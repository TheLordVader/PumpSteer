"""Offline cold start with real Core restore storage, start event and sensor reports."""

import asyncio
import json
import sys
import tempfile
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import restore_state
from homeassistant.util import dt as dt_util

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from custom_components.pumpsteer.external_heat import (
    ExternalHeatTracker,
    RoomSourceReading,
)  # noqa: E402
from custom_components.pumpsteer.sensor import PumpSteerSensor  # noqa: E402


def previous_run():
    """End a synthetic fire with an outstanding comfort watch."""
    tracker = ExternalHeatTracker()
    tracker.observe_composition((("sensor.room_a", 1.0), ("sensor.room_b", 1.0)))
    start = dt_util.now() - timedelta(minutes=21)
    for step, (indoor, stove) in enumerate(
        [(21, 21), (21, 24), (21.3, 25), (21.3, 21.3)]
    ):
        now = start + timedelta(minutes=5 * step)
        reading = RoomSourceReading(
            "stove", stove, 0, 0, source_kind="fireplace", entity_id="sensor.stove"
        )
        state = tracker.update(now, indoor, [reading])
        offset = tracker.replacement_offset(state, now, indoor, 21, 2, 0, 2, 10)
        if step == 2:
            assert offset > 0
    rooms = tracker.export_observations()
    assert rooms["stove"]["peak"] == 0 and rooms["stove"]["recovery"]
    return {
        "thermal_model": {
            "external_heat_profiles_json": json.dumps(tracker.export_profiles()),
            "room_observations_v1": rooms,
        }
    }


async def main(config):
    hass = HomeAssistant(config)
    loader.async_setup(hass)
    hass.config.skip_pip = True
    saved = previous_run()
    watch = saved["thermal_model"]["room_observations_v1"]["stove"]
    stored = restore_state.StoredState(
        State("sensor.pumpsteer", "2"),
        restore_state.RestoredExtraData(saved),
        dt_util.now(),
    )
    await restore_state.async_get(hass).store.async_save([stored.as_dict()])
    await bootstrap.async_from_config_dict(
        {
            "homeassistant": {
                "name": "Offline",
                "latitude": 0,
                "longitude": 0,
                "elevation": 0,
                "time_zone": "UTC",
            }
        },
        hass,
    )
    entry = SimpleNamespace(
        entry_id="probe",
        add_update_listener=lambda cb: lambda: None,
        data={},
        options={
            "indoor_temp_entity": "sensor.room_a",
            "indoor_temp_entity_2": "sensor.room_b",
            "real_outdoor_entity": "sensor.outdoor",
            "control_strategy": "heps",
            "target_temperature": 21,
            "heps_external_heat_control_enabled": True,
            "aggressiveness": 3,
            "external_heat_sources": [
                {"kind": "fireplace", "id": "stove", "temp_entity": "sensor.stove"}
            ],
        },
    )
    sensor = PumpSteerSensor(hass, entry)
    sensor.async_write_ha_state = lambda: None
    sensor._get_prices = AsyncMock(return_value=([1.5] * 24, ["normal"] * 24, 60, 0))
    sensor._forecast_temps = AsyncMock(return_value=[2] * 24)

    def pending():
        assert (
            sensor.extra_restore_state_data.as_dict()["thermal_model"][
                "room_observations_v1"
            ]["stove"]
            == watch
        )
        assert not sensor._external_heat._replacement_recovery
        assert not sensor.extra_state_attributes.get("heps_replacement_offset_c")

    def report(key, value):
        hass.states.async_set(
            "sensor." + key, str(value), {"unit_of_measurement": "°C"}
        )

    try:
        assert not hass.is_running
        await sensor.async_added_to_hass()
        pending()
        await sensor.async_update()
        assert sensor.extra_state_attributes["safe_mode_reason"] == "starting"
        pending()
        await hass.async_start()
        await hass.async_block_till_done()
        assert (
            sensor.extra_state_attributes["safe_mode_reason"] == "missing_temperatures"
        )
        pending()
        report("outdoor", 2)
        await sensor.async_update()
        assert (
            sensor.extra_state_attributes["mode"] == "safe_mode" and sensor.state == 2
        )
        pending()
        report("room_a", 21.2)
        report("stove", 21.2)
        await sensor.async_update()
        assert sensor.extra_state_attributes["mode"] == "normal"
        pending()
        report("room_b", 21.2)
        await sensor.async_update()
        assert not sensor._external_heat.awaiting_observations
        assert sensor._external_heat._replacement_recovery
        assert sensor.extra_state_attributes["heps_replacement_offset_c"] == 0
        # Exercise HA's real RestoreEntity serialization on a second load.
        sensor._pi.restore_integral(-4)
        await sensor.async_update()
        memory = sensor.extra_restore_state_data.as_dict()
        assert memory["pi_integral"] < -3.99
        snapshot = restore_state.StoredState(
            State("sensor.pumpsteer", "2"),
            restore_state.RestoredExtraData(memory),
            dt_util.now(),
        )
        await restore_state.async_get(hass).store.async_save([snapshot.as_dict()])
        loaded = (await restore_state.async_get(hass).store.async_load())[0][
            "extra_data"
        ]
        resumed = PumpSteerSensor(hass, entry)
        resumed.async_write_ha_state = lambda: None
        resumed._get_prices = sensor._get_prices
        resumed._forecast_temps = sensor._forecast_temps
        resumed.async_get_last_extra_data = AsyncMock(
            return_value=restore_state.RestoredExtraData(loaded)
        )
        resumed.async_get_last_state = AsyncMock(return_value=None)
        report("room_b", "unavailable")
        await resumed.async_added_to_hass()
        await resumed.async_update()
        assert resumed.extra_state_attributes["mode"] == "normal"
        assert (
            resumed.extra_restore_state_data.as_dict()["pi_integral"]
            == memory["pi_integral"]
        )
        for key in ("room_a", "room_b", "stove", "outdoor"):
            report(key, 2 if key == "outdoor" else 21.2)
        await resumed.async_update()
        assert -4.1 < resumed._pi.integral < -3.99, resumed._pi.integral
        print("PASS Core PI memory after Store round trip and reload")
        for key in ("room_a", "room_b", "stove"):
            report(key, 20.8)
        await sensor.async_update()
        assert (
            abs(sensor._external_heat.profiles["stove"].recovery_shortfall_c - 0.2)
            < 1e-6
        )
        for room in ("room_a", "room_b"):
            report(room, "unavailable")
        await sensor.async_update()
        assert sensor.extra_state_attributes["mode"] == "safe_mode"
        assert not sensor._external_heat._replacement_recovery
        assert not sensor._external_heat.export_observations()
        print(
            "PASS Core",
            version("homeassistant"),
            "cold start, safe fallback, staggered rooms and resumed comfort watch",
        )
    finally:
        await hass.async_stop()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(main(directory))
