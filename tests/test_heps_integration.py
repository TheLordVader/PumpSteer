"""Integration tests for HEPS-v4 (with preheat OFF and ON) through PumpSteerSensor."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.const import CONTROL_STRATEGY_OPTION
from custom_components.pumpsteer.control import PIController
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
    sensor._heps_had_preheat = True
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


def test_heps_cross_sign_guards_always_precede_applied_state(request, monkeypatch):
    # 1. Active brake (+0.8) + comfort_floor + cheap preheat desired -> never keep positive brake
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    sensor._heps_applied = 0.8
    sensor._heps_last_t = clock[0] - timedelta(minutes=1)
    states["sensor.indoor"].state = "19.5"  # comfort_floor = 21.0 - 1.5 = 19.5
    _set_intervals(sensor, [0.4] * 4 + [5.0] * 4 + [1.5] * 16, clock[0])
    asyncio.run(sensor.async_update())
    attrs = sensor.extra_state_attributes
    assert attrs["heps_applied_strength"] <= 0.0
    assert attrs["mode"] != MODE_BRAKING
    assert attrs["heps_reason"] == "comfort_floor"

    # 2. Active preheat (-0.8) + preheat_ceiling + expensive brake desired -> never keep negative preheat
    sensor2, states2, clock2 = _setup_heps(request, monkeypatch, preheat_on=True)
    sensor2._heps_applied = -0.8
    sensor2._heps_last_t = clock2[0] - timedelta(minutes=1)
    states2["sensor.indoor"].state = "21.8"  # ceiling = 21.0 + 0.7 = 21.7
    _set_intervals(sensor2, [5.0] * 8 + [1.0] * 16, clock2[0])
    asyncio.run(sensor2.async_update())
    attrs2 = sensor2.extra_state_attributes
    assert attrs2["heps_applied_strength"] >= 0.0
    assert attrs2["mode"] != MODE_PREHEAT
    assert attrs2["heps_reason"] == "preheat_ceiling"

    # 3. Active preheat (-0.8) + preheat switch turned OFF + expensive brake desired -> never keep negative preheat
    sensor3, states3, clock3 = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor3._heps_applied = -0.8
    sensor3._heps_last_t = clock3[0] - timedelta(minutes=1)
    states3["sensor.indoor"].state = "21.0"
    _set_intervals(sensor3, [5.0] * 8 + [1.0] * 16, clock3[0])
    asyncio.run(sensor3.async_update())
    attrs3 = sensor3.extra_state_attributes
    assert attrs3["heps_applied_strength"] >= 0.0
    assert attrs3["mode"] != MODE_PREHEAT
    assert attrs3["heps_reason"] == "preheat_disabled"


def test_clear_negative_integral_scoped_to_prior_preheat_and_pi_preview_matches_clamp(
    request, monkeypatch
):
    # Without prior preheat, braking below target must preserve legitimate negative PI integral
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor._pi._integral = -2.0
    sensor._heps_had_preheat = False
    states["sensor.indoor"].state = "20.5"
    _set_intervals(sensor, [5.0] * 8 + [1.0] * 16, clock[0])
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_BRAKING
    assert sensor.extra_state_attributes["pi_i_term"] == -2.0

    # PIController.preview matches PIController.compute(braking_active=True) including output_clamp & kd
    pi = PIController()
    pi._integral = -1.5
    pi._last_error = 0.5
    pi._last_time = clock[0] - timedelta(minutes=5)
    prev = pi.preview(
        21.0, 14.0, 2.0, 1.0, clock[0], kp=2.4, ki=0.035, kd=0.5, output_clamp=12.0
    )
    comp = pi.compute(
        21.0,
        14.0,
        2.0,
        1.0,
        clock[0],
        braking_active=True,
        kp=2.4,
        ki=0.035,
        kd=0.5,
        output_clamp=12.0,
    )
    assert prev == comp


def test_heps_preheat_budget_accumulates_and_preheat_status_attributes(
    request, monkeypatch
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    # 2h rising cheap prices before 1h expensive block (budget = 60 min)
    prices = [0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1] + [5.0] * 4 + [1.5] * 16
    step = timedelta(minutes=15)
    t_start = clock[0]
    ivs = [
        PriceInterval(start=t_start + step * i, end=t_start + step * (i + 1), price=p)
        for i, p in enumerate(prices)
    ]

    preheat_minutes = 0.0
    desired_preheat_minutes = 0.0
    saw_budget_reached = False
    # Step 5 minutes at a time across the 2h cheap window
    for m in range(0, 120, 5):
        now = t_start + timedelta(minutes=m)
        clock[0] = now
        states["sensor.indoor"].last_reported = now
        states["sensor.outdoor"].last_reported = now
        slot_idx = m // 15

        async def _fake_get_prices(cfg, n, _idx=slot_idx):
            sensor._current_price = prices[_idx]
            sensor._current_price_unit = "SEK/kWh"
            sensor._price_reference = sum(prices) / len(prices)
            sensor._heps_intervals = ivs
            return prices, ["normal"] * len(prices), 15, _idx

        sensor._get_prices = _fake_get_prices
        asyncio.run(sensor.async_update())
        attrs = sensor.extra_state_attributes
        if attrs["heps_desired_strength"] < 0.0:
            desired_preheat_minutes += 5.0
        if attrs["mode"] == MODE_PREHEAT:
            preheat_minutes += 5.0
        if attrs["heps_reason"] == "preheat_budget_reached":
            saw_budget_reached = True

    # Planner stops requesting preheat at exact 60 min budget; ramp_out (15 min) tapers off smoothly
    assert desired_preheat_minutes <= 60.0
    assert preheat_minutes <= 75.0
    assert saw_budget_reached is True
    assert sensor.extra_state_attributes["heps_preheat_enabled"] is True

    # During braking with preheat switch ON: enabled=True, active=False
    _set_intervals(sensor, [5.0] * 8 + [1.0] * 16, clock[0] + timedelta(minutes=5))
    clock[0] += timedelta(minutes=5)
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    attrs = sensor.extra_state_attributes
    assert attrs["mode"] == MODE_BRAKING
    assert attrs["heps_preheat_enabled"] is True
    assert attrs["heps_preheat_active"] is False


def test_heps_resets_state_on_error_and_strategy_switch_preserving_base_restore(
    request, monkeypatch
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    sensor._heps_applied = 0.65
    sensor._heps_last_t = clock[0]
    sensor._heps_preheat_used_minutes = 30.0
    sensor._heps_had_preheat = True

    # Unexpected error during _do_update() must clear HEPS state
    monkeypatch.setattr(
        sensor, "_do_update", AsyncMock(side_effect=RuntimeError("boom"))
    )
    asyncio.run(sensor.async_update())
    assert sensor._heps_applied == 0.0
    assert sensor._heps_last_t is None
    assert sensor._heps_preheat_used_minutes == 0.0
    assert sensor._heps_had_preheat is False

    # Switching heps -> base -> heps resets HEPS and Base ramp state cleanly
    sensor2, states2, clock2 = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor2._heps_applied = 0.7
    sensor2._heps_last_t = clock2[0]
    sensor2._handle_strategy_transition("base", clock2[0])
    assert sensor2._control_strategy == "base"
    assert sensor2._heps_applied == 0.0
    assert sensor2._heps_last_t is None

    sensor2._brake_ramp = 0.9
    sensor2._was_braking_last_cycle = True
    sensor2._handle_strategy_transition("heps", clock2[0] + timedelta(minutes=1))
    assert sensor2._control_strategy == "heps"
    assert sensor2._brake_ramp == 0.0
    assert sensor2._was_braking_last_cycle is False

    # Base entry initialized with strategy='base' keeps restored _brake_ramp on first update
    base, states_b, clock_b = request.getfixturevalue("setup_sensor")
    base._config_entry.options[CONTROL_STRATEGY_OPTION] = "base"
    sensor_b = PumpSteerSensor(base.hass, base._config_entry)
    assert sensor_b._control_strategy == "base"
    sensor_b._brake_ramp = 0.5
    sensor_b._handle_strategy_transition("base", clock_b[0])
    assert sensor_b._brake_ramp == 0.5


def test_heps_savings_counterfactual_integration(request, monkeypatch):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    # recovery_hold scenario: current price 1.50 < c_ref_future (~2.1) but > recovery (0.40)
    prices = [1.50] * 4 + [0.40] * 8 + [2.80] * 24 + [2.20] * 12
    _set_intervals(sensor, prices, clock[0])
    states["sensor.indoor"].state = "21.3"

    for step in range(4):
        clock[0] += timedelta(minutes=5)
        for name in ("sensor.indoor", "sensor.outdoor"):
            states[name].last_reported = clock[0]
            states[name].last_changed = clock[0]
        asyncio.run(sensor.async_update())

    assert sensor._attributes["mode"] == "braking"
    assert sensor._attributes["heps_reason"] == "recovery_hold"
    # Counterfactual reference stored by HEPS must be recovery effective_price (< 1.0), NOT c_ref_future (> 1.8)
    assert sensor._heps_savings_reference_price is not None
    assert sensor._heps_savings_reference_price < 1.0
    assert sensor._price_reference > 1.8

    # Preheat ramp-out retention: during active preheat before an expensive 4.0 block,
    # then switching to flat 1.2 prices while ramping out (< 0.0), savings must retain 4.0 counterfactual.
    sensor2, states2, clock2 = _setup_heps(request, monkeypatch, preheat_on=True)
    preheat_prices = [0.40] * 8 + [4.00] * 8 + [1.20] * 16
    _set_intervals(sensor2, preheat_prices, clock2[0])
    states2["sensor.indoor"].state = "21.0"
    for _ in range(4):
        clock2[0] += timedelta(minutes=5)
        for name in ("sensor.indoor", "sensor.outdoor"):
            states2[name].last_reported = clock2[0]
            states2[name].last_changed = clock2[0]
        asyncio.run(sensor2.async_update())
    assert sensor2._attributes["mode"] == "preheating"
    assert abs(sensor2._heps_savings_reference_price - 4.0) < 0.05

    _set_intervals(sensor2, [1.20] * 32, clock2[0])
    clock2[0] += timedelta(minutes=1)
    for name in ("sensor.indoor", "sensor.outdoor"):
        states2[name].last_reported = clock2[0]
        states2[name].last_changed = clock2[0]
    asyncio.run(sensor2.async_update())
    assert sensor2._attributes["mode"] == "preheating"
    assert abs(sensor2._heps_savings_reference_price - 4.0) < 0.05


def test_base_default_and_zero_loss_roundtrip_across_strategy_switch(
    request, monkeypatch
):
    # New entries without explicit control_strategy default safely to Base
    base, states, clock = request.getfixturevalue("setup_sensor")
    clock[0] = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    states["sensor.indoor"].state = "20.5"
    states["sensor.outdoor"].state = "2.0"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    base._config_entry.options.update(
        {
            "aggressiveness": 3,
            "target_temperature": 21.0,
            "external_heat_sources": [
                {
                    "id": "src_1",
                    "name": "Braskamin",
                    "kind": "fireplace",
                    "temp_entity": "sensor.indoor",
                }
            ],
        }
    )
    s_default = PumpSteerSensor(base.hass, base._config_entry)
    monkeypatch.setattr(
        s_default, "_forecast_temps", AsyncMock(return_value=[2.0] * 24)
    )
    _set_intervals(s_default, [1.0] * 24, clock[0])
    assert s_default._control_strategy == "base"
    asyncio.run(s_default.async_update())
    assert s_default._attributes["control_strategy"] == "base"
    assert "heps_reason" not in s_default._attributes
    assert "external_heat_active" not in s_default._attributes

    # Switching HEPS -> Base -> HA restart -> HEPS preserves sources, profiles & clean_sessions
    s_default._external_heat.restore_profiles(
        {
            "src_1": {
                "source_id": "src_1",
                "source_kind": "fireplace",
                "episodes": 2,
                "typical_peak_c": 3.5,
                "typical_duration_min": 65.0,
                "spread_ratio": 0.4,
                "afterheat_half_life_min": 55.0,
            }
        }
    )
    t_s = datetime(2026, 12, 5, 22, 0, tzinfo=timezone.utc)
    s_default._thermal_model.start_validation_session(t_s, 20.0, 0.0)
    for m in range(1, 51):
        s_default._thermal_model.update_validation_session(
            t_s + timedelta(minutes=m), 20.0 - 0.5 * (m / 50.0), 0.0
        )
    assert (
        s_default._thermal_model.end_validation_session(
            t_s + timedelta(minutes=50), 19.5
        )
        is True
    )

    from homeassistant.helpers import restore_state

    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    dumped = s_default.extra_restore_state_data.as_dict()
    assert "src_1" in json.loads(dumped["thermal_model"]["external_heat_profiles_json"])

    reloaded = PumpSteerSensor(base.hass, base._config_entry)
    reloaded._config_entry.add_update_listener = lambda f: lambda: None

    async def _no_state():
        return None

    async def _extra():
        return SimpleNamespace(as_dict=lambda: dumped)

    reloaded.async_get_last_state = _no_state
    reloaded.async_get_last_extra_data = _extra
    reloaded.hass.is_running = False
    reloaded.hass.bus = SimpleNamespace(async_listen_once=lambda ev, cb: lambda: None)
    asyncio.run(reloaded.async_added_to_hass())
    reloaded.hass.is_running = True
    assert reloaded._thermal_model.clean_session_count == 1
    assert reloaded._external_heat.profiles["src_1"].afterheat_half_life_min == 55.0

    # Switch back to HEPS cleanly picks up persisted profiles & external_heat_sources
    monkeypatch.setattr(reloaded, "_forecast_temps", AsyncMock(return_value=[2.0] * 24))
    reloaded._config_entry.options["control_strategy"] = "heps"
    clock[0] += timedelta(minutes=5)
    for name in ("sensor.indoor", "sensor.outdoor"):
        states[name].last_reported = clock[0]
        states[name].last_changed = clock[0]
    reloaded._handle_strategy_transition("heps", clock[0])
    _set_intervals(reloaded, [1.5] * 24, clock[0])
    asyncio.run(reloaded.async_update())
    assert reloaded._attributes["control_strategy"] == "heps"
    assert reloaded._attributes["external_heat_sources_count"] == 1
    assert "src_1" in reloaded._attributes["external_heat_sensor_health"]


def test_restore_hygiene_keeps_profiles_and_sessions_out_of_attributes(request):
    """Restore blobs live in ExtraStoredData and never leak into state attributes."""
    base, states, clock = request.getfixturevalue("setup_sensor")
    clock[0] = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    sensor = PumpSteerSensor(base.hass, base._config_entry)
    sensor._external_heat.restore_profiles(
        {
            "stove_a": {
                "source_id": "stove_a",
                "source_kind": "fireplace",
                "episodes": 3,
                "typical_peak_c": 4.2,
                "typical_duration_min": 75.0,
                "spread_ratio": 0.45,
                "afterheat_half_life_min": 62.0,
            }
        }
    )
    t_s = datetime(2026, 12, 5, 22, 0, tzinfo=timezone.utc)
    sensor._thermal_model.start_validation_session(t_s, 20.0, 0.0)
    for m in range(1, 51):
        sensor._thermal_model.update_validation_session(
            t_s + timedelta(minutes=m), 20.0 - 0.6 * (m / 50.0), 0.0
        )
    assert (
        sensor._thermal_model.end_validation_session(t_s + timedelta(minutes=50), 19.4)
        is True
    )

    dumped = sensor.extra_restore_state_data.as_dict()
    thermal_dump = dumped["thermal_model"]
    assert "external_heat_profiles_json" in thermal_dump
    assert "thermal_clean_sessions_json" in thermal_dump

    reloaded = PumpSteerSensor(base.hass, base._config_entry)
    reloaded._config_entry.add_update_listener = lambda f: lambda: None

    async def _last_state():
        return SimpleNamespace(
            state="20.1",
            attributes={
                "external_heat_profiles_json": thermal_dump[
                    "external_heat_profiles_json"
                ],
                "thermal_clean_sessions_json": thermal_dump[
                    "thermal_clean_sessions_json"
                ],
                "thermal_k_valid": True,
            },
        )

    async def _extra():
        return SimpleNamespace(as_dict=lambda: dumped)

    reloaded.async_get_last_state = _last_state
    reloaded.async_get_last_extra_data = _extra
    reloaded.hass.is_running = False
    reloaded.hass.bus = SimpleNamespace(async_listen_once=lambda ev, cb: lambda: None)
    asyncio.run(reloaded.async_added_to_hass())

    assert "stove_a" in reloaded._external_heat.profiles
    assert reloaded._external_heat.profiles["stove_a"].afterheat_half_life_min == 62.0
    assert reloaded._thermal_model.clean_session_count == 1
    attrs = reloaded.extra_state_attributes
    assert "external_heat_profiles_json" not in attrs
    assert "thermal_clean_sessions_json" not in attrs


def test_heps_ramp_out_tail_does_not_hijack_subsequent_short_spike(
    request, monkeypatch
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    prices = [0.85, 0.85, 0.45, 0.68, 0.45, 0.45] + [0.45] * 8 + [1.20] * 18
    step = timedelta(minutes=15)
    t_start = clock[0]
    ivs = [
        PriceInterval(start=t_start + step * i, end=t_start + step * (i + 1), price=p)
        for i, p in enumerate(prices)
    ]

    def _set_slot(idx):
        async def _fake(cfg, n, _i=idx):
            sensor._current_price = prices[_i]
            sensor._current_price_unit = "SEK/kWh"
            sensor._price_reference = sum(prices) / len(prices)
            sensor._heps_intervals = ivs[_i:]
            return prices, ["normal"] * len(prices), 15, _i

        sensor._get_prices = _fake

    for m, slot in ((0, 0), (5, 0), (16, 1)):
        clock[0] = t_start + timedelta(minutes=m)
        states["sensor.indoor"].last_reported = clock[0]
        states["sensor.outdoor"].last_reported = clock[0]
        _set_slot(slot)
        asyncio.run(sensor.async_update())
        assert sensor._attributes["mode"] == MODE_BRAKING
        assert sensor._heps_actively_braking is True

    clock[0] = t_start + timedelta(minutes=31)
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    _set_slot(2)
    asyncio.run(sensor.async_update())
    assert sensor._heps_applied > 0.0
    assert sensor._heps_actively_braking is False

    clock[0] = t_start + timedelta(minutes=46)
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    _set_slot(3)
    asyncio.run(sensor.async_update())
    assert sensor._attributes["heps_desired_strength"] == 0.0
    assert sensor._attributes["heps_reason"] == "short_spike"


def test_upgrade_parity_default_optins_preserve_beta2_behavior(request, monkeypatch):
    """Upgrading an active control_strategy=heps entry preserves 3.1.0-beta.2 behavior unless opted in."""
    from datetime import datetime, timedelta, timezone

    # Upgraded installation: control_strategy=heps, no opt-ins, but valid learned tau, solar & active fireplace
    upg, s_u, c_u = _setup_heps(request, monkeypatch, preheat_on=True)
    ref, s_r, c_r = _setup_heps(request, monkeypatch, preheat_on=True)

    # Identical forecast + weather lat/lon on HA config for upgraded sensor
    upg.hass.config = SimpleNamespace(latitude=59.3, longitude=18.0)
    upg._config_entry.options.update(
        {
            "house_inertia": 2.0,
            "external_heat_sources": [
                {
                    "id": "kamin",
                    "name": "Kamin",
                    "kind": "fireplace",
                    "temp_entity": "sensor.kok",
                }
            ],
        }
    )
    ref._config_entry.options.update({"house_inertia": 2.0})
    s_u["sensor.kok"] = SimpleNamespace(
        state="26.0",
        attributes={"unit_of_measurement": "°C"},
        last_reported=c_u[0],
        last_updated=c_u[0],
        last_changed=c_u[0],
    )

    # Seed valid learned tau=70h ONLY on upgraded sensor
    t_seed = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)
    upg._thermal_model.set_prior_tau_hours(40.0)
    for d in range(4):
        ts = t_seed + timedelta(days=d)
        upg._thermal_model.start_validation_session(ts, 20.0, 0.0, solar_wm2=0.0)
        for m in range(1, 91):
            val = 20.0 - (20.0 / 70.0) * (m / 60.0)
            upg._thermal_model.update_validation_session(
                ts + timedelta(minutes=m), val, 0.0, solar_wm2=0.0
            )
        assert (
            upg._thermal_model.end_validation_session(
                ts + timedelta(minutes=90), 20.0 - 1.5 * (20.0 / 70.0)
            )
            is True
        )
    assert upg._thermal_model.tau_valid is True

    # Run identical overheating / preheat scenario on both
    prices = [0.40] * 4 + [4.00] * 8 + [1.20] * 16
    for sensor_i, st_i, clk_i in ((upg, s_u, c_u), (ref, s_r, c_r)):
        st_i["sensor.indoor"].state = "22.2"
        sensor_i._pi._integral = -1.8
        sensor_i._pi._last_time = clk_i[0] - timedelta(minutes=5)
        _set_intervals(sensor_i, prices, clk_i[0])
        asyncio.run(sensor_i.async_update())

    au = upg.extra_state_attributes
    ar = ref.extra_state_attributes
    assert upg.state == ref.state
    assert au["mode"] == ar["mode"]
    assert au["pi_i_term"] == ar["pi_i_term"]
    assert au["heps_desired_strength"] == ar["heps_desired_strength"]
    assert au["heps_applied_strength"] == ar["heps_applied_strength"]
    assert au["heps_tau_active_hours"] == ar["heps_tau_prior_hours"]
    assert au["heps_solar_gain_c_now"] == 0.0
    assert au["heps_thermal_coupling_enabled"] is False
    assert au["heps_solar_planning_enabled"] is False
    assert au["heps_external_heat_control_enabled"] is False
    # Observation/learning stage stays visible without influencing control
    assert au["heps_thermal_stage"] == "learning"


def test_implicit_heps_is_restored_before_first_control_cycle(request):
    base, _, _ = request.getfixturevalue("setup_sensor")
    entry = base._config_entry
    entry.options.pop("control_strategy", None)
    entry.add_update_listener = lambda callback: lambda: None

    def update_entry(target, *, options):
        target.options = options

    base.hass.config_entries = SimpleNamespace(async_update_entry=update_entry)
    base.hass.is_running = False
    base.hass.bus = SimpleNamespace(async_listen_once=lambda *args: lambda: None)
    for explicit, expected in ((None, "heps"), ("base", "base")):
        if explicit:
            entry.options["control_strategy"] = explicit
        sensor = PumpSteerSensor(base.hass, entry)
        sensor.async_get_last_state = AsyncMock(
            return_value=SimpleNamespace(
                state="0", attributes={"control_strategy": "heps"}
            )
        )
        asyncio.run(sensor.async_added_to_hass())
        assert entry.options["control_strategy"] == sensor._control_strategy == expected


def test_snow_covered_solar_sensor_cannot_hide_forecast_sun(request):
    sensor, states, _ = request.getfixturevalue("setup_sensor")
    now = datetime(2026, 3, 21, 11, tzinfo=timezone.utc)
    sensor.hass.config = SimpleNamespace(latitude=59, longitude=18)
    sensor._last_forecast_points = [SimpleNamespace(timestamp=now, cloud_coverage=0)]
    states["sensor.sun"] = SimpleNamespace(
        state="0", attributes={"unit_of_measurement": "W/m²"}, last_reported=now
    )
    expected, guard = sensor._current_solar_wm2({}, now)
    assert guard == expected and guard > 150
    cfg = {"solar_radiation_entity": "sensor.sun"}
    assert sensor._current_solar_wm2(cfg, now) == (0, guard)
    states["sensor.sun"].last_reported -= timedelta(hours=2)
    assert sensor._current_solar_wm2(cfg, now) == (expected, guard)
    states["sensor.sun"].last_reported = now
    sensor._last_forecast_points = []
    assert sensor._current_solar_wm2(cfg, now) == (0, None)


def test_heps_frozen_forecasts_are_passive_through_comfort_release(
    request, monkeypatch
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor._thermal_model.restore_k(0.01)
    _set_intervals(sensor, [5.0] * 12 + [1.0] * 16, clock[0])

    def advance(temp):
        clock[0] += timedelta(minutes=1)
        states["sensor.indoor"].state = str(temp)
        for key in ("sensor.indoor", "sensor.outdoor"):
            states[key].last_reported = clock[0]
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    for _ in range(25):
        a = advance(21)
    assert a["mode"] == MODE_BRAKING
    assert a["thermal_shadow"]["60"]["predicted_indoor_c"] == 20.81
    for _ in range(60):
        a = advance(20.9)
    assert a["thermal_shadow"]["60"]["completed"] == 1
    assert a["thermal_shadow"]["60"]["actual_c"] == 0.1
    a = advance(19.5)
    assert a["mode"] == MODE_PI
    assert a["thermal_shadow"]["120"]["reason"] == "comfort_floor"


def test_preheat_tapers_before_peak_even_with_poll_gap(request, monkeypatch):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    sensor._config_entry.options.update(
        ohmigo_interval_minutes=5, modbus_interval_minutes=5
    )
    start = clock[0]
    prices = [0.5] * 8 + [5.0] * 8 + [1.0] * 20

    def cycle(m):
        clock[0] = start + timedelta(minutes=m)
        for k in ("indoor", "outdoor"):
            states["sensor." + k].last_reported = clock[0]
        _set_intervals(
            sensor, prices[m // 15 :], start + timedelta(minutes=m // 15 * 15)
        )
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    for m in range(0, 100, 5):
        peak = cycle(m)["preheat_boost_c"]
    assert 0 < cycle(110)["preheat_boost_c"] < peak
    assert cycle(115)["price_offset_c"] == 0
    assert cycle(120)["mode"] == MODE_BRAKING
    # Unannounced earlier peak cannot carry a negative output across zero.
    sensor._heps_applied = -1
    assert cycle(121)["price_offset_c"] >= 0


def test_revised_peak_uses_current_deadline_and_preserves_only_overlapping_budget(
    request, monkeypatch
):
    s, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    t0 = clock[0]

    def run(m, cheap, high):
        now = clock[0] = t0 + timedelta(minutes=m)
        for k in ("indoor", "outdoor"):
            states["sensor." + k].last_reported = now
        _set_intervals(
            s,
            [0.4] * cheap + [5.0] * high + [1.5] * 24,
            t0 + timedelta(minutes=m // 15 * 15),
        )
        asyncio.run(s.async_update())
        return s.extra_state_attributes

    assert run(0, 8, 8)["preheat_boost_c"] > 0
    # 12-14 becomes 12:30-14:30. Old deadline has passed.
    assert run(120, 2, 8)["preheat_boost_c"] > 0
    assert s._heps_preheat_used_minutes > 0
    # Now 15-17 is the only future peak.
    assert run(180, 8, 8)["preheat_boost_c"] > 0
    assert s._heps_preheat_used_minutes == 0
    assert s._heps_preheat_block_start == t0 + timedelta(hours=5)
    assert run(299, 1, 8)["preheat_boost_c"] == 0
    assert run(300, 0, 8)["preheat_boost_c"] == 0


def test_restart_does_not_buy_a_second_preheat_budget(request, monkeypatch):
    from homeassistant.helpers import restore_state

    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    s, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    t0 = clock[0]
    prices = [0.4 + i / 10 for i in range(8)] + [5.0] * 4 + [1.5] * 16

    def cycle(sensor, minute):
        now = clock[0] = t0 + timedelta(minutes=minute)
        for key in ("sensor.indoor", "sensor.outdoor"):
            states[key].last_reported = now
        slot = minute // 15
        _set_intervals(sensor, prices[slot:], t0 + timedelta(minutes=15 * slot))
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    for minute in range(0, 76, 5):
        attrs = cycle(s, minute)
    assert attrs["heps_reason"] == "preheat_budget_reached"
    saved = json.loads(json.dumps(s.extra_restore_state_data.as_dict()))

    def restart(data):
        new, _, _ = _setup_heps(request, monkeypatch, preheat_on=True)
        clock[0] = t0 + timedelta(minutes=76)
        new._config_entry.add_update_listener = lambda f: lambda: None
        new.async_get_last_state = AsyncMock(return_value=None)
        new.async_get_last_extra_data = AsyncMock(
            return_value=SimpleNamespace(as_dict=lambda: data)
        )
        new.hass.is_running = False
        new.hass.bus = SimpleNamespace(async_listen_once=lambda ev, cb: lambda: None)
        asyncio.run(new.async_added_to_hass())
        new.hass.is_running = True
        assert new._heps_applied == 0
        return new

    new = restart(saved)
    assert cycle(new, 77)["heps_reason"] == "preheat_budget_reached"
    assert new._heps_preheat_used_minutes == s._heps_preheat_used_minutes
    # A shorter saved budget can still qualify against the current prices.
    partial = restart({**saved, "heps_used_minutes": 5})
    assert cycle(partial, 77)["heps_desired_strength"] < 0
    assert partial._heps_preheat_used_minutes == 5

    # A different future peak has its own budget.
    separate = restart(
        {
            **saved,
            "heps_peak_start": (t0 + timedelta(hours=4)).isoformat(),
            "heps_peak_end": (t0 + timedelta(hours=5)).isoformat(),
        }
    )
    assert cycle(separate, 77)["heps_desired_strength"] < 0
    assert separate._heps_preheat_used_minutes == 0

    for bad in (
        {
            "heps_peak_start": t0.isoformat(),
            "heps_peak_end": (t0 + timedelta(hours=1)).isoformat(),
        },
        {"heps_used_minutes": "nan"},
        {"heps_peak_end": "invalid"},
        {"heps_peak_start": saved["heps_peak_end"]},
    ):
        assert restart({**saved, **bad})._heps_preheat_used_minutes == 0


def test_restart_brake_requires_new_price_and_comfort(request, monkeypatch):
    _brake_recovery(request, monkeypatch, False)


def test_restart_brake_after_partial_coverage(request, monkeypatch):
    _brake_recovery(request, monkeypatch, True)


def _brake_recovery(request, monkeypatch, staggered):
    from homeassistant.helpers import restore_state
    from test_adaptive_storage import boot

    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    if staggered:
        sensor._config_entry.options["indoor_temp_entity_2"] = "sensor.second"
        states["sensor.second"] = SimpleNamespace(
            state="21", attributes={}, last_reported=clock[0]
        )
    high = [5.0] * 8 + [1.0] * 16
    for _ in range(6):
        clock[0] += timedelta(minutes=1)
        for key in ("sensor.indoor", "sensor.outdoor"):
            states[key].last_reported = clock[0]
        _set_intervals(sensor, high, clock[0])
        asyncio.run(sensor.async_update())
    saved = json.loads(json.dumps(sensor.extra_restore_state_data.as_dict()))
    assert saved["heps_brake"] > 0.15
    for prices, indoor, resume in [
        (high, 21, True),
        ([1] * 24, 21, False),
        (high, 18, False),
    ]:
        new = PumpSteerSensor(sensor.hass, sensor._config_entry)
        boot(new, monkeypatch, saved)
        assert not new._heps_applied
        clock[0] += timedelta(minutes=1)
        if staggered:
            states["sensor.second"].state = "unavailable"
            states["sensor.indoor"].state = "21"
            _set_intervals(new, [1.0] * 24, clock[0])
            asyncio.run(new.async_update())
            assert (
                new.extra_restore_state_data.as_dict()["heps_brake"]
                == saved["heps_brake"]
            )
            clock[0] += timedelta(seconds=30)
            states["sensor.second"].state = str(indoor)
            states["sensor.second"].last_reported = clock[0]
        states["sensor.indoor"].state = str(indoor)
        for key in ("sensor.indoor", "sensor.outdoor"):
            states[key].last_reported = clock[0]
        _set_intervals(new, prices, clock[0])
        asyncio.run(new.async_update())
        if resume:
            assert new._heps_applied >= saved["heps_brake"]
        else:
            assert new._heps_applied == 0


def _restart_rooms(request, monkeypatch, limit=None):
    from homeassistant.helpers import restore_state
    from test_adaptive_storage import boot

    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    entry = sensor._config_entry
    if limit is not None:
        entry.options["max_simulated_outdoor_temperature"] = limit
    entry.options.update(
        target_temperature=18.0,
        ohmigo_interval_minutes=5,
        indoor_temp_entity_2="sensor.b",
        indoor_temp_entity_3="sensor.c",
        indoor_temp_weight_1=60,
        indoor_temp_weight_2=30,
        indoor_temp_weight_3=10,
    )
    states["number.ohmigo_test"].attributes = {
        "unit_of_measurement": "°C",
        "step": 0.1,
        "min": -40,
        "max": 40,
    }
    rooms = ("sensor.indoor", "sensor.b", "sensor.c")

    def cycle(seconds, count):
        clock[0] += timedelta(seconds=seconds)
        for i, k in enumerate(rooms):
            states[k] = SimpleNamespace(
                state="18.4" if i < count else "unavailable",
                attributes={},
                last_reported=clock[0],
            )
        states["sensor.outdoor"].state = "2.4"
        states["sensor.outdoor"].last_reported = clock[0]
        _set_intervals(sensor, [1.5] * 32, clock[0])
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    def restart():
        nonlocal sensor
        saved = json.loads(json.dumps(sensor.extra_restore_state_data.as_dict()))
        sensor = PumpSteerSensor(sensor.hass, entry)
        boot(sensor, monkeypatch, saved)
        sensor.hass.services.calls.clear()
        return sensor

    sensor._pi.restore_integral(-6)
    assert cycle(0, 3)["pi_i_term"] == -6
    return restart(), cycle, restart


def test_staggered_restart_rejoins_saved_pi_and_receiver(request, monkeypatch):
    for count, expected in [(3, [9.4]), (0, [2.4, 9.4]), (2, [3.4, 9.4])]:
        sensor, cycle, _ = _restart_rooms(request, monkeypatch)
        first = cycle(10, count)
        second = cycle(30, 3)

        def writes():
            return [
                data["value"]
                for domain, _, data in sensor.hass.services.calls
                if domain == "number"
            ]

        assert writes() == expected
        assert not any(d == "test_output" for d, _, _ in sensor.hass.services.calls)
        if count == 2:
            assert first["mode"] == MODE_PI
        assert second["pi_i_term"] == -6
        assert second["fake_outdoor_temperature"] == 9.4
        later = cycle(270, 3)
        assert later["pi_i_term"] == -6
        assert writes() == expected + ([9.4] if count == 3 else [])


def test_partial_restart_then_reload_before_complete(request, monkeypatch):
    _, cycle, restart = _restart_rooms(request, monkeypatch)
    cycle(10, 1)
    restart()
    cycle(10, 2)
    assert cycle(10, 3)["pi_i_term"] == -6


def test_partial_restart_preserves_age_across_reload_and_expires(request, monkeypatch):
    sensor, cycle, restart = _restart_rooms(request, monkeypatch)
    original = sensor.extra_restore_state_data.as_dict()
    for _ in range(5):
        attrs = cycle(300, 2)
        assert attrs["mode"] == MODE_PI and -1 < attrs["pi_i_term"] < 0
    data = sensor.extra_restore_state_data.as_dict()
    assert data["last_control_t"] == original["last_control_t"]
    assert data["pi_integral"] == -6
    sensor = restart()
    cycle(60, 2)
    assert cycle(300, 3)["pi_i_term"] > -1


def test_partial_restart_rechecks_basis(request, monkeypatch):
    sensor, cycle, restart = _restart_rooms(request, monkeypatch)
    cycle(10, 2)
    sensor = restart()
    sensor._config_entry.options["target_temperature"] = 19
    assert cycle(30, 3)["pi_i_term"] > 0
    sensor._config_entry.options["target_temperature"] = 18
    assert cycle(30, 3)["pi_i_term"] > -1


def test_recovery_retries_failed_write_without_replaying_old_value(
    request, monkeypatch
):
    sensor, cycle, _ = _restart_rooms(request, monkeypatch)
    cycle(10, 0)
    service = sensor.hass.services
    original = service.async_call
    service.async_call = AsyncMock(side_effect=RuntimeError("delivery failed"))
    cycle(30, 3)
    service.async_call = original
    sensor._config_entry.options["target_temperature"] = 19
    current = cycle(30, 3)
    cycle(30, 3)
    numbers = [d["value"] for domain, _, d in service.calls if domain == "number"]
    assert numbers == [2.4, current["fake_outdoor_temperature"]]
    assert numbers[-1] != 9.4


def test_ceiling_on_staggered_restart(request, monkeypatch):
    for limit in (7.5, 15, 25):
        sensor, cycle, _ = _restart_rooms(request, monkeypatch, limit)
        cycle(10, 2)
        attrs = cycle(30, 3)
        assert attrs["pi_i_term"] == -6
        assert attrs["fake_outdoor_temperature"] == min(9.4, limit)
        assert attrs["signal_limited"] == (limit < 9.4)
        assert [
            d["value"] for k, _, d in sensor.hass.services.calls if k == "number"
        ] == [3.4, min(9.4, limit)]


def test_ceiling_binds_both_paths_and_releases(request, monkeypatch):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor._config_entry.options["max_simulated_outdoor_temperature"] = 2.5
    samples = []
    monkeypatch.setattr(
        sensor, "_send_savings_sample", lambda now, value, **kw: samples.append(value)
    )

    def tick():
        clock[0] += timedelta(minutes=1)
        for key in ("sensor.indoor", "sensor.outdoor"):
            states[key].last_reported = clock[0]
        _set_intervals(sensor, [5.0] * 8 + [1.0] * 16, clock[0])
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    for _ in range(10):
        attrs = tick()
    assert attrs["signal_limited"] and attrs["mode"] == MODE_BRAKING
    assert {k: d["value"] for k, _, d in sensor.hass.services.calls} == {
        "number": 2.5,
        "test_output": 2.5,
    }
    assert samples[-1] == attrs["price_offset_c"] == 0.5
    assert 0 < attrs["heps_applied_strength"] < sensor._heps_applied
    states["sensor.indoor"].state = "22"
    attrs = tick()
    assert attrs["mode"] == MODE_PI
    assert attrs["heps_applied_strength"] == samples[-1] == 0
    states["sensor.indoor"].state = "19"
    assert tick()["fake_outdoor_temperature"] < 2.5
    states["sensor.outdoor"].state = "26"
    assert tick()["mode"] == "summer_mode"
    assert sensor.state == 26
    states["sensor.indoor"].state = "unavailable"
    states["sensor.outdoor"].state = "12"
    assert tick()["mode"] == MODE_SAFE
    assert sensor.state == 12
    assert sensor.hass.services.calls[-1][2]["value"] == 12
