# thermal_model.py

"""
Empirical thermal model for PumpSteer.

The model estimates the house's observed cooling response during PumpSteer braking.
It deliberately learns only from relevant heating/braking periods; it is not intended
to accumulate general year-round household telemetry.

In PumpSteer 2.2.x the fitted model remains diagnostic with respect to control
decisions. It can predict expected temperature drop and validate those predictions,
but it does NOT directly change brake depth or state-machine decisions.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Deque, Optional, Sequence

from .settings import THERMAL_SHADOW_HORIZONS, THERMAL_SHADOW_TOLERANCE_MINUTES

if TYPE_CHECKING:
    from .forecast import ForecastPoint

_LOGGER = logging.getLogger(__name__)

# Minimum braking samples before the model is considered valid.
_MIN_SAMPLES = 20

# Keep learning memory bounded even if several short sessions occur before a fit.
# At approximately one sample/minute this is at most about four hours of relevant data.
_MAX_LEARNING_SAMPLES = 240

# Fallback k if insufficient braking history exists.
_FALLBACK_K = 0.05

# Plausible range for k. During PumpSteer braking the heat pump is throttled,
# not stopped (fake outdoor = real outdoor + BRAKE_DELTA_C), so the observed
# effective k can be far below a true passive cooling constant.
_K_MIN = 0.001
_K_MAX = 0.5

# Small rolling buffer used only to estimate dT/dt. This is not retained training data.
_TEMP_BUFFER_SIZE = 10

# Minimum history span before rate is considered reliable.
_MIN_RATE_WINDOW_MINUTES = 3.0

# Break temperature history and sessions across stale observations.
_MAX_TEMP_GAP_MINUTES = 5.0

# Plausible bounds for measured indoor temperature rate (°C/h).
_MIN_RATE_C_PER_HOUR = -5.0
_MAX_RATE_C_PER_HOUR = 1.0

# Validation sessions shorter than this are too sensitive to sensor noise.
_MIN_VALIDATION_SESSION_MINUTES = 10.0

# Separate validation of predictive accuracy from learning on shorter segments.
_MIN_PREDICTION_VALIDATION_MINUTES = 60.0
_SENSOR_RESOLUTION_C = 0.1

VALIDATION_BASIS = "start_outdoor_v1"

# A flat session still validates the model when the model clearly predicted a drop.
_MIN_PREDICTED_DROP_FOR_FLAT_VALIDATION_C = 0.3

# Refit an already fitted model only after enough validation shows it is wrong.
# Refitting after every session would discard each validation before it can count.
_REFIT_MIN_VALIDATED_SESSIONS = 3
_REFIT_MAE_THRESHOLD_C = 0.3

# Without real prediction validation the confidence score is capped.
_UNVALIDATED_CONFIDENCE_CAP = 0.5

# External-heat-resilient session estimator parameters.
_MAX_CLEAN_SESSIONS = 24
_MIN_CLEAN_SESSION_MINUTES = 45.0
_MIN_FAST_DROP_SESSION_MINUTES = 15.0
_FAST_DROP_MIN_C = 0.25
_FLAT_QUANTIZATION_MIN_MINUTES = 120.0
_FLAT_QUANTIZATION_MIN_DROP_C = 0.05
_MIN_NET_DELTA_T_C = 3.0
_TAU_MIN_HOURS = 12.0
_TAU_MAX_HOURS = 150.0
_K_ROBUST_MIN = 1.0 / _TAU_MAX_HOURS
_K_ROBUST_MAX = 1.0 / _TAU_MIN_HOURS
_ROBUST_QUANTILE = 0.60
_MAX_UNCERTAINTY_PCT = 45.0
_HP_ACTIVE_KW_THRESHOLD = 0.25
_HP_ACTIVE_MAX_FRACTION = 0.25
_OOS_MAX_ERRORS = 20
_OOS_MIN_VALIDATED_SESSIONS = 2
_OOS_MAX_MAE_C = 0.35
_OOS_PRIOR_MARGIN_C = 0.03
_SOLAR_REJECT_WM2 = 150.0
SOLAR_DOWNWEIGHT_WM2 = 50.0
_WARMING_NET_DRIFT_C = 0.05
_WARMING_SLOPE_C_PER_HOUR = 0.08
_SPATIAL_SENSOR_RISE_C = 0.4
_SPATIAL_SENSOR_SPREAD_C = 0.6
_ANOMALOUS_DROP_RATIO = 0.45
_ANOMALOUS_MIN_PREDICTED_DROP_C = 0.35


def _weighted_quantile(weighted: list[tuple[float, float]], q: float) -> float:
    """Compute weighted quantile over (value, weight) pairs using midpoint ranks."""
    ordered = sorted(weighted, key=lambda item: item[0])
    total_w = sum(w for _, w in ordered)
    if total_w <= 0.0:
        return ordered[len(ordered) // 2][0]
    mids: list[tuple[float, float]] = []
    acc = 0.0
    for val, w in ordered:
        mids.append(((acc + 0.5 * w) / total_w, val))
        acc += w
    if q <= mids[0][0]:
        return mids[0][1]
    if q >= mids[-1][0]:
        return mids[-1][1]
    for (r0, v0), (r1, v1) in zip(mids[:-1], mids[1:]):
        if r0 <= q <= r1:
            span = r1 - r0
            frac = (q - r0) / span if span > 1e-12 else 0.5
            return v0 + frac * (v1 - v0)
    return mids[-1][1]


def _compute_delta_t_net(
    indoor_temp: float,
    outdoor_temp: float,
    *,
    target_temp: Optional[float] = None,
    fake_temp: Optional[float] = None,
    sh_power_kw: Optional[float] = None,
    compressor_on: Optional[bool] = None,
) -> float:
    """Gross passive-cooling driving temperature (never subtracts fake_temp proxy)."""
    del target_temp, fake_temp, sh_power_kw, compressor_on
    return max(0.0, indoor_temp - outdoor_temp)


# Adapted from JohanAlvedal/PumpSteer 388aad7 (passive forecasts).
@dataclass(frozen=True)
class _ShadowForecast:
    """Immutable issue-time inputs and results. Never retain live weather objects."""

    start: float
    indoor: float
    outdoor: float
    k: float
    generation: int
    factor: float
    depth: float
    floor: float
    weather: tuple[float, ...]
    predictions: tuple[tuple[float, str], ...]


@dataclass
class _ShadowScore:
    """Last outcome and running totals for one horizon, independent of confidence."""

    status: str = "idle"
    source: str | None = None
    reason: str | None = None
    last_interruption: str | None = None
    predicted: float | None = None
    predicted_indoor: float | None = None
    actual: float | None = None
    elapsed: float | None = None
    completed: int = 0
    interrupted: int = 0
    unavailable: int = 0
    absolute: float = 0.0
    signed: float = 0.0
    reference: float = 0.0

    def issue(
        self, predicted: float | None, source: str | None, reason: str | None = None
    ) -> None:
        self.predicted = predicted
        self.predicted_indoor = None
        self.source = source
        self.actual = self.elapsed = None
        self.reason = reason
        if predicted is None:
            self.status = "unavailable"
            self.unavailable += 1
        else:
            self.status = "pending"

    def interrupt(self, reason: str) -> None:
        if self.status == "pending":
            self.status = "interrupted"
            self.interrupted += 1
            self.reason = self.last_interruption = reason

    def score(self, elapsed: float, actual: float) -> None:
        error = actual - self.predicted
        self.status = "complete"
        self.elapsed = elapsed
        self.actual = actual
        self.completed += 1
        self.absolute += abs(error)
        self.signed += error
        self.reference += abs(actual)

    def diagnostics(self) -> dict:
        n = self.completed
        error = self.actual - self.predicted if self.actual is not None else None
        # Avoid dividing by a mean change below the assumed sensor resolution.
        skill = (
            1 - self.absolute / self.reference
            if n and self.reference / n >= _SENSOR_RESOLUTION_C - 1e-9
            else None
        )
        values = {
            "predicted_c": self.predicted,
            "predicted_indoor_c": self.predicted_indoor,
            "actual_c": self.actual,
            "elapsed_min": self.elapsed,
            "error_c": error,
            "reference_error_c": abs(self.actual) if self.actual is not None else None,
            "mae_c": self.absolute / n if n else None,
            "bias_c": self.signed / n if n else None,
            "reference_mae_c": self.reference / n if n else None,
            "skill": skill,
        }
        return {
            "status": self.status,
            "source": self.source,
            "reason": self.reason,
            "last_interruption": self.last_interruption,
            "completed": n,
            "interrupted": self.interrupted,
            "unavailable": self.unavailable,
            **{
                key: round(value, 4) if value is not None else None
                for key, value in values.items()
            },
        }


@dataclass
class ThermalSample:
    """One relevant data point collected during a stable braking period."""

    indoor_temp: float
    outdoor_temp: float
    rate: float  # °C/h, negative when indoor temperature is falling
    validated_segment: bool = False


@dataclass(frozen=True)
class CleanThermalSession:
    """Compact summary of one validated, external-heat-free braking session."""

    k_session: float
    duration_minutes: float
    weight: float
    drop_c: float = 0.20
    telemetry_verified: bool = False
    at_bound: bool = False


@dataclass
class _ValidationSession:
    """Small in-memory summary used to validate one relevant brake session."""

    start_time: datetime
    start_indoor: float
    prediction_k: float
    prediction_valid: bool
    start_outdoor: float
    last_time: datetime
    last_indoor: float
    outdoor_sum: float = 0.0
    delta_t_net_sum: float = 0.0
    sample_count: int = 1
    braking_samples: int = 0
    peak_warming_slope: float = 0.0
    localized_heat_detected: bool = False
    solar_high_seen: bool = False
    solar_sum: float = 0.0
    solar_peak: float = 0.0
    solar_samples: int = 0
    sensor_starts: Optional[dict[str, float]] = None
    sensor_lasts: Optional[dict[str, float]] = None
    temp_points: Optional[Deque[tuple[datetime, float]]] = None
    external_heat_observed: bool = False
    external_afterheat_observed: bool = False
    hp_telemetry_samples: int = 0
    hp_active_samples: int = 0

    @property
    def duration_minutes(self) -> float:
        return (self.last_time.timestamp() - self.start_time.timestamp()) / 60.0

    @property
    def actual_drop(self) -> float:
        return max(0.0, self.start_indoor - self.last_indoor)

    @property
    def delta_t_net_mean(self) -> float:
        return self.delta_t_net_sum / max(1, self.sample_count)

    @property
    def solar_mean(self) -> float | None:
        return self.solar_sum / self.solar_samples if self.solar_samples else None


class ThermalModel:
    """Estimate and validate observed house cooling response during braking."""

    def __init__(self) -> None:
        self._k: float = _FALLBACK_K
        self._valid: bool = False
        self._sample_count: int = 0
        self._fit_rmse: Optional[float] = None

        # Only relevant braking samples are retained, and the buffer is bounded.
        self._samples: Deque[ThermalSample] = deque(maxlen=_MAX_LEARNING_SAMPLES)

        # Tiny rolling buffer used to estimate indoor temperature rate.
        self._temp_history: Deque[tuple[datetime, float]] = deque(
            maxlen=_TEMP_BUFFER_SIZE
        )

        # Session-level validation statistics. Raw sessions are never persisted.
        self._session: Optional[_ValidationSession] = None
        self._learning_sessions: int = 0
        self._validated_sessions: int = 0
        self._prediction_mae: Optional[float] = None
        self._validation_mean_drop: Optional[float] = None
        self._validation_drop_count = 0
        self._last_prediction_error: Optional[float] = None
        self._last_session_duration_minutes: Optional[float] = None
        self._last_session_actual_drop: Optional[float] = None
        self._last_session_predicted_drop: Optional[float] = None
        self._clean_sessions: Deque[CleanThermalSession] = deque(
            maxlen=_MAX_CLEAN_SESSIONS
        )
        self._clean_oos_errors: Deque[tuple[float, float]] = deque(
            maxlen=_OOS_MAX_ERRORS
        )
        self._prior_tau_hours: float = 40.0
        self._external_heat_rejections: int = 0
        self._last_session_status: str = "none"

        # Issue at most once until the actual brake phase has fully ended.
        self._shadow_issued = False
        self._shadow: _ShadowForecast | None = None
        self._comfort_release: dict | None = None
        self._shadow_last = 0.0
        self._generation = 0
        self._shadow_generation = 0
        self._scores = {h: _ShadowScore() for h in THERMAL_SHADOW_HORIZONS}

    # ── Public properties ──────────────────────────────────────────────────────

    @property
    def k(self) -> float:
        """Estimated cooling rate constant in °C/h per °C delta."""
        return self._k

    @property
    def is_valid(self) -> bool:
        """True if k was fitted from relevant braking data."""
        return self._valid

    @property
    def sample_count(self) -> int:
        """Number of samples used in the most recent successful fit."""
        return self._sample_count

    @property
    def pending_samples(self) -> int:
        """Number of relevant samples waiting for the next fit."""
        return len(self._samples)

    @property
    def fit_rmse(self) -> Optional[float]:
        """RMSE of the most recent successful dT/dt fit in °C/h."""
        return self._fit_rmse

    @property
    def learning_sessions(self) -> int:
        """Number of completed relevant thermal-learning sessions."""
        return self._learning_sessions

    @property
    def validated_sessions(self) -> int:
        """Number of sessions validated using an already fitted model."""
        return self._validated_sessions

    @property
    def prediction_mae(self) -> Optional[float]:
        """Running mean absolute prediction error across validated sessions."""
        return self._prediction_mae

    @property
    def validation_drop_count(self) -> int:
        """Validations with measured drop size, excluding legacy MAE-only data."""
        return self._validation_drop_count

    @property
    def validation_mean_drop(self) -> Optional[float]:
        """Mean actual drop (°C) of the sessions that validated predictions."""
        return self._validation_mean_drop

    @property
    def relative_prediction_error(self) -> Optional[float]:
        """Prediction MAE relative to the size of the drops being predicted.

        The scale is never smaller than the sensor resolution, so a house that
        barely cools cannot look accurate just because every error is small.
        """
        if self._prediction_mae is None:
            return None
        # Legacy MAE has no drop size. Use sensor resolution only for that
        # share of the denominator. Never invent historical measurements.
        scale = _SENSOR_RESOLUTION_C
        if self._validation_mean_drop is not None and self._validated_sessions:
            measured = self._validation_drop_count / self._validated_sessions
            scale += measured * max(0.0, self._validation_mean_drop - scale)
        return self._prediction_mae / scale

    def expected_drop_rate(self, indoor: float, outdoor: float) -> Optional[float]:
        """Expected indoor drop in °C/h under braking right now (k × ΔT)."""
        if not self._valid:
            return None
        try:
            delta_t = float(indoor) - float(outdoor)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(delta_t):
            return None
        return self._k * max(0.0, delta_t)

    @property
    def last_prediction_error(self) -> Optional[float]:
        """Signed error from the latest validated session: actual - predicted drop."""
        return self._last_prediction_error

    @property
    def last_session_duration_minutes(self) -> Optional[float]:
        return self._last_session_duration_minutes

    @property
    def last_session_actual_drop(self) -> Optional[float]:
        return self._last_session_actual_drop

    @property
    def last_session_predicted_drop(self) -> Optional[float]:
        return self._last_session_predicted_drop

    @property
    def validation_session_active(self) -> bool:
        return self._session is not None

    @property
    def clean_session_count(self) -> int:
        return len(self._clean_sessions)

    @property
    def external_heat_rejections(self) -> int:
        return self._external_heat_rejections

    @property
    def last_session_status(self) -> str:
        return self._last_session_status

    def set_prior_tau_hours(self, tau_hours: float) -> None:
        """Record configured static house-inertia prior (hours) for OOS comparison."""
        if math.isfinite(tau_hours) and tau_hours > 0.0:
            self._prior_tau_hours = max(
                _TAU_MIN_HOURS, min(_TAU_MAX_HOURS, float(tau_hours))
            )

    def _clean_weighted_samples(self) -> list[tuple[float, float]]:
        return [
            (
                s.k_session,
                max(
                    0.05,
                    s.weight
                    * min(4.0, (s.duration_minutes / 60.0) ** 1.25)
                    * min(2.0, max(0.25, s.drop_c / 0.20)),
                ),
            )
            for s in self._clean_sessions
            if math.isfinite(s.k_session) and s.weight > 0.0
        ]

    def _interim_tau_hours(self) -> Optional[float]:
        """Causal tau estimate usable for OOS evaluation starting after 1 clean session."""
        weighted = self._clean_weighted_samples()
        if not weighted:
            return None
        kr = max(
            _K_ROBUST_MIN,
            min(_K_ROBUST_MAX, _weighted_quantile(weighted, _ROBUST_QUANTILE)),
        )
        return max(_TAU_MIN_HOURS, min(_TAU_MAX_HOURS, 1.0 / kr))

    @property
    def k_robust(self) -> Optional[float]:
        """Asymmetric weighted quantile estimate of cooling rate from clean sessions."""
        weighted = self._clean_weighted_samples()
        if len(weighted) < 3:
            return None
        est = _weighted_quantile(weighted, _ROBUST_QUANTILE)
        return max(_K_ROBUST_MIN, min(_K_ROBUST_MAX, est))

    @property
    def tau_learned_hours(self) -> Optional[float]:
        """Learned effective thermal time constant in hours from clean sessions."""
        kr = self.k_robust
        if kr is None or kr <= 0.0:
            return None
        return max(_TAU_MIN_HOURS, min(_TAU_MAX_HOURS, 1.0 / kr))

    @property
    def tau_iqr_low_hours(self) -> Optional[float]:
        """Empirical lower quartile for tau (faster cooling / 75th percentile k)."""
        weighted = self._clean_weighted_samples()
        if len(weighted) < 3:
            return None
        k75 = max(_K_ROBUST_MIN, min(_K_ROBUST_MAX, _weighted_quantile(weighted, 0.75)))
        return max(_TAU_MIN_HOURS, min(_TAU_MAX_HOURS, 1.0 / k75))

    @property
    def tau_iqr_high_hours(self) -> Optional[float]:
        """Empirical upper quartile for tau (slower cooling / 25th percentile k)."""
        weighted = self._clean_weighted_samples()
        if len(weighted) < 3:
            return None
        k25 = max(_K_ROBUST_MIN, min(_K_ROBUST_MAX, _weighted_quantile(weighted, 0.25)))
        return max(_TAU_MIN_HOURS, min(_TAU_MAX_HOURS, 1.0 / k25))

    @property
    def tau_ci_low_hours(self) -> Optional[float]:
        """Backwards-compatible alias for empirical lower quartile (`tau_iqr_low_hours`)."""
        return self.tau_iqr_low_hours

    @property
    def tau_ci_high_hours(self) -> Optional[float]:
        """Backwards-compatible alias for empirical upper quartile (`tau_iqr_high_hours`)."""
        return self.tau_iqr_high_hours

    @property
    def tau_uncertainty_pct(self) -> Optional[float]:
        """Relative IQR uncertainty (%) of learned k across clean sessions."""
        weighted = self._clean_weighted_samples()
        if len(weighted) < 3:
            return None
        k25 = _weighted_quantile(weighted, 0.25)
        k50 = _weighted_quantile(weighted, 0.50)
        k75 = _weighted_quantile(weighted, 0.75)
        return round(100.0 * max(0.0, k75 - k25) / max(k50, 1e-4), 1)

    @property
    def tau_at_bound(self) -> bool:
        """True when learned tau or majority of clean sessions are saturated at [12, 150] h."""
        tau = self.tau_learned_hours
        if tau is None:
            return False
        if tau <= _TAU_MIN_HOURS * 1.02 or tau >= _TAU_MAX_HOURS * 0.98:
            return True
        total_w = 0.0
        bound_w = 0.0
        for s in self._clean_sessions:
            w = max(0.05, s.weight * min(4.0, (s.duration_minutes / 60.0) ** 1.25))
            total_w += w
            if s.at_bound:
                bound_w += w
        return total_w > 0.0 and (bound_w / total_w) > 0.50

    @property
    def tau_basis(self) -> str:
        """Describe whether clean sessions had heat-pump telemetry verification."""
        if not self._clean_sessions:
            return "insufficient_data"
        total = len(self._clean_sessions)
        verified = sum(1 for s in self._clean_sessions if s.telemetry_verified)
        return (
            "verified_passive_cooling"
            if (verified / total) >= 0.50
            else "observed_brake_cooling"
        )

    @property
    def clean_oos_validated_sessions(self) -> int:
        return len(self._clean_oos_errors)

    @property
    def clean_oos_mae_c(self) -> Optional[float]:
        if not self._clean_oos_errors:
            return None
        return round(
            sum(e[0] for e in self._clean_oos_errors) / len(self._clean_oos_errors), 4
        )

    @property
    def clean_oos_prior_mae_c(self) -> Optional[float]:
        if not self._clean_oos_errors:
            return None
        return round(
            sum(e[1] for e in self._clean_oos_errors) / len(self._clean_oos_errors), 4
        )

    @property
    def tau_oos_improved(self) -> bool:
        """True when causal OOS drop error is bounded and matches or beats static prior."""
        if len(self._clean_oos_errors) < _OOS_MIN_VALIDATED_SESSIONS:
            return False
        mae = self.clean_oos_mae_c
        p_mae = self.clean_oos_prior_mae_c
        if mae is None or p_mae is None:
            return False
        return mae <= _OOS_MAX_MAE_C and mae <= (p_mae + _OOS_PRIOR_MARGIN_C)

    @property
    def tau_valid(self) -> bool:
        """True when clean sessions >= 3, IQR bounded, unsaturated, and OOS validated."""
        unc = self.tau_uncertainty_pct
        return (
            len(self._clean_weighted_samples()) >= 3
            and unc is not None
            and unc <= _MAX_UNCERTAINTY_PCT
            and not self.tau_at_bound
            and self.tau_oos_improved
        )

    def export_braking_samples(self):
        return [
            (s.indoor_temp, s.outdoor_temp, s.rate)
            for s in self._samples
            if s.validated_segment
        ]

    def restore_braking_samples(self, rows):
        if not isinstance(rows, list) or len(rows) > _MAX_LEARNING_SAMPLES:
            return
        for row in rows:
            if not isinstance(row, (tuple, list)) or len(row) != 3:
                continue
            indoor, outdoor, rate = (self._signed_finite_or_none(v) for v in row)
            if (
                indoor is not None
                and outdoor is not None
                and rate is not None
                and -50 <= indoor <= 60
                and -50 <= outdoor <= 60
                and _MIN_RATE_C_PER_HOUR <= rate <= _MAX_RATE_C_PER_HOUR
            ):
                self._samples.append(
                    ThermalSample(indoor, outdoor, rate, validated_segment=True)
                )

    def export_clean_sessions(self) -> list[list[Any]]:
        """Return compact JSON-serializable summary of clean braking sessions."""
        return [
            [
                round(s.k_session, 6),
                round(s.duration_minutes, 1),
                round(s.weight, 2),
                round(s.drop_c, 3),
                1 if s.telemetry_verified else 0,
                1 if s.at_bound else 0,
            ]
            for s in self._clean_sessions
        ]

    def export_oos_errors(self) -> list[list[float]]:
        """Return compact JSON-serializable rolling OOS prediction errors."""
        return [
            [round(l_err, 4), round(p_err, 4)]
            for l_err, p_err in self._clean_oos_errors
        ]

    def discard_pending_samples(self) -> None:
        """Clear pending sample buffer (e.g. after an external-heat session)."""
        self._samples.clear()

    @property
    def confidence(self) -> float:
        """Return a conservative 0..1 diagnostic confidence score.

        This is intentionally a heuristic quality indicator, not a statistical
        probability. It combines fit sample count, fit residual quality, completed
        learning sessions and real prediction validation.
        """
        if not self._valid:
            return 0.0

        sample_score = min(1.0, self._sample_count / 60.0)
        fit_score = (
            0.0
            if self._fit_rmse is None
            else max(0.0, min(1.0, 1.0 - (self._fit_rmse / 1.0)))
        )
        session_score = min(1.0, self._learning_sessions / 5.0)
        relative_error = self.relative_prediction_error
        validation_score = (
            0.0 if relative_error is None else max(0.0, min(1.0, 1.0 - relative_error))
        )

        score = max(
            0.0,
            min(
                1.0,
                0.35 * sample_score
                + 0.35 * fit_score
                + 0.15 * session_score
                + 0.15 * validation_score,
            ),
        )
        # A good in-sample fit does not prove predictive accuracy.
        if self._validated_sessions == 0:
            score = min(score, _UNVALIDATED_CONFIDENCE_CAP)
        else:
            # Validation is the real test. Predictions no better than the drops
            # they predict earn no more trust than an unvalidated model.
            score = min(
                score,
                _UNVALIDATED_CONFIDENCE_CAP
                + (1.0 - _UNVALIDATED_CONFIDENCE_CAP) * validation_score,
            )
        return score

    def should_refit(self) -> bool:
        """Return True when pending samples should replace the current k.

        An unfitted model is fitted as soon as enough samples exist. A fitted
        model is kept until validation sessions show a consistent error, so
        each new k actually gets validated before it is replaced.
        """
        if len(self._samples) < _MIN_SAMPLES:
            return False
        if not self._valid:
            return True
        return (
            self._validated_sessions >= _REFIT_MIN_VALIDATED_SESSIONS
            and self._prediction_mae is not None
            and self._prediction_mae > _REFIT_MAE_THRESHOLD_C
        )

    # ── Persistence ────────────────────────────────────────────────────────────

    def restore_k(self, k: float) -> None:
        """Restore k from previously saved Home Assistant state."""
        if math.isfinite(k) and _K_MIN < k < _K_MAX:
            self._k = k
            self._valid = True
            _LOGGER.debug("ThermalModel: restored k=%.4f from state", k)
        else:
            _LOGGER.debug(
                "ThermalModel: restored k=%.4f is out of range, using fallback", k
            )

    def restore_diagnostics(
        self,
        *,
        sample_count: int = 0,
        fit_rmse: Optional[float] = None,
        learning_sessions: int = 0,
        validated_sessions: int = 0,
        prediction_mae: Optional[float] = None,
        validation_mean_drop: Optional[float] = None,
        validation_drop_count: Optional[int] = None,
        validation_basis: Optional[str] = VALIDATION_BASIS,
        last_prediction_error: Optional[float] = None,
        last_session_duration_minutes: Optional[float] = None,
        last_session_actual_drop: Optional[float] = None,
        last_session_predicted_drop: Optional[float] = None,
        clean_sessions: Optional[Sequence[Sequence[Any]]] = None,
        oos_errors: Optional[Sequence[Sequence[float]]] = None,
        external_heat_rejections: int = 0,
        last_session_status: Optional[str] = None,
    ) -> None:
        """Restore compact model-quality summaries without restoring raw samples."""

        def count(value):
            try:
                return max(0, int(value))
            except (TypeError, ValueError, OverflowError):
                return 0

        self._sample_count = count(sample_count)
        self._fit_rmse = self._finite_or_none(fit_rmse)
        self._learning_sessions = count(learning_sessions)
        # Older summaries used future outdoor observations and are not forecasts.
        if validation_basis == VALIDATION_BASIS:
            self._validated_sessions = count(validated_sessions)
            self._prediction_mae = self._finite_or_none(prediction_mae)
        else:
            self._validated_sessions = 0
            self._prediction_mae = None
        self._validation_mean_drop = (
            self._finite_or_none(validation_mean_drop)
            if self._validated_sessions and self._prediction_mae is not None
            else None
        )
        self._validation_drop_count = 0
        if self._validation_mean_drop is not None:
            self._validation_drop_count = (
                self._validated_sessions
                if validation_drop_count is None
                else min(count(validation_drop_count), self._validated_sessions)
            )
            if not self._validation_drop_count:
                self._validation_mean_drop = None
        if validation_basis != VALIDATION_BASIS:
            last_prediction_error = None
            last_session_duration_minutes = None
            last_session_actual_drop = None
            last_session_predicted_drop = None
        self._last_prediction_error = self._signed_finite_or_none(last_prediction_error)
        self._last_session_duration_minutes = self._finite_or_none(
            last_session_duration_minutes
        )
        self._last_session_actual_drop = self._finite_or_none(last_session_actual_drop)
        self._last_session_predicted_drop = self._finite_or_none(
            last_session_predicted_drop
        )
        self._external_heat_rejections = count(external_heat_rejections)
        if isinstance(last_session_status, str) and last_session_status:
            self._last_session_status = last_session_status
        if isinstance(clean_sessions, (list, tuple)):
            restored: list[CleanThermalSession] = []
            for row in clean_sessions:
                if not isinstance(row, (list, tuple)) or len(row) < 3:
                    continue
                kv = self._finite_or_none(row[0])
                dur = self._finite_or_none(row[1])
                wt = self._finite_or_none(row[2])
                if kv is not None and dur is not None and wt is not None and dur > 0.0:
                    drop_c = self._finite_or_none(row[3]) if len(row) >= 4 else None
                    tel_ver = bool(row[4]) if len(row) >= 5 else False
                    at_bnd = bool(row[5]) if len(row) >= 6 else False
                    restored.append(
                        CleanThermalSession(
                            k_session=max(_K_MIN, min(_K_MAX, kv)),
                            duration_minutes=dur,
                            weight=min(1.0, wt),
                            drop_c=(drop_c if drop_c is not None else 0.20),
                            telemetry_verified=tel_ver,
                            at_bound=at_bnd,
                        )
                    )
            self._clean_sessions = deque(
                restored[-_MAX_CLEAN_SESSIONS:], maxlen=_MAX_CLEAN_SESSIONS
            )
        if isinstance(oos_errors, (list, tuple)):
            restored_oos: list[tuple[float, float]] = []
            for pair in oos_errors:
                if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                    continue
                le = self._finite_or_none(pair[0])
                pe = self._finite_or_none(pair[1])
                if le is not None and pe is not None:
                    restored_oos.append((le, pe))
            self._clean_oos_errors = deque(
                restored_oos[-_OOS_MAX_ERRORS:], maxlen=_OOS_MAX_ERRORS
            )

    @staticmethod
    def _signed_finite_or_none(value: Optional[float]) -> Optional[float]:
        if value is None:
            return None
        try:
            numeric = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return numeric if math.isfinite(numeric) else None

    @staticmethod
    def _finite_or_none(value: Optional[float]) -> Optional[float]:
        if value is None:
            return None
        try:
            numeric = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return numeric if math.isfinite(numeric) and numeric >= 0.0 else None

    # ── Temperature history and learning samples ───────────────────────────────

    def record_temp(self, now: datetime, indoor_temp: Optional[float]) -> None:
        """
        Record indoor temperature for later cooling-rate estimation.

        Call every polling cycle, including missing readings, so an invalid
        observation breaks the rate history instead of inventing a temperature.
        """
        if indoor_temp is None or not math.isfinite(indoor_temp):
            self._temp_history.clear()
            return
        if self._temp_history:
            elapsed_seconds = now.timestamp() - self._temp_history[-1][0].timestamp()
            if elapsed_seconds <= 0.0 or elapsed_seconds > _MAX_TEMP_GAP_MINUTES * 60:
                self._temp_history.clear()
        self._temp_history.append((now, indoor_temp))

    def reset_temp_history(self, now: datetime, indoor_temp: float) -> None:
        """Start a fresh rate window when stable thermal learning becomes eligible."""
        self._temp_history.clear()
        self._temp_history.append((now, indoor_temp))

    def collect_braking_sample(
        self,
        indoor_temp: float,
        outdoor_temp: float,
        *,
        target_temp: Optional[float] = None,
        fake_temp: Optional[float] = None,
        sh_power_kw: Optional[float] = None,
        compressor_on: Optional[bool] = None,
    ) -> bool:
        """Collect one relevant stable-braking sample.

        The caller is responsible for deciding whether current operating conditions
        are relevant for learning. This method still rejects noisy/non-cooling data.

        Returns True when a sample was accepted.
        """
        if self._session is not None and (
            self._session.localized_heat_detected
            or self._session.external_heat_observed
            or self._session.external_afterheat_observed
            or self._session.peak_warming_slope > _WARMING_SLOPE_C_PER_HOUR
        ):
            return False

        rate = self._compute_rate()
        if rate is None:
            return False

        # Flat and slightly rising rates are kept on purpose. With a 0.1 °C sensor
        # most short-window rates are 0 or one quantization step; dropping the
        # non-negative ones keeps only the noise that points downward and biases
        # k upwards. The bounds below still reject implausible values.
        if rate < _MIN_RATE_C_PER_HOUR or rate > _MAX_RATE_C_PER_HOUR:
            return False

        if (
            target_temp is not None
            or compressor_on is not None
            or sh_power_kw is not None
        ):
            delta_t = _compute_delta_t_net(
                indoor_temp,
                outdoor_temp,
                target_temp=target_temp,
                fake_temp=fake_temp,
                sh_power_kw=sh_power_kw,
                compressor_on=compressor_on,
            )
            effective_outdoor = indoor_temp - delta_t
        else:
            delta_t = indoor_temp - outdoor_temp
            effective_outdoor = outdoor_temp

        if abs(delta_t) < 2.0:
            return False

        if self._session is not None:
            self._session.braking_samples += 1
        self._samples.append(
            ThermalSample(
                indoor_temp=indoor_temp,
                outdoor_temp=effective_outdoor,
                rate=rate,
            )
        )
        return True

    def _compute_rate(self) -> Optional[float]:
        """
        Compute indoor temperature rate of change in °C/h.

        Returns None if:
        - there are fewer than two samples
        - the history span is too short to be reliable
        """
        if len(self._temp_history) < 2:
            return None

        t_old, temp_old = self._temp_history[0]
        t_now, temp_now = self._temp_history[-1]

        dt_hours = (t_now.timestamp() - t_old.timestamp()) / 3600.0
        if dt_hours < (_MIN_RATE_WINDOW_MINUTES / 60.0):
            # Too little history — the estimate becomes noisy and unstable.
            return None

        return (temp_now - temp_old) / dt_hours

    # ── Model fitting ──────────────────────────────────────────────────────────

    def fit(self) -> bool:
        """Fit k from accumulated relevant braking samples.

        Returns True when a new valid fit was accepted.
        """
        if len(self._samples) < _MIN_SAMPLES:
            _LOGGER.debug(
                "ThermalModel: only %d relevant braking samples, keeping k=%.4f",
                len(self._samples),
                self._k,
            )
            return False

        samples = list(self._samples)
        sum_xy = 0.0
        sum_xx = 0.0
        for sample in samples:
            delta_t = sample.indoor_temp - sample.outdoor_temp
            sum_xy += sample.rate * delta_t
            sum_xx += delta_t**2

        if sum_xx < 1e-6:
            _LOGGER.debug("ThermalModel: degenerate data, skipping fit")
            return False

        k = -sum_xy / sum_xx

        if math.isfinite(k) and _K_MIN < k < _K_MAX:
            residual_sq = 0.0
            for sample in samples:
                delta_t = sample.indoor_temp - sample.outdoor_temp
                predicted_rate = -k * delta_t
                residual_sq += (sample.rate - predicted_rate) ** 2

            self._k = k
            self._valid = True
            self._sample_count = len(samples)
            self._fit_rmse = math.sqrt(residual_sq / len(samples))

            self._generation += 1
            self._validation_mean_drop = None
            self._validation_drop_count = 0
            # Prediction metrics describe the previous k and must be revalidated.
            # Keep the historical learning-session count, not the old accuracy.
            self.cancel_validation_session()
            self._validated_sessions = 0
            self._prediction_mae = None
            self._last_prediction_error = None
            self._last_session_duration_minutes = None
            self._last_session_actual_drop = None
            self._last_session_predicted_drop = None

            _LOGGER.info(
                "ThermalModel: fitted k=%.4f from %d relevant samples (RMSE=%.3f°C/h)",
                k,
                self._sample_count,
                self._fit_rmse,
            )
            self._samples.clear()
            return True

        _LOGGER.warning(
            "ThermalModel: fitted k=%.4f outside [%.3f, %.3f], keeping k=%.4f",
            k,
            _K_MIN,
            _K_MAX,
            self._k,
        )
        self._samples.clear()
        return False

    # ── Session validation ─────────────────────────────────────────────────────

    @staticmethod
    def _record_hp_telemetry(
        session: _ValidationSession,
        sh_power_kw: Optional[float],
        compressor_on: Optional[bool],
    ) -> None:
        if sh_power_kw is not None and math.isfinite(float(sh_power_kw)):
            session.hp_telemetry_samples += 1
            if float(sh_power_kw) >= _HP_ACTIVE_KW_THRESHOLD:
                session.hp_active_samples += 1
        elif compressor_on is not None:
            session.hp_telemetry_samples += 1
            if compressor_on is True:
                session.hp_active_samples += 1

    def start_validation_session(
        self,
        now: datetime,
        indoor_temp: float,
        outdoor_temp: float,
        *,
        sensor_temps: Optional[dict[str, float]] = None,
        solar_high: bool = False,
        target_temp: Optional[float] = None,
        fake_temp: Optional[float] = None,
        solar_wm2: Optional[float] = None,
        sh_power_kw: Optional[float] = None,
        compressor_on: Optional[bool] = None,
        external_heat_observed: bool = False,
        external_afterheat_observed: bool = False,
    ) -> None:
        """Start one relevant stable-braking validation session."""
        if self._session is not None:
            return

        clean_sensors = (
            {
                k: float(v)
                for k, v in sensor_temps.items()
                if v is not None and math.isfinite(float(v))
            }
            if sensor_temps
            else None
        )
        pts: Deque[tuple[datetime, float]] = deque(maxlen=60)
        pts.append((now, indoor_temp))
        dt_net = _compute_delta_t_net(
            indoor_temp,
            outdoor_temp,
            target_temp=target_temp,
            fake_temp=fake_temp,
            sh_power_kw=sh_power_kw,
            compressor_on=compressor_on,
        )
        sol_val = (
            float(solar_wm2)
            if solar_wm2 is not None and math.isfinite(float(solar_wm2))
            else None
        )
        self._session = _ValidationSession(
            start_time=now,
            start_indoor=indoor_temp,
            prediction_k=self._k,
            prediction_valid=self._valid,
            start_outdoor=outdoor_temp,
            last_time=now,
            last_indoor=indoor_temp,
            outdoor_sum=outdoor_temp,
            delta_t_net_sum=dt_net,
            sample_count=1,
            localized_heat_detected=False,
            solar_high_seen=bool(solar_high),
            solar_sum=max(0.0, sol_val) if sol_val is not None else 0.0,
            solar_peak=max(0.0, sol_val) if sol_val is not None else 0.0,
            solar_samples=1 if sol_val is not None else 0,
            sensor_starts=dict(clean_sensors) if clean_sensors else None,
            sensor_lasts=dict(clean_sensors) if clean_sensors else None,
            temp_points=pts,
            external_heat_observed=bool(external_heat_observed),
            external_afterheat_observed=bool(external_afterheat_observed),
        )
        self._record_hp_telemetry(self._session, sh_power_kw, compressor_on)

    def update_validation_session(
        self,
        now: datetime,
        indoor_temp: float,
        outdoor_temp: float,
        *,
        sensor_temps: Optional[dict[str, float]] = None,
        solar_high: bool = False,
        target_temp: Optional[float] = None,
        fake_temp: Optional[float] = None,
        solar_wm2: Optional[float] = None,
        sh_power_kw: Optional[float] = None,
        compressor_on: Optional[bool] = None,
        external_heat_observed: bool = False,
        external_afterheat_observed: bool = False,
    ) -> bool:
        """Update only contiguous observations during stable price braking."""
        session = self._session
        if session is None:
            return False
        elapsed = (now.timestamp() - session.last_time.timestamp()) / 60.0
        if (
            elapsed <= 0.0
            or elapsed > _MAX_TEMP_GAP_MINUTES
            or not all(math.isfinite(x) for x in (indoor_temp, outdoor_temp))
        ):
            self.cancel_validation_session()
            return False
        session.last_time = now
        session.last_indoor = indoor_temp
        session.outdoor_sum += outdoor_temp
        session.delta_t_net_sum += _compute_delta_t_net(
            indoor_temp,
            outdoor_temp,
            target_temp=target_temp,
            fake_temp=fake_temp,
            sh_power_kw=sh_power_kw,
            compressor_on=compressor_on,
        )
        session.sample_count += 1
        self._record_hp_telemetry(session, sh_power_kw, compressor_on)
        if external_heat_observed:
            session.external_heat_observed = True
        if external_afterheat_observed:
            session.external_afterheat_observed = True
        if solar_high:
            session.solar_high_seen = True
        if solar_wm2 is not None and math.isfinite(float(solar_wm2)):
            sv = max(0.0, float(solar_wm2))
            session.solar_sum += sv
            session.solar_peak = max(session.solar_peak, sv)
            session.solar_samples += 1

        if session.temp_points is not None:
            session.temp_points.append((now, indoor_temp))
            # Check rolling 30..60 min warming slope when enough window exists.
            for t_old, temp_old in session.temp_points:
                dt_h = (now.timestamp() - t_old.timestamp()) / 3600.0
                if dt_h >= 0.45:
                    slope = (indoor_temp - temp_old) / dt_h
                    if slope > session.peak_warming_slope:
                        session.peak_warming_slope = slope
                    break

        if sensor_temps and session.sensor_starts:
            deltas: list[float] = []
            for eid, val in sensor_temps.items():
                if val is None or not math.isfinite(float(val)):
                    continue
                v = float(val)
                if session.sensor_lasts is not None:
                    session.sensor_lasts[eid] = v
                if eid in session.sensor_starts:
                    delta = v - session.sensor_starts[eid]
                    deltas.append(delta)
                    if delta >= _SPATIAL_SENSOR_RISE_C:
                        session.localized_heat_detected = True
            if (
                len(deltas) >= 2
                and (max(deltas) - min(deltas)) >= _SPATIAL_SENSOR_SPREAD_C
            ):
                session.localized_heat_detected = True
        return True

    def _disturbance_reason(
        self, session: _ValidationSession, *, assess_window: bool
    ) -> str | None:
        """Read shared guards without committing or discarding learning samples."""
        if (
            assess_window
            and session.hp_telemetry_samples
            and session.hp_active_samples / session.hp_telemetry_samples
            > _HP_ACTIVE_MAX_FRACTION
        ):
            return "heatpump_active_during_brake"
        if session.localized_heat_detected:
            return "localized_external_heat"
        if session.external_heat_observed:
            return "external_heat_observed"
        if session.external_afterheat_observed:
            return "external_afterheat_observed"
        if session.peak_warming_slope > _WARMING_SLOPE_C_PER_HOUR:
            return "external_heat_suspected"
        if assess_window and session.delta_t_net_mean >= _MIN_NET_DELTA_T_C:
            if session.last_indoor - session.start_indoor > _WARMING_NET_DRIFT_C:
                return "external_heat_suspected"
            kr = self.k_robust
            if kr is not None:
                predicted = (
                    kr * session.delta_t_net_mean * (session.duration_minutes / 60.0)
                )
                if (
                    predicted >= _ANOMALOUS_MIN_PREDICTED_DROP_C
                    and session.actual_drop < _ANOMALOUS_DROP_RATIO * predicted
                ):
                    return "external_heat_suspected"
        if (
            session.solar_high_seen
            or session.solar_peak >= _SOLAR_REJECT_WM2
            or (
                session.solar_mean is not None
                and session.solar_mean >= _SOLAR_REJECT_WM2
            )
        ):
            return "solar_gain_suspected"
        return None

    def end_validation_session(self, now: datetime, indoor_temp: float) -> bool:
        """Finish a session, guard against external heat, and update clean k_robust.

        Returns True when the session was long enough to count as a learning session.
        """
        session = self._session
        self._session = None
        if session is None:
            return False

        # Do not attribute time after the last stable-brake observation.
        duration_minutes = session.duration_minutes
        if duration_minutes < _MIN_VALIDATION_SESSION_MINUTES:
            return False
        actual_drop = session.actual_drop
        delta_t_net_mean = session.delta_t_net_mean

        predicted_drop = self._predict_drop_with_k(
            session.prediction_k,
            session.start_indoor,
            session.start_outdoor,
            duration_minutes,
        )

        reason = self._disturbance_reason(session, assess_window=True)
        if reason:
            if reason != "heatpump_active_during_brake":
                self._external_heat_rejections += 1
            self._last_session_status = reason
            self.discard_pending_samples()
            return False

        solar_mean = session.solar_mean
        if session.braking_samples:
            for sample in list(self._samples)[-session.braking_samples :]:
                sample.validated_segment = True
        self._last_session_status = "clean"
        self._learning_sessions += 1
        self._last_session_duration_minutes = duration_minutes
        self._last_session_actual_drop = actual_drop
        self._last_session_predicted_drop = predicted_drop

        long_enough_clean = duration_minutes >= _MIN_CLEAN_SESSION_MINUTES or (
            duration_minutes >= _MIN_FAST_DROP_SESSION_MINUTES
            and actual_drop >= _FAST_DROP_MIN_C
        )
        not_quantized_flat = (
            actual_drop >= _FLAT_QUANTIZATION_MIN_DROP_C
            or duration_minutes >= _FLAT_QUANTIZATION_MIN_MINUTES
        )
        if (
            long_enough_clean
            and not_quantized_flat
            and delta_t_net_mean >= _MIN_NET_DELTA_T_C
        ):
            dur_h = duration_minutes / 60.0
            k_raw = actual_drop / (delta_t_net_mean * dur_h)
            tau_raw = (1.0 / k_raw) if k_raw > 1e-9 else (_TAU_MAX_HOURS * 2.0)
            at_bound = (
                tau_raw <= _TAU_MIN_HOURS * 1.02 or tau_raw >= _TAU_MAX_HOURS * 0.98
            )
            pre_tau = self._interim_tau_hours()
            if pre_tau is not None:
                pred_learned = max(
                    0.0, delta_t_net_mean * (1.0 - math.exp(-dur_h / pre_tau))
                )
                pred_prior = max(
                    0.0,
                    delta_t_net_mean * (1.0 - math.exp(-dur_h / self._prior_tau_hours)),
                )
                self._clean_oos_errors.append(
                    (abs(actual_drop - pred_learned), abs(actual_drop - pred_prior))
                )
            k_sess = max(_K_ROBUST_MIN, min(_K_ROBUST_MAX, k_raw))
            if solar_mean is not None:
                weight = 0.4 if solar_mean >= SOLAR_DOWNWEIGHT_WM2 else 1.0
            else:
                local_dt = (
                    session.start_time.astimezone()
                    if session.start_time.tzinfo is not None
                    else session.start_time
                )
                hour = local_dt.hour
                is_night = hour >= 20 or hour < 7
                weight = 1.0 if is_night else 0.5
            telemetry_verified = (
                session.hp_telemetry_samples > 0
                and (session.hp_active_samples / session.hp_telemetry_samples)
                <= _HP_ACTIVE_MAX_FRACTION
            )
            self._clean_sessions.append(
                CleanThermalSession(
                    k_session=k_sess,
                    duration_minutes=duration_minutes,
                    weight=weight,
                    drop_c=actual_drop,
                    telemetry_verified=telemetry_verified,
                    at_bound=at_bound,
                )
            )

        # Flat readings alone do not prove the model accurate, but a flat session
        # where the model predicted a clear drop is real evidence against it.
        if (
            session.prediction_valid
            and duration_minutes >= _MIN_PREDICTION_VALIDATION_MINUTES
            and (
                actual_drop >= _SENSOR_RESOLUTION_C - 1e-9
                or predicted_drop >= _MIN_PREDICTED_DROP_FOR_FLAT_VALIDATION_C
            )
        ):
            error = actual_drop - predicted_drop
            abs_error = abs(error)
            previous_count = self._validated_sessions
            previous_total = (self._prediction_mae or 0.0) * previous_count
            self._validated_sessions += 1
            self._prediction_mae = (
                previous_total + abs_error
            ) / self._validated_sessions
            self._validation_drop_count += 1
            previous_mean = self._validation_mean_drop or 0.0
            self._validation_mean_drop = (
                previous_mean
                + (actual_drop - previous_mean) / self._validation_drop_count
            )
            self._last_prediction_error = error
            _LOGGER.info(
                "ThermalModel validation: duration=%.0fmin actual_drop=%.2f°C "
                "predicted_drop=%.2f°C error=%+.2f°C",
                duration_minutes,
                actual_drop,
                predicted_drop,
                error,
            )

        return True

    def cancel_validation_session(self) -> None:
        """Discard an active validation session without changing statistics."""
        self._session = None

    # ── Prediction helpers ─────────────────────────────────────────────────────

    @staticmethod
    def _predict_drop_with_k(
        k: float,
        indoor: float,
        outdoor: float,
        duration_minutes: float,
    ) -> float:
        delta_t = max(0.0, indoor - outdoor)
        return max(0.0, k * delta_t * (duration_minutes / 60.0))

    def predict_drop(
        self,
        indoor: float,
        outdoor: float,
        duration_minutes: float,
    ) -> float:
        """Estimate indoor temperature drop for a constant outdoor temperature."""
        return self._predict_drop_with_k(
            self._k,
            indoor,
            outdoor,
            duration_minutes,
        )

    def predict_drop_robust(
        self,
        indoor: float,
        outdoor: float,
        duration_minutes: float,
    ) -> float:
        """Estimate indoor temperature drop using k_robust when available."""
        k_use = self.k_robust if self.k_robust is not None else self._k
        return self._predict_drop_with_k(
            k_use,
            indoor,
            outdoor,
            duration_minutes,
        )

    def predict_drop_profile(
        self,
        indoor: float,
        current_outdoor: float,
        future_outdoor_temps: Optional[Sequence[float]],
        duration_minutes: float,
        step_minutes: float = 60.0,
    ) -> float:
        """Estimate temperature drop using the available future outdoor profile.

        The model advances in bounded steps. When the requested duration extends past
        the available forecast, the last available outdoor temperature is held.
        """
        if duration_minutes <= 0.0:
            return 0.0

        profile = [current_outdoor]
        if future_outdoor_temps:
            profile.extend(float(value) for value in future_outdoor_temps)

        temp = indoor
        remaining = duration_minutes
        index = 0
        step_minutes = max(1.0, step_minutes)

        while remaining > 0.0:
            dt_minutes = min(step_minutes, remaining)
            outdoor = profile[min(index, len(profile) - 1)]
            delta_t = max(0.0, temp - outdoor)
            temp -= self._k * delta_t * (dt_minutes / 60.0)
            remaining -= dt_minutes
            index += 1

        return max(0.0, indoor - temp)

    def _freeze_shadow(
        self,
        timestamp: float,
        indoor: float,
        outdoor: float,
        points: Sequence[ForecastPoint],
        factor: float,
        depth: float,
        floor: float,
    ) -> _ShadowForecast:
        # The profile starts with measured outdoor temperature. Each subsequent
        # step uses the UTC hourly bin containing that step's start.
        hourly = {int(p.timestamp.timestamp() // 3600): p.outdoor_temp for p in points}
        weather = []
        for offset in range(1, max(self._scores) // 60):
            value = hourly.get(int(timestamp // 3600) + offset)
            if value is None or not math.isfinite(value):
                break
            weather.append(value)

        predictions = []
        for h in self._scores:
            if h > 60 and len(weather) >= h // 60 - 1:
                drop = self.predict_drop_profile(indoor, outdoor, weather, h)
                source = "weather_profile"
            else:
                drop = self.predict_drop(indoor, outdoor, h)
                source = "constant"
            if not math.isfinite(drop):
                raise ValueError("Non-finite shadow prediction")
            predictions.append((drop, source))
        return _ShadowForecast(
            timestamp,
            indoor,
            outdoor,
            self.k,
            self._generation,
            factor,
            depth,
            floor,
            tuple(weather),
            tuple(predictions),
        )

    def observe_shadow(
        self,
        now: datetime,
        indoor: float,
        outdoor: float,
        points: Sequence[ForecastPoint],
        factor: float,
        depth: float,
        floor: float,
    ) -> None:
        """Observe only qualified braking. Never recompute an issued prediction."""
        timestamp = now.timestamp()
        if not self._shadow_issued:
            self._shadow_issued = True
            self._comfort_release = None
            if self._shadow_generation != self._generation:
                # Start a new score cohort only when the next model is first used.
                self._scores = {h: _ShadowScore() for h in THERMAL_SHADOW_HORIZONS}
                self._shadow_generation = self._generation
            if (
                not self._valid
                or not math.isfinite(indoor)
                or not math.isfinite(outdoor)
            ):
                reason = "unfitted" if not self._valid else "missing_sensor"
                for score in self._scores.values():
                    score.issue(None, None, reason)
                return

            if self._session is not None:
                reason = self._disturbance_reason(self._session, assess_window=False)
                if reason:
                    for score in self._scores.values():
                        score.issue(None, None, reason)
                    return
            try:
                self._shadow = self._freeze_shadow(
                    timestamp, indoor, outdoor, points, factor, depth, floor
                )
            except Exception:
                # A partially computed set must never leave pending targets.
                for score in self._scores.values():
                    score.issue(None, None, "diagnostic_error")
                _LOGGER.exception("Could not issue thermal shadow predictions")
                return
            for score, (drop, source) in zip(
                self._scores.values(), self._shadow.predictions, strict=True
            ):
                score.issue(drop, source)
                score.predicted_indoor = indoor - drop
            self._shadow_last = timestamp
            return

        forecast = self._shadow
        if forecast is None:
            return
        if not 0 < timestamp - self._shadow_last <= _MAX_TEMP_GAP_MINUTES * 60:
            self.interrupt_shadow("observation_gap")
            return
        if not math.isfinite(indoor) or not math.isfinite(outdoor):
            self.interrupt_shadow("missing_sensor")
            return
        self._shadow_last = timestamp
        elapsed = (timestamp - forecast.start) / 60
        if self._session is not None:
            # Fractions and net drift need a full horizon. Latched flags do not.
            due = any(
                score.status == "pending"
                and h <= elapsed <= h + THERMAL_SHADOW_TOLERANCE_MINUTES
                for h, score in self._scores.items()
            )
            reason = self._disturbance_reason(self._session, assess_window=due)
            if reason:
                self.interrupt_shadow(reason)
                return
        for h, score in self._scores.items():
            if score.status != "pending" or elapsed < h:
                continue
            if elapsed > h + THERMAL_SHADOW_TOLERANCE_MINUTES:
                score.interrupt("missed_target")
            else:
                score.score(elapsed, forecast.indoor - indoor)

    def record_shadow_release(self, now: datetime, indoor: float) -> None:
        """Compare a comfort release with the frozen curve, outside target MAE."""
        forecast = self._shadow
        if forecast is None:
            return
        elapsed = (now.timestamp() - forecast.start) / 60
        if not 0 < now.timestamp() - self._shadow_last <= _MAX_TEMP_GAP_MINUTES * 60:
            return
        # The existing profile is piecewise linear within each hourly step.
        previous = 0.0
        for h, (drop, source) in zip(self._scores, forecast.predictions, strict=True):
            if elapsed <= h:
                if source == "constant":
                    expected = drop * elapsed / h
                else:
                    expected = previous + (drop - previous) * (elapsed - h + 60) / 60
                predicted = forecast.indoor - expected
                self._comfort_release = {
                    "elapsed_min": round(elapsed, 2),
                    "observed_c": indoor,
                    "predicted_c": round(predicted, 4),
                    "margin_c": round(predicted - forecast.floor, 4),
                }
                return
            previous = drop

    def interrupt_shadow(self, reason: str) -> None:
        """Close outstanding targets but keep the episode latch through a hold."""
        for score in self._scores.values():
            score.interrupt(reason)
        self._shadow = None

    def end_shadow_episode(self, reason: str = "brake_ended") -> None:
        self.interrupt_shadow(reason)
        self._shadow_issued = False

    def shadow_diagnostics(self) -> dict:
        return {str(h): score.diagnostics() for h, score in self._scores.items()}

    def shadow_summary(self) -> dict:
        """Expose current scores without publishing time series or weather lists."""
        data = self.shadow_diagnostics()
        data["generation"] = self._shadow_generation
        if self._shadow is not None:
            data["start"] = self._shadow.start
            data["k"] = self._shadow.k
        if self._comfort_release is not None:
            data["comfort_release"] = self._comfort_release.copy()
        return data

    def shadow_state(self) -> dict:
        """Persist three bounded summaries, never observations or weather data."""
        return {
            "version": 1,
            "issued": self._shadow_issued,
            "generation": self._generation,
            "cohort": self._shadow_generation,
            "scores": {str(h): asdict(score) for h, score in self._scores.items()},
        }

    def restore_shadow(self, state: dict) -> None:
        """Reject invalid summaries atomically and never bridge a restart."""
        if not isinstance(state, dict) or state.get("version") != 1:
            return
        try:
            scores = {}
            for h in THERMAL_SHADOW_HORIZONS:
                score = _ShadowScore(**state["scores"][str(h)])
                counts = (
                    score.completed,
                    score.interrupted,
                    score.unavailable,
                    state["generation"],
                    state["cohort"],
                )
                if any(type(n) is not int or not 0 <= n < 2**63 for n in counts):
                    return
                if score.status not in (
                    "idle",
                    "unavailable",
                    "pending",
                    "complete",
                    "interrupted",
                ):
                    return
                if any(
                    v is not None and (not isinstance(v, str) or len(v) > 64)
                    for v in (score.source, score.reason, score.last_interruption)
                ):
                    return
                if any(
                    not math.isfinite(v)
                    for v in (score.absolute, score.signed, score.reference)
                ):
                    return
                if score.absolute < 0 or score.reference < 0:
                    return
                if any(
                    v is not None and not math.isfinite(v)
                    for v in (
                        score.actual,
                        score.predicted,
                        score.predicted_indoor,
                        score.elapsed,
                    )
                ):
                    return
                if (
                    score.actual is not None or score.status == "pending"
                ) and score.predicted is None:
                    return
                score.interrupt("restart")
                scores[h] = score
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        self._scores = scores
        self._generation = state["generation"]
        self._shadow_generation = state["cohort"]
        self._shadow_issued = state.get("issued") is True
        self._shadow = None

    def brake_is_safe(
        self,
        indoor: float,
        outdoor: float,
        brake_duration_minutes: float,
        comfort_floor: float,
    ) -> bool:
        """Estimate whether indoor temperature remains above the comfort floor."""
        drop = self.predict_drop(indoor, outdoor, brake_duration_minutes)
        predicted = indoor - drop
        return predicted >= comfort_floor
