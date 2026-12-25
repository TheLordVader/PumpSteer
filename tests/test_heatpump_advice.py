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
        "republished",
        "future",
        "stale",
        "restored",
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
    if case == "republished":
        balance.attributes["measurement_time"] = (T - timedelta(minutes=61)).isoformat()
    if case == "future":
        balance.attributes["measurement_time"] = (T + timedelta(seconds=1)).isoformat()
    if case == "stale":
        balance = state("-200", "DM", 3601)
    if case == "restored":
        heat.attributes["restored"] = True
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
    d = reported(state("29", "°C", 301), state("90", "°F"))
    assert "supply_minus_target_c" not in d and "supply_minus_return_c" not in d


@pytest.mark.parametrize("source_age", [301, 3601, -1, None])
def test_reported_differences_do_not_hide_conflicting_source_times(source_age):
    supply = state("32", "°C")
    supply.attributes["measurement_time"] = (
        None if source_age is None else T - timedelta(seconds=source_age)
    )
    raw = evaluate(supply=supply, **{"return": state("29", "°C")})["reported"]
    assert (raw["supply"], raw["return"]) == (32, 29)
    assert "supply_minus_return_c" not in raw


def test_native_ha_reports_qualify_without_claiming_physical_measurement_time():
    states = {
        "supply": state("32", "°C"),
        "return": state("29", "°C", age=75),
        "space_heating": state("on"),
        "balance": state("-200", "DM"),
    }
    for item in states.values():
        del item.attributes["measurement_time"]
    result = evaluate(**states)
    assert result["reported"]["supply_minus_return_c"] == 3
    assert result["measurement_time_epoch"] == {}
    assert result["decision"] == "ease_price_brake"


@pytest.mark.parametrize(
    ("mode_clock", "last_change", "water_clock", "expected"),
    [
        (0, 900, 245, True),
        (0, 150, 245, False),
        (0, 5400, 3601, False),
        (2400, 5400, 0, True),
        (50, 20, 0, False),
    ],
)
def test_heat_interval_qualification_for_passive_advice(
    request, mode_clock, last_change, water_clock, expected
):
    sensor, ha_states, _ = request.getfixturevalue("setup_sensor")
    roles = {
        "space_heating": "binary_sensor.mode",
        "supply": "sensor.supply",
        "return": "sensor.return",
        "auxiliary": "binary_sensor.aux",
        "balance": "sensor.balance",
    }
    states = {
        "space_heating": state("on", age=mode_clock),
        "supply": state("33", "°C", water_clock),
        "return": state("29", "°C", water_clock),
        "auxiliary": state("on", age=water_clock),
        "balance": state("-200", "DM", water_clock),
    }
    heat = states["space_heating"]
    # A cached mode sample may arrive after a newer HA mode transition.
    heat.last_reported = T
    heat.last_changed = T - timedelta(seconds=last_change)
    cfg = {**roles, **CFG}
    ha_states.update({entity: states[role] for role, entity in roles.items()})
    sensor._advice_config = cfg
    sensor._advice_since = T - timedelta(hours=1)
    from custom_components.pumpsteer.heatpump_advice import read_observations

    _, inputs = read_observations(T, sensor._advice_since, cfg, states)
    assert inputs == ((4, True, 1) if expected else (None, False, 0))
    for base, decision in ((BRAKE, "ease_price_brake"), (BOOST, "omit_extra_preheat")):
        assert evaluate(base, **states)["decision"] == (
            decision if expected else "base"
        )


@pytest.mark.parametrize(
    ("running", "unit", "valve", "mapping", "qualified"),
    [
        ("on", None, "off", "off", True),
        ("28", "Hz", "Heating", "Heating", True),
        ("32", "%", "on", "on", True),
        ("off", None, "off", "off", False),
        ("0", "Hz", "off", "off", False),
        ("1", "kW", "off", "off", False),
        ("on", None, "dhw", "heating", False),
        ("on", None, "defrost", "heating", False),
        ("on", None, "unknown", "unknown", False),
        ("on", None, "off", None, False),
    ],
)
def test_independent_compressor_and_mapped_valve(
    running, unit, valve, mapping, qualified
):
    states = {
        "compressor": state(running, unit, age=1200),
        "valve": state(valve, age=2450),
        "balance": state("-175", "DM", age=330),
    }
    for item in states.values():
        del item.attributes["measurement_time"]
    result = evaluate(cfg={"valve_heat_state": mapping}, **states)
    assert result.get("candidate_brake_factor") == (0.5 if qualified else None)
    assert result["measurement_time_epoch"] == {}


def test_mode_switch_dropout_and_recovery_with_unchanged_native_reports():
    states = {
        "compressor": state("on"),
        "valve": state("space"),
        "balance": state("-200", "DM", age=300),
    }
    for item in states.values():
        del item.attributes["measurement_time"]
    states["valve"].last_changed = T - timedelta(minutes=2)
    cfg = {"valve_heat_state": "space"}
    assert evaluate(cfg=cfg, **states)["decision"] == "base"
    states["balance"].last_reported = T
    assert evaluate(cfg=cfg, **states)["decision"] == "ease_price_brake"
    states["compressor"].state = "unavailable"
    assert evaluate(cfg=cfg, **states)["decision"] == "base"
    states["compressor"].state = "on"
    states["compressor"].last_changed = T
    assert evaluate(cfg=cfg, **states)["decision"] == "ease_price_brake"
    assert evaluate(cfg=cfg, space_heating=state("off"), **states)["decision"] == "base"


@pytest.mark.parametrize(("running", "unit"), [("on", None), ("32", "Hz"), ("45", "%")])
def test_held_valve_survives_compressor_start_or_modulation(request, running, unit):
    sensor, states, _ = request.getfixturevalue("setup_sensor")
    roles = {
        "valve": "sensor.valve",
        "valve_heat_state": "heat",
        "compressor": "sensor.compressor",
        "supply": "sensor.supply",
        "return": "sensor.return",
    }
    states.update(
        {
            "sensor.valve": state("heat", age=2400),
            "sensor.compressor": state(running, unit, age=1200),
            "sensor.supply": state("33", "°C", age=900),
            "sensor.return": state("29", "°C", age=890),
        }
    )
    for name in ("valve", "compressor", "supply", "return"):
        del states[roles[name]].attributes["measurement_time"]
    compressor = states["sensor.compressor"]
    compressor.last_changed = compressor.last_reported
    sensor._advice_config = roles
    sensor._advice_since = T - timedelta(hours=2)

    def water():
        from custom_components.pumpsteer.heatpump_advice import read_observations

        return read_observations(
            T,
            sensor._advice_since,
            roles,
            {k: states[v] for k, v in roles.items() if v in states},
        )[1].water_delta

    assert water() == 4
    # New speed or observed restart. Old pipe samples belonged to the previous
    # interval, but the valve can remain in the same position throughout.
    compressor.last_changed = compressor.last_reported = T - timedelta(minutes=2)
    assert water() is None
    states["sensor.supply"].last_reported = states["sensor.return"].last_reported = T
    assert water() == 4
    states["sensor.valve"].last_reported = T - timedelta(minutes=61)
    assert water() is None


def test_new_valve_position_can_pair_with_held_running_compressor():
    readings = {
        "valve": state("heat"),
        "compressor": state("on", age=180),
        "auxiliary": state("on", age=120),
    }
    readings["valve"].last_changed = T - timedelta(seconds=60)
    cfg = {"valve_heat_state": "heat"}
    assert evaluate(BOOST, cfg, **readings)["decision"] == "base"
    readings["auxiliary"] = state("on", age=30)
    assert evaluate(BOOST, cfg, **readings)["decision"] == "omit_extra_preheat"


def test_exclusive_mode_cannot_override_a_mapped_hot_water_valve():
    result = evaluate(
        BOOST,
        {"valve_heat_state": "heat"},
        space_heating=state("on"),
        valve=state("dhw"),
        auxiliary=state("on"),
    )
    assert result["decision"] == "base"


def test_unitless_or_uncalibrated_balance_remains_diagnostic():
    for unit, calibration in ((None, None), ("DM", None), ("°min", "DM")):
        result = evaluate(
            cfg={"balance_unit": calibration},
            space_heating=state("on"),
            balance=state("-250", unit),
        )
        assert result["decision"] == "base"
        assert result["reported"]["balance"] == -250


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
