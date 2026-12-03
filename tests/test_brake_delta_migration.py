"""Existing entries retain the brake delta they had before beta.10."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.pumpsteer import async_migrate_entry
from custom_components.pumpsteer.sensor import PumpSteerSensor


@pytest.mark.parametrize("override", [None, 12.0])
def test_upgrade_retains_implicit_default_and_explicit_override(override):
    update = Mock()
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=update))
    options = {} if override is None else {"brake_delta_c": override}
    entry = SimpleNamespace(
        version=1, minor_version=1, data={"price": "sensor.price"}, options=options
    )
    assert asyncio.run(async_migrate_entry(hass, entry))
    update.assert_called_once_with(
        entry,
        data={"price": "sensor.price", "legacy_brake_delta_c": 10.0},
        minor_version=2,
    )
    entry.data = update.call_args.kwargs["data"]
    entry.minor_version = update.call_args.kwargs["minor_version"]
    sensor = SimpleNamespace(_cfg=lambda: {**entry.data, **entry.options})
    assert PumpSteerSensor._brake_temp(sensor, 0.0) == 10.0
    assert PumpSteerSensor._brake_temp(sensor, 0.0, options.get("brake_delta_c")) == (
        10.0 if override is None else override
    )
    assert asyncio.run(async_migrate_entry(hass, entry))
    update.assert_called_once()


def test_new_entry_uses_upstream_default():
    sensor = SimpleNamespace(_cfg=lambda: {})
    assert PumpSteerSensor._brake_temp(sensor, 0.0) == 15.0
