"""Optional PumpSteer sidebar panel.

Imported lazily from __init__.py so the core integration never depends on
the frontend. Switch actions use Home Assistant services.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import (
    CONTROL_STRATEGY_OPTION,
    DEFAULT_CONTROL_STRATEGY,
    DOMAIN,
    HEATPUMP_POWER_ENTITY,
    HEPS_EXTERNAL_HEAT_CONTROL_OPTION,
    HEPS_SOLAR_PLANNING_OPTION,
    HEPS_THERMAL_COUPLING_OPTION,
    SHOW_ESTIMATED_SAVINGS_OPTION,
    SHOW_PANEL_OPTION,
    SOLAR_RADIATION_ENTITY,
    STRATEGY_BASE,
    STRATEGY_HEPS,
)
from .external_heat import normalize_external_heat_sources
from .heatpump_advice import ROLES
from .settings import PUMPSTEER_VERSION
from .source_names import source_labels
from .temperature_inputs import INDOOR_KEYS, OUTDOOR_KEYS, indoor_slots

_LOGGER = logging.getLogger(__name__)

PANEL_URL_PATH = "pumpsteer"
STATIC_URL = "/pumpsteer_static"
WEBCOMPONENT = "pumpsteer-panel"
_DATA_KEY = "pumpsteer_frontend"

# Entity keys exposed to the panel: (domain, unique_id suffix or "" for entry_id).
_LIVE_SWITCHES = {
    "notifications": "_notifications_enabled",
    "ohmigo_push": "_ohmigo_enabled",
    "relay_guard": "_ohmigo_relay_guard",
}

_ENTITY_MAP: dict[str, tuple[str, str]] = {
    "control": ("sensor", ""),
    "savings": ("sensor", "_estimated_savings"),
    "outlook": ("sensor", "_thermal_outlook"),
    "indoor": ("sensor", "_indoor_temperature"),
    "outdoor": ("sensor", "_outdoor_temperature"),
    "target_temperature": ("number", "_target_temperature"),
    "aggressiveness": ("number", "_aggressiveness"),
    "house_inertia": ("number", "_house_inertia"),
    "summer_threshold": ("number", "_summer_threshold"),
    "preheat": ("switch", "_preheat_enabled"),
    "holiday": ("switch", "_holiday_mode"),
    "holiday_start": ("datetime", "_holiday_start"),
    "holiday_end": ("datetime", "_holiday_end"),
}


def _panel_sources(hass, entry, can_read):
    """Describe configured inputs. Active inputs come from the actual control cycle."""
    cfg = {**entry.data, **entry.options}

    names = source_labels(hass, cfg, can_read=can_read)

    def visible(entity):
        return (
            entity if isinstance(entity, str) and entity and can_read(entity) else None
        )

    multiple = any(cfg.get(key) for key in INDOOR_KEYS[1:])
    indoor = [
        {"entity_id": entity, "weight": weight, "name": names[key]}
        for key, entity, weight in indoor_slots(cfg, multiple)
        if key in names
    ]

    outdoor = {"primary": OUTDOOR_KEYS[0], "backup": OUTDOOR_KEYS[1]}
    telemetry = cfg.get("heatpump_observations")
    control_strategy = (
        STRATEGY_HEPS
        if cfg.get(CONTROL_STRATEGY_OPTION, DEFAULT_CONTROL_STRATEGY) == STRATEGY_HEPS
        else STRATEGY_BASE
    )
    ext_sources = []
    for src in normalize_external_heat_sources(cfg):
        entities = []
        for key in ("temp_entity", "power_entity", "climate_entity", "status_entity"):
            eid = src.get(key)
            if eid and can_read(eid):
                entities.append({"role": key, "entity_id": eid})
        if entities:
            ext_sources.append(
                {
                    "id": src["id"],
                    "name": src["name"],
                    "kind": src["kind"],
                    "entities": entities,
                }
            )
    solar_entity = visible(cfg.get(SOLAR_RADIATION_ENTITY))
    result = {
        "indoor": indoor,
        "outdoor": {
            role: cfg[key] if key in names else None for role, key in outdoor.items()
        },
        "outdoor_names": {
            role: names[key] for role, key in outdoor.items() if key in names
        },
        "zones": [
            {"slot": slot, "entity_id": cfg[key], "name": names[key]}
            for slot in range(1, 5)
            if (key := f"zone_{slot}_entity") in names
        ],
        "telemetry": {
            role: entity
            for role in (*ROLES, "run_prerequisite")
            if isinstance(telemetry, dict) and (entity := visible(telemetry.get(role)))
        },
        "adaptive_enabled": cfg.get("adaptive_control_enabled") is True,
        "control_strategy": control_strategy,
    }
    if "balance" in result["telemetry"] and "balance_scale" in telemetry:
        result["balance_scale"] = telemetry["balance_scale"]
    if power_entity := visible(cfg.get(HEATPUMP_POWER_ENTITY)):
        result["telemetry"]["power"] = power_entity
    if ext_sources:
        result["external_heat_sources"] = ext_sources
    if solar_entity:
        result["solar_radiation_entity"] = solar_entity
    if control_strategy == STRATEGY_HEPS:
        result["heps_thermal_coupling_enabled"] = (
            cfg.get(HEPS_THERMAL_COUPLING_OPTION) is True
        )
        result["heps_solar_planning_enabled"] = (
            cfg.get(HEPS_SOLAR_PLANNING_OPTION) is True
        )
        result["heps_external_heat_control_enabled"] = (
            cfg.get(HEPS_EXTERNAL_HEAT_CONTROL_OPTION) is True
        )
    return result


@websocket_api.websocket_command({vol.Required("type"): "pumpsteer/entities"})
@callback
def _ws_entities(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    """Return the real entity IDs per config entry (no guessing in JS)."""
    registry = er.async_get(hass)
    result = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        entities = {
            key: registry.async_get_entity_id(
                domain, DOMAIN, f"{entry.entry_id}{suffix}"
            )
            for key, (domain, suffix) in _ENTITY_MAP.items()
        }
        if connection.user.is_admin:
            for key, suffix in _LIVE_SWITCHES.items():
                entity = registry.async_get_entity_id(
                    "switch", DOMAIN, f"{entry.entry_id}{suffix}"
                )
                if entity and connection.user.permissions.check_entity(
                    entity, POLICY_READ
                ):
                    entities[key] = entity
        if not entry.options.get(
            SHOW_ESTIMATED_SAVINGS_OPTION,
            entry.data.get(SHOW_ESTIMATED_SAVINGS_OPTION, True),
        ):
            entities["savings"] = None
        result.append(
            {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "entities": entities,
                "sources": _panel_sources(
                    hass,
                    entry,
                    lambda entity: connection.user.permissions.check_entity(
                        entity, POLICY_READ
                    ),
                ),
            }
        )
    connection.send_result(msg["id"], result)


def _file_mtime(path: Path) -> int:
    try:
        return int(path.stat().st_mtime)
    except OSError:
        return 0


def _panel_wanted(hass: HomeAssistant, exclude_entry_id: str | None) -> bool:
    return any(
        bool(
            entry.options.get(
                SHOW_PANEL_OPTION, entry.data.get(SHOW_PANEL_OPTION, False)
            )
        )
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.entry_id != exclude_entry_id
    )


async def async_sync_panel(
    hass: HomeAssistant, exclude_entry_id: str | None = None
) -> None:
    """Register or remove the sidebar panel to match the options."""
    state = hass.data.setdefault(
        _DATA_KEY, {"static": False, "ws": False, "panel": False}
    )
    wanted = _panel_wanted(hass, exclude_entry_id)

    if wanted and not state["panel"]:
        if not state["static"]:
            await hass.http.async_register_static_paths(
                [
                    StaticPathConfig(
                        STATIC_URL, str(Path(__file__).parent / "frontend"), False
                    )
                ]
            )
            state["static"] = True
        if not state["ws"]:
            websocket_api.async_register_command(hass, _ws_entities)
            state["ws"] = True
        js_file = Path(__file__).parent / "frontend" / "pumpsteer-panel.js"
        mtime = await hass.async_add_executor_job(_file_mtime, js_file)
        await panel_custom.async_register_panel(
            hass,
            frontend_url_path=PANEL_URL_PATH,
            webcomponent_name=WEBCOMPONENT,
            sidebar_title="PumpSteer",
            sidebar_icon="mdi:heat-pump-outline",
            # Version + file mtime busts the browser cache whenever the file changes.
            module_url=f"{STATIC_URL}/pumpsteer-panel.js?v={PUMPSTEER_VERSION}-{mtime}",
            require_admin=False,
        )
        state["panel"] = True
        _LOGGER.info("PumpSteer panel registered at /%s", PANEL_URL_PATH)
    elif not wanted and state["panel"]:
        frontend.async_remove_panel(hass, PANEL_URL_PATH)
        state["panel"] = False
        _LOGGER.info("PumpSteer panel removed")
