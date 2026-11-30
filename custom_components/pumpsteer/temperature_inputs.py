"""Control temperatures, based on PumpSteer 81632a4's HA-report selection rules."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import homeassistant.util.dt as dt_util

from .utils import get_temperature, safe_float

INDOOR_KEYS = ("indoor_temp_entity", "indoor_temp_entity_2", "indoor_temp_entity_3")
INDOOR_AGE = "temperature_report_max_age_minutes"
OUTDOOR_AGE = "outdoor_temperature_report_max_age_minutes"


def uses_source_limits(cfg):
    return bool(
        any(cfg.get(key) for key in (*INDOOR_KEYS[1:], "outdoor_temp_entity_2"))
        or INDOOR_AGE in cfg
        or OUTDOOR_AGE in cfg
    )


def report_cutoff(cfg, now, started, *, outdoor):
    """Bound HA receipt age independently of the time of physical measurement."""
    default = 360
    if outdoor:
        shared = safe_float(cfg.get(INDOOR_AGE))
        default = min(120, shared) if shared is not None and shared > 0 else 120
    limit = safe_float(cfg.get(OUTDOOR_AGE if outdoor else INDOOR_AGE))
    minutes = limit if limit is not None and limit > 0 else default
    try:
        cutoff = now.astimezone(UTC) - timedelta(minutes=minutes)
    except (OverflowError, ValueError):
        cutoff = now.astimezone(UTC) - timedelta(minutes=default)
    return max(cutoff, started) if started is not None else cutoff


def temperature_from_state(state):
    attrs = getattr(state, "attributes", {}) or {}
    if attrs.get("restored") or attrs.get("unit_of_measurement") not in (None, "°C"):
        return None
    return safe_float(getattr(state, "state", None), -50, 60)


@dataclass(frozen=True)
class TemperatureInputs:
    indoor: float | None
    outdoor: float | None
    rows: tuple
    configured: int
    outdoor_entity: str | None
    source_identity: tuple
    primary_good: bool
    backup_good: bool

    @property
    def sources(self):
        return tuple(row[0] for row in self.rows) + (
            (self.outdoor_entity,) if self.outdoor_entity else ()
        )

    @property
    def coverage(self):
        return {
            "indoor_active": [row[0] for row in self.rows],
            "indoor_configured": self.configured,
            "indoor_coverage": "complete"
            if len(self.rows) == self.configured
            else "reduced",
            "outdoor_active": self.outdoor_entity,
            "physical_measurement_time": "unknown",
        }


def read_inputs(hass, cfg, indoor_cutoff, outdoor_cutoff, prefer_backup=False):
    bounded = uses_source_limits(cfg)

    def value(entity, cutoff):
        if not bounded:
            return get_temperature(hass, entity, cutoff)
        if not entity:
            return None
        state = hass.states.get(entity)
        reported = getattr(state, "last_reported", None)
        if (
            not isinstance(reported, datetime)
            or reported.utcoffset() is None
            or not cutoff.timestamp()
            < reported.timestamp()
            <= dt_util.now().timestamp()
        ):
            return None
        return temperature_from_state(state)

    rows = []
    configured = 0
    seen = set()
    multiple = any(cfg.get(key) for key in INDOOR_KEYS[1:])
    for index, key in enumerate(INDOOR_KEYS, 1):
        entity = cfg.get(key)
        if not entity:
            continue
        configured += 1
        if entity in seen:
            continue
        seen.add(entity)
        weight = (
            safe_float(cfg.get(f"indoor_temp_weight_{index}", 1)) if multiple else 1
        )
        temp = value(entity, indoor_cutoff)
        if temp is not None and weight is not None and weight > 0:
            rows.append((entity, weight, temp))
    if len(rows) == 1:
        indoor = rows[0][2]
    elif rows:
        # Scale first, so a large finite weight cannot overflow the average.
        scale = max(row[1] for row in rows)
        indoor = sum(w / scale * v for _, w, v in rows) / sum(
            w / scale for _, w, _ in rows
        )
    else:
        indoor = None

    primary, backup = cfg.get("real_outdoor_entity"), cfg.get("outdoor_temp_entity_2")
    primary_temp, backup_temp = (
        value(primary, outdoor_cutoff),
        value(backup, outdoor_cutoff),
    )
    primary_good, backup_good = primary_temp is not None, backup_temp is not None
    if backup_good and (prefer_backup or not primary_good):
        selected, outdoor = backup, backup_temp
    elif primary_good:
        selected, outdoor = primary, primary_temp
    else:
        selected, outdoor = None, None
    outdoor_attrs = (
        getattr(hass.states.get(selected), "attributes", {}) if selected else {}
    )
    components = tuple((entity, weight) for entity, weight, _ in rows)
    if not multiple and rows:
        # A single configured entity may itself report a source composition.
        attrs = hass.states.get(rows[0][0]).attributes
        contributors = attrs.get("source_weights") or attrs.get(
            "source_temperatures_used"
        )
        if isinstance(contributors, dict) and all(
            isinstance(k, str) for k in contributors
        ):
            source_components = (
                tuple(sorted(contributors.items()))
                if attrs.get("source_weights")
                else tuple(sorted(contributors))
            )
            components = (components, source_components)
    identity = (components, selected, outdoor_attrs.get("selected_source"))
    return TemperatureInputs(
        indoor,
        outdoor,
        tuple(rows),
        configured,
        selected,
        identity,
        primary_good,
        backup_good,
    )
