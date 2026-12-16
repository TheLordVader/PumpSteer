# ruff: noqa: F811
"""Operational regressions with synthetic signals and no external services."""

import asyncio
from datetime import timedelta
import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401
from test_heatpump_advice import T, state
from custom_components.pumpsteer.sensor import MODE_PI
from custom_components.pumpsteer.heatpump_advice import read_observations
from custom_components.pumpsteer.response_monitor import Monitor, PumpState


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


def tick(m, t, comp, kw=1):
    m.tick(
        t,
        dict(
            status="ok",
            mode="normal",
            compressor_configured=True,
            heatpump_advice={"reported": {"compressor": comp}},
        ),
        int(t >= 300),
        (t, kw),
    )


@pytest.mark.parametrize("event", ["off", None, "unknown", "zero"])
def test_stop_restart(event):
    m = Monitor()
    for t in range(0, 3301, 30):
        tick(
            m,
            t,
            "on" if t != 900 or event == "zero" else event,
            0 if event == "zero" and t == 900 else 1,
        )
    assert m.summary()["steps"] == 0


def test_support():
    m = Monitor()
    for t in (0, 30, 60):
        m.model.observe_step(PumpState(t, 1), PumpState(t + 1800, 2))
        assert m.model.freeze(3000).predict(PumpState(3600, 1), 30) is None
    for t in (3000, 6000):
        m.model.observe_step(PumpState(t, 1), PumpState(t + 1800, 2))
    assert m.model.freeze(9000).predict(PumpState(9600, 1), 30).kw == 2


def test_scaled_balance():
    cfg = dict(
        balance="sensor.balance",
        balance_scale=0.1,
        balance_unit="DM",
        deficit_start=-50,
        deficit_full=-100,
        space_heating="binary_sensor.heat",
    )
    details, inputs = read_observations(
        T,
        T - timedelta(minutes=2),
        cfg,
        {"balance": state("-661", "DM"), "space_heating": state("on")},
    )
    assert details["reported"]["balance"] == pytest.approx(-66.1)
    assert inputs.heat_deficit == pytest.approx(0.322)


def test_no_telemetry_unpaired_recovery_keeps_measurements():
    m = Monitor()
    for t in range(-30, 2730, 30):
        m.tick(
            t,
            dict(
                status="ok",
                mode="braking" if t < 0 else "normal",
                target_temperature=18,
                indoor_temperature=18,
                current_price=1,
                price_slot=(0, 3600),
                current_price_unit="SEK/kWh",
            ),
            int(t >= 0),
            (t, 1),
            (t, t / 3600 + 1, "meter"),
        )
    assert m.last["kwh"] == 0.75 and not m.last["room_only"]
    assert "expected" not in m.last and m.unpaired == 2
    assert m.summary()["steps"] == 1


def test_recovery_after_real_stop_needs_a_new_step():
    m = Monitor()
    tick(m, 0, "off")
    for t in range(300, 3601, 30):
        tick(m, t, "on")
    assert not m.summary()["steps"]
    for t in range(3630, 6601, 30):
        m.tick(
            t,
            dict(
                status="ok",
                mode="normal",
                heatpump_advice={"reported": {"compressor": "on"}},
            ),
            2,
            (t, 1),
        )
    assert m.summary()["steps"] == 1


def test_invalid_device_time_does_not_confirm_running():
    comp = state("on")
    comp.attributes["measurement_time"] = "invalid"
    a, _ = read_observations(
        T, T - timedelta(minutes=2), {"compressor": "sensor.comp"}, {"compressor": comp}
    )
    m = Monitor()
    m.tick(0, dict(status="ok", mode="normal", heatpump_advice=a), 1, (0, 1))
    assert m.excluded == "unknown_mode"


def test_safe_output_waits_for_valid_receiver_and_outdoor(setup_sensor):
    s, states, clock = setup_sensor
    asyncio.run(s._set_state(3.9, MODE_PI, {}, clock[0]))
    states.pop("sensor.indoor")
    s.hass.services.calls.clear()
    clock[0] += timedelta(seconds=30)
    states["sensor.outdoor"].state = "unavailable"
    asyncio.run(s.async_update())
    states["sensor.outdoor"].state = "1.6"
    states["number.ohmigo_test"].attributes.update(
        step=0.1, unit_of_measurement="°C", min=5, max=40
    )
    asyncio.run(s.async_update())
    assert not s.hass.services.calls
    states["number.ohmigo_test"].attributes["min"] = -40
    asyncio.run(s.async_update())
    asyncio.run(s.async_update())
    assert [c[2]["value"] for c in s.hass.services.calls] == [1.6]
