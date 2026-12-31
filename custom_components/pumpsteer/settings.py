import logging
from typing import Final, List

_LOGGER = logging.getLogger(__name__)

PUMPSTEER_VERSION: Final[str] = "3.7.0-beta.11"

# Retain the Base startup grace before accepting already-live temperatures.
STARTUP_REPORT_GRACE_MINUTES: Final[int] = 5

# === FAKE TEMPERATURE LIMITS ===
MIN_FAKE_TEMP: Final[float] = -20.0
MAX_FAKE_TEMP: Final[float] = 25.0
SIGNAL_LIMIT: Final = "max_simulated_outdoor_temperature"


def valid_signal_limit(value: object) -> bool:
    """Both receiver resolutions can represent every allowed ceiling exactly."""
    return (
        type(value) in (float, int) and 0 <= value <= MAX_FAKE_TEMP and value % 0.5 == 0
    )


def signal_limit(cfg: dict) -> float:
    value = cfg.get(SIGNAL_LIMIT)
    return float(value) if valid_signal_limit(value) else MAX_FAKE_TEMP


# === SUMMER / PRECOOL SETTINGS ===
PRECOOL_LOOKAHEAD: Final[int] = 24
PRECOOL_MARGIN: Final[float] = 3.0

# === PI CONTROLLER ===
PID_KP: Final[float] = 2.4
PID_KI: Final[float] = 0.035
PID_KD: Final[float] = 0.0
PID_INTEGRAL_CLAMP: Final[float] = 6
PID_OUTPUT_CLAMP: Final[float] = 12

# === PRICE CLASSIFICATION ===
# Daily P30/P80 from the validated local price day.
# cheap     = below P30
# normal    = P30 to P80
# expensive = above P80
PRICE_PERCENTILE_CHEAP: Final[float] = 30.0
PRICE_PERCENTILE_EXPENSIVE: Final[float] = 80.0
MIN_SAMPLES_FOR_CLASSIFICATION: Final[int] = 5
ABSOLUTE_CHEAP_LIMIT: Final[float] = (
    0.50  # SEK/kWh — always cheap regardless of history
)

# === COMFORT FLOOR PER AGGRESSIVENESS ===
# How many °C below target each level tolerates before releasing the brake
# Index 0 = aggressiveness 0 (no price control), index 5 = max saving
COMFORT_FLOOR_BY_AGGRESSIVENESS: Final[List[float]] = [
    0.0,  # 0 — pure PI, no price logic
    0.5,  # 1 — very gentle
    1.0,  # 2 — mild
    1.5,  # 3 — normal / balanced
    2.0,  # 4 — aggressive
    3.0,  # 5 — maximum saving, can get cold
]

# Preferred temporary economic setback during normal expensive periods (°C below target).
# Keep the remaining margin for inertia and forecast uncertainty, even at peak prices.
ECO_SETBACK_BY_AGGRESSIVENESS: Final[List[float]] = [
    0.0,  # 0 — pure PI, no price logic
    0.3,  # 1 — very gentle
    0.5,  # 2 — mild
    0.8,  # 3 — balanced
    1.2,  # 4 — aggressive
    1.8,  # 5 — maximum saving
]

MAX_ECO_SETBACK_C: Final[float] = 4.0
MAX_COMFORT_DROP_C: Final[float] = 5.0
MAX_PREHEAT_RISE_C: Final[float] = 4.0


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def resolve_comfort_band(
    cfg: dict, target: float, aggressiveness: int
) -> tuple[float, float, float, float, bool]:
    """Return (eco_floor, hard_floor, preheat_ceiling, preheat_headroom, custom_active).

    All user overrides are relative °C margins from ``target`` so the comfort
    band follows changes to ``target_temperature`` and holiday mode seamlessly.
    """
    agg = max(0, min(5, int(aggressiveness)))
    if agg == 0:
        return target, target, target, 0.0, False

    raw_hard = _finite_float(cfg.get("max_comfort_drop_c"))
    raw_eco = _finite_float(cfg.get("eco_setback_c"))
    raw_pre = _finite_float(cfg.get("max_preheat_rise_c"))
    custom = any(v is not None for v in (raw_hard, raw_eco, raw_pre))

    hard_drop = (
        max(0.0, min(MAX_COMFORT_DROP_C, raw_hard))
        if raw_hard is not None
        else COMFORT_FLOOR_BY_AGGRESSIVENESS[agg]
    )
    eco_drop = (
        max(0.0, min(MAX_ECO_SETBACK_C, raw_eco))
        if raw_eco is not None
        else ECO_SETBACK_BY_AGGRESSIVENESS[agg]
    )
    eco_drop = min(eco_drop, hard_drop)
    preheat_rise = (
        max(0.0, min(MAX_PREHEAT_RISE_C, raw_pre))
        if raw_pre is not None
        else PREHEAT_HEADROOM_BY_AGGRESSIVENESS[agg]
    )
    return (
        target - eco_drop,
        target - hard_drop,
        target + preheat_rise,
        preheat_rise,
        custom,
    )


# === BRAKE TARGET OFFSET ===
# Full-brake target:
# fake outdoor temperature = real outdoor temperature + BRAKE_DELTA_C
# Higher value = stronger braking, because the heat pump sees a warmer outdoor temperature.
# Typical: 10–15°C. 10°C is conservative, while 15°C gives very strong braking
# for many heating systems.
BRAKE_DELTA_C: Final[float] = 15.0

# === RAMP TIMING ===
# Ramp duration scales with house inertia and is clamped between
# RAMP_MIN_MINUTES and RAMP_MAX_MINUTES.
# Example: inertia=5 × 6 = 30 min ramp_in, 15 min ramp_out (× 0.5)
RAMP_SCALE: Final[float] = 6.0  # multiplier: inertia × scale = ramp_in minutes
RAMP_MIN_MINUTES: Final[float] = 15.0  # floor — never shorter than this (1 price slot)
RAMP_MAX_MINUTES: Final[float] = (
    60.0  # ceiling — never longer than this (4 price slots)
)
# Ramp-out duration as a fraction of ramp-in time.
# < 1.0 = faster release than engagement (0.5 = 50 % of ramp-in).
# > 1.0 = slower release than engagement.
RAMP_OUT_FACTOR: Final[float] = 0.5

# Preheating: extra boost applied during the preheat window (°C)
PREHEAT_BOOST_C: Final[float] = 4.0

# Maximum allowed indoor temperature headroom above target during preheat.
# The boost is tapered linearly from full at target to zero at target + headroom.
# Index follows aggressiveness / saving level 0-5.
PREHEAT_HEADROOM_BY_AGGRESSIVENESS: Final[List[float]] = [
    0.0,  # 0 — price optimization disabled
    0.3,  # 1 — very gentle thermal charging
    0.5,  # 2 — mild thermal charging
    0.7,  # 3 — balanced thermal charging
    1.0,  # 4 — aggressive thermal charging
    1.5,  # 5 — maximum allowed thermal charging
]

# Peak filter: ignore expensive spikes shorter than this
PEAK_FILTER_MIN_DURATION_MINUTES: Final[int] = 30

# How many hours ahead to scan for upcoming expensive periods
PRICE_LOOKAHEAD_HOURS: Final[int] = 6

# BRAKE HOLD TIME: keep brake active this many minutes after price drops
# to avoid rapid on/off cycling over short cheap dips within an expensive block.
# E.g. 30 min = holds brake across 2 cheap 15-min slots before releasing.
BRAKE_HOLD_MINUTES: Final[float] = 30.0

# === PREHEATING FORECAST BEHAVIOR ===
# Controls what _forecast_is_cold() returns when the forecast entity has no data.
#
# False (default, recommended):
#   No preheating is triggered when forecast data is missing.
#   Safer behavior — avoids unnecessary preheating if the forecast entity is misconfigured.
#
# True:
#   Missing forecast data is treated as cold weather, so preheating may trigger.
#   This may be useful in climates where cold weather is the default assumption.
PREHEAT_ON_MISSING_FORECAST: Final[bool] = False

# === DEFAULTS ===
DEFAULT_SUMMER_THRESHOLD: Final[float] = 18.0
DEFAULT_AGGRESSIVENESS: Final[float] = 3.0
DEFAULT_HOUSE_INERTIA: Final[float] = 2.0
DEFAULT_TARGET_TEMP: Final[float] = 21.0
HOLIDAY_TEMP: Final[float] = 17.0

# === OHMIGO INTEGRATION ===
# Default minimum interval between pushes to the Ohmigo number entity.
# Users can override this per-installation in options (ohmigo_interval_minutes).
OHMIGO_DEFAULT_INTERVAL_MINUTES: Final[float] = 5.0

# Hysteresis: treat values within this range as unchanged; due keepalive pushes are still sent.
OHMIGO_HYSTERESIS_C: Final[float] = 0.2

# === PUMP LOG ===
PUMP_LOG_ENABLED: Final[bool] = True


def validate_core_settings() -> None:
    errors = []
    if MIN_FAKE_TEMP >= MAX_FAKE_TEMP:
        errors.append("MIN_FAKE_TEMP must be less than MAX_FAKE_TEMP")
    if len(COMFORT_FLOOR_BY_AGGRESSIVENESS) != 6:
        errors.append("COMFORT_FLOOR_BY_AGGRESSIVENESS must have 6 entries (0-5)")
    if len(ECO_SETBACK_BY_AGGRESSIVENESS) != 6:
        errors.append("ECO_SETBACK_BY_AGGRESSIVENESS must have 6 entries (0-5)")
    if len(PREHEAT_HEADROOM_BY_AGGRESSIVENESS) != 6:
        errors.append("PREHEAT_HEADROOM_BY_AGGRESSIVENESS must have 6 entries (0-5)")
    if any(value < 0 for value in PREHEAT_HEADROOM_BY_AGGRESSIVENESS):
        errors.append("PREHEAT_HEADROOM_BY_AGGRESSIVENESS values must be >= 0")
    if not (0 < PRICE_PERCENTILE_CHEAP < PRICE_PERCENTILE_EXPENSIVE < 100):
        errors.append("Price percentiles must be 0 < P_cheap < P_expensive < 100")
    if RAMP_MIN_MINUTES >= RAMP_MAX_MINUTES:
        errors.append("RAMP_MIN_MINUTES must be less than RAMP_MAX_MINUTES")
    if BRAKE_DELTA_C <= 0:
        errors.append("BRAKE_DELTA_C must be positive")
    if BRAKE_HOLD_MINUTES < 0:
        errors.append("BRAKE_HOLD_MINUTES must be >= 0")
    if errors:
        msg = f"Settings validation failed: {'; '.join(errors)}"
        _LOGGER.error(msg)
        raise ValueError(msg)


validate_core_settings()
_LOGGER.debug("PumpSteer settings loaded (version %s)", PUMPSTEER_VERSION)
