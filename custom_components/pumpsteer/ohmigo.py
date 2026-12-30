"""PumpSteer output push logic for Ohmigo and Generic Output System."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable, Optional

import homeassistant.util.dt as dt_util
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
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
    """Match upstream 5630f54 for declared tenths. Preserve legacy ties."""
    return round(fake_temp, 1) if tenths else round(fake_temp * 2) / 2


@dataclass(frozen=True)
class Receiver:
    """HA number contract. A declaration says nothing about physical delivery."""

    status: str
    step: float | None = None
    declared: float | None = None
    low: float | None = None
    high: float | None = None

    def initialized(self):
        """Expected live contract after a first write on this exact grid."""
        return (
            replace(self, status="compatible")
            if self.status == "initializing"
            else self
        )

    def accepts(self, value):
        return self.step is not None and (
            self.low is None or self.low <= value <= self.high
        )


def receiver_contract(state, *, known=False):
    attrs = getattr(state, "attributes", {})

    def numeric(key):
        raw = attrs.get(key)
        return None if isinstance(raw, bool) else safe_float(raw)

    step = numeric("step")
    raw = getattr(state, "state", None)
    # Some HA numbers have no value until their first set_value. Only a
    # declared grid may bootstrap. A return to unknown revokes old receipts.
    initial = raw == "unknown" and "step" in attrs
    if (
        attrs.get("restored")
        or isinstance(raw, bool)
        or (safe_float(raw) is None and not initial)
    ):
        return Receiver("unavailable", declared=step)
    unit = attrs.get("unit_of_measurement")
    if unit not in (None, "°C"):
        return Receiver("unit", declared=step)
    legacy = "step" not in attrs
    if legacy and known:
        return Receiver("metadata_lost")
    if not legacy and (step not in (0.1, 0.5) or unit != "°C"):
        return Receiver("step" if unit == "°C" else "unit", declared=step)
    if legacy and "min" not in attrs and "max" not in attrs:
        return Receiver("legacy", 0.5)
    low, high = numeric("min"), numeric("max")
    selected = 0.5 if legacy else step
    if (
        low is None
        or high is None
        or low >= high
        or (round(low, 1) != low if selected == 0.1 else low % 0.5 != 0)
    ):
        return Receiver("bounds", declared=step)
    status = "initializing" if initial else "legacy" if legacy else "compatible"
    return Receiver(status, selected, step, low, high)


def _runtime(hass, entry):
    return getattr(hass, "data", {}).get(DOMAIN, {}).get(entry.entry_id, {})


def declared_receiver(hass, entry):
    """Retain only negative evidence against treating a receiver as legacy."""
    cfg = {**entry.data, **entry.options}
    entity = cfg.get("ohmigo_entity")
    if (
        cfg.get("ohmigo_tenths") is True
        or _runtime(hass, entry).get("declared_receiver") == entity
    ):
        return entity
    return None


def restore_receiver(hass, entry, saved):
    if saved and saved == {**entry.data, **entry.options}.get("ohmigo_entity"):
        _runtime(hass, entry)["declared_receiver"] = saved


def current_receiver(hass, entry, entity):
    return receiver_contract(
        hass.states.get(entity),
        known=declared_receiver(hass, entry) == entity,
    )


def uses_tenths(hass, entry, cfg):
    entity = cfg.get("ohmigo_entity")
    return bool(entity) and current_receiver(hass, entry, entity).step == 0.1


def receiver_diagnostics(hass, entry, entity):
    receiver = current_receiver(hass, entry, entity)
    blocked = _runtime(hass, entry).get("blocked_setpoint") == (entity, receiver)
    return {
        "selected_step_c": receiver.step,
        "declared_step": receiver.declared,
        "status": "range" if blocked else receiver.status,
        "physical_verified": False,
    }


def _invalidate(runtime):
    runtime.pop("receiver_receipt", None)
    if (guard := runtime.get("relay_guard")) is not None:
        guard.invalidate_output_receipt()


def watch_receiver(hass, entry):
    """Latch even short-lived capability changes, ignoring ordinary value reports."""
    runtime = _runtime(hass, entry)
    entity = {**entry.data, **entry.options}.get("ohmigo_entity")
    if runtime.get("watched_receiver") == entity:
        return
    if unsubscribe := runtime.pop("receiver_unsub", None):
        unsubscribe()
    runtime["watched_receiver"] = entity
    runtime["receiver_epoch"] = runtime.get("receiver_epoch", 0) + 1
    runtime.pop("declared_receiver", None)
    runtime.pop("blocked_setpoint", None)
    runtime.pop("receiver_warning", None)

    def update(state):
        if runtime.get("watched_receiver") != entity:
            return
        if "step" in getattr(state, "attributes", {}):
            runtime["declared_receiver"] = entity
        contract = receiver_contract(
            state,
            known=declared_receiver(hass, entry) == entity,
        )
        previous = runtime.get("receiver_contract")
        if previous != contract:
            runtime.pop("blocked_setpoint", None)
            runtime["receiver_contract"] = contract
            if previous is not None and previous.initialized() == contract:
                return
            runtime["receiver_epoch"] = runtime.get("receiver_epoch", 0) + 1
            _invalidate(runtime)

    @callback
    def changed(event):
        update(event.data.get("new_state"))

    _invalidate(runtime)
    if entity:
        update(hass.states.get(entity))
        runtime["receiver_unsub"] = async_track_state_change_event(
            hass, [entity], changed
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


def output_receipts_valid(hass, entry, cfg, ohmigo_stamp, now, grace_seconds=0):
    """Check configured transport receipts and guards. Physical delivery is unknown."""
    paths = []
    if cfg.get("ohmigo_entity"):
        runtime = _runtime(hass, entry)
        guard = runtime.get("relay_guard")
        entity = cfg["ohmigo_entity"]
        receipt = runtime.get("receiver_receipt")
        if not receipt or receipt[:2] != (ohmigo_stamp, entity):
            return False
        if receipt[2] != current_receiver(hass, entry, entity):
            _invalidate(runtime)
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
    safety_transition: bool = False,
    temperature_check: Optional[Callable[[], bool]] = None,
    temperature_sources: tuple[str, ...] | None = None,
    on_interrupted: Optional[Callable[[], None]] = None,
    source_event: Optional[Callable] = None,
) -> Optional[datetime]:
    """Push fake_temp to GOS and, when configured, to an Ohmigo number entity."""
    runtime = _runtime(hass, entry)
    epoch = runtime.get("receiver_epoch")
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
    if last_push_time is not None and not safety_transition:
        elapsed = (now.timestamp() - last_push_time.timestamp()) / 60.0
        if elapsed < interval_minutes:
            return last_push_time

    receiver = current_receiver(hass, entry, ohmigo_entity)
    tenths = receiver.step == 0.1
    new_val = ohmigo_setpoint(fake_temp, tenths)

    cur_state = hass.states.get(ohmigo_entity)
    expected = receiver.initialized()
    within_hysteresis = False
    if cur_state is not None:
        try:
            cur_val = float(cur_state.state)
            if abs(new_val - cur_val) < OHMIGO_HYSTERESIS_C:
                within_hysteresis = True
        except (ValueError, TypeError):
            pass

    guard = runtime.get("relay_guard")
    renewal = guard is not None and guard.confirms_output(last_push_time, now)
    _invalidate(runtime)
    runtime.pop("blocked_setpoint", None)
    if "step" in getattr(cur_state, "attributes", {}):
        runtime["declared_receiver"] = ohmigo_entity
    if not receiver.accepts(new_val):
        if receiver.step is not None:
            runtime["blocked_setpoint"] = (ohmigo_entity, receiver)
        if runtime.get("receiver_warning") != ohmigo_entity:
            _LOGGER.warning(
                "Ohmigo write blocked (%s)",
                receiver.status if receiver.step is None else "range",
            )
            runtime["receiver_warning"] = ohmigo_entity
        return None
    runtime.pop("receiver_warning", None)

    sent = False

    def receiver_valid():
        current = {**entry.data, **entry.options}
        return (
            current.get("ohmigo_entity") == ohmigo_entity
            and runtime.get("receiver_epoch") == epoch
            and current_receiver(hass, entry, ohmigo_entity)
            == (expected if sent else receiver)
            and (
                not sent
                or receiver == expected
                or safe_float(hass.states.get(ohmigo_entity).state) == new_val
            )
        )

    def output_check():
        return (
            receiver_valid() and temperature_check is not None and temperature_check()
        )

    context = (
        guard.temperature_write(
            output_check,
            written_at=now,
            source_entities=temperature_sources,
            source_event=source_event,
            renewal=renewal,
        )
        if guard is not None and temperature_check is not None
        else nullcontext(output_check if temperature_check is not None else None)
    )
    try:
        with context as check:
            if not receiver_valid() or (check is not None and not check()):
                return last_push_time
            await hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": ohmigo_entity, "value": new_val},
                blocking=True,
            )
            sent = True
            if guard is not None and check is not None and check():
                await guard.async_temperature_written(check)
            # Keep scheduling separate from acceptance. Capability can change
            # while either blocking service call is in flight.
            if receiver_valid():
                if check is None or check():
                    runtime["receiver_receipt"] = (now, ohmigo_entity, expected)
                elif on_interrupted is not None:
                    # Guard can latch a transient change even when both
                    # temperatures have returned to their initial values.
                    on_interrupted()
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
