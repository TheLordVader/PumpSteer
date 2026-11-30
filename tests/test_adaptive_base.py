"""Drive the candidate through Base and its simulated HA output services."""

import asyncio
import math
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.adaptive import (
    RecoveryExperience,
    bounded_price_signal,
    cheaper_window,
)
from custom_components.pumpsteer.sensor import PumpSteerSensor


@pytest.fixture
def pair(request, monkeypatch):
    base, states, clock = request.getfixturevalue("setup_sensor")
    base._config_entry.options.update(
        aggressiveness=3,
        target_temperature=21,
        ohmigo_interval_minutes=1,
        modbus_interval_minutes=1,
    )
    opts = {**base._config_entry.options, "adaptive_control_enabled": True}
    candidate = PumpSteerSensor(
        base.hass, SimpleNamespace(data={}, entry_id="candidate", options=opts)
    )
    prices = [2, 1, 1, 1, 1, 3]
    categories = ["normal"] * 5 + ["expensive"]
    for s in (base, candidate):
        monkeypatch.setattr(
            s, "_get_prices", AsyncMock(return_value=(prices, categories, 15, 0))
        )
        monkeypatch.setattr(s, "_forecast_temps", AsyncMock(return_value=[0] * 6))

    def tick(temp=21.2, fresh=True):
        clock[0] += timedelta(minutes=1)
        states["sensor.indoor"].state = str(temp)
        for key in ("sensor.outdoor", "sensor.indoor"):
            states[key].last_reported = (
                clock[0] if fresh else clock[0] - timedelta(minutes=6)
            )
        calls = []
        for s in (base, candidate):
            base.hass.services.calls.clear()
            asyncio.run(s.async_update())
            calls.append({d: data["value"] for d, _, data in base.hass.services.calls})
        return calls

    return base, candidate, states, clock, categories, tick


def test_all_phases_outcomes_and_switch_off(pair):
    base, s, _states, _clock, cats, tick = pair
    tick()
    for _ in range(10):
        a, b = tick()
    assert s.extra_state_attributes["adaptive_reason"] == "cheaper"
    assert 0 < b["test_output"] - a["test_output"] <= 1
    assert abs(s.extra_state_attributes["adaptive_delta_c"]) <= 1
    cats[:] = ["expensive"] * 6
    for _ in range(25):
        a, b = tick(20)
    first = s.extra_state_attributes["adaptive_delta_c"]
    assert -1 <= first < 0 and s.extra_state_attributes["adaptive_reason"] == "brake"
    assert a["number"] > b["number"]
    assert base._brake_ramp == s._brake_ramp and base._pi._integral == s._pi._integral
    cats[:] = ["normal"] * 6
    a, b = tick(20)
    assert s.extra_state_attributes["adaptive_reason"] == "recovery"
    assert a["test_output"] > b["test_output"]
    for _ in range(30):
        tick(20)
    assert len(s._recovery.history) == 1
    learned = s._recovery.history[0][1]
    assert learned > 0
    assert s._recovery.fraction("braking", 0.2, False, False, 0, 1)[0] > 0.125 * 0.2
    cats[:] = ["expensive"] * 6
    tick(20)
    assert s.extra_state_attributes["adaptive_completed_recoveries"] == 1
    s._config_entry.options["adaptive_control_enabled"] = False
    a, b = tick(20)
    assert (
        a == b
        and base._brake_ramp == s._brake_ramp
        and base._pi._integral == s._pi._integral
    )
    assert "adaptive_delta_c" not in s.extra_state_attributes


def test_failure_stale_inputs_and_base_safe_mode(pair, monkeypatch):
    _base, s, _states, _clock, _cats, tick = pair
    tick()
    a, b = tick(fresh=False)
    assert a == b and s.extra_state_attributes["adaptive_reason"] == "fallback"
    a, b = tick()
    assert s.extra_state_attributes["adaptive_reason"] == "cheaper"
    monkeypatch.setattr(s._recovery, "fraction", lambda *args: 1 / 0)
    a, b = tick()
    assert a == b and s.extra_state_attributes["adaptive_reason"] == "fallback"
    a, b = tick("unavailable")
    assert a == b and s.extra_state_attributes["mode"] == "safe_mode"
    assert s._recovery.braking_since is None


def test_known_output_problem_and_return(pair, monkeypatch):
    _, s, states, _clock, _cats, tick = pair
    tick()
    states["switch.push"].state = "off"
    a, b = tick()
    assert a == b and s.extra_state_attributes["adaptive_reason"] == "fallback"
    states["switch.push"].state = "on"
    a, b = tick()
    assert a == b
    tick()
    assert s.extra_state_attributes["adaptive_reason"] == "cheaper"
    original = s.hass.services.async_call

    async def broken(domain, *args, **kw):
        if domain == "test_output":
            raise RuntimeError("simulated GOS failure")
        return await original(domain, *args, **kw)

    monkeypatch.setattr(s.hass.services, "async_call", broken)
    tick()
    tick()
    assert s.extra_state_attributes["adaptive_reason"] == "fallback"
    monkeypatch.setattr(s.hass.services, "async_call", original)
    tick()
    tick()
    assert s.extra_state_attributes["adaptive_reason"] == "cheaper"


def test_sensor_only_and_pump_qualification(pair):
    _, s, states, clock, cats, tick = pair
    opts = s._config_entry.options
    for key in ("modbus_service", "ohmigo_entity"):
        opts.pop(key)
    obs = {
        "space_heating": "binary_sensor.space",
        "auxiliary": "sensor.aux",
        "balance": "sensor.balance",
        "balance_unit": "DM",
        "deficit_start": -100,
        "deficit_full": -200,
    }
    opts["heatpump_observations"] = obs
    tick()

    def inputs(on):
        for key, val, unit in [
            ("space_heating", on, None),
            ("auxiliary", "20", "%"),
            ("balance", "-200", "DM"),
        ]:
            t = clock[0] + timedelta(minutes=1)
            states[obs[key]] = SimpleNamespace(
                state=val,
                last_reported=t,
                last_changed=clock[0],
                attributes={"measurement_time": t, "unit_of_measurement": unit},
            )

    inputs("on")
    tick()
    assert s.extra_state_attributes["adaptive_reason"] == "aux"
    cats[:] = ["expensive"] * 6
    inputs("on")
    tick(20.8)
    assert s.extra_state_attributes["adaptive_reason"] == "deficit"
    inputs("off")
    tick(20.8)
    assert s.extra_state_attributes["adaptive_reason"] == "brake"
    inputs("on")
    del states["sensor.balance"].attributes["measurement_time"]
    tick(20.8)
    assert s.extra_state_attributes["adaptive_reason"] == "brake"


def test_persistence_context_expiry_and_interruption():
    e = RecoveryExperience()
    for t in range(0, 3001, 60):
        e.begin(t, "house")
        e.observe(t, "braking" if t < 1200 else "normal", 0.6)
    saved = e.dump()
    assert len(saved["history"]) == 1
    new = RecoveryExperience()
    new.restore(saved, 3900)
    new.begin(3900, "house")
    assert new.history == e.history and new.released is None
    new.begin(4000, "new")
    assert not new.history
    new.restore(saved, 8 * 86400)
    assert not new.history
    for data in [
        None,
        {"context": "house", "history": [[1, float("nan")]]},
        {"context": "house", "history": [[99999, 1]]},
    ]:
        new.restore(data, 4000)
        assert not new.history
    for t in range(0, 1201, 60):
        new.begin(t, "house")
        new.observe(t, "braking", 1)
    new.begin(1600, "house")
    new.observe(1600, "normal", 1)
    assert new.braking_since is None and not new.history


def test_price_window_cannot_cross_expensive_slot():
    assert cheaper_window([3, 1, 2, 4], ["normal"] * 3 + ["expensive"], 0, 15)
    assert not cheaper_window(
        [3, 1, 4, 1], ["normal", "normal", "expensive", "normal"], 0, 15
    )
    assert not cheaper_window([3, 1], ["normal", "normal"], 0, 15)


def test_guard_and_non_price_modes_retain_base(pair):
    base, candidate, _, _, cats, tick = pair
    tick()
    guard = SimpleNamespace(status="recovering")
    # Supply only the status to the adaptive check; simulate dropped physical output
    # with sensor-only fixtures for direct guard readiness in this test.
    from custom_components.pumpsteer.ohmigo import adaptive_output_ready

    now = candidate._ohmigo_last_push
    candidate.hass.data = {"pumpsteer": {"candidate": {"relay_guard": guard}}}
    assert not adaptive_output_ready(
        candidate.hass, candidate._config_entry, candidate._cfg(), now, now
    )
    candidate.hass.data.clear()
    cats[:] = ["normal"] * len(cats)
    original, adapted = tick(20.8)
    assert original == adapted and candidate.extra_state_attributes["mode"] == "normal"
    assert candidate.extra_state_attributes["adaptive_delta_c"] == 0
    base._config_entry.options["aggressiveness"] = 0
    candidate._config_entry.options["aggressiveness"] = 0
    cats[:] = ["expensive"] * len(cats)
    original, adapted = tick(20)
    assert (
        original == adapted
        and "adaptive_reason" not in candidate.extra_state_attributes
    )


def test_floor_and_signal_bound(pair):
    base, candidate, _, _, cats, tick = pair
    cats[:] = ["expensive"] * len(cats)
    for _ in range(25):
        tick(21)
    for _ in range(40):
        original, adapted = tick(17)
        assert (
            base._brake_ramp == candidate._brake_ramp
            and base._pi._integral == candidate._pi._integral
        )
        assert 0 <= original["test_output"] - adapted["test_output"] <= 1.0000001
    assert candidate._brake_ramp == 0 and original == adapted


def test_overlay_limits_on_gos_input_and_ohmigo_command(pair, monkeypatch):
    base, candidate, _, _, categories, tick = pair
    for sensor in (base, candidate):
        sensor._config_entry.options["ohmigo_interval_minutes"] = 5
    decision = candidate._adaptive_decision
    signals = {}

    def record(now, mode, nominal, pi, extra):
        signals.update(nominal=nominal, pi=pi)
        return decision(now, mode, nominal, pi, extra)

    monkeypatch.setattr(candidate, "_adaptive_decision", record)
    changed = set()
    for minute in range(160):
        phase = minute % 80
        categories[:] = (
            ["normal"] * 5 + ["expensive"]
            if phase < 30
            else ["expensive"] * 6
            if phase < 65
            else ["normal"] * 6
        )
        indoor = 21.2 if phase < 30 else 20.2 + (minute % 9) * 0.03
        signals.clear()
        ordinary, adapted = tick(indoor)
        if not signals:
            assert ordinary == adapted
            continue
        for output in ordinary:
            nominal, pi = signals["nominal"], signals["pi"]
            if output == "number":
                nominal, pi = round(2 * nominal) / 2, round(2 * pi) / 2
            assert ordinary[output] == nominal
            delta = adapted[output] - nominal
            assert abs(delta) <= min(1, abs(pi - nominal) * 0.25)
            assert delta * (pi - nominal) >= 0
            if delta:
                changed.add(output)
    assert changed == {"number", "test_output"}


@pytest.mark.parametrize("sign", [-1, 1])
def test_half_degree_ties_and_clipped_base(sign):
    # Both parities of ties-to-even, and one float on either side.
    for tie in (0.25, 0.75, 1.25, 1.75):
        for base in (math.nextafter(tie, 0), tie, math.nextafter(tie, 2)):
            base *= sign
            for pi in (-20.0, -1.75, -0.25, 0.25, 1.75, 25.0):
                for fraction in (0, 0.125, 0.25, 1):
                    adapted = bounded_price_signal(base, pi, fraction, ohmigo=True)
                    for nominal, reference, value in (
                        (base, pi, adapted),
                        tuple(round(x * 2) / 2 for x in (base, pi, adapted)),
                    ):
                        assert abs(value - nominal) <= min(
                            1, abs(reference - nominal) / 4
                        )
                        assert (value - nominal) * (reference - nominal) >= 0
    for bound in (-20.0, 25.0):
        assert bounded_price_signal(bound, bound, 0.25, ohmigo=True) == bound
    # The Ohmigo cap only restricts configured Ohmigo paths. An unmodified
    # GOS template can accept this in-between value without quantization.
    assert bounded_price_signal(0.25, 1.25, 0.25, ohmigo=False) == 0.5
    assert bounded_price_signal(0.25, 1.25, 0.25, ohmigo=True) == 0.25
