"""Presentation names for configured temperature sensors, scoped to one entry."""

from collections import defaultdict

from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import NAME_KEYS


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _ha_name(hass, entity_id):
    entity = er.async_get(hass).async_get(entity_id)
    device_id = entity.device_id if entity else None
    device = dr.async_get(hass).async_get(device_id) if device_id else None
    area_id = (entity.area_id if entity else None) or (
        device.area_id if device else None
    )
    area = ar.async_get(hass).async_get_area(area_id) if area_id else None
    state = hass.states.get(entity_id)
    friendly = _text(getattr(state, "attributes", {}).get("friendly_name"))
    entity_override = _text(entity.name) if entity else ""
    original = _text(entity.original_name) if entity else ""
    entity_name = entity_override or original or friendly
    if area and _text(area.name) and entity_name:
        return f"{area.name.strip()} · {entity_name}"
    device_name = (_text(device.name_by_user) or _text(device.name)) if device else ""
    return device_name or entity_override or friendly or original or entity_id


def source_labels(hass, cfg, can_read=None):
    """Resolve visible slots together so duplicate names have stable entity-ID suffixes."""
    sensors = {
        key: entity
        for key in NAME_KEYS
        if isinstance(entity := cfg.get(key), str)
        and entity
        and (can_read is None or can_read(entity))
    }
    names = {
        key: _text(cfg.get(NAME_KEYS[key])) or _ha_name(hass, entity)
        for key, entity in sensors.items()
    }

    # Reserve existing captions first: an alias can look exactly like a suffixed caption.
    def normalized(label):
        return " ".join(label.casefold().split())

    groups = defaultdict(set)
    for key, label in names.items():
        groups[normalized(label)].add(sensors[key])
    reserved = set(groups)
    qualified = {}
    for key, label in names.items():
        group = normalized(label)
        if len(groups[group]) == 1:
            continue
        ident = (group, sensors[key])
        if ident not in qualified:
            base = f"{label} [{sensors[key]}]"
            candidate = base
            n = 1
            while normalized(candidate) in reserved:
                n += 1
                candidate = f"{base} ({n})"
            qualified[ident] = candidate
            reserved.add(normalized(candidate))
        names[key] = qualified[ident]
    return names
