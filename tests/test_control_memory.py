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

    def cycle(minute, *, indoor=18.0, outdoor=2.0, prices=None):
        now = clock[0] = T0 + timedelta(minutes=minute)
        for key, value in (("indoor", indoor), ("outdoor", outdoor)):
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
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    def exhaust_budget():
        attrs = {}
        for m in range(0, 76, 5):
            attrs = cycle(m)
        assert attrs["heps_reason"] == "preheat_budget_reached"
        assert sensor._heps_preheat_used_minutes == pytest.approx(70.0)
        return attrs

    return SimpleNamespace(
        sensor=sensor,
        entry=entry,
        states=states,
        clock=clock,
        monkeypatch=monkeypatch,
        cycle=cycle,
        exhaust_budget=exhaust_budget,
    )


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
    assert env.sensor._heps_preheat_used_minutes == pytest.approx(70.0)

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
    assert env.sensor._heps_applied == 0.0
    assert env.sensor._heps_preheat_used_minutes == pytest.approx(70.0)

    env.monkeypatch.setattr(env.sensor, "_do_update", orig_do_update)
    attrs = env.cycle(77)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor.state == 2.0


def test_budget_survives_temporary_summer_mode(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    summer = env.cycle(76, outdoor=16.0)
    assert summer["mode"] == "summer_mode"
    assert env.sensor._heps_preheat_used_minutes == pytest.approx(70.0)

    attrs = env.cycle(77, outdoor=2.0)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor.state == 2.0


def test_budget_survives_temporary_aggressiveness_zero(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    env.entry.options["aggressiveness"] = 0
    zero = env.cycle(76)
    assert zero["mode"] == "normal"
    assert env.sensor._heps_preheat_used_minutes == pytest.approx(70.0)

    env.entry.options["aggressiveness"] = 3
    attrs = env.cycle(77)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    assert env.sensor.state == 2.0


def test_budget_survives_strategy_roundtrip_heps_base_heps(preheat_env):
    env = preheat_env
    env.exhaust_budget()
    env.sensor._handle_strategy_transition("base", T0 + timedelta(minutes=76))
    assert env.sensor._heps_preheat_used_minutes == pytest.approx(70.0)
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
        assert env.sensor._heps_preheat_used_minutes == pytest.approx(70.0)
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
