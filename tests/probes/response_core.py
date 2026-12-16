"""Isolated real Core load, controller callback, shutdown flush and cold restart."""

import asyncio
import hashlib
import json
import sys
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from time import time
from unittest.mock import AsyncMock

from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler
from homeassistant.helpers import device_registry as dr
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

sys.path.insert(0, str(Path.cwd()))
from custom_components.pumpsteer.sensor import PumpSteerSensor  # noqa:E402
from custom_components.pumpsteer import response_monitor as rm  # noqa:E402


async def run(directory, second):
    hass = HomeAssistant(directory)
    loader.async_setup(hass)
    hass.config.skip_pip = True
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
    await hass.async_start()
    try:
        entry = SimpleNamespace(
            entry_id="offline",
            data={},
            options={
                "ohmigo_entity": "number.rx",
                "heatpump_power_entity": "sensor.test_power",
                "control_strategy": "heps",
            },
        )
        sensor = PumpSteerSensor(hass, entry)
        sensor._attributes = dict(
            mode="normal",
            status="ok",
            control_strategy="heps",
            indoor_temperature=20,
            target_temperature=20,
        )
        sensor._do_update = AsyncMock()
        sensor._observe_zones = lambda: None
        hass.states.async_set("number.rx", "3")
        registry = er.async_get(hass)
        dev = ConfigEntry(
            domain="demo",
            version=1,
            minor_version=1,
            data={},
            options={},
            source="user",
            title="Offline",
            unique_id=None,
            discovery_keys={},
            subentries_data=[],
            disabled_by=ConfigEntryDisabler.USER,
        )
        if second:
            dev = hass.config_entries.async_entries("demo", include_disabled=True)[0]
        else:
            await hass.config_entries.async_add(dev)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=dev.entry_id, identifiers={("demo", "meter")}
        )
        for key, unit in (("power", "W"), ("energy", "kWh")):
            name = "test_" + key
            reg = registry.async_get_or_create(
                "sensor", "test", name, suggested_object_id=name, device_id=device.id
            )
            hass.states.async_set(
                reg.entity_id,
                "1000",
                {
                    "unit_of_measurement": unit,
                    "device_class": key,
                    "state_class": "total_increasing",
                },
            )
        assert rm.paired_meter(hass, "sensor.test_power") == "sensor.test_energy"
        # Exercise HA's actual registry IDs and config entry options with renamed sensors.
        members = []
        for i in range(3):
            for key, unit in (("power", "W"), ("energy", "Wh")):
                reg = registry.async_get_or_create(
                    "sensor",
                    "test",
                    f"demo-meter_{i}-{key}",
                    suggested_object_id=f"{key}_renamed_{i}",
                    device_id=device.id,
                    config_entry=dev,
                )
                if key == "power":
                    members.append(reg.id)
                hass.states.async_set(
                    reg.entity_id,
                    "1000",
                    {
                        "unit_of_measurement": unit,
                        "device_class": key,
                        "state_class": "total_increasing",
                    },
                )
        helper = ConfigEntry(
            domain="min_max",
            version=1,
            minor_version=1,
            data={},
            options={"type": "sum", "entity_ids": members},
            source="user",
            title="Offline",
            unique_id=None,
            discovery_keys={},
            subentries_data=[],
            disabled_by=ConfigEntryDisabler.USER,
        )
        if second:
            helper = hass.config_entries.async_entries(
                "min_max", include_disabled=True
            )[0]
        else:
            await hass.config_entries.async_add(helper)
        total = registry.async_get_or_create(
            "sensor",
            "min_max",
            helper.entry_id,
            suggested_object_id="phase_sum",
            config_entry=helper,
        )
        sources = rm.power_sources(hass, total.entity_id)
        assert len(sources) == 3
        readings = rm.meter_readings(hass, sources, time())
        assert len({r[2] for r in readings}) == 3 and sum(r[1] for r in readings) == 3
        # A conflicting entity name or different device must never be enough.
        bad = registry.async_get_or_create(
            "sensor",
            "test",
            "wrong-power",
            suggested_object_id="wrong_power",
            device_id=device.id,
        )
        wrong = registry.async_get_or_create(
            "sensor",
            "test",
            "different-energy",
            suggested_object_id="wrong_energy",
            device_id=device.id,
        )
        for ent, kind in ((bad, "power"), (wrong, "energy")):
            hass.states.async_set(
                ent.entity_id,
                "1",
                {"device_class": kind, "state_class": "total_increasing"},
            )
        assert rm.paired_meter(hass, bad.entity_id) is None
        device2 = dr.async_get(hass).async_get_or_create(
            config_entry_id=dev.entry_id, identifiers={("demo", "other")}
        )
        other = registry.async_get_or_create(
            "sensor",
            "test",
            "wrong-energy",
            suggested_object_id="other_energy",
            device_id=device2.id,
        )
        hass.states.async_set(
            other.entity_id,
            "1",
            {"device_class": "energy", "state_class": "total_increasing"},
        )
        assert rm.paired_meter(hass, bad.entity_id) is None
        hass.config_entries.async_update_entry(
            helper, options={"type": "sum", "entity_ids": members + members}
        )
        assert rm.power_sources(hass, total.entity_id) is None
        hass.config_entries.async_update_entry(
            helper, options={"type": "mean", "entity_ids": members}
        )
        assert rm.power_sources(hass, total.entity_id) is None
        print("PASS single channel, registered three-phase sum and rejected mismatches")
        # Seed the old, unverifiable aggregate and exercise actual HA stores
        # through two different compositions and a separate cold process.
        mapping = [total.entity_id, "number.rx", None, "heps"]
        legacy_key = (
            "pumpsteer.response.offline."
            + hashlib.sha256(json.dumps(mapping, sort_keys=True).encode()).hexdigest()[
                :20
            ]
        )
        legacy = Store(hass, 1, legacy_key)
        old = rm.Monitor()
        old.scores["30"] = [12, 3, 5]
        if not second:
            await legacy.async_save(old.dump())
        entry.options["heatpump_power_entity"] = total.entity_id

        async def select(ids):
            hass.config_entries.async_update_entry(
                helper, options={"type": "sum", "entity_ids": ids}
            )
            hass.states.async_set(
                total.entity_id, str(1000 * len(ids)), {"unit_of_measurement": "W"}
            )
            await sensor.async_update()
            session = sensor._response_session
            assert session.store.key != legacy_key
            await session.task
            await sensor.async_update()
            assert session.monitor.points[-1][1] == len(ids)
            return session

        for ids, delta in ((members, 0.5), (members[:2], 0.25)):
            current = await select(ids)
            m = current.monitor
            assert m.scores["30"][0] == 0
            if second:
                assert m.summary()["steps"] == 3
                assert m.model.predict(rm.PumpState(14000, 1), 30).kw == 1 + delta
            else:
                assert m.summary()["steps"] == 0
                for t in (1000, 5000, 9000):
                    assert m.model.observe_step(
                        rm.PumpState(t, 1), rm.PumpState(t + 1800, 1 + delta)
                    )
                m.dirty = True
                current.save()
        again = await select(members[::-1])
        assert again.monitor.model.predict(rm.PumpState(14000, 1), 30).kw == 1.5
        assert await legacy.async_load() == old.dump()
        print(
            "PASS separate physical compositions, order, preserved legacy store", second
        )
        entry.options["heatpump_power_entity"] = "sensor.test_power"
        await sensor.async_update()
        session = sensor._response_session
        await session.task
        assert session.monitor
        await sensor.async_update()
        m = session.monitor
        assert m.command == 3 and m.points[-1][1] == 1
        if second:
            assert sensor.extra_state_attributes["power_response"]["steps"] == 3
            assert not m.pending and m.watch is None
            assert m.summary()["45"] == [1, 0.0, 0.5]
        else:
            m.interrupt()
            epoch = time() - 10000
            for offset in (-8000, -4000):
                for h in rm.HORIZONS:
                    t = epoch + offset
                    assert m.model.observe_step(
                        rm.PumpState(t, 1), rm.PumpState(t + h * 60, 1.5)
                    )
            for i in range(0, 6601, 30):
                now = epoch + i
                a = dict(sensor._attributes, mode="braking" if i == 3630 else "normal")
                m.tick(
                    now,
                    a,
                    1 if i < 300 else 2,
                    (now, 1 if i < 600 else 1.5 if i < 3660 else 2),
                )
            assert m.summary()["45"] == [1, 0.0, 0.5]
            m.tick(
                epoch + 6630,
                dict(sensor._attributes, mode="braking"),
                3,
                (epoch + 6630, 1),
            )
            m.tick(epoch + 6660, sensor._attributes, 4, (epoch + 6660, 1))
            assert m.pending and m.watch
            session.save()
        print(
            "PASS Core response",
            "cold restore" if second else "observation and pending window",
        )
    finally:
        await hass.async_stop()


if __name__ == "__main__":
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory() as root:
            for phase in ("first", "second"):
                subprocess.run(
                    [sys.executable, "-B", __file__, root, phase], check=True
                )
    else:
        asyncio.run(run(sys.argv[1], sys.argv[2] == "second"))
