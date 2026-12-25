"""Run against real HA Core, with isolated storage, a real entity and a local notify sink."""

import asyncio
from datetime import timedelta
from importlib.metadata import version
import logging
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import EntityPlatform

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from custom_components.pumpsteer import sensor as module  # noqa: E402


async def run(folder):
    hass = HomeAssistant(folder)
    loader.async_setup(hass)
    hass.config.skip_pip = True
    assert (
        await bootstrap.async_from_config_dict(
            {
                "homeassistant": dict(
                    name="Offline",
                    latitude=0,
                    longitude=0,
                    elevation=0,
                    time_zone="Europe/Stockholm",
                )
            },
            hass,
        )
        is hass
    )
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name="pumpsteer",
        platform=module,
        scan_interval=timedelta(hours=1),
        entity_namespace=None,
    )
    options = dict(
        indoor_temp_entity="sensor.indoor",
        real_outdoor_entity="sensor.outdoor",
        aggressiveness=0,
        zone_1_entity="sensor.zone",
        zone_1_enabled=True,
        zone_1_threshold=8,
        zone_1_alarm_delay_minutes=1,
        zone_notify_service="notify.local_test",
    )
    entry = SimpleNamespace(
        entry_id="local",
        data={},
        options=options,
        add_update_listener=lambda cb: lambda: None,
    )
    hass.data["pumpsteer"] = {"local": {}}
    messages = []
    notified = asyncio.Event()

    async def receive(call):
        messages.append(call.data["message"])
        notified.set()

    hass.services.async_register("notify", "local_test", receive)

    def report(value):
        hass.states.async_set("sensor.zone", str(value), {"unit_of_measurement": "°C"})

    report(9)
    sensor = module.PumpSteerSensor(hass, entry)
    await platform.async_add_entities([sensor])
    assert sensor.platform is platform
    await hass.async_start()
    for key, value in (("indoor", 18), ("outdoor", 4)):
        hass.states.async_set(
            "sensor." + key, str(value), {"unit_of_measurement": "°C"}
        )
    await hass.async_block_till_done()
    await sensor.async_update()
    sensor.async_write_ha_state()
    assert sensor.available

    def zone():
        return hass.states.get(sensor.entity_id).attributes["extra_temperature_zones"][
            "1"
        ]

    try:
        loop = asyncio.get_running_loop()
        errors = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(
            lambda _, context: errors.append(
                str(context.get("exception") or context.get("message"))
            )
        )
        report(8.9)
        await asyncio.sleep(0.25)
        await hass.async_block_till_done()
        assert not errors, errors
        assert zone()["temperature"] == 8.9
        report(7)
        await hass.async_block_till_done()
        assert zone()["status"] == "pending" and not messages
        report(9)
        await hass.async_block_till_done()
        assert zone()["status"] == "normal" and not messages
        start = asyncio.get_running_loop().time()
        report(7)
        await hass.async_block_till_done()
        assert zone()["status"] == "pending"
        await asyncio.wait_for(notified.wait(), 75)
        elapsed = asyncio.get_running_loop().time() - start
        await hass.async_block_till_done()
        assert elapsed >= 59.9 and len(messages) == 1 and zone()["notification_sent"]
        print("alarm", round(elapsed, 2), zone()["status"], flush=True)
        notified.clear()
        report(7.5)
        await hass.async_block_till_done()
        assert len(messages) == 1
        report(9)
        await asyncio.wait_for(notified.wait(), 5)
        await hass.async_block_till_done()
        assert (
            len(messages) == 2
            and messages[0] != messages[1]
            and zone()["status"] == "normal"
        )
        report(6)
        await hass.async_block_till_done()
        assert zone()["status"] == "pending"
        await sensor.async_remove()
        report(10)
        await hass.async_block_till_done()
        ctrl = sensor._zone_controller
        assert (
            ctrl._alarm_cancel is None
            and ctrl._unsubscribe is None
            and not ctrl._notify_tasks
        )
        assert len(messages) == 2
        print(
            "PASS",
            version("homeassistant"),
            "live state, cancellation, timer, alarm, recovery, unload",
            messages,
        )
    finally:
        await hass.async_stop()
        loop.set_exception_handler(previous)
        assert not errors, errors


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(run(folder))
