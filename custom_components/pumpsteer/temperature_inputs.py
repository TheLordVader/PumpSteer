"""Control temperatures, based on PumpSteer 81632a4's HA-report selection rules."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
from math import isfinite

from .const import HEPS_EXTERNAL_HEAT_CONTROL_OPTION
from .settings import STARTUP_REPORT_GRACE_MINUTES
from .utils import (
    get_temperature,
    safe_float,
    temperature_reading,
    temperature_report_time,
    TEMPERATURE_TIME,
)

INDOOR_KEYS = ("indoor_temp_entity", "indoor_temp_entity_2", "indoor_temp_entity_3")
INDOOR_WEIGHT_KEYS = (
    "indoor_temp_weight_1",
    "indoor_temp_weight_2",
    "indoor_temp_weight_3",
)
OUTDOOR_KEYS = ("real_outdoor_entity", "outdoor_temp_entity_2")
TEMPERATURE_KEYS = (*INDOOR_KEYS, *OUTDOOR_KEYS)
INDOOR_AGE = "temperature_report_max_age_minutes"
OUTDOOR_AGE = "outdoor_temperature_report_max_age_minutes"


def uses_source_limits(cfg):
    return bool(
        any(cfg.get(key) for key in (*INDOOR_KEYS[1:], OUTDOOR_KEYS[1]))
        or INDOOR_AGE in cfg
        or OUTDOOR_AGE in cfg
    )


def report_cutoff(cfg, now, started, *, outdoor, require_age=False):
    """Bound HA receipt age independently of the time of physical measurement."""
    if (
        started is not None
        and now.timestamp() - started.timestamp() >= STARTUP_REPORT_GRACE_MINUTES * 60
    ):
        started = None
    default = 360
    if outdoor:
        shared = safe_float(cfg.get(INDOOR_AGE))
        default = min(120, shared) if shared is not None and shared > 0 else 120
    limit = safe_float(cfg.get(OUTDOOR_AGE if outdoor else INDOOR_AGE))
    if limit is None or limit <= 0:
        if started is None and not require_age and not uses_source_limits(cfg):
            return None
        limit = default
    try:
        cutoff = now.astimezone(UTC) - timedelta(minutes=limit)
    except (OverflowError, ValueError):
        cutoff = now.astimezone(UTC) - timedelta(minutes=default)
    return max(cutoff, started) if started is not None else cutoff


@dataclass(frozen=True)
class RoomReading:
    """One validated indoor reading carrying physical id and actual report time."""

    entity_id: str
    room_id: str
    temp_c: float
    weight: float
    reported_at: float | None


def _room_id_for_attrs(entity: str, attrs: dict) -> str:
    members = attrs.get("source_weights") or sorted(
        attrs.get("source_temperatures_used") or {}
    )
    return hashlib.sha256(
        json.dumps((entity, members), sort_keys=True).encode()
    ).hexdigest()[:16]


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
    indoor_report_time: float | None = None
    indoor_configured_weights: tuple[tuple[str, float], ...] = ()
    indoor_composition: tuple = ()
    issues: tuple = ()
    physical_identity: tuple = ()
    room_observations: tuple[RoomReading, ...] = ()

    @property
    def complete_indoor(self):
        return bool(self.rows) and len(self.rows) == sum(
            weight > 0 for _, weight in self.indoor_configured_weights
        )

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
            **({"issues": dict(self.issues)} if self.issues else {}),
            **(
                {"effective_weights": self.indoor_attributes["effective_weights"]}
                if self.rows and not self.complete_indoor
                else {}
            ),
            "indoor_active": [row[0] for row in self.rows],
            "indoor_configured": self.configured,
            "indoor_coverage": "complete"
            if len(self.rows) == self.configured
            else "reduced",
            "outdoor_active": self.outdoor_entity,
            "physical_measurement_time": "unknown",
        }

    @property
    def indoor_attributes(self) -> dict[str, object]:
        active_weights = (
            {entity: float(weight) for entity, weight, _ in self.rows}
            if self.indoor is not None
            else {}
        )
        total = sum(active_weights.values())
        use_total = total > 0 and isfinite(total)
        configured_sensors = [entity for entity, _ in self.indoor_configured_weights]
        active_sensors = [
            entity for entity in configured_sensors if entity in active_weights
        ]
        configured_weights = {
            entity: weight for entity, weight in self.indoor_configured_weights
        }
        effective_weights = {
            entity: (
                round(active_weights[entity] / total, 4)
                if use_total and entity in active_weights
                else 0.0
            )
            for entity, _ in self.indoor_configured_weights
        }
        sensors = [
            {
                "entity_id": entity,
                "configured_weight": weight,
                "effective_weight": effective_weights[entity],
                "active": entity in active_weights,
            }
            for entity, weight in self.indoor_configured_weights
        ]
        return {
            "configured_sensors": configured_sensors,
            "active_sensors": active_sensors,
            "configured_weights": configured_weights,
            "effective_weights": effective_weights,
            "sensors": sensors,
        }


def _indoor_report_time(hass, entity, contributors, cutoff):
    """Oldest report represented by this published room temperature."""
    stamp = temperature_report_time(hass.states.get(entity))
    if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
        return None
    published = stamp.timestamp()
    oldest = published
    for source in contributors:
        if get_temperature(hass, source, cutoff) is None:
            return None
        stamp = temperature_report_time(hass.states.get(source))
        if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
            return None
        reported = stamp.timestamp()
        if reported > published:
            # The composite has yet to confirm this source update.
            return None
        oldest = min(oldest, reported)
    return oldest


def room_readings(hass, inputs, cutoff=None) -> tuple[RoomReading, ...]:
    """Reuse cached validated room readings, falling back for manual test fixtures."""
    cached = getattr(inputs, "room_observations", ())
    if cached:
        if cutoff is None:
            return cached
        limit = cutoff.timestamp()
        return tuple(
            RoomReading(
                o.entity_id,
                o.room_id,
                o.temp_c,
                o.weight,
                o.reported_at
                if (o.reported_at is not None and o.reported_at > limit)
                else None,
            )
            for o in cached
        )
    readings = []
    limit = cutoff.timestamp() if cutoff is not None else None
    for entity, weight, temp in inputs.rows:
        state = hass.states.get(entity)
        attrs = getattr(state, "attributes", None) or {}
        contributors = (
            attrs.get("source_weights") or attrs.get("source_temperatures_used") or {}
        )
        stamp = (
            _indoor_report_time(hass, entity, contributors, cutoff)
            if state is not None
            else None
        )
        if limit is not None and (stamp is None or stamp <= limit):
            stamp = None
        readings.append(
            RoomReading(
                entity_id=entity,
                room_id=_room_id_for_attrs(entity, attrs),
                temp_c=float(temp),
                weight=float(weight),
                reported_at=stamp,
            )
        )
    return tuple(readings)


def observation_reports(hass, inputs, cutoff, *, per_room=False):
    """Reuse the oldest represented report, also for composite room sensors."""
    cached = getattr(inputs, "room_observations", ())
    if cached:
        stamps = {}
        for reading in room_readings(hass, inputs, cutoff):
            if reading.reported_at is None:
                if per_room:
                    stamps[reading.entity_id] = None
                    continue
                return {}
            stamps[reading.entity_id] = reading.reported_at
        return stamps
    stamps = {}
    for entity, _, _ in inputs.rows:
        state = hass.states.get(entity)
        if state is None:
            return {}
        attrs = getattr(state, "attributes", None) or {}
        contributors = (
            attrs.get("source_weights") or attrs.get("source_temperatures_used") or {}
        )
        stamp = _indoor_report_time(hass, entity, contributors, cutoff)
        if stamp is None or stamp <= cutoff.timestamp():
            if per_room:
                stamps[entity] = None
                continue
            return {}
        stamps[entity] = stamp
    return stamps


def indoor_slots(cfg, multiple):
    """Use the same slot and weight pairing in the panel and control cycle."""
    for key, weight_key in zip(INDOOR_KEYS, INDOOR_WEIGHT_KEYS, strict=True):
        if entity := cfg.get(key):
            yield key, entity, safe_float(cfg.get(weight_key, 1)) if multiple else 1


def read_inputs(
    hass,
    cfg,
    indoor_cutoff,
    outdoor_cutoff,
    prefer_backup=False,
    resume_observations=False,
):
    issues = {}

    def read(entity, cutoff, outdoor=False):
        if not entity:
            return None
        state = hass.states.get(entity)
        if cutoff is None and TEMPERATURE_TIME in (
            getattr(state, "attributes", {}) or {}
        ):
            # Legacy single-input entries have no steady-state HA age limit.
            # Explicit source reports use the normal source-specific defaults.
            from homeassistant.util import dt as dt_util

            cutoff = report_cutoff(
                cfg, dt_util.now(), None, outdoor=outdoor, require_age=True
            )
        value, reason = temperature_reading(state, cutoff)
        if reason:
            issues[entity] = reason
        return value

    rows = []
    configured = 0
    configured_weights = []
    seen = set()
    multiple = any(cfg.get(key) for key in INDOOR_KEYS[1:])
    for _, entity, weight in indoor_slots(cfg, multiple):
        configured += 1
        if not isinstance(entity, str) or entity in seen:
            continue
        seen.add(entity)
        configured_weights.append(
            (entity, float(weight) if weight is not None and weight > 0 else 0.0)
        )
        if not weight or weight <= 0:
            continue
        temp = read(entity, indoor_cutoff)
        if temp is not None:
            rows.append((entity, weight, temp))
    indoor = None
    if rows and not multiple:
        indoor = rows[0][2]
    elif rows:
        weighted = sum(w * v for _, w, v in rows)
        total = sum(w for _, w, _ in rows)
        if isfinite(weighted) and isfinite(total):
            indoor = weighted / total

    primary, backup = (cfg.get(key) for key in OUTDOOR_KEYS)
    primary_temp, backup_temp = (
        read(primary, outdoor_cutoff, True),
        read(backup, outdoor_cutoff, True),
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
    indoor_contributors = []
    evidence = []
    control_tracks_composition = not multiple or cfg.get(
        HEPS_EXTERNAL_HEAT_CONTROL_OPTION
    )
    indoor_composition = components
    physical_indoor = []
    room_observations = []
    for entity, weight, temp in rows:
        state = hass.states.get(entity)
        attrs = getattr(state, "attributes", None) or {}
        weights = attrs.get("source_weights")
        sources = weights or attrs.get("source_temperatures_used") or {}
        if not isinstance(sources, dict) or not all(
            isinstance(k, str) for k in sources
        ):
            sources = {}
        physical_indoor.append((entity, tuple(sorted(sources.keys()))))
        if sources:
            composition = tuple(sorted(sources.items() if weights else sources))
            indoor_composition = (
                indoor_composition,
                (entity, composition) if multiple else composition,
            )
            if control_tracks_composition and weights:
                indoor_contributors.extend(sources)
        rep_ts = _indoor_report_time(hass, entity, sources, indoor_cutoff)
        room_observations.append(
            RoomReading(
                entity_id=entity,
                room_id=_room_id_for_attrs(entity, attrs),
                temp_c=float(temp),
                weight=float(weight),
                reported_at=rep_ts,
            )
        )
        if resume_observations:
            evidence.append(rep_ts)
    if control_tracks_composition:
        components = indoor_composition
    identity = (components, selected, outdoor_attrs.get("selected_source"))
    physical_identity = (
        tuple(sorted(physical_indoor)),
        selected,
        outdoor_attrs.get("selected_source"),
    )
    indoor_report_time = min(evidence) if evidence and None not in evidence else None
    return TemperatureInputs(
        indoor,
        outdoor,
        tuple(rows),
        configured,
        selected,
        identity,
        primary_good,
        backup_good,
        tuple(indoor_contributors),
        indoor_report_time,
        tuple(configured_weights),
        indoor_composition,
        tuple(issues.items()),
        physical_identity,
        tuple(room_observations),
    )
