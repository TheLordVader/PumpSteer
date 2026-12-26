# ruff: noqa: F811
"""Operational regressions with synthetic signals and no external services."""

import asyncio
from datetime import timedelta

from test_safe_mode_output import setup_sensor  # noqa: F401
from custom_components.pumpsteer.sensor import MODE_PI


def test_safe_first_valid_output_only(setup_sensor):
    s, states, clock = setup_sensor
    states["sensor.outdoor"].state = "1.6"
    states["number.ohmigo_test"].attributes.update(
        unit_of_measurement="°C", step=0.1, min=-40, max=40
    )
    asyncio.run(s._set_state(3.9, MODE_PI, {}, clock[0]))
    assert s._ohmigo_last_push == clock[0]
    states.pop("sensor.indoor")
    s.hass.services.calls.clear()
    clock[0] += timedelta(seconds=209)
    for _ in range(3):
        asyncio.run(s.async_update())
        clock[0] += timedelta(seconds=30)
    assert [c[2]["value"] for c in s.hass.services.calls] == [1.6]
