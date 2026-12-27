"""Unified thermal cooling model for PumpSteer.

Estimates the building's cooling constant ``k`` (1/h) and thermal time constant
``tau = 1 / k`` (h) solely from uninterrupted, idle cooling segments observed
during active braking:
  dT/dt = -k * (T_in - T_out)

Key properties:
- A brief heat-pump pulse (e.g. DHW or a space-heat cycle under a signal cap)
  restarts the current segment instead of discarding the entire brake block.
- External heat, strong solar irradiance, stale/missing readings, and tiny
  indoor-outdoor deltas disqualify or restart the affected segment cleanly.
- Robust ``k`` uses a weighted median over the last 30 clean sessions, gently
  shrunk toward the user's ``house_inertia`` prior.
- Compatible with legacy ``3.5.0-beta.6`` restore payloads
  (``thermal_clean_sessions_json`` and ``thermal_k_restore``).
"""

from __future__ import annotations

import json
import math
from statistics import median
from dataclasses import dataclass, field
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

# Bayesian prior weight (equivalent number of clean session-hours)
_PRIOR_WEIGHT_HOURS: float = 3.0


def _weighted_median(items: list[tuple[float, float]]) -> float:
    """Return weighted median of (value, weight) pairs."""
    if not items:
        return DEFAULT_K
    ordered = sorted(items, key=lambda pair: pair[0])
    total = sum(max(0.0, w) for _, w in ordered)
    if total <= 0.0:
        return ordered[len(ordered) // 2][0]
    acc = 0.0
    half = total * 0.5
    for val, w in ordered:
        acc += max(0.0, w)
        if acc >= half:
            return val
    return ordered[-1][0]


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


@dataclass
class _CleanSegment:
    start_ts: float
    last_ts: float
    start_indoor: float
    last_indoor: float
    last_outdoor: float
    min_indoor: float
    forecast_k: Optional[float]
    forecast_prior_hours: float
    start_outdoor: float
    outdoor_area_h: float = 0.0
    indoor_area_h: float = 0.0
    sample_count: int = 1
    solar_seen: bool = False
    solar_downweight_samples: int = 0
    external_heat_seen: bool = False
    sensor_starts: dict[str, float] = field(default_factory=dict)
    sensor_lasts: dict[str, float] = field(default_factory=dict)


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
            # Early 3.6 candidates used five fields, including zero for imports.
            if len(row) != (6 if versioned else 5):
                return None
            if any(_finite(v) is None for v in row):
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
        if len(row) not in (4, 6) or (len(row) == 6 and row[5]):
            return None
        if any(_finite(v) is None for v in row[:4]):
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


@dataclass
class _LowLoad:
    """One conditional forecast per uninterrupted low-load spell."""

    start: float
    last: float
    initial: float
    minimum: float
    rooms: dict[str, float]
    origin: float | None = None
    indoor: float = 0.0
    delta: float = 0.0
    predicted: float | None = None
    done: bool = False


class ThermalModel:
    """Single clean RC cooling estimator backed by uninterrupted idle segments."""

    def __init__(self) -> None:
        self._prior_tau_hours: float = DEFAULT_TAU_HOURS
        self._low: _LowLoad | None = None
        # Forecast UTC epoch, elapsed seconds, initial drop, starting indoor–outdoor
        # difference, observed and previously predicted cooling rates (°C/h).
        self._outcomes: list[list[float | None]] = []
        self._sessions: list[CleanSession] = []
        self._scores: list[tuple[float, float, float]] = []
        self._segment: Optional[_CleanSegment] = None
        self._external_heat_rejections: int = 0
        self._last_status: str = "observing"
        self._k_cached: float = DEFAULT_K
        self._k_seeded: Optional[float] = None
        self._recompute()

    # ── Public properties ────────────────────────────────────────────────────

    @property
    def k(self) -> float:
        return self._k_cached

    @property
    def tau_hours(self) -> float:
        return max(TAU_MIN_HOURS, min(TAU_MAX_HOURS, 1.0 / max(self._k_cached, 1e-6)))

    @property
    def tau_prior_hours(self) -> float:
        return self._prior_tau_hours

    @property
    def tau_learned_hours(self) -> Optional[float]:
        if len(self._sessions) < 1:
            return None
        w_k = _weighted_median([(s.k, s.effective_hours) for s in self._sessions])
        return max(TAU_MIN_HOURS, min(TAU_MAX_HOURS, 1.0 / max(w_k, 1e-6)))

    @property
    def tau_valid(self) -> bool:
        if len(self._sessions) < MIN_VALID_SESSIONS:
            return False
        at_bound = sum(
            1 for s in self._sessions if s.k <= K_MIN * 1.1 or s.k >= K_MAX * 0.90
        )
        if at_bound * 2 > len(self._sessions):
            return False
        # Imported rows inform the estimate, never its forward score.
        return (
            self.confidence >= MIN_VALID_CONFIDENCE
            and len(self._scores) >= MIN_VALID_SESSIONS - 1
            # A change in the building must not hide behind earlier wins.
            and all(
                sum(learned) < min(sum(persistent), sum(prior))
                for learned, persistent, prior in (
                    zip(*self._scores),
                    zip(*self._scores[-(MIN_VALID_SESSIONS - 1) :]),
                )
            )
        )

    @property
    def clean_session_count(self) -> int:
        return len(self._sessions)

    @property
    def external_heat_rejections(self) -> int:
        return self._external_heat_rejections

    @property
    def last_session_status(self) -> str:
        return self._last_status

    @property
    def segment_active(self) -> bool:
        return self._segment is not None

    @property
    def confidence(self) -> float:
        n = len(self._sessions)
        if n == 0:
            return 0.0 if self._k_seeded is None else 0.25
        count_score = min(1.0, n / 6.0)
        if n < 2:
            return round(0.35 * count_score, 3)
        ks = [s.k for s in self._sessions]
        med = _weighted_median([(s.k, s.effective_hours) for s in self._sessions])
        # Upper-quartile absolute deviation ignores 1 extreme outlier in >=4 sessions
        # while still catching genuinely noisy 3-session sets.
        devs = sorted(abs(v - med) for v in ks)
        spread = devs[min(len(devs) - 1, int(0.75 * (len(devs) - 1)))]
        rel_spread = spread / max(med, 1e-6)
        consistency = max(0.25, min(1.0, 1.0 - rel_spread * 2.0))
        return round(min(1.0, count_score * consistency), 3)

    def expected_drop_rate(self, indoor: float, outdoor: float) -> Optional[float]:
        dt = indoor - outdoor
        if dt <= 0.0:
            return 0.0
        return round(self._k_cached * dt, 4)

    def set_prior_tau_hours(self, tau_hours: float) -> None:
        val = _finite(tau_hours)
        if val is None or val <= 0.0:
            return
        clamped = max(TAU_MIN_HOURS, min(TAU_MAX_HOURS, val))
        if abs(clamped - self._prior_tau_hours) > 1e-4:
            self._scores.clear()
            self._prior_tau_hours = clamped
            self._recompute()

    # ── Segment observation ──────────────────────────────────────────────────

    def _recompute(self) -> None:
        k_prior = 1.0 / max(TAU_MIN_HOURS, min(TAU_MAX_HOURS, self._prior_tau_hours))
        if not self._sessions:
            self._k_cached = self._k_seeded if self._k_seeded is not None else k_prior
            return
        items = [(s.k, s.effective_hours) for s in self._sessions]
        learned_k = _weighted_median(items)
        total_hours = sum(w for _, w in items)
        weight_learned = total_hours / (total_hours + _PRIOR_WEIGHT_HOURS)
        blended = (1.0 - weight_learned) * k_prior + weight_learned * learned_k
        self._k_cached = max(K_MIN, min(K_MAX, blended))

    def _close_segment(self, status: str, *, accept: bool = False) -> None:
        seg = self._segment
        self._segment = None
        if seg is None:
            return
        if not accept:
            self._last_status = status
            return
        dur_min = (seg.last_ts - seg.start_ts) / 60.0
        if dur_min < MIN_CLEAN_DURATION_MINUTES or seg.sample_count < 2:
            self._last_status = "too_short"
            return
        if seg.external_heat_seen:
            self._external_heat_rejections += 1
            self._last_status = "external_heat"
            return
        if seg.solar_seen:
            self._last_status = "solar_disturbance"
            return
        mean_in = (
            seg.indoor_area_h / (dur_min / 60.0) if dur_min > 0.0 else seg.last_indoor
        )
        mean_out = (
            seg.outdoor_area_h / (dur_min / 60.0) if dur_min > 0.0 else seg.last_outdoor
        )
        dt_mean = mean_in - mean_out
        drop_c = seg.start_indoor - seg.last_indoor
        if dt_mean < MIN_DELTA_T_C or drop_c <= 0.0:
            self._last_status = "no_cooling"
            return
        if dur_min < 90.0 and drop_c < MIN_DROP_SHORT_SESSION_C:
            self._last_status = "below_resolution"
            return
        # Mild diffuse solar irradiance (150-250 W/m2) reduces effective weight cleanly.
        weight = (
            0.4 if seg.solar_downweight_samples > max(1, seg.sample_count // 3) else 1.0
        )
        k_obs = drop_c / ((dur_min / 60.0) * dt_mean)
        if not (K_MIN <= k_obs <= K_MAX):
            self._last_status = "out_of_bounds"
            return
        if self._sessions and seg.start_ts < self._sessions[-1].ended_ts:
            self._last_status = "overlap"
            return
        if (
            seg.forecast_k is not None
            and seg.forecast_prior_hours == self._prior_tau_hours
        ):
            # Freeze both inputs at entry. Evaluate idle decay at the last
            # observed instant before incorporating this session into k.
            expected = (seg.start_indoor - seg.start_outdoor) * (
                -math.expm1(-seg.forecast_k * dur_min / 60)
            )
            prior = (seg.start_indoor - seg.start_outdoor) * (
                -math.expm1(-dur_min / (60 * seg.forecast_prior_hours))
            )
            self._scores.append((abs(expected - drop_c), drop_c, abs(prior - drop_c)))
            self._scores = self._scores[-MAX_CLEAN_SESSIONS:]
        self._sessions.append(
            CleanSession(
                ended_ts=seg.last_ts,
                duration_minutes=dur_min,
                weight=weight,
                k=k_obs,
                delta_t_mean=dt_mean,
                drop_c=drop_c,
            )
        )
        if len(self._sessions) > MAX_CLEAN_SESSIONS:
            self._sessions = self._sessions[-MAX_CLEAN_SESSIONS:]
        self._last_status = "clean"
        self._recompute()

    def observe(
        self,
        *,
        active: bool,
        now: datetime,
        indoor: float,
        outdoor: float,
        sensor_temps: Optional[Mapping[str, float]] = None,
        solar_wm2: Optional[float] = None,
        sh_power_kw: Optional[float] = None,
        compressor_on: Optional[bool] = None,
        external_heat_observed: bool = False,
        external_afterheat_observed: bool = False,
    ) -> None:
        """Feed one control cycle into the unified idle-cooling estimator."""
        if not (math.isfinite(indoor) and math.isfinite(outdoor)):
            self.cancel_segment("invalid_input")
            return

        if not active:
            self._close_segment("inactive", accept=True)
            return

        now_ts = now.timestamp()
        if not math.isfinite(now_ts):
            self.cancel_segment("invalid_input")
            return

        # Reject disturbed cycles immediately. Crucially, a brief heat-pump
        # run ends only the current segment so a fresh clean segment begins
        # as soon as the compressor goes idle again within the same brake block.
        if external_heat_observed or external_afterheat_observed:
            if self._segment is not None:
                self._segment.external_heat_seen = True
                self._close_segment("external_heat", accept=True)
            else:
                self._external_heat_rejections += 1
                self._last_status = "external_heat"
            return

        if (
            solar_wm2 is not None
            and math.isfinite(solar_wm2)
            and solar_wm2 >= SOLAR_REJECT_WM2
        ):
            had_seg = self._segment is not None
            self._close_segment("solar_disturbance", accept=True)
            if not had_seg or self._last_status != "clean":
                self._last_status = "solar_disturbance"
            return

        hp_active = (
            sh_power_kw is not None
            and math.isfinite(sh_power_kw)
            and sh_power_kw >= ACTIVE_HEATPUMP_POWER_KW
        ) or compressor_on is True
        if hp_active:
            # Finalize if already long enough; otherwise restart cleanly next idle cycle.
            had_seg = self._segment is not None
            self._close_segment("heatpump_active_during_brake", accept=True)
            if not had_seg or self._last_status != "clean":
                self._last_status = "heatpump_active_during_brake"
            return

        if indoor - outdoor < MIN_DELTA_T_C:
            had_seg = self._segment is not None
            self._close_segment("small_delta_t", accept=True)
            if not had_seg or self._last_status != "clean":
                self._last_status = "small_delta_t"
            return

        finite_sensors = {
            str(eid): float(val)
            for eid, val in (sensor_temps or {}).items()
            if type(val) in (int, float) and math.isfinite(float(val))
        }
        solar_mild = (
            solar_wm2 is not None
            and math.isfinite(solar_wm2)
            and solar_wm2 >= SOLAR_DOWNWEIGHT_WM2
        )

        seg = self._segment
        if seg is not None and finite_sensors.keys() != seg.sensor_starts.keys():
            self.cancel_segment("temperature_sources_changed")
            seg = None
        if seg is not None and now_ts == seg.last_ts:
            # Duplicate report timestamp: ignore without corrupting duration or means.
            return
        if (
            seg is None
            or (now_ts - seg.last_ts) > MAX_SAMPLE_GAP_SECONDS
            or now_ts < seg.last_ts
        ):
            if seg is not None:
                self._close_segment("observation_gap", accept=True)
            self._segment = _CleanSegment(
                start_ts=now_ts,
                last_ts=now_ts,
                start_indoor=indoor,
                last_indoor=indoor,
                last_outdoor=outdoor,
                min_indoor=indoor,
                forecast_prior_hours=self._prior_tau_hours,
                forecast_k=1.0 / tau if (tau := self.tau_learned_hours) else None,
                start_outdoor=outdoor,
                solar_downweight_samples=1 if solar_mild else 0,
                sensor_starts=dict(finite_sensors),
                sensor_lasts=dict(finite_sensors),
            )
            return

        # Guard against unconfigured internal heat sources warming a segment mid-flight.
        seg.min_indoor = min(seg.min_indoor, indoor)
        if indoor - seg.min_indoor > MAX_INTRA_WARMING_C:
            self.cancel_segment("disturbed_warming")
            return

        # Spatial divergence guard across multi-sensor rooms (catches unconfigured stoves).
        for eid, val in finite_sensors.items():
            seg.sensor_starts.setdefault(eid, val)
            seg.sensor_lasts[eid] = val
        shared_deltas = [
            seg.sensor_lasts[eid] - seg.sensor_starts[eid]
            for eid in seg.sensor_lasts
            if eid in seg.sensor_starts
        ]
        if _localized_heat(shared_deltas):
            self.cancel_segment("localized_heat")
            return

        dt_h = (now_ts - seg.last_ts) / 3600.0
        seg.indoor_area_h += 0.5 * (seg.last_indoor + indoor) * dt_h
        seg.outdoor_area_h += 0.5 * (seg.last_outdoor + outdoor) * dt_h
        seg.last_ts = now_ts
        seg.last_indoor = indoor
        seg.last_outdoor = outdoor
        seg.sample_count += 1
        if solar_mild:
            seg.solar_downweight_samples += 1

    def end_low_load(self) -> None:
        self._low = None

    def observe_low_load(
        self, now: datetime, indoor: float, outdoor: float, rooms: Mapping[str, float]
    ) -> None:
        """Observe the combined system including residual radiator heat.

        This signed response is never a clean cooling session, a source of k
        or an input to control. Keep flat and rising outcomes too.
        """
        ts = now.timestamp()
        if (
            not all(math.isfinite(v) for v in (ts, indoor, outdoor, *rooms.values()))
            or indoor - outdoor < MIN_DELTA_T_C
        ):
            self.end_low_load()
            return
        w = self._low
        if (
            w is None
            or not 0 <= ts - w.last <= MAX_SAMPLE_GAP_SECONDS
            or w.rooms.keys() != rooms.keys()
        ):
            self._low = _LowLoad(ts, ts, indoor, indoor, dict(rooms))
            return
        if ts == w.last:
            return
        w.last = ts
        if w.done:
            return
        w.minimum = min(w.minimum, indoor)
        rises = [v - w.rooms[k] for k, v in rooms.items()]
        if indoor - w.minimum > MAX_INTRA_WARMING_C or _localized_heat(rises):
            w.done = True
            return
        if w.origin is None:
            # Score a later hour separately from the transient first half hour.
            if ts - w.start >= 1800:
                w.origin, w.indoor, w.delta = ts, indoor, indoor - outdoor
                if self._outcomes:
                    # Do not train or score overlapping windows after clock rollback.
                    if ts < self._outcomes[-1][0] + self._outcomes[-1][1]:
                        w.done = True
                        return
                    w.predicted = median(row[4] for row in self._outcomes)
            return
        elapsed = ts - w.origin
        if elapsed >= 3600:
            # First actual sample at/after the horizon. Record duration and
            # compare rates per hour, without inventing a boundary reading.
            drop = (w.indoor - indoor) * 3600 / elapsed
            self._outcomes.append(
                [w.origin, elapsed, w.initial - w.indoor, w.delta, drop, w.predicted]
            )
            del self._outcomes[:-MAX_CLEAN_SESSIONS]
            w.done = True

    def cancel_segment(self, reason: str = "interrupted") -> None:
        """Discard an in-progress segment (e.g. sensor swap or safe mode)."""
        if self._segment is not None:
            self._segment = None
            self._last_status = reason

    # ── Persistence (compatible with beta.6) ─────────────────────────────────

    def export_state(self) -> dict[str, Any]:
        return {
            "low_load_v1": [row.copy() for row in self._outcomes],
            "thermal_k_restore": round(self._k_cached, 6),
            "thermal_k_valid": self.tau_valid,
            "seeded": self._k_seeded is not None,
            "validation_prior_hours": self._prior_tau_hours,
            "forward_errors": [list(pair) for pair in self._scores],
            "thermal_external_heat_rejections": self._external_heat_rejections,
            "thermal_last_session_status": self._last_status,
            "sessions": [s.to_row() for s in self._sessions],
        }

    def restore_state(
        self, data: Any, fallback_attrs: Optional[dict[str, Any]] = None
    ) -> None:
        """Read cooling_v1, or import old observations once without rewriting them."""
        src = data if isinstance(data, dict) else {}
        attrs = fallback_attrs if isinstance(fallback_attrs, dict) else {}
        self._segment = None
        self.end_low_load()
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
        self._sessions = [
            session
            for row in (rows if isinstance(rows, list) else [])
            if (session := CleanSession.from_row(row, versioned=versioned)) is not None
        ][-MAX_CLEAN_SESSIONS:]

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
        scores = src.get("forward_errors")
        prior = _finite(src.get("validation_prior_hours"))
        if (
            versioned
            and self._sessions
            and isinstance(scores, list)
            and prior is not None
            and TAU_MIN_HOURS <= prior <= TAU_MAX_HOURS
        ):
            self._prior_tau_hours = prior
            for row in scores[-len(self._sessions) :]:
                if (
                    isinstance(row, list)
                    and len(row) == 3
                    and all(_finite(v) is not None for v in row)
                    and row[0] >= 0
                    and row[1] > 0
                    and row[2] >= 0
                ):
                    self._scores.append(tuple(row))
        if (
            saved_k is not None
            and (k_valid is True or src.get("seeded") is True)
            and K_MIN <= saved_k <= K_MAX
        ):
            self._k_seeded = saved_k
        self._recompute()
