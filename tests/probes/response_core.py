"""Restore a completed response through real Core storage, twice, offline."""

import asyncio
from importlib.metadata import version
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import restore_state
from homeassistant.util import dt as dt_util

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from custom_components.pumpsteer.response import ResponseHistory  # noqa: E402
from custom_components.pumpsteer.sensor import PumpSteerSensor  # noqa: E402


def history():
    data = ResponseHistory()
    start = dt_util.now().timestamp() - 3 * 3600
    for m in range(-10, 126, 5):
        t = start + m * 60
        x = 17.8 if m == 45 else 18.0
        data.observe(
            t,
            key="physical",
            indoor=x,
            outdoor=0,
            target=18,
            load=None,
            braking=m < 0,
            requested=m < 0,
            clean=True,
            floor=17.5,
            rooms={"a": x, "b": x},
            room_weights={"a": 60, "b": 40},
            reports={"a": t, "b": t},
        )
    assert data.summary()["minimum_min"] == 45
    return data.export()


async def reload(directory, previous):
    hass = HomeAssistant(directory)
    loader.async_setup(hass)
    hass.config.skip_pip = True
    stored = restore_state.StoredState(
        State("sensor.pumpsteer", "3"),
        restore_state.RestoredExtraData(previous),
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
            "indoor_temp_entity": "sensor.a",
            "real_outdoor_entity": "sensor.outdoor",
        },
    )
    sensor = PumpSteerSensor(hass, entry)
    sensor.async_write_ha_state = lambda: None
    try:
        await sensor.async_added_to_hass()
        assert not sensor._response.current
        saved = sensor.extra_restore_state_data.as_dict()
        assert saved["response_v1"] == previous["response_v1"]
        return saved
    finally:
        await hass.async_stop()


if __name__ == "__main__":
    store = {"response_v1": history()}
    for _ in range(2):
        with tempfile.TemporaryDirectory() as tmp:
            store = asyncio.run(reload(tmp, store))
    print(
        "PASS",
        version("homeassistant"),
        "two cold reads, joint minimum and room records intact",
    )
