"""Control temperatures, based on PumpSteer 81632a4's HA-report selection rules."""

from dataclasses import dataclass
from datetime import UTC, timedelta
from math import isfinite

from .utils import get_temperature, safe_float
from .utils import temperature_from_state as temperature_from_state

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
    if limit is None or limit <= 0:
        if started is None:
            return None
        limit = default
    try:
        cutoff = now.astimezone(UTC) - timedelta(minutes=limit)
    except (OverflowError, ValueError):
        cutoff = now.astimezone(UTC) - timedelta(minutes=default)
    return max(cutoff, started) if started is not None else cutoff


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
    indoor_contributors: tuple[str, ...] = ()

    @property
    def sources(self):
        return tuple(row[0] for row in self.rows) + (
            (self.outdoor_entity,) if self.outdoor_entity else ()
        )

    @property
    def guard_sources(self):
        """Latch changes to the selected sensors and reported indoor contributors."""
        return tuple(dict.fromkeys((*self.sources, *self.indoor_contributors)))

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
        temp = get_temperature(hass, entity, indoor_cutoff)
        if temp is not None and weight is not None and weight > 0:
            rows.append((entity, weight, temp))
    indoor = None
    if rows and not multiple:
        indoor = rows[0][2]
    elif rows:
        weighted = sum(w * v for _, w, v in rows)
        total = sum(w for _, w, _ in rows)
        if isfinite(weighted) and isfinite(total):
            indoor = weighted / total

    primary, backup = cfg.get("real_outdoor_entity"), cfg.get("outdoor_temp_entity_2")
    primary_temp, backup_temp = (
        get_temperature(hass, primary, outdoor_cutoff),
        get_temperature(hass, backup, outdoor_cutoff),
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
    indoor_contributors = ()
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
            if attrs.get("source_weights"):
                indoor_contributors = tuple(contributors)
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
        indoor_contributors,
    )
