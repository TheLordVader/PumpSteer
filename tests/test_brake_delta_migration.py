"""Preserve the previous brake target on both supported upgrade paths."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.pumpsteer import async_migrate_entry
from custom_components.pumpsteer.sensor import PumpSteerSensor

# Required data fields of the official v2.3.0 setup flow.
UPSTREAM = {
    "indoor_temp_entity": "sensor.room",
    "real_outdoor_entity": "sensor.outside",
    "electricity_price_entity": "sensor.today",
    "price_tomorrow_entity": "sensor.tomorrow",
}
BETA = {k: v for k, v in UPSTREAM.items() if k != "price_tomorrow_entity"}


@pytest.mark.parametrize(
    ("data", "options", "expected"),
    [
        (UPSTREAM, {}, 15.0),
        (UPSTREAM, {"show_panel": True, "brake_delta_c": 12.0}, 15.0),
        (UPSTREAM, {"adaptive_control_enabled": False}, 10.0),
        (BETA, {"show_panel": True}, 10.0),
        (BETA, {"show_panel": True, "brake_delta_c": 12.0}, 10.0),
    ],
)
def test_direct_upgrade(data, options, expected):
    update = Mock()
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=update))
    entry = SimpleNamespace(version=1, minor_version=1, data=data, options=options)

    assert asyncio.run(async_migrate_entry(hass, entry))
    update.assert_called_once()
    changed = update.call_args.kwargs
    assert changed["minor_version"] == 2
    assert changed.get("data", data) == (
        {**data, "legacy_brake_delta_c": 10.0} if expected == 10.0 else data
    )
    entry.data = changed.get("data", data)
    entry.minor_version = changed["minor_version"]
    sensor = SimpleNamespace(_cfg=lambda: {**entry.data, **entry.options})
    assert PumpSteerSensor._brake_temp(sensor, 0.0) == expected
    assert PumpSteerSensor._brake_temp(sensor, 0.0, options.get("brake_delta_c")) == (
        options.get("brake_delta_c", expected)
    )

    assert asyncio.run(async_migrate_entry(hass, entry))
    update.assert_called_once()


@pytest.mark.parametrize("legacy", [None, 10.0, 15.0])
def test_beta10_entries_are_untouched(legacy):
    update = Mock()
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=update))
    data = {} if legacy is None else {"legacy_brake_delta_c": legacy}
    entry = SimpleNamespace(version=1, minor_version=2, data=data, options={})
    assert asyncio.run(async_migrate_entry(hass, entry))
    update.assert_not_called()
    sensor = SimpleNamespace(_cfg=lambda: entry.data)
    assert PumpSteerSensor._brake_temp(sensor, 0.0) == (legacy or 15.0)
