"""Presentation names for configured temperature sensors, scoped to one entry."""

from collections import defaultdict

from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import NAME_KEYS


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _normalized(label):
    return " ".join(label.casefold().split())


def _ha_names(hass, entity_id):
    entity = er.async_get(hass).async_get(entity_id)
    device_id = entity.device_id if entity else None
    device = dr.async_get(hass).async_get(device_id) if device_id else None
    area_id = (entity.area_id if entity else None) or (
        device.area_id if device else None
    )
    area = ar.async_get(hass).async_get_area(area_id) if area_id else None
    state = hass.states.get(entity_id)
    candidates = [
        _text(area.name) if area else "",
        _text(entity.name) if entity else "",
        (_text(device.name_by_user) or _text(device.name)) if device else "",
        _text(getattr(state, "attributes", {}).get("friendly_name")),
        _text(entity.original_name) if entity else "",
    ]
    return [label for label in candidates if label] or [entity_id]


def source_labels(hass, cfg, can_read=None):
    """Prefer a short room name, then a distinctive HA name for shared rooms."""
    sensors = {
        key: entity
        for key in NAME_KEYS
        if isinstance(entity := cfg.get(key), str)
        and entity
        and (can_read is None or can_read(entity))
    }
    candidates = {}
    primary = defaultdict(set)
    alternatives = defaultdict(set)
    aliases = defaultdict(set)
    for key, entity in sensors.items():
        alias = _text(cfg.get(NAME_KEYS[key]))
        choices = [alias] if alias else _ha_names(hass, entity)
        candidates[key] = choices
        primary[_normalized(choices[0])].add(entity)
        if alias:
            aliases[_normalized(alias)].add(entity)
        for label in choices[1:]:
            alternatives[_normalized(label)].add(entity)

    names = {}
    reserved = set(primary) | set(alternatives)
    qualified = {}
    for key, choices in candidates.items():
        entity = sensors[key]
        first = choices[0]
        group = _normalized(first)
        if len(primary[group]) == 1 or aliases.get(group) == {entity}:
            names[key] = first
            continue
        for label in choices[1:]:
            detail = _normalized(label)
            if detail not in primary and alternatives[detail] == {entity}:
                names[key] = label
                break
        else:
            # Even a manual alias can look exactly like a qualified caption.
            ident = (group, entity)
            if ident not in qualified:
                base = f"{first} [{entity}]"
                candidate = base
                n = 1
                while _normalized(candidate) in reserved:
                    n += 1
                    candidate = f"{base} ({n})"
                qualified[ident] = candidate
                reserved.add(_normalized(candidate))
            names[key] = qualified[ident]
    return names
