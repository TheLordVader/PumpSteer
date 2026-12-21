"""Isolated real-Core service/event test; no integration or hardware deployment."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from importlib.metadata import version

from homeassistant.core import HomeAssistant
from homeassistant import bootstrap, loader
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from custom_components.pumpsteer import relay_guard  # noqa: E402
from custom_components.pumpsteer.sensor import PumpSteerSensor  # noqa: E402


async def main():
    tenths = sys.argv[2:] == ["tenths"]
    config = Path(sys.argv[1]).resolve()
    config.mkdir(exist_ok=False)
    hass = HomeAssistant(str(config))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    assert (
        await bootstrap.async_from_config_dict(
            {
                "homeassistant": {
                    "name": "Isolated safety probe",
                    "latitude": 0,
                    "longitude": 0,
                    "elevation": 0,
                    "time_zone": "UTC",
                }
            },
            hass,
        )
        is hass
    )
    entry = SimpleNamespace(
        entry_id="isolated",
        data={},
        options={
            "indoor_temp_entity": "sensor.indoor",
            "real_outdoor_entity": "sensor.outdoor",
            "ohmigo_entity": "number.receiver",
            "ohmigo_relay_entity": "switch.relay",
            "ohmigo_interval_minutes": 5,
            "aggressiveness": 0,
        },
    )
    registry = er.async_get(hass)
    if version("homeassistant") == "2026.10.1":
        await registry.async_load()
    for key, object_id in (("ohmigo_enabled", "push"), ("ohmigo_relay_guard", "guard")):
        entity = registry.async_get_or_create(
            "switch", "pumpsteer", f"isolated_{key}", suggested_object_id=object_id
        )
        hass.states.async_set(entity.entity_id, "on")
    hass.states.async_set("switch.relay", "off")
    guard = relay_guard.OhmigoRelayGuard(hass, entry, "switch.relay")
    hass.data["pumpsteer"] = {entry.entry_id: {"relay_guard": guard}}
    sensor = PumpSteerSensor(hass, entry)
    from custom_components.pumpsteer.ohmigo import watch_receiver

    watch_receiver(hass, entry)
    sensor.async_write_ha_state = lambda: None

    async def prices(*args):
        return [1.0] * 24, ["normal"] * 24, 60, 0

    async def forecast():
        return []

    sensor._get_prices = prices
    sensor._forecast_temps = forecast
    calls = []
    applied = [None]
    fail = [False]

    caps = {
        "unit_of_measurement": "°C",
        "min": -60,
        "max": 60,
        "step": 0.1 if tenths else 0.5,
    }
    hass.states.async_set("number.receiver", "unknown", caps)

    async def number(call):
        await asyncio.sleep(0)  # real awaited HA handler boundary
        if fail[0]:
            raise HomeAssistantError("isolated simulated delivery failure")
        applied[0] = call.data["value"]
        calls.append("number_applied")
        hass.states.async_set("number.receiver", str(applied[0]), caps)

    async def active(call):
        assert applied[0] is not None
        calls.append("ACTIVE")
        hass.states.async_set("switch.relay", "on")

    hass.services.async_register("number", "set_value", number)
    hass.services.async_register("switch", "turn_on", active)
    # Only recovery sleep durations are accelerated; real HA service scheduling.
    relay_guard._STABILIZE_SECONDS = 0
    relay_guard._VERIFY_SECONDS = 0
    assert version("homeassistant") in ("2026.10.1", "2026.12.2")
    result = {"core_version": version("homeassistant"), "scenarios": []}
    try:
        await hass.async_start()
        guard.async_start()
        await hass.async_block_till_done()
        assert calls == []
        await sensor._handle_ha_started(None)
        assert calls == []
        result["scenarios"].append("startup_without_sources_no_commands")

        for entity, value in (("sensor.indoor", "21"), ("sensor.outdoor", "-3.3")):
            hass.states.async_set(entity, value, {"unit_of_measurement": "°C"})
        await sensor.async_update()
        await hass.async_block_till_done()
        assert calls == ["number_applied", "ACTIVE"], calls
        result["scenarios"].append("awaited_number_handler_before_ACTIVE")

        before = list(calls)
        hass.states.async_set("sensor.outdoor", "unavailable")
        await sensor.async_update()
        hass.states.async_set("switch.relay", "off")
        await hass.async_block_till_done()
        assert calls == before
        hass.states.async_set("sensor.outdoor", "-3.3", {"unit_of_measurement": "°C"})
        await sensor.async_update()
        await hass.async_block_till_done()
        assert calls == before
        result["scenarios"].append("loss_recovery_before_interval_no_old_ACTIVE")

        sensor._ohmigo_last_push = None  # force due interval, test boundary only
        fail[0] = True
        await sensor.async_update()
        await hass.async_block_till_done()
        assert calls == before
        result["scenarios"].append("awaited_number_service_error_no_ACTIVE")

        fail[0] = False
        await sensor.async_update()
        await hass.async_block_till_done()
        assert calls == before + ["number_applied", "ACTIVE"]
        result["scenarios"].append("next_successful_write_requalifies")
        assert applied[0] == (-3.3 if tenths else -3.5)
        result["setpoint"] = applied[0]
        from custom_components.pumpsteer.ohmigo import adaptive_output_ready

        def ready():
            return adaptive_output_ready(
                hass,
                entry,
                entry.options,
                sensor._ohmigo_last_push,
                sensor._ohmigo_last_push,
            )

        assert ready()
        hass.states.async_set(
            "number.receiver", "0", {**caps, "friendly_name": "Updated"}
        )
        await hass.async_block_till_done()
        assert ready()
        hass.states.async_set(
            "number.receiver", "0", {**caps, "step": 0.5 if tenths else 0.1}
        )
        hass.states.async_set("number.receiver", "0", caps)
        await hass.async_block_till_done()
        assert not ready()
        result["scenarios"].append("step_round_trip_revokes_receipt")
        # A normal guarded write, then a loss well inside the interval.
        hass.states.async_set("sensor.outdoor", "3.9", {"unit_of_measurement": "°C"})
        sensor._ohmigo_last_push = None
        await sensor.async_update()
        await hass.async_block_till_done()
        assert applied[0] == (3.9 if tenths else 4)
        n = len(calls)
        hass.states.async_set("sensor.outdoor", "1.6", {"unit_of_measurement": "°C"})
        hass.states.async_set("sensor.indoor", "unavailable")
        for _ in range(3):
            await sensor.async_update()
            await hass.async_block_till_done()
        assert applied[0] == (1.6 if tenths else 1.5)
        assert calls[n:].count("number_applied") == 1
        assert calls[n] == "number_applied"
        assert ready()
        result["scenarios"].append("safe_transition_once_with_guard")
        n = len(calls)
        hass.states.async_set("sensor.indoor", "22", {"unit_of_measurement": "°C"})
        for _ in range(3):
            await sensor.async_update()
            await hass.async_block_till_done()
        assert calls[n:].count("number_applied") == 1, calls[n:]
        assert applied[0] != (1.6 if tenths else 1.5)
        assert ready()
        result["scenarios"].append("normal_recovery_once_with_guard")
        result["calls"] = calls
        result["physical_ack_verified"] = False
        print(json.dumps(result, indent=2))
    finally:
        await guard.async_stop()
        await hass.async_stop()


asyncio.run(main())
