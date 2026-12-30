"""Unified per-room thermal cooling model for PumpSteer.

Estimates each physical room sensor's cooling constant ``k_r`` (1/h) and thermal
time constant ``tau_r = 1 / k_r`` (h) solely from uninterrupted, idle cooling
segments observed during active braking:
  dT_r/dt = -k_r * (T_r - T_out)

Key properties:
- Physical inertia is learned strictly per physical room sensor. Changing the
  user's comfort weights never alters learned room or building time constants.
- Building inertia aggregates learned room rates with equal weight across
  rooms. A comfort-weighted projection is available on demand without mutating
  learned physical state.
- A brief heat-pump pulse restarts the current segment instead of discarding the
  whole brake block. External heat, strong solar irradiance, stale readings, and
  cross-room localized heat reject the affected segment cleanly.
- Compatible with legacy ``3.5.0-beta.6`` / ``3.6.0-beta.10`` restore payloads
  (``thermal_clean_sessions_json``, ``sessions``, and ``thermal_k_restore``).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional

# Bounds and defaults
K_MIN: float = 0.005  # tau = 200 h (clamped to TAU_MAX for planning)
K_MAX: float = 0.08  # tau = 12.5 h (clamped to TAU_MIN for planning)
TAU_MIN_HOURS: float = 15.0
TAU_MAX_HOURS: float = 100.0
DEFAULT_TAU_HOURS: float = 40.0
DEFAULT_K: float = 1.0 / DEFAULT_TAU_HOURS

# Qualification rules for a clean idle-cooling segment
MIN_CLEAN_DURATION_MINUTES: float = 45.0
MIN_DELTA_T_C: float = 3.0
MIN_DROP_SHORT_SESSION_C: float = 0.15
MAX_SAMPLE_GAP_SECONDS: float = 900.0  # 15 min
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
    """Return weighted median of (value, weight) pairs."""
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
    consistency = max(0.25, min(1.0, 1.0 - (spread / max(med, 1e-6)) * 2.0))
    return round(min(1.0, count_score * consistency), 3)


def _scores_valid(scores: list[tuple[float, float, float]]) -> bool:
    return len(scores) >= MIN_VALID_SESSIONS - 1 and all(
        sum(learned) < min(sum(persistent), sum(prior))
        for learned, persistent, prior in (
            zip(*scores),
            zip(*scores[-(MIN_VALID_SESSIONS - 1) :]),
        )
    )


def _parse_scores(raw: Any, limit: int) -> list[tuple[float, float, float]]:
    if not isinstance(raw, list) or limit <= 0:
        return []
    out: list[tuple[float, float, float]] = []
    for row in raw[-limit:]:
        if (
            isinstance(row, list)
            and len(row) == 3
            and all(_finite(v) is not None for v in row)
            and row[0] >= 0
            and row[1] > 0
            and row[2] >= 0
        ):
            out.append((float(row[0]), float(row[1]), float(row[2])))
    return out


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
        # Zero is the explicit unknown end time of an imported 3.5 observation.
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
        # 3.5: k, minutes, weight, drop, telemetry flag, bound flag.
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
        self._scores: list[tuple[float, float, float]] = []
        self._segments: dict[str, _RoomSegment] = {}
        self._expected_rooms: set[str] = set()
        self._segment_ts: Optional[float] = None
        self._external_heat_rejections: int = 0
        self._last_status: str = "observing"
        self._k_cached: float = DEFAULT_K
        self._k_seeded: Optional[float] = None
        self._recompute()

    # ── Internal helpers ─────────────────────────────────────────────────────

    def _active_rooms(self) -> list[str]:
        return sorted(rid for rid, rows in self._room_sessions.items() if rows)

    def _all_sessions(self) -> list[CleanSession]:
        rooms = self._active_rooms()
        if rooms:
            return [s for rid in rooms for s in self._room_sessions[rid]]
        return self._legacy_sessions

    def _room_k(self, rid: str) -> Optional[float]:
        rows = self._room_sessions.get(rid)
        if not rows:
            return None
        return _weighted_median([(s.k, s.effective_hours) for s in rows])

    def _learned_k_and_hours(self) -> tuple[Optional[float], float]:
        rooms = self._active_rooms()
        if rooms:
            ks = [self._room_k(rid) for rid in rooms]
            hours = [
                sum(s.effective_hours for s in self._room_sessions[rid])
                for rid in rooms
            ]
            return sum(ks) / len(ks), sum(hours) / len(hours)  # type: ignore[arg-type]
        if self._legacy_sessions:
            items = [(s.k, s.effective_hours) for s in self._legacy_sessions]
            return _weighted_median(items), sum(w for _, w in items)
        return None, 0.0

    # ── Public properties ────────────────────────────────────────────────────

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

    @property
    def tau_valid(self) -> bool:
        sessions = self._all_sessions()
        if self.clean_session_count < MIN_VALID_SESSIONS or not sessions:
            return False
        at_bound = sum(1 for s in sessions if s.k <= K_MIN * 1.1 or s.k >= K_MAX * 0.90)
        if at_bound * 2 > len(sessions):
            return False
        return self.confidence >= MIN_VALID_CONFIDENCE and _scores_valid(self._scores)

    @property
    def clean_session_count(self) -> int:
        rooms = self._active_rooms()
        if rooms:
            return max(len(self._room_sessions[rid]) for rid in rooms)
        return len(self._legacy_sessions)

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
            return round(sum(vals) / len(vals), 3)
        if self._legacy_sessions:
            return _session_confidence(self._legacy_sessions)
        return 0.0 if self._k_seeded is None else 0.25

    def room_tau_hours(self, room_id: str) -> Optional[float]:
        rk = self._room_k(room_id)
        return round(_clamp_tau(rk), 2) if rk is not None else None

    def room_summary(self, room_ids: Mapping[str, str]) -> dict[str, dict[str, Any]]:
        """Return compact weight-independent inertia metrics per physical room."""
        out: dict[str, dict[str, Any]] = {}
        for entity_id, rid in room_ids.items():
            rows = self._room_sessions.get(rid)
            if not rows:
                continue
            rk = self._room_k(rid)
            scores = self._room_scores.get(rid, [])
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
                    and _scores_valid(scores)
                ),
            }
        return out

    def projected_k(
        self, weights: Mapping[str, float], room_ids: Mapping[str, str]
    ) -> Optional[float]:
        """Derive a comfort-weighted cooling rate without mutating physical state."""
        active = [
            (float(w), self._room_k(room_ids.get(eid, eid)))
            for eid, w in weights.items()
            if w > 0.0
        ]
        if not active or any(rk is None for _, rk in active):
            return None
        total = sum(w for w, _ in active)
        return sum(w * rk for w, rk in active) / total  # type: ignore[operator]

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

    # ── Segment observation ──────────────────────────────────────────────────

    def _recompute(self) -> None:
        k_prior = 1.0 / max(TAU_MIN_HOURS, min(TAU_MAX_HOURS, self._prior_tau_hours))
        learned_k, total_hours = self._learned_k_and_hours()
        if learned_k is None:
            self._k_cached = self._k_seeded if self._k_seeded is not None else k_prior
            return
        weight_learned = total_hours / (total_hours + _PRIOR_WEIGHT_HOURS)
        blended = (1.0 - weight_learned) * k_prior + weight_learned * learned_k
        self._k_cached = max(K_MIN, min(K_MAX, blended))

    def _close_room(
        self, rid: str, seg: _RoomSegment
    ) -> Optional[tuple[float, float, float]]:
        dur_min = (seg.last_ts - seg.start_ts) / 60.0
        if dur_min < MIN_CLEAN_DURATION_MINUTES or seg.sample_count < 2:
            return None
        duration_h = dur_min / 60.0
        dt_mean = seg.indoor_area_h / duration_h - seg.outdoor_area_h / duration_h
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
            expected = (seg.start_temp - seg.start_outdoor) * (
                -math.expm1(-seg.forecast_k * duration_h)
            )
            prior = (seg.start_temp - seg.start_outdoor) * (
                -math.expm1(-duration_h / seg.forecast_prior_hours)
            )
            score = (abs(expected - drop_c), drop_c, abs(prior - drop_c))
            rscores = self._room_scores.setdefault(rid, [])
            rscores.append(score)
            if len(rscores) > MAX_CLEAN_SESSIONS:
                del rscores[:-MAX_CLEAN_SESSIONS]
        weight = (
            0.4 if seg.solar_downweight_samples > max(1, seg.sample_count // 3) else 1.0
        )
        prev_rows.append(
            CleanSession(
                ended_ts=seg.last_ts,
                duration_minutes=dur_min,
                k=k_obs,
                delta_t_mean=dt_mean,
                drop_c=drop_c,
                weight=weight,
            )
        )
        if len(prev_rows) > MAX_CLEAN_SESSIONS:
            del prev_rows[:-MAX_CLEAN_SESSIONS]
        return score

    def _close_segment(self, *, external_heat: bool = False) -> None:
        segments = self._segments
        self._segments = {}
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
            if rid in self._room_sessions and (
                self._room_sessions[rid]
                and self._room_sessions[rid][-1].ended_ts == segments[rid].last_ts
            ):
                accepted += 1
                if score is not None:
                    ep_scores.append(score)
        if accepted:
            if ep_scores:
                n = len(ep_scores)
                self._scores.append(
                    (
                        sum(s[0] for s in ep_scores) / n,
                        sum(s[1] for s in ep_scores) / n,
                        sum(s[2] for s in ep_scores) / n,
                    )
                )
                if len(self._scores) > MAX_CLEAN_SESSIONS:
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
        solar_wm2: Optional[float] = None,
        sh_power_kw: Optional[float] = None,
        compressor_on: Optional[bool] = None,
        external_heat_observed: bool = False,
        external_afterheat_observed: bool = False,
    ) -> None:
        """Feed one control cycle into the per-room idle-cooling estimator."""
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
        if solar_valid and solar_wm2 >= SOLAR_REJECT_WM2:
            reason = "solar_disturbance"
        elif hp_active:
            reason = "heatpump_active_during_brake"
        else:
            reason = None
        if reason:
            had_seg = bool(self._segments)
            self._close_segment()
            if not had_seg or self._last_status != "clean":
                self._last_status = reason
            return

        # Map finite sensors onto weight-independent physical room IDs.
        readings: dict[str, float] = {}
        if sensor_temps:
            for eid, val in sensor_temps.items():
                if type(val) in (int, float) and math.isfinite(float(val)):
                    rid = (
                        room_ids.get(str(eid), str(eid))
                        if room_ids is not None
                        else str(eid)
                    )
                    readings[rid] = float(val)
        if not readings:
            readings[_SINGLE_ROOM] = float(indoor)

        if self._segments and set(readings) != self._expected_rooms:
            # Restart only when the actual configured sensor set changes.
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
            self._expected_rooms = set(readings)
            started = 0
            for rid, temp in readings.items():
                if temp - outdoor < MIN_DELTA_T_C:
                    continue
                rk = self._room_k(rid)
                self._segments[rid] = _RoomSegment(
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
                )
                started += 1
            if started:
                self._segment_ts = now_ts
            else:
                self._expected_rooms = set()
                self._last_status = "small_delta_t"
            return

        # Per-room warming & delta-T isolation, plus cross-room stove guard.
        deltas = [readings[rid] - seg.start_temp for rid, seg in self._segments.items()]
        if _localized_heat(deltas):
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
            dt_h = (now_ts - seg.last_ts) / 3600.0
            seg.indoor_area_h += 0.5 * (seg.last_temp + temp) * dt_h
            seg.outdoor_area_h += 0.5 * (seg.last_outdoor + outdoor) * dt_h
            seg.last_ts = now_ts
            seg.last_temp = temp
            seg.last_outdoor = outdoor
            seg.sample_count += 1
            if solar_mild:
                seg.solar_downweight_samples += 1

        if not self._segments:
            self._segment_ts = None
            self._expected_rooms = set()
            if dropped_reason:
                self._last_status = dropped_reason
        else:
            self._segment_ts = now_ts

    def cancel_segment(self, reason: str = "interrupted") -> None:
        """Discard in-progress segments (e.g. sensor swap or safe mode)."""
        if self._segments:
            self._segments = {}
            self._expected_rooms = set()
            self._segment_ts = None
            self._last_status = reason

    # ── Persistence (compatible with beta.6 / beta.10) ───────────────────────

    def export_state(self) -> dict[str, Any]:
        single = self._room_sessions.get(_SINGLE_ROOM)
        # Preserve legacy weighted sessions verbatim for beta.10 rollback unless
        # operating in single-sensor mode (where _single IS the physical series).
        compat_sessions = single if single else self._legacy_sessions
        return {
            "low_load_v1": [row.copy() for row in self._outcomes],
            "thermal_k_restore": round(self._k_cached, 6),
            "thermal_k_valid": self.tau_valid,
            "seeded": self._k_seeded is not None,
            "validation_prior_hours": self._prior_tau_hours,
            "forward_errors": [list(pair) for pair in self._scores],
            "thermal_external_heat_rejections": self._external_heat_rejections,
            "thermal_last_session_status": self._last_status,
            "sessions": [s.to_row() for s in compat_sessions],
            "room_sessions": {
                rid: [s.to_row() for s in rows]
                for rid, rows in sorted(self._room_sessions.items())
                if rows
            },
            "room_scores": {
                rid: [list(pair) for pair in rows]
                for rid, rows in sorted(self._room_scores.items())
                if rows
            },
        }

    def restore_state(
        self, data: Any, fallback_attrs: Optional[dict[str, Any]] = None
    ) -> None:
        """Read cooling_v1 (per-room or legacy), or import 3.5 observations once."""
        src = data if isinstance(data, dict) else {}
        attrs = fallback_attrs if isinstance(fallback_attrs, dict) else {}
        self._segments = {}
        self._segment_ts = None
        self._outcomes = []
        history = src.get("low_load_v1")
        if isinstance(history, list):
            for row in history[-MAX_CLEAN_SESSIONS:]:
                if (
                    isinstance(row, list)
                    and len(row) == 6
                    and all(
                        type(v) in (float, int) and -1e12 < v < 1e12
                        for v in (row[:5] if row[5] is None else row)
                    )
                    and row[0] > 0
                    and (
                        not self._outcomes
                        or row[0] >= self._outcomes[-1][0] + self._outcomes[-1][1]
                    )
                    and 3600 <= row[1] <= 3600 + MAX_SAMPLE_GAP_SECONDS
                    and MIN_DELTA_T_C <= row[3] < 200
                    and all(abs(v) < 100 for v in (row[2], row[4], row[5] or 0))
                ):
                    self._outcomes.append(row.copy())

        self._k_seeded = None
        self._room_sessions = {}
        self._room_scores = {}
        self._legacy_sessions = []

        raw_rooms = src.get("room_sessions")
        if isinstance(raw_rooms, dict):
            for rid, rrows in raw_rooms.items():
                if not isinstance(rid, str) or not isinstance(rrows, list):
                    continue
                parsed = [
                    s
                    for row in rrows
                    if (s := CleanSession.from_row(row, versioned=True)) is not None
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
        legacy_parsed = [
            s
            for row in (rows if isinstance(rows, list) else [])
            if (s := CleanSession.from_row(row, versioned=versioned)) is not None
        ][-MAX_CLEAN_SESSIONS:]
        if _SINGLE_ROOM in self._room_sessions:
            self._legacy_sessions = []
        else:
            self._legacy_sessions = legacy_parsed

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

        saved_k = _finite(
            src.get(
                "thermal_k_restore",
                attrs.get("thermal_k_restore", attrs.get("thermal_k")),
            )
        )
        k_valid = src.get("thermal_k_valid", attrs.get("thermal_k_valid"))
        self._scores = []
        prior = _finite(src.get("validation_prior_hours"))
        if (
            (versioned or self._room_sessions)
            and prior is not None
            and TAU_MIN_HOURS <= prior <= TAU_MAX_HOURS
        ):
            self._prior_tau_hours = prior
            limit = self.clean_session_count
            self._scores = _parse_scores(src.get("forward_errors"), limit)
            raw_rs = src.get("room_scores")
            if isinstance(raw_rs, dict):
                for rid, rrows in self._room_sessions.items():
                    parsed_rs = _parse_scores(raw_rs.get(rid), len(rrows))
                    if parsed_rs:
                        self._room_scores[rid] = parsed_rs

        if (
            saved_k is not None
            and (k_valid is True or src.get("seeded") is True)
            and K_MIN <= saved_k <= K_MAX
        ):
            self._k_seeded = saved_k
        self._recompute()
