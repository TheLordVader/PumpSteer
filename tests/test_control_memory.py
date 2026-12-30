"""Regression tests for ControlMemory and PreheatBudget lifecycle (F1 & F2)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.helpers import restore_state
from restore_helpers import boot
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer import forecast
from custom_components.pumpsteer.control_memory import ControlMemory, PreheatBudget
from custom_components.pumpsteer.sensor import PumpSteerSensor

T0 = datetime(2026, 12, 22, tzinfo=UTC)
PREHEAT_PRICES = [0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1] + [5.0] * 4 + [1.5] * 84


def test_preheat_budget_unit_lifecycle():
    budget = PreheatBudget()
    start = T0 + timedelta(hours=2)
    end = T0 + timedelta(hours=3)

    budget.record_preheat(T0, start, end)
    budget.advance(T0 + timedelta(minutes=10))
    assert budget.used_minutes == pytest.approx(10.0)

    # Backwards clock jump must not decrease or inflate spent minutes.
    budget.record_preheat(T0 + timedelta(minutes=10), start, end)
    budget.advance(T0 + timedelta(minutes=5))
    assert budget.used_minutes == pytest.approx(10.0)

    # Overlapping shifted peak retains spent time and adopts updated bounds.
    shifted_start = start + timedelta(minutes=15)
    shifted_end = end + timedelta(minutes=15)
    budget.record_preheat(T0 + timedelta(minutes=10), shifted_start, shifted_end)
    assert budget.used_minutes == pytest.approx(10.0)
    assert budget.block_start == shifted_start
    assert budget.block_end == shifted_end

    # Pause stops accrual without losing the future peak budget.
    budget.pause(T0 + timedelta(minutes=45))
    assert budget.used_minutes == pytest.approx(10.0)
    assert budget.last_tick is None

    # Non-overlapping later peak resets spent minutes.
    later_start = end + timedelta(hours=2)
    later_end = end + timedelta(hours=3)
    budget.record_preheat(T0 + timedelta(minutes=50), later_start, later_end)
    assert budget.used_minutes == 0.0

    # Expiration discards budget cleanly.
    budget.advance(later_end)
    assert budget.active_usage(later_end) is None
    assert budget.export_restore(later_end) == {}


def test_control_memory_keeps_pending_block_while_resume_waits():
    mem = ControlMemory()
    mem.resume_from = T0
    mem.snapshot = {"control_basis": "abc", "heps_block": [9999999999.0, {}]}

    mem.record_cycle(
        T0 + timedelta(minutes=1),
        complete_indoor=False,
        basis="abc",
        pi_integral=-1.0,
        block=None,
    )
    assert "heps_block" in mem.snapshot
    assert mem.resume_from == T0

    mem.resume_from = None
    mem.record_cycle(
        T0 + timedelta(minutes=2),
        complete_indoor=False,
        basis="abc",
        pi_integral=-1.0,
        block=None,
    )
    assert "heps_block" not in mem.snapshot


@pytest.fixture
def preheat_env(request, monkeypatch):
    base, states, clock = request.getfixturevalue("setup_sensor")
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    clock[0] = T0
    monkeypatch.setattr(forecast.dt_util, "utcnow", lambda: clock[0], raising=False)
    monkeypatch.setattr(
        forecast.dt_util, "as_utc", lambda t: t.astimezone(UTC), raising=False
    )
    entry = base._config_entry
    entry.options.update(
        control_strategy="heps",
        aggressiveness=3,
        house_inertia=2,
        target_temperature=18.0,
        summer_threshold=15.0,
        max_simulated_outdoor_temperature=15.0,
        ohmigo_interval_minutes=1,
        preheat_boost_enabled=True,
        weather_entity="weather.test",
    )
    entry.options.pop("modbus_service", None)
    states["number.ohmigo_test"].attributes.update(
        step=0.1, min=-40, max=40, unit_of_measurement="°C"
    )
    fc_data = [
        {"datetime": (T0 + timedelta(hours=h)).isoformat(), "temperature": 2.0}
        for h in range(25)
    ]
    states["weather.test"] = SimpleNamespace(
        state="cloudy",
        attributes={"forecast": fc_data},
        last_reported=clock[0],
        last_updated=clock[0],
        last_changed=clock[0],
    )

    async def fake_fc(*_a, **_kw):
        return {"weather.test": {"forecast": fc_data}}

    base.hass.services.async_call = fake_fc
    sensor = PumpSteerSensor(base.hass, entry)
    env = SimpleNamespace(
        sensor=sensor,
        entry=entry,
        states=states,
        clock=clock,
        monkeypatch=monkeypatch,
    )

    def cycle(minute, *, indoor=18.0, outdoor=2.0, prices=None, indoor2=None):
        now = clock[0] = T0 + timedelta(minutes=minute)
        sensors = [("indoor", indoor), ("outdoor", outdoor)]
        if indoor2 is not None or "indoor_temp_entity_2" in entry.options:
            sensors.append(("indoor2", indoor if indoor2 is None else indoor2))
        for key, value in sensors:
            states[f"sensor.{key}"] = SimpleNamespace(
                state=str(value),
                attributes={"unit_of_measurement": "°C"},
                last_reported=now,
                last_updated=now,
                last_changed=now,
            )
        plist = prices or PREHEAT_PRICES
        states["sensor.price"] = SimpleNamespace(
            state=str(plist[0]),
            attributes={"today": plist, "unit_of_measurement": "SEK/kWh"},
            last_reported=now,
            last_updated=now,
            last_changed=now,
        )
        asyncio.run(env.sensor.async_update())
        return env.sensor.extra_state_attributes

    def exhaust_budget():
        attrs = {}
        for m in range(0, 76, 5):
            attrs = cycle(m)
        assert attrs["heps_reason"] == "preheat_budget_reached"
        assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)
        return attrs

    env.cycle = cycle
    env.exhaust_budget = exhaust_budget
    return env


@pytest.mark.parametrize("gap_minutes", [31, 32])
def test_budget_survives_long_outage_past_pi_hold(preheat_env, gap_minutes):
    env = preheat_env
    env.exhaust_budget()
    env.sensor._pi.restore_integral(-2.0)

    # Sensor dropout lasting longer than 30 min resets PI/ramps, not peak budget.
    env.clock[0] = T0 + timedelta(minutes=75 + gap_minutes)
    env.states["sensor.indoor"].state = "unavailable"
    asyncio.run(env.sensor.async_update())
    assert env.sensor.extra_state_attributes["controller_state"] == "reset"
    assert env.sensor._pi.integral == 0.0
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    attrs = env.cycle(75 + gap_minutes + 1)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor.state == 2.0


def test_budget_survives_internal_update_error(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    orig_do_update = env.sensor._do_update
    env.monkeypatch.setattr(
        env.sensor, "_do_update", AsyncMock(side_effect=RuntimeError("boom"))
    )
    env.clock[0] = T0 + timedelta(minutes=76)
    asyncio.run(env.sensor.async_update())
    assert env.sensor._memory.heps_applied == 0.0
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    env.monkeypatch.setattr(env.sensor, "_do_update", orig_do_update)
    attrs = env.cycle(77)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor.state == 2.0


def test_budget_survives_temporary_summer_mode(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    summer = env.cycle(76, outdoor=16.0)
    assert summer["mode"] == "summer_mode"
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    attrs = env.cycle(77, outdoor=2.0)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor.state == 2.0


def test_budget_survives_temporary_aggressiveness_zero(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    env.entry.options["aggressiveness"] = 0
    zero = env.cycle(76)
    assert zero["mode"] == "normal"
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    env.entry.options["aggressiveness"] = 3
    attrs = env.cycle(77)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor.state == 2.0


def test_budget_survives_strategy_roundtrip_heps_base_heps(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    env.sensor._handle_strategy_transition("base", T0 + timedelta(minutes=76))
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)
    env.sensor._handle_strategy_transition("heps", T0 + timedelta(minutes=77))
    attrs = env.cycle(77)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor.state == 2.0


def test_budget_survives_multiple_restarts_without_charging_downtime(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    for step in (76, 80, 115):
        snap = json.loads(json.dumps(env.sensor.extra_restore_state_data.as_dict()))
        new_sensor = PumpSteerSensor(env.sensor.hass, env.entry)
        env.clock[0] = T0 + timedelta(minutes=step)
        boot(new_sensor, env.monkeypatch, snap)
        env.sensor = new_sensor
        assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)
    now = env.clock[0] = T0 + timedelta(minutes=116)
    for key, val in (("indoor", "18.0"), ("outdoor", "2.0")):
        env.states[f"sensor.{key}"] = SimpleNamespace(
            state=val,
            attributes={"unit_of_measurement": "°C"},
            last_reported=now,
            last_updated=now,
            last_changed=now,
        )
    env.states["sensor.price"] = SimpleNamespace(
        state=str(PREHEAT_PRICES[0]),
        attributes={"today": PREHEAT_PRICES, "unit_of_measurement": "SEK/kWh"},
        last_reported=now,
        last_updated=now,
        last_changed=now,
    )
    asyncio.run(env.sensor.async_update())
    assert env.sensor.extra_state_attributes["heps_reason"] == "preheat_budget_reached"


def _restart_sensor(env, minute):
    snap = json.loads(json.dumps(env.sensor.extra_restore_state_data.as_dict()))
    new_sensor = PumpSteerSensor(env.sensor.hass, env.entry)
    env.clock[0] = T0 + timedelta(minutes=minute)
    boot(new_sensor, env.monkeypatch, snap)
    env.sensor = new_sensor
    return snap


def test_budget_survives_heps_base_restart_heps(preheat_env):
    """ChatGPT countertest: HEPS 70m -> Base -> restart -> HEPS keeps budget."""
    env = preheat_env
    env.exhaust_budget()

    # Switch to Base and run live Base cycles before restarting.
    env.entry.options["control_strategy"] = "base"
    base_attrs = env.cycle(76)
    assert base_attrs["control_strategy"] == "base"
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)
    env.cycle(77)

    # Restart while in Base.
    saved = _restart_sensor(env, 78)
    assert saved["heps_used_minutes"] == pytest.approx(70.0)
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    # Return to HEPS before the same peak window.
    env.entry.options["control_strategy"] = "heps"
    attrs = env.cycle(79)
    assert attrs["control_strategy"] == "heps"
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)
    assert env.sensor.state == 2.0


def test_budget_survives_double_base_restart_and_prunes_after_expiry(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    peak_end = env.sensor._memory.preheat_budget.block_end
    assert peak_end is not None

    env.entry.options["control_strategy"] = "base"
    env.cycle(76)
    _restart_sensor(env, 77)
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)
    env.cycle(78)
    _restart_sensor(env, 79)
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    env.entry.options["control_strategy"] = "heps"
    attrs = env.cycle(80)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor.state == 2.0

    # Once past peak_end while in Base, RAM budget is pruned cleanly.
    env.entry.options["control_strategy"] = "base"
    after_min = int((peak_end - T0).total_seconds() // 60) + 1
    env.cycle(after_min)
    assert env.sensor._memory.preheat_budget.used_minutes == 0.0
    assert env.sensor._memory.preheat_budget.block_start is None


def test_summer_mode_discards_pending_resume_but_keeps_budget(preheat_env):
    env = preheat_env
    env.entry.options["indoor_temp_entity_2"] = "sensor.indoor2"
    env.exhaust_budget()
    env.sensor._pi.restore_integral(-3.5)
    env.cycle(76, indoor2=18.0)
    _restart_sensor(env, 77)
    assert env.sensor._memory.resume_from is not None

    # Temporary summer_mode while indoor2 is missing leaves resume_from pending
    # through _resume_control(), so summer_mode itself must discard it.
    summer = env.cycle(78, outdoor=16.0, indoor2="unavailable")
    assert summer["mode"] == "summer_mode"
    assert env.sensor._memory.resume_from is None
    assert env.sensor._pi.integral == 0.0
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    # Returning with complete indoor coverage within 30 min must not resurrect PI.
    attrs = env.cycle(79, outdoor=2.0, indoor2=18.0)
    assert attrs["pi_i_term"] == 0.0
    assert attrs["heps_reason"] == "preheat_budget_reached"


def test_agg_zero_discards_pending_resume_and_keeps_steady_pi(preheat_env):
    env = preheat_env
    env.entry.options["indoor_temp_entity_2"] = "sensor.indoor2"
    env.exhaust_budget()
    env.sensor._pi.restore_integral(-3.5)
    env.cycle(76, indoor2=18.0)
    _restart_sensor(env, 77)
    assert env.sensor._memory.resume_from is not None

    # Entering aggressiveness=0 while indoor2 is missing must discard stale resume.
    env.entry.options["aggressiveness"] = 0
    zero = env.cycle(78, indoor=18.0, indoor2="unavailable")
    assert zero["mode"] == "normal"
    assert env.sensor._memory.resume_from is None
    assert env.sensor._pi.integral == 0.0
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    # Restoring aggressiveness=3 and indoor2 must not resurrect pre-reset PI (-3.5).
    env.entry.options["aggressiveness"] = 3
    recovered = env.cycle(79, indoor=18.0, indoor2=18.0)
    assert recovered["pi_i_term"] == 0.0
    assert recovered["heps_reason"] == "preheat_budget_reached"

    # Steady-state aggressiveness=0 preserves PI across a short restart.
    env.entry.options["aggressiveness"] = 0
    env.cycle(80, indoor=17.0, indoor2=17.0)
    steady_i = env.sensor._pi.integral
    assert steady_i > 0.0
    _restart_sensor(env, 81)
    resumed = env.cycle(82, indoor=17.0, indoor2=17.0)
    assert resumed["pi_i_term"] >= steady_i
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)


def test_strategy_switch_discards_pending_heps_brake_but_keeps_budget(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    env.sensor._memory.heps_applied = 0.7
    env.sensor._memory.snapshot = {
        "control_basis": "abc",
        "pi_integral": -2.0,
        "heps_brake": 0.7,
        "heps_block": [9999999999.0, {}],
    }
    env.sensor._memory.resume_from = T0 + timedelta(minutes=75)

    env.sensor._handle_strategy_transition("base", T0 + timedelta(minutes=76))
    assert env.sensor._memory.resume_from is None
    assert env.sensor._memory.snapshot == {}
    assert env.sensor._memory.heps_applied == 0.0
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    _restart_sensor(env, 77)
    env.sensor._handle_strategy_transition("heps", T0 + timedelta(minutes=78))
    assert env.sensor._memory.heps_applied == 0.0
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)


def test_update_error_pauses_short_and_resets_long_pi_while_keeping_budget(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    env.cycle(76, indoor=17.0)
    pi_before = env.sensor._pi.integral
    assert pi_before > 0.0

    # Short error (10 min): pauses PI clock without integrating the 10-min gap.
    orig_do_update = env.sensor._do_update
    env.monkeypatch.setattr(
        env.sensor, "_do_update", AsyncMock(side_effect=RuntimeError("boom"))
    )
    env.clock[0] = T0 + timedelta(minutes=86)
    asyncio.run(env.sensor.async_update())
    assert env.sensor._pi.integral == pytest.approx(pi_before)
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)

    env.monkeypatch.setattr(env.sensor, "_do_update", orig_do_update)
    after_short = env.cycle(87, indoor=17.0)
    # Only ~1 min integrated, not 11 min.
    assert after_short["pi_i_term"] == pytest.approx(pi_before + 0.035, abs=0.005)

    # Long error (31 min): resets PI integral and brake ramp, keeps budget.
    env.sensor._memory.brake_ramp = 0.8
    env.monkeypatch.setattr(
        env.sensor, "_do_update", AsyncMock(side_effect=RuntimeError("boom"))
    )
    env.clock[0] = T0 + timedelta(minutes=118)
    asyncio.run(env.sensor.async_update())
    assert env.sensor._pi.integral == 0.0
    assert env.sensor._memory.brake_ramp == 0.0
    assert env.sensor._memory.preheat_budget.used_minutes == pytest.approx(70.0)


def test_heps_had_preheat_survives_short_restart(preheat_env):
    env = preheat_env
    env.cycle(0, indoor=18.0)
    assert env.sensor._memory.heps_had_preheat is True
    env.sensor._pi.restore_integral(-2.5)
    env.sensor._memory.snapshot["pi_integral"] = -2.5

    snap = _restart_sensor(env, 1)
    assert snap.get("heps_had_preheat") is True
    # Braking below target after restart clears the preheat negative integral.
    brake_prices = [5.0] * 8 + [1.0] * 88
    attrs = env.cycle(2, indoor=17.5, prices=brake_prices)
    assert attrs["mode"] == "braking"
    assert attrs["pi_i_term"] == 0.0
    assert env.sensor._memory.heps_had_preheat is False
