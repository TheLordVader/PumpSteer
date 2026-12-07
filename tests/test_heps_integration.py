"""Integration tests for HEPS-v4 (with preheat OFF and ON) through PumpSteerSensor."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.const import CONTROL_STRATEGY_OPTION
from custom_components.pumpsteer.price_planner import PriceInterval
from custom_components.pumpsteer.savings import SavingsEstimator, SavingsSample
from custom_components.pumpsteer.sensor import (
    MODE_BRAKING,
    MODE_PI,
    MODE_PREHEAT,
    MODE_SAFE,
    PumpSteerSensor,
)


def _setup_heps(request, monkeypatch, *, preheat_on: bool, adaptive_on: bool = False):
    base, states, clock = request.getfixturevalue("setup_sensor")
    clock[0] = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    states["sensor.indoor"].state = "21.0"
    states["sensor.outdoor"].state = "2.0"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    states["switch.preheat"] = SimpleNamespace(
        state="on" if preheat_on else "off", attributes={}
    )
    base._config_entry.options.update(
        {
            CONTROL_STRATEGY_OPTION: "heps",
            "aggressiveness": 3,
            "target_temperature": 21.0,
            "summer_threshold": 15.0,
            "house_inertia": 2.0,
            "preheat_boost_enabled": preheat_on,
            "adaptive_control_enabled": adaptive_on,
            "ohmigo_interval_minutes": 1,
            "modbus_interval_minutes": 1,
        }
    )
    sensor = PumpSteerSensor(base.hass, base._config_entry)
    monkeypatch.setattr(sensor, "_forecast_temps", AsyncMock(return_value=[2.0] * 24))
    return sensor, states, clock


def _set_intervals(sensor, prices, start):
    step = timedelta(minutes=15)
    ivs = [
        PriceInterval(
            start=start + step * i, end=start + step * (i + 1), price=float(p)
        )
        for i, p in enumerate(prices)
    ]

    async def _fake_get_prices(cfg, now):
        sensor._current_price = prices[0]
        sensor._current_price_unit = "SEK/kWh"
        sensor._price_reference = sum(prices) / len(prices)
        sensor._heps_intervals = ivs
        return prices, ["normal"] * len(prices), 15, 0

    sensor._get_prices = _fake_get_prices


def test_heps_preheat_off_never_preheats_and_brakes_with_direct_comfort_release(
    request, monkeypatch
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    # Variant 1: preheat OFF -> cheap window before expensive peak must stay normal
    _set_intervals(sensor, [0.5] * 8 + [5.0] * 8 + [1.0] * 16, clock[0])
    asyncio.run(sensor.async_update())
    attrs = sensor.extra_state_attributes
    assert attrs["control_strategy"] == "heps"
    assert attrs["heps_preheat_active"] is False
    assert attrs["heps_adaptive_active"] is False
    assert attrs["mode"] == MODE_PI

    # Expensive peak -> brakes proportionally; PI integral frozen
    _set_intervals(sensor, [5.0] * 8 + [1.0] * 16, clock[0])
    clock[0] += timedelta(minutes=1)
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    attrs = sensor.extra_state_attributes
    assert attrs["mode"] == MODE_BRAKING
    assert attrs["heps_reason"] == "economic_brake"
    assert attrs["heps_applied_strength"] > 0.0
    assert attrs["pi_i_term"] == 0.0

    # Drop to comfort_floor (21.0 - 1.5 = 19.5) -> immediate release (zero slew residue)
    # and PI integration resumes cleanly without gap!
    clock[0] += timedelta(minutes=1)
    states["sensor.indoor"].state = "19.5"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    attrs = sensor.extra_state_attributes
    assert attrs["mode"] == MODE_PI
    assert attrs["heps_reason"] == "comfort_floor"
    assert attrs["heps_applied_strength"] == 0.0
    assert attrs["pi_i_term"] > 0.0


def test_heps_preheat_on_preheats_clears_negative_integral_and_non_stacks(
    request, monkeypatch
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    _set_intervals(sensor, [0.5] * 4 + [5.0] * 8 + [1.0] * 16, clock[0])

    # Run 1: indoor=21.0 -> economic preheating
    asyncio.run(sensor.async_update())
    attrs = sensor.extra_state_attributes
    assert attrs["mode"] == MODE_PREHEAT
    assert attrs["heps_reason"] == "economic_preheat"
    assert attrs["heps_preheat_active"] is True
    assert attrs["preheat_boost_c"] > 0.0

    # Non-stacking check: when indoor drops to 19.8 (high positive pi_demand),
    # effective boost is reduced compared to indoor=21.0 at equal applied strength.
    boost_at_target = attrs["preheat_boost_c"]
    clock[0] += timedelta(minutes=1)
    states["sensor.indoor"].state = "19.8"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["preheat_boost_c"] < boost_at_target

    # Simulate stale negative PI integral from prior overshoot, then step into braking below target
    sensor._pi._integral = -3.0
    _set_intervals(sensor, [5.0] * 8 + [1.0] * 16, clock[0])
    states["sensor.indoor"].state = "20.5"
    for _ in range(5):
        clock[0] += timedelta(minutes=5)
        states["sensor.indoor"].last_reported = clock[0]
        states["sensor.outdoor"].last_reported = clock[0]
        asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_BRAKING
    assert sensor.extra_state_attributes["pi_i_term"] == 0.0


def test_heps_preheat_ceiling_and_safe_mode_clear_immediately(request, monkeypatch):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    _set_intervals(sensor, [0.5] * 4 + [5.0] * 8 + [1.0] * 16, clock[0])
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_PREHEAT

    # Hit preheat ceiling (21.0 + 0.7 = 21.7) -> immediate clear
    clock[0] += timedelta(minutes=1)
    states["sensor.indoor"].state = "21.8"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_PI
    assert sensor.extra_state_attributes["heps_reason"] == "preheat_ceiling"
    assert sensor.extra_state_attributes["heps_applied_strength"] == 0.0

    # Brake then enter safe_mode -> clears HEPS slew state immediately
    _set_intervals(sensor, [5.0] * 8 + [1.0] * 16, clock[0])
    clock[0] += timedelta(minutes=1)
    states["sensor.indoor"].state = "21.0"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_BRAKING

    clock[0] += timedelta(minutes=1)
    states["sensor.indoor"].state = "unavailable"
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_SAFE
    assert sensor._heps_applied == 0.0
    assert sensor._heps_last_t is None


def test_heps_preserves_adaptive_snapshots_without_running_adaptive(
    request, monkeypatch
):
    sensor, states, clock = _setup_heps(
        request, monkeypatch, preheat_on=False, adaptive_on=True
    )
    saved_rec = json.dumps({"version": 2, "context": "ctx", "history": [[100.0, 0.4]]})
    saved_exp = json.dumps({"version": 1, "context": "ctx2", "hours": []})
    sensor._recovery_snapshot = saved_rec
    sensor._experience_snapshot = saved_exp
    _set_intervals(sensor, [5.0] * 8 + [1.0] * 16, clock[0])

    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["heps_adaptive_active"] is False
    assert sensor._recovery_snapshot == saved_rec
    assert sensor._experience_snapshot == saved_exp


def test_savings_estimator_respects_shift_efficiency():
    est = SavingsEstimator()
    t0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    est.update(SavingsSample(t0, 10.0, 2.0, 1.5, 0.10, shift_efficiency=0.88))
    added = est.update(
        SavingsSample(
            t0 + timedelta(minutes=5), 10.0, 2.0, 1.5, 0.10, shift_efficiency=0.88
        )
    )
    # 5 min * 10 C * 0.10 kWh/C/h = 1/12 kWh; (2.0 - 1.5 / 0.88) / 12
    assert abs(added - ((2.0 - 1.5 / 0.88) / 12.0)) < 1e-6
