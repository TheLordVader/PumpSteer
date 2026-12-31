"""Unified per-room thermal cooling model for PumpSteer.

Estimates each physical room sensor's cooling constant ``k_r`` (1/h) and thermal
time constant ``tau_r = 1 / k_r`` (h) solely from uninterrupted idle segments:
  dT_r/dt = -k_r * (T_r - T_out)

Physical inertia is learned strictly per physical room ID and aggregated with
equal weight across active rooms so comfort weights never alter learned room
or building time constants. Compatible with legacy 3.5 / 3.6.0-beta.10 restore
payloads (``thermal_clean_sessions_json``, ``sessions``, ``low_load_v1``).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional

K_MIN: float = 0.005  # tau = 200 h (clamped to TAU_MAX for planning)
K_MAX: float = 0.08  # tau = 12.5 h (clamped to TAU_MIN for planning)
TAU_MIN_HOURS: float = 15.0
TAU_MAX_HOURS: float = 100.0
DEFAULT_TAU_HOURS: float = 40.0
DEFAULT_K: float = 1.0 / DEFAULT_TAU_HOURS

MIN_CLEAN_DURATION_MINUTES: float = 45.0
MIN_DELTA_T_C: float = 3.0
MIN_DROP_SHORT_SESSION_C: float = 0.15
MAX_SAMPLE_GAP_SECONDS: float = 900.0
MAX_START_REPORT_AGE_SECONDS: float = MAX_SAMPLE_GAP_SECONDS
MAX_ROOM_SILENCE_SECONDS: float = (
    5400.0  # 90 min: tolerates sparse Zigbee, rejects frozen sensors
)
ACTIVE_HEATPUMP_POWER_KW: float = 0.25
SOLAR_DOWNWEIGHT_WM2: float = 150.0
SOLAR_REJECT_WM2: float = 250.0
MAX_INTRA_WARMING_C: float = 0.35
MAX_SENSOR_SPREAD_JUMP_C: float = 0.80
MAX_CLEAN_SESSIONS: int = 30
MIN_VALID_SESSIONS: int = 3
MIN_VALID_CONFIDENCE: float = 0.35

_PRIOR_WEIGHT_HOURS: float = 3.0
_SINGLE_ROOM: str = "_single"


def _weighted_median(items: list[tuple[float, float]]) -> float:
    if not items:
        return DEFAULT_K
    ordered = sorted(items, key=lambda pair: pair[0])
    half = sum(max(0.0, w) for _, w in ordered) * 0.5
    if half <= 0.0:
        return ordered[len(ordered) // 2][0]
    acc = 0.0
    for val, w in ordered:
        acc += max(0.0, w)
        if acc >= half:
            return val
    return ordered[-1][0]


def _clamp_tau(k: float) -> float:
    return max(TAU_MIN_HOURS, min(TAU_MAX_HOURS, 1.0 / max(k, 1e-6)))


def _localized_heat(rises: list[float]) -> bool:
    return (
        len(rises) >= 2
        and max(rises) >= 0.40
        and max(rises) - min(rises) >= MAX_SENSOR_SPREAD_JUMP_C
    )


def _finite(value: Any) -> Optional[float]:
    if type(value) not in (int, float):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _session_confidence(sessions: list["CleanSession"]) -> float:
    n = len(sessions)
    if n == 0:
        return 0.0
    count_score = min(1.0, n / 6.0)
    if n < 2:
        return round(0.35 * count_score, 3)
    med = _weighted_median([(s.k, s.effective_hours) for s in sessions])
    devs = sorted(abs(s.k - med) for s in sessions)
    spread = devs[min(len(devs) - 1, int(0.75 * (len(devs) - 1)))]
    return round(
        min(
            1.0,
            count_score * max(0.25, min(1.0, 1.0 - (spread / max(med, 1e-6)) * 2.0)),
        ),
        3,
    )


def _score_group_beats(scores: list[tuple[float, float, float]]) -> bool:
    if not scores:
        return False
    learned = math.fsum(s[0] for s in scores)
    persistent = math.fsum(s[1] for s in scores)
    prior = math.fsum(s[2] for s in scores)
    return learned < min(persistent, prior)


def _scores_valid(scores: list[tuple[float, float, float]]) -> bool:
    need = MIN_VALID_SESSIONS - 1
    return (
        len(scores) >= need
        and _score_group_beats(scores)
        and _score_group_beats(scores[-need:])
    )


def _parse_scores(raw: Any, limit: int) -> list[tuple[float, float, float]]:
    if not isinstance(raw, list) or limit <= 0:
        return []
    return [
        (float(r[0]), float(r[1]), float(r[2]))
        for r in raw[-limit:]
        if isinstance(r, list)
        and len(r) == 3
        and all(_finite(v) is not None for v in r)
        and r[0] >= 0
        and r[1] > 0
        and r[2] >= 0
    ]


@dataclass
class _RoomSegment:
    start_ts: float
    last_ts: float
    start_temp: float
    last_temp: float
    min_temp: float
    start_outdoor: float
    last_outdoor: float
    forecast_k: Optional[float]
    forecast_prior_hours: float
    outdoor_area_h: float = 0.0
    indoor_area_h: float = 0.0
    sample_count: int = 1
    solar_downweight_samples: int = 0
    report_checked: bool = False
    last_report_ts: float = 0.0
    max_report_gap_s: float = 0.0


@dataclass(frozen=True)
class CleanSession:
    """One verified idle-cooling observation used to fit ``k`` and ``tau``."""

    ended_ts: float
    duration_minutes: float
    k: float
    delta_t_mean: float
    drop_c: float
    weight: float = 1.0

    @property
    def effective_hours(self) -> float:
        return self.duration_minutes * self.weight / 60.0

    def to_row(self) -> list[float]:
        return [
            self.ended_ts,
            self.duration_minutes,
            self.k,
            self.delta_t_mean,
            self.drop_c,
            self.weight,
        ]

    @classmethod
    def from_row(cls, row: Any, *, versioned: bool = False) -> Optional["CleanSession"]:
        if not isinstance(row, (list, tuple)):
            return None
        if versioned or len(row) == 5:
            if len(row) != (6 if versioned else 5) or any(
                _finite(v) is None for v in row
            ):
                return None
            ts, dur, k, delta, drop = row[:5]
            weight = row[5] if versioned else 1.0
            if (
                ts >= 0
                and dur >= MIN_CLEAN_DURATION_MINUTES
                and K_MIN <= k <= K_MAX
                and delta >= MIN_DELTA_T_C
                and drop > 0
                and 0 < weight <= 1
            ):
                return cls(ts, dur, k, delta, drop, weight)
            return None
        if (
            len(row) not in (4, 6)
            or (len(row) == 6 and row[5])
            or any(_finite(v) is None for v in row[:4])
        ):
            return None
        k, dur, weight, drop = row[:4]
        if (
            K_MIN <= k <= K_MAX
            and dur >= MIN_CLEAN_DURATION_MINUTES
            and weight > 0
            and drop > 0
        ):
            delta = drop / (k * (dur / 60))
            if delta >= MIN_DELTA_T_C:
                return cls(0.0, dur, k, delta, drop, min(weight, 1.0))
        return None


class ThermalModel:
    """Per-room clean RC cooling estimator backed by uninterrupted idle segments."""

    def __init__(self) -> None:
        self._prior_tau_hours: float = DEFAULT_TAU_HOURS
        self._outcomes: list[list[float | None]] = []
        self._legacy_sessions: list[CleanSession] = []
        self._room_sessions: dict[str, list[CleanSession]] = {}
        self._room_scores: dict[str, list[tuple[float, float, float]]] = {}
        self._active_room_ids: Optional[set[str]] = None
        self._scores: list[tuple[float, float, float]] = []
        self._segments: dict[str, _RoomSegment] = {}
        self._deferred_rooms: dict[str, float] = {}
        self._expected_rooms: set[str] = set()
        self._segment_ts: Optional[float] = None
        self._external_heat_rejections: int = 0
        self._last_status: str = "observing"
        self._basis: str = "legacy_weighted"
        self._segment_basis: str = "commanded_brake"
        self._k_cached: float = DEFAULT_K
        self._k_seeded: Optional[float] = None
        self._recompute()

    def set_active_rooms(self, room_ids: Optional[Mapping[str, str]]) -> None:
        """Restrict building aggregation to currently configured physical rooms."""
        new_set = set(room_ids.values()) if room_ids else None
        if new_set != self._active_room_ids:
            self._active_room_ids = new_set
            self._recompute()

    def _active_rooms(self) -> list[str]:
        if self._active_room_ids is not None:
            matched = sorted(
                rid for rid in self._active_room_ids if self._room_sessions.get(rid)
            )
            if matched:
                return matched
            if len(self._room_sessions) == 1 and _SINGLE_ROOM in self._room_sessions:
                return [_SINGLE_ROOM]
            return []
        return sorted(rid for rid, rows in self._room_sessions.items() if rows)

    def _all_sessions(self) -> list[CleanSession]:
        rooms = self._active_rooms()
        if rooms:
            return [s for rid in rooms for s in self._room_sessions[rid]]
        return (
            self._legacy_sessions
            if self._active_room_ids is None or not self._room_sessions
            else []
        )

    def _room_k(self, rid: str) -> Optional[float]:
        rows = self._room_sessions.get(rid)
        return (
            _weighted_median([(s.k, s.effective_hours) for s in rows]) if rows else None
        )

    def _learned_k_and_hours(self) -> tuple[Optional[float], float]:
        rooms = self._active_rooms()
        if rooms:
            ks = [self._room_k(rid) for rid in rooms]
            hours = [
                sum(s.effective_hours for s in self._room_sessions[rid])
                for rid in rooms
            ]
            return math.fsum(ks) / len(ks), math.fsum(hours) / len(hours)  # type: ignore[arg-type]
        if self._legacy_sessions and not self._room_sessions:
            items = [(s.k, s.effective_hours) for s in self._legacy_sessions]
            return _weighted_median(items), sum(w for _, w in items)
        return None, 0.0

    @property
    def k(self) -> float:
        return self._k_cached

    @property
    def tau_hours(self) -> float:
        return _clamp_tau(self._k_cached)

    @property
    def tau_prior_hours(self) -> float:
        return self._prior_tau_hours

    @property
    def tau_learned_hours(self) -> Optional[float]:
        learned_k, _ = self._learned_k_and_hours()
        return _clamp_tau(learned_k) if learned_k is not None else None

    def _active_scores_valid(self) -> bool:
        if not self._scores:
            return False
        rooms = self._active_rooms()
        if rooms and any(rid in self._room_scores for rid in rooms):
            need = MIN_VALID_SESSIONS - 1
            all_scores = [sc for rid in rooms for sc in self._room_scores.get(rid, [])]
            recent = [
                sc for rid in rooms for sc in self._room_scores.get(rid, [])[-need:]
            ]
            return (
                len(all_scores) >= need
                and _score_group_beats(all_scores)
                and _score_group_beats(recent)
            )
        return _scores_valid(self._scores) if not self._room_sessions else False

    @property
    def tau_valid(self) -> bool:
        sessions = self._all_sessions()
        if self.clean_session_count < MIN_VALID_SESSIONS or not sessions:
            return False
        at_bound = sum(1 for s in sessions if s.k <= K_MIN * 1.1 or s.k >= K_MAX * 0.90)
        if at_bound * 2 > len(sessions) or self.confidence < MIN_VALID_CONFIDENCE:
            return False
        if self._active_room_ids is not None and self._room_sessions:
            if len(self._active_rooms()) < len(self._active_room_ids):
                return False
        return self._active_scores_valid()

    @property
    def tau_source(self) -> str:
        """Honest provenance label for the displayed thermal time constant."""
        if self.tau_valid:
            return "verified"
        if self._legacy_sessions and not self._room_sessions:
            return "legacy"
        if self.clean_session_count > 0:
            return "preliminary"
        return "prior"

    @property
    def clean_session_count(self) -> int:
        rooms = self._active_rooms()
        if rooms:
            return max(len(self._room_sessions[rid]) for rid in rooms)
        return len(self._legacy_sessions) if not self._room_sessions else 0

    @property
    def external_heat_rejections(self) -> int:
        return self._external_heat_rejections

    @property
    def last_session_status(self) -> str:
        return self._last_status

    @property
    def segment_active(self) -> bool:
        return bool(self._segments)

    @property
    def confidence(self) -> float:
        rooms = self._active_rooms()
        if rooms:
            vals = [_session_confidence(self._room_sessions[rid]) for rid in rooms]
            return round(math.fsum(vals) / len(vals), 3)
        if self._legacy_sessions and not self._room_sessions:
            return _session_confidence(self._legacy_sessions)
        return 0.0 if (self._k_seeded is None or self._room_sessions) else 0.25

    def room_tau_hours(self, room_id: str) -> Optional[float]:
        rk = self._room_k(room_id)
        return round(_clamp_tau(rk), 2) if rk is not None else None

    def room_summary(self, room_ids: Mapping[str, str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for entity_id, rid in room_ids.items():
            rows = self._room_sessions.get(rid)
            if not rows:
                continue
            rk = self._room_k(rid)
            at_bound = sum(1 for s in rows if s.k <= K_MIN * 1.1 or s.k >= K_MAX * 0.90)
            conf = _session_confidence(rows)
            out[entity_id] = {
                "tau_hours": round(_clamp_tau(rk), 2),  # type: ignore[arg-type]
                "k": round(rk, 5),  # type: ignore[arg-type]
                "sessions": len(rows),
                "confidence_percent": round(conf * 100.0, 1),
                "valid": (
                    len(rows) >= MIN_VALID_SESSIONS
                    and at_bound * 2 <= len(rows)
                    and conf >= MIN_VALID_CONFIDENCE
                    and _scores_valid(self._room_scores.get(rid, []))
                ),
            }
        return out

    def building_summary(self, room_ids: Mapping[str, str]) -> dict[str, Any]:
        """Honest building inertia summary with coverage, basis, and weight flag."""
        self.set_active_rooms(room_ids)
        active = self._active_rooms()
        total = len(set(room_ids.values()))
        covered = len(active)
        full_cov = (covered == total) if total > 0 else bool(covered)
        using_rooms = bool(active)
        basis = (
            self._basis
            if using_rooms
            else (
                "legacy_weighted"
                if self._legacy_sessions and not self._room_sessions
                else "none"
            )
        )
        learned = self.tau_learned_hours
        return {
            "tau_hours": round(self.tau_hours, 2),
            "tau_learned_hours": round(learned, 2) if learned is not None else None,
            "sessions": self.clean_session_count,
            "confidence_percent": round(self.confidence * 100.0, 1),
            "valid": self.tau_valid and full_cov,
            "weight_independent": using_rooms,
            "basis": basis,
            "rooms_covered": covered,
            "rooms_total": total,
            "full_coverage": full_cov,
        }

    def projected_k(
        self, weights: Mapping[str, float], room_ids: Mapping[str, str]
    ) -> Optional[float]:
        active = [
            (float(w), self._room_k(room_ids.get(eid, eid)))
            for eid, w in weights.items()
            if w > 0.0
        ]
        if not active or any(rk is None for _, rk in active):
            return None
        return sum(w * rk for w, rk in active) / sum(w for w, _ in active)  # type: ignore[operator]

    def projected_tau_hours(
        self, weights: Mapping[str, float], room_ids: Mapping[str, str]
    ) -> Optional[float]:
        pk = self.projected_k(weights, room_ids)
        return round(_clamp_tau(pk), 2) if pk is not None else None

    def set_prior_tau_hours(self, tau_hours: float) -> None:
        val = _finite(tau_hours)
        if val is None or val <= 0.0:
            return
        clamped = max(TAU_MIN_HOURS, min(TAU_MAX_HOURS, val))
        if abs(clamped - self._prior_tau_hours) > 1e-4:
            self._scores.clear()
            self._room_scores.clear()
            self._prior_tau_hours = clamped
            self._recompute()

    def _recompute(self) -> None:
        k_prior = 1.0 / max(TAU_MIN_HOURS, min(TAU_MAX_HOURS, self._prior_tau_hours))
        learned_k, total_hours = self._learned_k_and_hours()
        if learned_k is None:
            self._k_cached = (
                self._k_seeded
                if (self._k_seeded is not None and not self._room_sessions)
                else k_prior
            )
            return
        w = total_hours / (total_hours + _PRIOR_WEIGHT_HOURS)
        self._k_cached = max(K_MIN, min(K_MAX, (1.0 - w) * k_prior + w * learned_k))

    def _close_room(
        self, rid: str, seg: _RoomSegment
    ) -> Optional[tuple[float, float, float]]:
        dur_min = (seg.last_ts - seg.start_ts) / 60.0
        if dur_min < MIN_CLEAN_DURATION_MINUTES or seg.sample_count < 2:
            return None
        if seg.report_checked:
            tail_gap = max(0.0, seg.last_ts - seg.last_report_ts)
            if (
                seg.last_report_ts <= seg.start_ts
                or max(seg.max_report_gap_s, tail_gap) > MAX_ROOM_SILENCE_SECONDS
            ):
                self._last_status = "stale_room_sensor"
                return None
        duration_h = dur_min / 60.0
        dt_mean = (seg.indoor_area_h - seg.outdoor_area_h) / duration_h
        drop_c = seg.start_temp - seg.last_temp
        if dt_mean < MIN_DELTA_T_C or drop_c <= 0.0:
            self._last_status = "no_cooling"
            return None
        if dur_min < 90.0 and drop_c < MIN_DROP_SHORT_SESSION_C:
            self._last_status = "below_resolution"
            return None
        k_obs = drop_c / (duration_h * dt_mean)
        if not (K_MIN <= k_obs <= K_MAX):
            self._last_status = "out_of_bounds"
            return None
        prev_rows = self._room_sessions.setdefault(rid, [])
        if prev_rows and seg.start_ts < prev_rows[-1].ended_ts:
            self._last_status = "overlap"
            return None
        score: Optional[tuple[float, float, float]] = None
        if (
            seg.forecast_k is not None
            and seg.forecast_prior_hours == self._prior_tau_hours
        ):
            exp = (seg.start_temp - seg.start_outdoor) * (
                -math.expm1(-seg.forecast_k * duration_h)
            )
            prior = (seg.start_temp - seg.start_outdoor) * (
                -math.expm1(-duration_h / seg.forecast_prior_hours)
            )
            score = (abs(exp - drop_c), drop_c, abs(prior - drop_c))
            rscores = self._room_scores.setdefault(rid, [])
            rscores.append(score)
            del rscores[:-MAX_CLEAN_SESSIONS]
        weight = (
            0.4 if seg.solar_downweight_samples > max(1, seg.sample_count // 3) else 1.0
        )
        prev_rows.append(
            CleanSession(seg.last_ts, dur_min, k_obs, dt_mean, drop_c, weight)
        )
        del prev_rows[:-MAX_CLEAN_SESSIONS]
        return score

    def _new_segment(
        self,
        rid: str,
        now_ts: float,
        temp: float,
        outdoor: float,
        solar_mild: bool,
        checked: bool,
        rep: Optional[float],
    ) -> _RoomSegment:
        rk = self._room_k(rid)
        return _RoomSegment(
            start_ts=now_ts,
            last_ts=now_ts,
            start_temp=temp,
            last_temp=temp,
            min_temp=temp,
            start_outdoor=outdoor,
            last_outdoor=outdoor,
            forecast_k=1.0 / _clamp_tau(rk) if rk is not None else None,
            forecast_prior_hours=self._prior_tau_hours,
            solar_downweight_samples=1 if solar_mild else 0,
            report_checked=checked,
            last_report_ts=rep if rep is not None else 0.0,
        )

    def _close_segment(self, *, external_heat: bool = False) -> None:
        segments = self._segments
        self._segments = {}
        self._deferred_rooms = {}
        self._expected_rooms = set()
        self._segment_ts = None
        if not segments:
            return
        if external_heat:
            self._external_heat_rejections += 1
            self._last_status = "external_heat"
            return
        accepted = 0
        ep_scores: list[tuple[float, float, float]] = []
        prior_status = self._last_status
        self._last_status = "too_short"
        for rid in sorted(segments):
            score = self._close_room(rid, segments[rid])
            if (
                self._room_sessions.get(rid)
                and self._room_sessions[rid][-1].ended_ts == segments[rid].last_ts
            ):
                accepted += 1
                if score is not None:
                    ep_scores.append(score)
        if accepted:
            self._basis = self._segment_basis
            if ep_scores:
                n = len(ep_scores)
                self._scores.append(
                    tuple(math.fsum(s[i] for s in ep_scores) / n for i in range(3))
                )  # type: ignore[arg-type]
                del self._scores[:-MAX_CLEAN_SESSIONS]
            self._last_status = "clean"
            self._recompute()
        elif self._last_status == "too_short" and prior_status in (
            "disturbed_warming",
            "small_delta_t",
        ):
            self._last_status = prior_status

    def observe(
        self,
        *,
        active: bool,
        now: datetime,
        indoor: float,
        outdoor: float,
        sensor_temps: Optional[Mapping[str, float]] = None,
        room_ids: Optional[Mapping[str, str]] = None,
        room_reports: Optional[Mapping[str, Optional[float]]] = None,
        solar_wm2: Optional[float] = None,
        sh_power_kw: Optional[float] = None,
        compressor_on: Optional[bool] = None,
        external_heat_observed: bool = False,
        external_afterheat_observed: bool = False,
        basis: str = "commanded_brake",
    ) -> None:
        """Feed one control cycle into the per-room idle-cooling estimator."""
        if room_ids:
            self.set_active_rooms(room_ids)
        if not (math.isfinite(indoor) and math.isfinite(outdoor)):
            self.cancel_segment("invalid_input")
            return
        if not active:
            self._close_segment()
            return
        now_ts = now.timestamp()
        if not math.isfinite(now_ts):
            self.cancel_segment("invalid_input")
            return
        if external_heat_observed or external_afterheat_observed:
            if self._segments:
                self._close_segment(external_heat=True)
            else:
                self._external_heat_rejections += 1
                self._last_status = "external_heat"
            return

        hp_active = (
            sh_power_kw is not None
            and math.isfinite(sh_power_kw)
            and sh_power_kw >= ACTIVE_HEATPUMP_POWER_KW
        ) or compressor_on is True
        solar_valid = solar_wm2 is not None and math.isfinite(solar_wm2)
        reason = (
            "solar_disturbance"
            if solar_valid and solar_wm2 >= SOLAR_REJECT_WM2
            else ("heatpump_active_during_brake" if hp_active else None)
        )
        if reason:
            had_seg = bool(self._segments)
            self._close_segment()
            if not had_seg or self._last_status != "clean":
                self._last_status = reason
            return

        readings: dict[str, float] = {}
        reports_by_rid: dict[str, float] = {}
        checked_rids: set[str] = set()
        if sensor_temps:
            for eid, val in sensor_temps.items():
                if type(val) in (int, float) and math.isfinite(float(val)):
                    rid = (
                        room_ids.get(str(eid), str(eid))
                        if room_ids is not None
                        else str(eid)
                    )
                    readings[rid] = float(val)
                    if room_reports and eid in room_reports:
                        checked_rids.add(rid)
                        rep_val = room_reports[eid]
                        if rep_val is not None and math.isfinite(rep_val):
                            reports_by_rid[rid] = float(rep_val)
        if not readings:
            readings[_SINGLE_ROOM] = float(indoor)

        if self._segments and set(readings) != self._expected_rooms:
            self.cancel_segment("temperature_sources_changed")
        if self._segment_ts is not None and now_ts == self._segment_ts:
            return
        if (
            self._segment_ts is None
            or (now_ts - self._segment_ts) > MAX_SAMPLE_GAP_SECONDS
            or now_ts < self._segment_ts
        ):
            if self._segments:
                self._close_segment()
            solar_mild = solar_valid and solar_wm2 >= SOLAR_DOWNWEIGHT_WM2
            self._deferred_rooms = {}
            self._expected_rooms = set(readings)
            self._segment_basis = basis
            skipped_stale = False
            for rid, temp in readings.items():
                if temp - outdoor < MIN_DELTA_T_C:
                    continue
                rep = reports_by_rid.get(rid)
                if rid in checked_rids:
                    if rep is None:
                        skipped_stale = True
                        continue
                    if now_ts - rep > MAX_START_REPORT_AGE_SECONDS:
                        skipped_stale = True
                        self._deferred_rooms[rid] = rep
                        continue
                self._segments[rid] = self._new_segment(
                    rid, now_ts, temp, outdoor, solar_mild, rid in checked_rids, rep
                )
            if self._segments:
                self._segment_ts = now_ts
            else:
                self._deferred_rooms = {}
                self._expected_rooms = set()
                self._last_status = (
                    "stale_room_sensor" if skipped_stale else "small_delta_t"
                )
            return

        if _localized_heat(
            [readings[rid] - seg.start_temp for rid, seg in self._segments.items()]
        ):
            self.cancel_segment("localized_heat")
            return

        solar_mild = solar_valid and solar_wm2 >= SOLAR_DOWNWEIGHT_WM2
        dropped_reason: Optional[str] = None
        for rid, seg in list(self._segments.items()):
            temp = readings[rid]
            seg.min_temp = min(seg.min_temp, temp)
            if temp - seg.min_temp > MAX_INTRA_WARMING_C:
                del self._segments[rid]
                dropped_reason = "disturbed_warming"
                continue
            if temp - outdoor < MIN_DELTA_T_C:
                del self._segments[rid]
                dropped_reason = "small_delta_t"
                continue
            rep = reports_by_rid.get(rid)
            if rep is not None and seg.report_checked and rep > seg.last_report_ts:
                seg.max_report_gap_s = max(
                    seg.max_report_gap_s, rep - seg.last_report_ts
                )
                seg.last_report_ts = rep
            dt_h = (now_ts - seg.last_ts) / 3600.0
            seg.indoor_area_h += 0.5 * (seg.last_temp + temp) * dt_h
            seg.outdoor_area_h += 0.5 * (seg.last_outdoor + outdoor) * dt_h
            seg.last_ts = now_ts
            seg.last_temp = temp
            seg.last_outdoor = outdoor
            seg.sample_count += 1
            if solar_mild:
                seg.solar_downweight_samples += 1

        for rid, prev_rep in list(self._deferred_rooms.items()):
            rep = reports_by_rid.get(rid)
            if (
                rep is not None
                and rep > prev_rep
                and now_ts - rep <= MAX_START_REPORT_AGE_SECONDS
            ):
                del self._deferred_rooms[rid]
                if rid in readings and readings[rid] - outdoor >= MIN_DELTA_T_C:
                    self._segments[rid] = self._new_segment(
                        rid, now_ts, readings[rid], outdoor, solar_mild, True, rep
                    )

        if not self._segments:
            self._deferred_rooms = {}
            self._segment_ts = None
            self._expected_rooms = set()
            if dropped_reason:
                self._last_status = dropped_reason
        else:
            self._segment_ts = now_ts

    def cancel_segment(self, reason: str = "interrupted") -> None:
        if self._segments or self._deferred_rooms:
            self._segments = {}
            self._deferred_rooms = {}
            self._expected_rooms = set()
            self._segment_ts = None
            self._last_status = reason

    def export_state(self) -> dict[str, Any]:
        single = self._room_sessions.get(_SINGLE_ROOM)
        return {
            "low_load_v1": [row.copy() for row in self._outcomes],
            "thermal_k_restore": round(self._k_cached, 6),
            "thermal_k_valid": self.tau_valid,
            "seeded": self._k_seeded is not None,
            "validation_prior_hours": self._prior_tau_hours,
            "forward_errors": [list(pair) for pair in self._scores],
            "thermal_external_heat_rejections": self._external_heat_rejections,
            "thermal_last_session_status": self._last_status,
            "basis": self._basis,
            "sessions": [
                s.to_row() for s in (single if single else self._legacy_sessions)
            ],
            "room_sessions": {
                rid: [s.to_row() for s in rows]
                for rid, rows in sorted(self._room_sessions.items())
                if rows
            },
            "room_scores": {
                rid: [list(p) for p in rows]
                for rid, rows in sorted(self._room_scores.items())
                if rows
            },
        }

    def restore_state(
        self, data: Any, fallback_attrs: Optional[dict[str, Any]] = None
    ) -> None:
        src = data if isinstance(data, dict) else {}
        attrs = fallback_attrs if isinstance(fallback_attrs, dict) else {}
        self._segments = {}
        self._deferred_rooms = {}
        self._expected_rooms = set()
        self._segment_ts = None
        self._outcomes = [
            row.copy()
            for row in (
                src.get("low_load_v1")
                if isinstance(src.get("low_load_v1"), list)
                else []
            )[-MAX_CLEAN_SESSIONS:]
            if isinstance(row, list)
            and len(row) == 6
            and all(
                type(v) in (float, int) and -1e12 < v < 1e12
                for v in (row[:5] if row[5] is None else row)
            )
            and row[0] > 0
            and 3600 <= row[1] <= 3600 + MAX_SAMPLE_GAP_SECONDS
            and MIN_DELTA_T_C <= row[3] < 200
            and all(abs(v) < 100 for v in (row[2], row[4], row[5] or 0))
        ]
        self._room_sessions = {}
        self._room_scores = {}
        raw_rooms = src.get("room_sessions")
        if isinstance(raw_rooms, dict):
            for rid, rrows in raw_rooms.items():
                if isinstance(rid, str) and isinstance(rrows, list):
                    parsed = [
                        s
                        for r in rrows
                        if (s := CleanSession.from_row(r, versioned=True)) is not None
                    ][-MAX_CLEAN_SESSIONS:]
                    if parsed:
                        self._room_sessions[rid] = parsed

        versioned = "sessions" in src
        rows = src.get("sessions")
        if not versioned:
            try:
                rows = json.loads(
                    src.get("thermal_clean_sessions_json")
                    or attrs.get("thermal_clean_sessions_json")
                    or "[]"
                )
            except (TypeError, ValueError):
                rows = []
        legacy = [
            s
            for r in (rows if isinstance(rows, list) else [])
            if (s := CleanSession.from_row(r, versioned=versioned)) is not None
        ][-MAX_CLEAN_SESSIONS:]
        self._legacy_sessions = [] if _SINGLE_ROOM in self._room_sessions else legacy

        rej = src.get(
            "thermal_external_heat_rejections",
            attrs.get("thermal_external_heat_rejections", 0),
        )
        if type(rej) is int and rej >= 0:
            self._external_heat_rejections = rej
        status = src.get(
            "thermal_last_session_status", attrs.get("thermal_last_session_status")
        )
        if isinstance(status, str) and status:
            self._last_status = status
        basis = src.get("basis")
        self._basis = (
            basis
            if basis in ("verified_idle", "commanded_brake", "legacy_weighted")
            else ("commanded_brake" if self._room_sessions else "legacy_weighted")
        )

        self._scores = []
        prior = _finite(src.get("validation_prior_hours"))
        if (
            (versioned or self._room_sessions)
            and prior is not None
            and TAU_MIN_HOURS <= prior <= TAU_MAX_HOURS
        ):
            self._prior_tau_hours = prior
            self._scores = _parse_scores(
                src.get("forward_errors"), self.clean_session_count
            )
            raw_rs = src.get("room_scores") if self._scores else None
            if isinstance(raw_rs, dict):
                for rid, rrows in self._room_sessions.items():
                    parsed_rs = _parse_scores(raw_rs.get(rid), len(rrows))
                    if parsed_rs:
                        self._room_scores[rid] = parsed_rs

        saved_k = _finite(
            src.get(
                "thermal_k_restore",
                attrs.get("thermal_k_restore", attrs.get("thermal_k")),
            )
        )
        k_valid = src.get("thermal_k_valid", attrs.get("thermal_k_valid"))
        self._k_seeded = (
            saved_k
            if saved_k is not None
            and (k_valid is True or src.get("seeded") is True)
            and K_MIN <= saved_k <= K_MAX
            else None
        )
        self._recompute()
