"""Sparse statuses must neither manufacture fresh telemetry nor hide stops."""

from datetime import timedelta

import pytest

from test_heatpump_advice import T, state
from custom_components.pumpsteer import response_monitor as rm
from custom_components.pumpsteer.heatpump_advice import read_observations, PumpInputs


def mode(value, unit=None):
    s = state(value, unit)
    s.attributes.pop("measurement_time")
    return s


def test_recovery_crosses_hour_without_refreshing_control_inputs():
    states = dict(
        valve=mode("off"),
        compressor=mode("on"),
        space_heating=mode("on"),
        auxiliary=mode("0", "%"),
    )
    cfg = {**{k: "sensor." + k for k in states}, "valve_heat_state": "off"}
    m = rm.Monitor()
    for t in range(3000, 6001, 30):
        a, inputs = read_observations(
            T + timedelta(seconds=t), T - timedelta(hours=2), cfg, states
        )
        m.tick(
            t,
            dict(
                status="ok",
                mode="braking" if t < 3300 else "normal",
                indoor_temperature=18,
                target_temperature=18,
                heatpump_advice=a,
                compressor_configured=True,
                space_configured=True,
                auxiliary_configured=True,
                valve_heat_state="off",
            ),
            int(t >= 3300),
            (t, 1),
        )
        if t == 3570:
            assert a["space_heat_basis"] and m.watch.room_only
        if t == 3600:
            assert not a["reported"] and not a["reported_at"]
            assert inputs == PumpInputs() and "space_heat_basis" not in a
            assert m.watch and not m.watch.room_only and m.pending
    assert m.last["minutes"] == 45 and not m.last["room_only"]
    assert m.dropped == 0 and m.summary()["steps"] == 1


@pytest.mark.parametrize(
    "role,value,unit,reason",
    [
        ("valve", "on", None, "other_mode"),
        ("valve", "unknown", None, "unknown_mode"),
        ("valve", "unavailable", None, "unknown_mode"),
        ("compressor", "off", None, "stopped"),
        ("compressor", "22", "Hz", "unknown_mode"),
        ("space_heating", "off", None, "other_mode"),
        ("auxiliary", "25", "%", "auxiliary"),
        ("auxiliary", "unknown", None, "unknown_mode"),
    ],
)
def test_long_held_exclusions(role, value, unit, reason):
    s = mode(value, unit)
    a, _ = read_observations(T + timedelta(days=2), T, {role: "sensor.x"}, {role: s})
    assert (
        rm.disturbance(
            {
                "heatpump_advice": a,
                role + "_configured": True,
                "valve_heat_state": "off" if role == "valve" else None,
            }
        )
        == reason
    )


@pytest.mark.parametrize("error", ["missing", "future", "restored", "old_device_time"])
def test_failed_reports_cannot_be_held(error):
    s = mode("off")
    if error == "future":
        s.last_reported = T + timedelta(days=3)
    if error == "restored":
        s.attributes["restored"] = True
    if error == "old_device_time":
        s.attributes["measurement_time"] = T.isoformat()
    a, _ = read_observations(
        T + timedelta(days=2),
        T,
        {"valve": "sensor.x"},
        {"valve": None if error == "missing" else s},
    )
    assert (
        rm.disturbance(dict(heatpump_advice=a, valve_heat_state="off"))
        == "unknown_mode"
    )


def test_prerequisite_can_exclude_but_never_confirm():
    s = mode("on")
    s.last_changed = T
    t = T.timestamp()
    assert rm._run_exclusion(s, t + 60) == "starting"
    assert rm._run_exclusion(s, t + 299) == "starting"
    assert rm._run_exclusion(s, t + 300) is None
    assert rm._run_exclusion(s, t + 7200) is None
    s.state = "off"
    assert rm._run_exclusion(s, t + 7200) == "standby"
    s.state = "unavailable"
    assert rm._run_exclusion(s, t + 7200) == "unknown_mode"
    assert rm._run_exclusion(None, t) == "unknown_mode"


@pytest.mark.parametrize(
    "original", [{}, {"valve": "binary_sensor.valve", "valve_heat_state": "off"}]
)
def test_prerequisite_is_invisible_to_control(original):
    from custom_components.pumpsteer.sensor import PumpSteerSensor

    ctrl = PumpSteerSensor._control_options
    cfg = {"control_strategy": "heps"}
    if original:
        cfg["heatpump_observations"] = original
    obs = dict(original, run_prerequisite="binary_sensor.loop")
    assert ctrl(dict(cfg, heatpump_observations=obs)) == ctrl(cfg)
    assert obs["run_prerequisite"] == "binary_sensor.loop"
    assert ctrl(dict(cfg, heatpump_observations=original)) == ctrl(cfg)
