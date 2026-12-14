"""PumpSteer output push logic for Ohmigo and Generic Output System."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import datetime
from typing import Callable, Optional

import homeassistant.util.dt as dt_util
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .utils import safe_float
from .const import DOMAIN, OHMIGO_RELAY_ENTITY
from .settings import OHMIGO_DEFAULT_INTERVAL_MINUTES, OHMIGO_HYSTERESIS_C

_LOGGER = logging.getLogger(__name__)

_MODBUS_DEFAULT_INTERVAL_MINUTES: float = 5.0

# GOS used to keep its last-push timestamp in sensor.py. Version 2.1.2 lost
# that runtime path together with the options fields. Keep the timestamp in
# the output module for the hotfix so GOS remains independent from Ohmigo
# timing without replacing or downgrading the current sensor implementation.
_modbus_last_push_by_entry: dict[str, datetime] = {}


def clear_output_state(entry_id: str) -> None:
    """Clear per-entry output timestamps when an integration entry unloads."""
    _modbus_last_push_by_entry.pop(entry_id, None)


def ohmigo_setpoint(fake_temp: float, tenths: bool = False) -> float:
    """Match upstream 5630f54 when explicitly enabled. Preserve legacy ties."""
    return round(fake_temp, 1) if tenths else round(fake_temp * 2) / 2


def supports_tenths(state, value=None):
    """HA can address tenths. This does not certify the physical sensor."""
    attrs = getattr(state, "attributes", {})
    low, high = safe_float(attrs.get("min")), safe_float(attrs.get("max"))
    return (
        attrs.get("unit_of_measurement") == "°C"
        and safe_float(attrs.get("step")) == 0.1
        and not attrs.get("restored")
        and safe_float(state.state) is not None
        and low is not None
        and high is not None
        and low < high
        and round(low, 1) == low
        and (value is None or low <= value <= high)
    )


def _switch_entity_id(hass: HomeAssistant, entry_id: str) -> Optional[str]:
    registry = er.async_get(hass)
    return registry.async_get_entity_id("switch", DOMAIN, f"{entry_id}_ohmigo_enabled")


def _ohmigo_push_enabled(hass: HomeAssistant, entry_id: str) -> bool:
    switch_id = _switch_entity_id(hass, entry_id)
    if not switch_id:
        return True
    state = hass.states.get(switch_id)
    if state is None:
        return True
    return state.state == "on"


def output_destinations(cfg):
    """Identify what each configured service call actually addresses."""
    destinations = {}
    if cfg.get("ohmigo_entity"):
        destinations["ohmigo"] = (cfg["ohmigo_entity"], cfg.get(OHMIGO_RELAY_ENTITY))
    if cfg.get("modbus_service"):
        destinations["gos"] = (
            cfg["modbus_service"],
            cfg.get("modbus_payload_template"),
        )
    return destinations


def output_receipts(entry_id, cfg, ohmigo_stamp):
    """Last accepted transfer per configured path, each on its own schedule."""
    receipts = {}
    if cfg.get("ohmigo_entity"):
        receipts["ohmigo"] = ohmigo_stamp
    if cfg.get("modbus_service"):
        receipts["gos"] = _modbus_last_push_by_entry.get(entry_id)
    return receipts


def adaptive_output_ready(hass, entry, cfg, ohmigo_stamp, now, grace_seconds=0):
    """Check configured transport receipts and guards. Physical delivery is unknown."""
    paths = []
    if cfg.get("ohmigo_entity"):
        runtime = getattr(hass, "data", {}).get(DOMAIN, {}).get(entry.entry_id, {})
        guard = runtime.get("relay_guard")
        if cfg.get("ohmigo_tenths") is True:
            receipt = runtime.get("tenths_receipt")
            if not receipt or receipt[:2] != (ohmigo_stamp, cfg["ohmigo_entity"]):
                return False
            if not supports_tenths(hass.states.get(cfg["ohmigo_entity"]), receipt[2]):
                runtime.pop("tenths_receipt", None)
                if guard is not None:
                    guard.invalidate_output_receipt()
                return False
        if not _ohmigo_push_enabled(hass, entry.entry_id):
            return False
        if cfg.get(OHMIGO_RELAY_ENTITY) and guard is None:
            return False
        if guard is not None and not guard.confirms_output(ohmigo_stamp, now):
            return False
        paths.append(
            (
                ohmigo_stamp,
                cfg.get("ohmigo_interval_minutes", OHMIGO_DEFAULT_INTERVAL_MINUTES),
            )
        )
    if cfg.get("modbus_service"):
        paths.append(
            (
                _modbus_last_push_by_entry.get(entry.entry_id),
                cfg.get("modbus_interval_minutes", _MODBUS_DEFAULT_INTERVAL_MINUTES),
            )
        )
    return all(
        stamp is not None
        and 0
        <= now.timestamp() - stamp.timestamp()
        < float(minutes) * 60 + grace_seconds
        for stamp, minutes in paths
    )


async def async_push_modbus(
    hass: HomeAssistant,
    entry: ConfigEntry,
    fake_temp: float,
    last_push_time: Optional[datetime],
    *,
    temperature_check: Optional[Callable[[], bool]] = None,
) -> Optional[datetime]:
    """Push fake_temp through a configurable Home Assistant service call."""
    cfg = {**entry.data, **entry.options}
    service_str: str = str(cfg.get("modbus_service", "")).strip()
    if not service_str:
        return last_push_time

    interval_minutes: float = float(
        cfg.get("modbus_interval_minutes", _MODBUS_DEFAULT_INTERVAL_MINUTES)
    )
    now = dt_util.now()
    if last_push_time is not None:
        elapsed = (now.timestamp() - last_push_time.timestamp()) / 60.0
        if elapsed < interval_minutes:
            return last_push_time

    if "." not in service_str:
        _LOGGER.warning(
            "modbus_service '%s' is not valid (expected 'domain.service')", service_str
        )
        return last_push_time

    domain, service = service_str.split(".", 1)

    payload_template: str = str(cfg.get("modbus_payload_template", "")).strip()
    if not payload_template:
        _LOGGER.warning("modbus_service is set but modbus_payload_template is empty")
        return last_push_time

    try:
        from homeassistant.helpers import template as template_helper

        tmpl = template_helper.Template(payload_template, hass)
        rendered = tmpl.async_render({"fake_temp": fake_temp})
    except Exception as err:
        _LOGGER.warning("modbus_payload_template render failed: %s", err)
        return last_push_time

    if isinstance(rendered, dict):
        service_data = rendered
    else:
        try:
            import yaml

            service_data = yaml.safe_load(str(rendered))
            if not isinstance(service_data, dict):
                raise ValueError(f"Expected dict, got {type(service_data)}")
        except Exception as err:
            _LOGGER.warning("modbus_payload_template did not produce a dict: %s", err)
            return last_push_time

    try:
        if temperature_check is not None and not temperature_check():
            return last_push_time
        await hass.services.async_call(
            domain,
            service,
            service_data,
            blocking=False,
        )
        _LOGGER.debug(
            "Generic output push: %s → fake_temp=%.1f °C", service_str, fake_temp
        )
        return now
    except Exception as err:
        _LOGGER.warning("Generic output push failed (%s): %s", service_str, err)
        return last_push_time


async def _async_push_generic_output(
    hass: HomeAssistant,
    entry: ConfigEntry,
    fake_temp: float,
    temperature_check: Optional[Callable[[], bool]] = None,
) -> None:
    """Run GOS independently from Ohmigo while keeping its own interval state."""
    cfg = {**entry.data, **entry.options}
    service_str = str(cfg.get("modbus_service", "")).strip()

    if not service_str:
        _modbus_last_push_by_entry.pop(entry.entry_id, None)
        return

    last_push_time = _modbus_last_push_by_entry.get(entry.entry_id)
    updated_last_push = await async_push_modbus(
        hass,
        entry,
        fake_temp,
        last_push_time,
        temperature_check=temperature_check,
    )
    if updated_last_push is not None:
        _modbus_last_push_by_entry[entry.entry_id] = updated_last_push


async def async_push_ohmigo(
    hass: HomeAssistant,
    entry: ConfigEntry,
    fake_temp: float,
    last_push_time: Optional[datetime],
    *,
    temperature_check: Optional[Callable[[], bool]] = None,
    temperature_sources: tuple[str, ...] | None = None,
) -> Optional[datetime]:
    """Push fake_temp to GOS and, when configured, to an Ohmigo number entity."""
    # GOS is independent from Ohmigo and must run even if no Ohmigo entity is configured.
    await _async_push_generic_output(hass, entry, fake_temp, temperature_check)

    cfg = {**entry.data, **entry.options}
    ohmigo_entity: str = cfg.get("ohmigo_entity", "")
    if not ohmigo_entity:
        return last_push_time

    if not _ohmigo_push_enabled(hass, entry.entry_id):
        return last_push_time

    interval_minutes: float = float(
        cfg.get("ohmigo_interval_minutes", OHMIGO_DEFAULT_INTERVAL_MINUTES)
    )
    now = dt_util.now()
    if last_push_time is not None:
        elapsed = (now.timestamp() - last_push_time.timestamp()) / 60.0
        if elapsed < interval_minutes:
            return last_push_time

    tenths = cfg.get("ohmigo_tenths") is True
    new_val = ohmigo_setpoint(fake_temp, tenths)

    cur_state = hass.states.get(ohmigo_entity)
    within_hysteresis = False
    if cur_state is not None:
        try:
            cur_val = float(cur_state.state)
            if abs(new_val - cur_val) < OHMIGO_HYSTERESIS_C:
                within_hysteresis = True
        except (ValueError, TypeError):
            pass

    runtime = getattr(hass, "data", {}).get(DOMAIN, {}).get(entry.entry_id, {})
    guard = runtime.get("relay_guard")
    if guard is not None:
        # A due attempt supersedes the last guarded write even if dispatch fails.
        guard.invalidate_output_receipt()

    runtime.pop("tenths_receipt", None)
    if tenths and not supports_tenths(cur_state, new_val):
        if runtime.get("tenths_warning_entity") != ohmigo_entity:
            _LOGGER.warning(
                "Ohmigo tenths unavailable or setpoint outside receiver range"
            )
            runtime["tenths_warning_entity"] = ohmigo_entity
        return None
    runtime.pop("tenths_warning_entity", None)

    def receiver_valid():
        # The grant belongs to this write, never to a newly configured target.
        current = {**entry.data, **entry.options}
        return (
            current.get("ohmigo_entity") == ohmigo_entity
            and (current.get("ohmigo_tenths") is True) == tenths
            and (not tenths or supports_tenths(hass.states.get(ohmigo_entity), new_val))
        )

    def output_check():
        return (
            receiver_valid() and temperature_check is not None and temperature_check()
        )

    context = (
        guard.temperature_write(
            output_check, written_at=now, source_entities=temperature_sources
        )
        if guard is not None and temperature_check is not None
        else nullcontext(output_check if temperature_check is not None else None)
    )
    try:
        with context as check:
            if check is not None and not check():
                return last_push_time
            await hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": ohmigo_entity, "value": new_val},
                blocking=True,
            )
            if guard is not None and check is not None and check():
                await guard.async_temperature_written(check)
            # Keep scheduling separate from acceptance. Capability can change
            # while either blocking service call is in flight.
            if tenths and receiver_valid() and (check is None or check()):
                runtime["tenths_receipt"] = (now, ohmigo_entity, new_val)
        if within_hysteresis:
            _LOGGER.debug(
                "Ohmigo keepalive resend: %s → %.1f °C", ohmigo_entity, new_val
            )
            return now
        _LOGGER.debug("Ohmigo push: %s → %.1f °C", ohmigo_entity, new_val)

        try:
            from homeassistant.components import logbook

            logbook.async_log_entry(
                hass,
                name="PumpSteer",
                message=f"Ohmigo push → {new_val} °C",
                domain=DOMAIN,
                entity_id=ohmigo_entity,
            )
        except Exception:
            pass

        return now
    except Exception as err:
        _LOGGER.warning("Ohmigo push failed for %s: %s", ohmigo_entity, err)
        return last_push_time
