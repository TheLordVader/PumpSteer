import json
import logging
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

from .settings import MAX_REASONABLE_TEMP, MIN_REASONABLE_TEMP

_LOGGER = logging.getLogger(__name__)


def get_version() -> str:
    """Load integration version from manifest.json."""
    manifest_path = Path(__file__).resolve().parent / "manifest.json"
    try:
        with open(manifest_path, encoding="utf-8") as f:
            data = json.load(f)
        version = data.get("version")
        if not version:
            _LOGGER.error("Version not set in manifest.json")
            return "unknown"
        return version
    except FileNotFoundError:
        _LOGGER.error("manifest.json not found at %s", manifest_path)
        return "unknown"
    except json.JSONDecodeError as err:
        _LOGGER.error("Error decoding manifest.json: %s", err)
        return "unknown"


def safe_float(
    val: StateType,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
) -> Optional[float]:
    """
    Safely convert value to float with optional bounds.

    Returns None for:
      - None input
      - Non-numeric strings (e.g. "unavailable", "unknown")
      - NaN and +-Inf
      - Values outside [min_val, max_val] if specified
    """
    if val is None:
        return None
    try:
        f = float(val)
        if not math.isfinite(f):
            return None
        if min_val is not None and f < min_val:
            return None
        if max_val is not None and f > max_val:
            return None
        return f
    except (TypeError, ValueError, OverflowError):
        return None


def get_state(
    hass: HomeAssistant,
    entity_id: str,
    default: Optional[str] = None,
) -> Optional[str]:
    """Get entity state, returning default if unavailable/unknown."""
    if not entity_id or not isinstance(entity_id, str):
        return default
    entity = hass.states.get(entity_id)
    if not entity:
        _LOGGER.debug("Entity not found: %s", entity_id)
        return default
    if entity.state in {
        STATE_UNAVAILABLE,
        STATE_UNKNOWN,
        "unavailable",
        "unknown",
        None,
    }:
        return default
    return entity.state


TEMPERATURE_TIME = "temperature_reported_at"


# fromisoformat alone accepts arbitrary date separators and normalizes +00:60.
_REPORT_FORMAT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.,][0-9]+)?)?(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)"
)


def parse_temperature_time(raw):
    """Parse an explicit, offset-aware report into an unambiguous UTC instant."""
    if not isinstance(raw, str) or not _REPORT_FORMAT.fullmatch(raw):
        return None
    try:
        return datetime.fromisoformat(raw).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def temperature_report_time(state):
    """Optional source receipt, never newer than the HA receipt it accompanies."""
    receipt = getattr(state, "last_reported", None)
    attrs = getattr(state, "attributes", {}) or {}
    if TEMPERATURE_TIME not in attrs:
        return receipt
    try:
        stamp = parse_temperature_time(attrs[TEMPERATURE_TIME])
        if (
            stamp is not None
            and receipt.utcoffset() is not None
            and stamp.timestamp() <= receipt.timestamp()
        ):
            return stamp
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        pass
    return None


def temperature_reading(state, cutoff):
    """Return a value or one reason shared by control and diagnostics."""
    if state is None or state.state in (None, STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None, "missing"
    if state.attributes.get("restored"):
        return None, "restored"
    value = temperature_from_state(state)
    if value is None:
        return None, "invalid"
    stamp = temperature_report_time(state)
    if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
        if cutoff is not None or TEMPERATURE_TIME in state.attributes:
            return None, "time"
    else:
        now = dt_util.now().timestamp()
        if stamp.timestamp() > now or state.last_reported.timestamp() > now:
            return None, "time"
        if cutoff is not None and (
            cutoff.utcoffset() is None or stamp.timestamp() <= cutoff.timestamp()
        ):
            return None, "old"
    return value, None


def get_temperature(
    hass: HomeAssistant, entity_id: str, reported_after: Optional[datetime] = None
) -> Optional[float]:
    state = hass.states.get(entity_id) if entity_id else None
    return temperature_reading(state, reported_after)[0]


CELSIUS_UNITS = (None, "°C")


def temperature_from_state(entity):
    """Validate Celsius temperature without assuming a foreign unit is Celsius."""
    attrs = getattr(entity, "attributes", {}) or {}
    if attrs.get("restored") or attrs.get("unit_of_measurement") not in CELSIUS_UNITS:
        return None
    return safe_float(getattr(entity, "state", None), -50, 60)


def get_attr(
    hass: HomeAssistant,
    entity_id: str,
    attribute: str,
    default: Any = None,
) -> Any:
    """Get entity attribute."""
    if not entity_id or not attribute:
        return default
    entity = hass.states.get(entity_id)
    if not entity or not entity.attributes:
        return default
    return entity.attributes.get(attribute, default)


def safe_parse_temperature_forecast(
    csv: str,
    max_hours: Optional[int] = None,
) -> Optional[List[float]]:
    """Parse comma-separated temperature forecast string."""
    if not csv or not isinstance(csv, str):
        return None
    parts = [t.strip() for t in csv.split(",") if t.strip()]
    if not parts:
        return None
    if max_hours and max_hours > 0:
        parts = parts[:max_hours]
    temps = []
    for p in parts:
        try:
            t = float(p)
            if not math.isfinite(t):
                continue
            if MIN_REASONABLE_TEMP <= t <= MAX_REASONABLE_TEMP:
                temps.append(t)
            else:
                _LOGGER.debug("Ignoring out-of-range forecast temp: %s", t)
        except (ValueError, TypeError):
            continue
    return temps if temps else None


def detect_price_interval_minutes(prices: List[Any]) -> int:
    """Detect interval in minutes between price points.

    Preferred method:
    - Read "start" and "end" timestamps from dict items.

    Fallback:
    - Infer interval from the number of price points in one day.
    """
    if not prices:
        return 60

    # Prefer explicit timestamps if available.
    for item in prices:
        if not isinstance(item, dict):
            continue

        start_raw = item.get("start")
        end_raw = item.get("end")
        if not start_raw or not end_raw:
            continue

        try:
            start_dt = datetime.fromisoformat(str(start_raw))
            end_dt = datetime.fromisoformat(str(end_raw))
            delta_min = int((end_dt - start_dt).total_seconds() / 60)

            if delta_min > 0:
                return delta_min
        except (TypeError, ValueError):
            continue

    # Fallback: infer from number of slots in one day.
    count = len(prices)

    for interval in [5, 10, 15, 20, 30, 60, 120]:
        if count * interval == 1440:
            return interval

    if 1440 % count == 0:
        interval = 1440 // count
        if interval > 0:
            return interval

    estimated = max(1, math.floor(1440 / max(1, count)))
    return min(
        [5, 10, 15, 20, 30, 60, 120],
        key=lambda x: abs(x - estimated),
    )


def compute_price_slot_index(
    current_time: datetime,
    price_interval_minutes: int,
    total_slots: int,
) -> int:
    """Compute index of current price slot."""
    if total_slots <= 0:
        return 0
    interval = max(1, price_interval_minutes)

    if current_time.tzinfo is not None and current_time.utcoffset() is not None:
        midnight = current_time.replace(hour=0, minute=0, second=0, microsecond=0)
        minutes = max(
            0,
            int((current_time.timestamp() - midnight.timestamp()) // 60),
        )
    else:
        minutes = current_time.hour * 60 + current_time.minute

    slot = minutes // interval
    return max(0, min(total_slots - 1, slot))


def get_price_window_for_hours(
    prices: List[float],
    current_slot: int,
    hours: int,
    price_interval_minutes: int,
) -> List[float]:
    """Return price slice covering the next N hours."""
    if not prices or current_slot < 0:
        return []
    interval = max(1, price_interval_minutes)
    slots = max(1, math.ceil(hours * 60 / interval))
    start = min(current_slot, len(prices) - 1)
    return prices[start : min(len(prices), start + slots)]
