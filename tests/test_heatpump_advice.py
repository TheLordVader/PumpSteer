import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401
from test_temperature_input_safety import control  # noqa: F401

from custom_components.pumpsteer.heatpump_advice import advice

T = datetime(2026, 1, 2, tzinfo=UTC)
CFG = {"balance_unit": "DM", "deficit_start": -100, "deficit_full": -200}
BRAKE = {"status": "ok", "mode": "braking", "brake_factor": 0.8}
BOOST = {"status": "ok", "mode": "preheating", "preheat_boost_c": 2}


def state(value, unit=None, age=0):
    t = T - timedelta(seconds=age)
    return SimpleNamespace(
        state=value,
        last_reported=t,
        last_changed=t - timedelta(hours=1),
        attributes={"measurement_time": t.isoformat(), "unit_of_measurement": unit},
    )


def evaluate(base=BRAKE, cfg=None, since=T - timedelta(hours=1), **states):
    mapping = {key: f"sensor.{key}" for key in states}
    return advice(T, since, base, {**CFG, **mapping, **(cfg or {})}, states)


@pytest.mark.parametrize(
    ("raw", "expected"), [("-150", 0.6), ("-250", 0.4), ("-80", None)]
)
def test_deficit_and_bounds(raw, expected):
    result = evaluate(space_heating=state("on"), balance=state(raw, "DM"))
    assert result.get("candidate_brake_factor") == expected


def test_native_positive_deficit():
    assert (
        evaluate(
            cfg={"deficit_start": 100, "deficit_full": 200},
            space_heating=state("on"),
            balance=state("150", "DM"),
        )["candidate_brake_factor"]
        == 0.6
    )


@pytest.mark.parametrize("value,unit", [("on", None), ("25", "%")])
def test_only_extra_boost(value, unit):
    assert (
        evaluate(BOOST, space_heating=state("on"), auxiliary=state(value, unit))[
            "candidate_boost_c"
        ]
        == 0
    )
    assert (
        evaluate(BRAKE, space_heating=state("on"), auxiliary=state(value, unit))[
            "decision"
        ]
        == "base"
    )


@pytest.mark.parametrize(
    "case",
    [
        "no_mode",
        "off",
        "no_clock",
        "republished",
        "future",
        "stale",
        "restored",
        "skew",
        "before_mode",
        "restart",
        "alias",
        "unit",
        "thresholds",
        "safe",
        "other_mode",
    ],
)
def test_unqualified_keeps_base(case):
    heat = state("on")
    balance = state("-200", "DM")
    base = BRAKE.copy()
    cfg = {}
    since = T - timedelta(hours=1)
    if case == "no_mode":
        heat = None
    if case == "off":
        heat.state = "off"
    if case == "no_clock":
        del balance.attributes["measurement_time"]
    if case == "republished":
        balance.attributes["measurement_time"] = (T - timedelta(minutes=9)).isoformat()
    if case == "future":
        balance.attributes["measurement_time"] = (T + timedelta(seconds=1)).isoformat()
    if case == "stale":
        balance = state("-200", "DM", 301)
    if case == "restored":
        heat.attributes["restored"] = True
    if case == "skew":
        balance = state("-200", "DM", 121)
    if case == "before_mode":
        heat.last_changed = T
        balance = state("-200", "DM", 2)
    if case == "restart":
        since = T
    if case == "alias":
        cfg["space_heating"] = "sensor.balance"
    if case == "unit":
        cfg["balance_unit"] = "min"
    if case == "thresholds":
        cfg["deficit_full"] = 80
    if case == "safe":
        base["status"] = "error"
    if case == "other_mode":
        base["mode"] = "precool"
    assert (
        evaluate(base, cfg, since, space_heating=heat, balance=balance)["decision"]
        == "base"
    )


def test_differences_without_extra_sensors():
    s = state("32", "°C")
    del s.attributes["measurement_time"]

    def reported(ret, target):
        return evaluate(supply=s, **{"return": ret, "calculated_supply": target})[
            "reported"
        ]

    d = reported(state("29", "°C"), state("36", "°C"))
    assert (d["supply_minus_return_c"], d["supply_minus_target_c"]) == (3, -4)
    d = reported(state("29", "°C", 121), state("90", "°F"))
    assert "supply_minus_target_c" not in d and "supply_minus_return_c" not in d


def test_controller_observation_is_optional_and_can_be_removed(request):
    controller, _states, _ = request.getfixturevalue("control")
    asyncio.run(controller.async_update())
    before = controller.state
    assert "heatpump_advice" not in controller.extra_state_attributes
    controller._config_entry.options["heatpump_observations"] = {
        "supply": "sensor.unavailable"
    }
    asyncio.run(controller.async_update())
    assert controller.extra_state_attributes["heatpump_advice"]["decision"] == "base"
    assert controller.state == before
    del controller._config_entry.options["heatpump_observations"]
    asyncio.run(controller.async_update())
    assert "heatpump_advice" not in controller.extra_state_attributes


@pytest.mark.parametrize(
    ("mode", "suggestion"),
    [("braking", "ease_price_brake"), ("preheating", "omit_extra_preheat")],
)
def test_qualified_advice_preserves_base_dispatch(
    request, monkeypatch, mode, suggestion
):
    from unittest.mock import AsyncMock

    from custom_components.pumpsteer.sensor import PumpSteerSensor

    base, states, clock = request.getfixturevalue("setup_sensor")
    opts = base._config_entry.options
    opts.update(aggressiveness=3, target_temperature=21, preheat_boost_enabled=True)
    entry = SimpleNamespace(
        entry_id="telemetry-test",
        data={},
        options={
            **opts,
            "heatpump_observations": {
                **CFG,
                "space_heating": "binary_sensor.space",
                "auxiliary": "binary_sensor.aux",
                "balance": "sensor.balance",
            },
        },
    )
    candidate = PumpSteerSensor(base.hass, entry)
    categories = (
        ["expensive"] * 3 if mode == "braking" else ["normal", "normal", "expensive"]
    )
    for controller in (base, candidate):
        monkeypatch.setattr(
            controller,
            "_get_prices",
            AsyncMock(return_value=([1.0, 1.0, 3.0], categories, 15, 0)),
        )
        monkeypatch.setattr(
            controller, "_forecast_temps", AsyncMock(return_value=[0.0] * 6)
        )
        monkeypatch.setattr(controller, "_push_validated_temperature", AsyncMock())
        asyncio.run(controller.async_update())
    clock[0] += timedelta(seconds=60)
    for key, value, unit in (
        ("binary_sensor.space", "on", None),
        ("binary_sensor.aux", "on", None),
        ("sensor.balance", "-200", "DM"),
    ):
        states[key] = SimpleNamespace(
            state=value,
            last_changed=clock[0] - timedelta(minutes=1),
            last_reported=clock[0],
            attributes={"measurement_time": clock[0], "unit_of_measurement": unit},
        )
    for controller in (base, candidate):
        asyncio.run(controller.async_update())
    assert candidate.extra_state_attributes["heatpump_advice"]["decision"] == suggestion
    assert base.state == candidate.state
    assert base._pi._integral == candidate._pi._integral
    assert base._brake_ramp == candidate._brake_ramp
    for reference, observed in zip(
        base._push_validated_temperature.await_args_list,
        candidate._push_validated_temperature.await_args_list,
        strict=True,
    ):
        assert reference.args[0] == observed.args[0]
        assert reference.args[2] == observed.args[2]
