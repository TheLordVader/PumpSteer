"""Focused tests for 3.6.0-beta.1 two-tier comfort bounds, preheating, and PI unwind."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from test_heps_integration import _set_intervals, _setup_heps
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.const import STRATEGY_BASE
from custom_components.pumpsteer.control import PIController
from custom_components.pumpsteer.price_planner import PriceInterval, plan_heps_step
from custom_components.pumpsteer.sensor import MODE_BRAKING, MODE_PREHEAT
from custom_components.pumpsteer.settings import resolve_comfort_band


def _comfort_options() -> dict:
    return {
        "target_temperature": 18.0,
        "eco_setback_c": 0.5,
        "max_comfort_drop_c": 1.0,
        "max_preheat_rise_c": 1.5,
        "aggressiveness": 3,
    }


def test_resolve_comfort_band_follows_target_and_holiday():
    cfg = _comfort_options()
    assert resolve_comfort_band(cfg, 18.0, 3) == (17.5, 17.0, 19.5, 1.5, True)
    # Relative shift when target drops to 15.0 (e.g. Holiday Mode)
    assert resolve_comfort_band(cfg, 15.0, 3) == (14.5, 14.0, 16.5, 1.5, True)
    # Aggressiveness 0 collapses band to target
    assert resolve_comfort_band(cfg, 18.0, 0) == (18.0, 18.0, 18.0, 0.0, False)


def test_two_tier_braking_eco_floor_vs_extreme_spike(request, monkeypatch):
    # Ordinary spread: ~1.60 vs ~1.00 -> brakes at 18.0, releases at eco_floor 17.5
    s1, st1, clk1 = _setup_heps(request, monkeypatch, preheat_on=False)
    s1._config_entry.options.update(_comfort_options())
    st1["sensor.indoor"].state = "17.4"
    _set_intervals(s1, [1.60] * 8 + [1.00] * 24, clk1[0])
    asyncio.run(s1.async_update())
    a1 = s1.extra_state_attributes
    assert a1["eco_floor_c"] == 17.5
    assert a1["comfort_floor_c"] == 17.0
    assert a1["active_comfort_floor_c"] == 17.5
    assert a1["mode"] != MODE_BRAKING
    assert a1["heps_reason"] == "eco_floor"

    # Moderate peak (2.00 vs 1.20 -> <2.0x c_ref) still protects eco_floor 17.5
    s1m, st1m, clk1m = _setup_heps(request, monkeypatch, preheat_on=False)
    s1m._config_entry.options.update(_comfort_options())
    st1m["sensor.indoor"].state = "17.4"
    _set_intervals(s1m, [2.00] * 8 + [1.20] * 24, clk1m[0])
    asyncio.run(s1m.async_update())
    assert s1m.extra_state_attributes["active_comfort_floor_c"] == 17.5
    assert s1m.extra_state_attributes["heps_reason"] == "eco_floor"

    # Extreme spike: c0=3.50 vs 1.00 future (gain_ratio >= 0.45, c0 >= 2.0*c_ref, save >= 1.50)
    s2, st2, clk2 = _setup_heps(request, monkeypatch, preheat_on=False)
    s2._config_entry.options.update(_comfort_options())
    st2["sensor.indoor"].state = "17.4"
    _set_intervals(s2, [3.50] * 8 + [1.00] * 24, clk2[0])
    asyncio.run(s2.async_update())
    a2 = s2.extra_state_attributes
    assert a2["active_comfort_floor_c"] == 17.5
    assert a2["mode"] != MODE_BRAKING
    assert a2["heps_reason"] == "eco_floor"

    # At hard floor 17.0, even extreme spike releases with comfort_floor
    clk2[0] += timedelta(minutes=5)
    st2["sensor.indoor"].state = "17.0"
    st2["sensor.indoor"].last_reported = clk2[0]
    st2["sensor.outdoor"].last_reported = clk2[0]
    asyncio.run(s2.async_update())
    a2_floor = s2.extra_state_attributes
    assert a2_floor["mode"] != MODE_BRAKING
    assert a2_floor["heps_reason"] == "comfort_floor"


def test_target_based_preheat_clears_negative_i_tapers_and_non_stacks(
    request, monkeypatch
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    sensor._config_entry.options.update(_comfort_options())
    states["sensor.outdoor"].state = "2.0"
    states["sensor.indoor"].state = "18.0"
    sensor._pi._integral = -6.0
    sensor._pi._last_time = clock[0] - timedelta(minutes=5)
    _set_intervals(sensor, [0.25] * 6 + [2.50] * 8 + [1.00] * 20, clock[0])

    # Starts charging from 18.0, clears stale I=-6.0, pushes fake_temp < outdoor
    asyncio.run(sensor.async_update())
    a0 = sensor.extra_state_attributes
    assert a0["mode"] == MODE_PREHEAT
    assert a0["pi_i_term"] == 0.0
    assert a0["preheat_ceiling_c"] == 19.5
    assert float(sensor.state) < 2.0
    boost_at_target = a0["preheat_boost_c"]
    assert boost_at_target > 0.0

    # Taper smoothly as indoor nears 19.5
    clock[0] += timedelta(minutes=5)
    states["sensor.indoor"].state = "19.1"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    a_mid = sensor.extra_state_attributes
    assert 0.0 < a_mid["preheat_boost_c"] < boost_at_target

    # Stops cleanly at 19.5 ceiling
    clock[0] += timedelta(minutes=5)
    states["sensor.indoor"].state = "19.5"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    a_ceil = sensor.extra_state_attributes
    assert a_ceil["mode"] != MODE_PREHEAT
    assert a_ceil["preheat_boost_c"] == 0.0

    # Non-stacking when indoor < target: P-deficit replaces redundant boost
    clock[0] += timedelta(minutes=5)
    states["sensor.indoor"].state = "16.8"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["preheat_boost_c"] < boost_at_target


def test_preheat_margin_rejects_low_spread_and_suppresses_on_fire_or_sun():
    t0 = datetime(2026, 12, 20, 4, 0, tzinfo=UTC)

    def _ivs(prices, outdoor=2.0, solar=0.0):
        return [
            PriceInterval(
                t0 + timedelta(minutes=15 * i),
                t0 + timedelta(minutes=15 * (i + 1)),
                p,
                outdoor_temp=outdoor,
                solar_wm2=solar,
            )
            for i, p in enumerate(prices)
        ]

    # Low excl-tax spread (0.25 -> 0.47 SEK/kWh) must NOT preheat
    low = plan_heps_step(
        _ivs([0.25] * 6 + [0.47] * 8 + [0.35] * 24),
        t0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
    )
    assert low.action == "normal"

    # High spread (0.25 -> 2.50 SEK/kWh) DOES preheat
    high_ivs = _ivs([0.25] * 6 + [2.50] * 8 + [0.90] * 24)
    high = plan_heps_step(
        high_ivs,
        t0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
    )
    assert high.action == "preheating"

    # Active fireplace suppresses preheat
    fire = plan_heps_step(
        high_ivs,
        t0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
        external_heat_active=True,
    )
    assert fire.action == "normal"

    # Warm sunny forecast during the expensive block suppresses preheat
    sunny_ivs = _ivs([0.25] * 6 + [2.50] * 8 + [0.90] * 24, outdoor=14.0, solar=600.0)
    sunny = plan_heps_step(
        sunny_ivs,
        t0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
    )
    assert sunny.action == "normal"


def test_pi_negative_unwind_heps_vs_mild_vs_base(request, monkeypatch):
    t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)

    # Unit level: mild steady-state I=-0.8 uses 1.0x; deep I=-4.0 unwinds 2.5x toward target
    mild = PIController()
    mild.restore_integral(-0.8)
    mild.compute(18.0, 17.5, 2.0, 3, t0)
    mild.compute(18.0, 17.5, 2.0, 3, t0 + timedelta(minutes=10))

    mild_fast = PIController()
    mild_fast.restore_integral(-0.8)
    mild_fast.compute(18.0, 17.5, 2.0, 3, t0, neg_unwind_gain=2.5, unwind_target=-1.5)
    mild_fast.compute(
        18.0,
        17.5,
        2.0,
        3,
        t0 + timedelta(minutes=10),
        neg_unwind_gain=2.5,
        unwind_target=-1.5,
    )
    assert mild_fast._integral == pytest.approx(mild._integral)

    deep_normal = PIController()
    deep_normal.restore_integral(-4.0)
    deep_normal.compute(18.0, 17.5, 2.0, 3, t0)
    deep_normal.compute(18.0, 17.5, 2.0, 3, t0 + timedelta(minutes=10))

    deep_fast = PIController()
    deep_fast.restore_integral(-4.0)
    deep_fast.compute(18.0, 17.5, 2.0, 3, t0, neg_unwind_gain=2.5, unwind_target=-1.5)
    deep_fast.compute(
        18.0,
        17.5,
        2.0,
        3,
        t0 + timedelta(minutes=10),
        neg_unwind_gain=2.5,
        unwind_target=-1.5,
    )
    assert deep_fast._integral > deep_normal._integral

    # Integration level: HEPS unwinds faster than Base at identical I=-4.0
    # (run sequentially because _setup_heps shares the fixture config_entry).
    heps_s, heps_st, heps_clk = _setup_heps(request, monkeypatch, preheat_on=False)
    heps_s._config_entry.options["target_temperature"] = 18.0
    heps_st["sensor.indoor"].state = "17.5"
    heps_st["sensor.outdoor"].state = "2.0"
    heps_s._pi.restore_integral(-4.0)
    heps_s._pi._last_time = heps_clk[0] - timedelta(minutes=10)
    _set_intervals(heps_s, [1.2] * 24, heps_clk[0])
    asyncio.run(heps_s.async_update())
    heps_integral = heps_s._pi._integral

    base_s, base_st, base_clk = _setup_heps(request, monkeypatch, preheat_on=False)
    base_s._control_strategy = STRATEGY_BASE
    base_s._config_entry.options["control_strategy"] = STRATEGY_BASE
    base_s._config_entry.options["target_temperature"] = 18.0
    base_st["sensor.indoor"].state = "17.5"
    base_st["sensor.outdoor"].state = "2.0"
    base_s._pi.restore_integral(-4.0)
    base_s._pi._last_time = base_clk[0] - timedelta(minutes=10)
    _set_intervals(base_s, [1.2] * 24, base_clk[0])
    asyncio.run(base_s.async_update())
    base_integral = base_s._pi._integral

    assert heps_integral > base_integral


def test_steady_integral_baseline_prevents_unwind_on_biased_curve(request, monkeypatch):
    from homeassistant.helpers import restore_state

    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    s, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(_comfort_options())
    states["sensor.outdoor"].state = "6.0"

    # Train steady-state curve compensation baseline around I=-3.4 (18 normal cycles)
    s._pi.restore_integral(-3.4)
    s._pi._last_time = clock[0] - timedelta(minutes=5)
    for _ in range(18):
        clock[0] += timedelta(minutes=5)
        states["sensor.indoor"].state = "18.0"
        states["sensor.indoor"].last_reported = clock[0]
        states["sensor.outdoor"].last_reported = clock[0]
        _set_intervals(s, [1.0] * 24, clock[0])
        asyncio.run(s.async_update())
    assert s._memory.steady_i_samples >= 12
    assert s._memory.steady_i == pytest.approx(-3.4, abs=0.2)

    # Mild dip (17.90 C, error=+0.10) MUST NOT accelerate unwind above I=-3.4
    clock[0] += timedelta(minutes=10)
    states["sensor.indoor"].state = "17.9"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(s.async_update())
    assert s._pi._integral < -3.3

    # Deep drop (I=-6.0, 17.6 C, error=+0.40) DOES unwind briskly toward -3.4 (not 0.0!)
    s._pi.restore_integral(-6.0)
    s._pi._last_time = clock[0] - timedelta(minutes=120)
    clock[0] += timedelta(minutes=120)
    states["sensor.indoor"].state = "17.6"
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(s.async_update())
    # Caps cleanly at steady_i (~ -3.4), zero overshoot above steady curve baseline
    assert s._pi._integral <= -3.2

    # Export/restore preserves learned steady_i baseline across HA restart
    saved = s.extra_restore_state_data.as_dict()
    assert saved["steady_i_samples"] >= 12
    assert saved["steady_i_baseline"] == pytest.approx(-3.4, abs=0.2)


def test_base_invariance_and_asymmetric_brake_tau(request, monkeypatch):
    # Asymmetrically fast learned tau=15h with high inertia=4.0 keeps tau_brake >= 35h
    t0 = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
    ivs = [
        PriceInterval(
            t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * (i + 1)), p
        )
        for i, p in enumerate([2.2] * 4 + [1.2] * 16 + [0.9] * 8 + [1.5] * 20)
    ]
    d_asym = plan_heps_step(
        ivs,
        t0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        tau_hours_override=15.0,
    )
    assert d_asym.action == "braking"

    # STRATEGY_BASE produces identical fake_temp whether ThermalModel tau_valid is False or True
    def _run_base(with_tau):
        s, st, clk = _setup_heps(request, monkeypatch, preheat_on=False)
        s._control_strategy = STRATEGY_BASE
        s._config_entry.options["control_strategy"] = STRATEGY_BASE
        if with_tau:
            ts0 = clk[0] - timedelta(days=4)
            for d in range(3):
                for m in range(0, 65, 5):
                    s._thermal_model.observe(
                        active=True,
                        now=ts0 + timedelta(days=d, minutes=m),
                        indoor=20.0 - 0.03 * 20.0 * (m / 60.0),
                        outdoor=0.0,
                    )
                s._thermal_model.observe(
                    active=False,
                    now=ts0 + timedelta(days=d, minutes=70),
                    indoor=19.4,
                    outdoor=0.0,
                )
            assert s._thermal_model.tau_valid is True
        _set_intervals(s, [5.0] * 8 + [1.0] * 16, clk[0])
        asyncio.run(s.async_update())
        return s.state, s.extra_state_attributes["pi_i_term"]

    assert _run_base(False) == _run_base(True)
