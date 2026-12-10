"""Unit and integration tests for external-heat-resilient ThermalModel & active HEPS coupling."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from test_heps_integration import _set_intervals, _setup_heps
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.thermal_model import ThermalModel


def _run_brake_session(
    model: ThermalModel,
    start: datetime,
    minutes: int,
    indoor_fn,
    outdoor: float = 0.0,
    sensors_fn=None,
    solar_high: bool = False,
) -> bool:
    s0 = sensors_fn(0) if sensors_fn else None
    t0 = indoor_fn(0)
    model.reset_temp_history(start, t0)
    model.start_validation_session(
        start, t0, outdoor, sensor_temps=s0, solar_high=solar_high
    )
    for m in range(1, minutes + 1):
        t_cur = start + timedelta(minutes=m)
        ind = indoor_fn(m)
        model.record_temp(t_cur, ind)
        sens = sensors_fn(m) if sensors_fn else None
        assert model.update_validation_session(
            t_cur, ind, outdoor, sensor_temps=sens, solar_high=solar_high
        )
        model.collect_braking_sample(ind, outdoor)
    return model.end_validation_session(
        start + timedelta(minutes=minutes), indoor_fn(minutes)
    )


def test_single_sensor_external_heat_rejection_and_robust_convergence():
    model = ThermalModel()
    # True house tau = 40h -> k_true = 0.025 /h. Outdoor = 0 C, indoor ~ 18 C (dT = 18 C -> ~0.45 C/h).
    t_night = datetime(2026, 12, 5, 22, 0, tzinfo=timezone.utc)
    for idx in range(3):
        s_t = t_night + timedelta(days=idx)
        accepted = _run_brake_session(
            model,
            s_t,
            90,
            lambda m: 18.0 - 0.025 * 18.0 * (m / 60.0),
            outdoor=0.0,
        )
        assert accepted is True
        assert model.last_session_status == "clean"

    assert model.clean_session_count == 3
    assert model.k_robust == pytest.approx(0.025, abs=0.003)
    assert model.tau_learned_hours == pytest.approx(40.0, abs=5.0)
    assert model.external_heat_rejections == 0

    # Fit legacy k too so validation MAE would otherwise be affected
    assert model.fit() is True
    assert model.k == pytest.approx(0.025, abs=0.003)

    # 1. Wood stove warming session (net positive drift +0.3 C) -> rejected
    accepted_stove = _run_brake_session(
        model,
        t_night + timedelta(days=3),
        90,
        lambda m: 18.0 + 0.3 * (m / 90.0),
        outdoor=0.0,
    )
    assert accepted_stove is False
    assert model.last_session_status == "external_heat_suspected"
    assert model.external_heat_rejections == 1
    assert model.clean_session_count == 3
    assert model.pending_samples == 0  # contaminated pending samples discarded

    # 2. Rolling warming spike mid-session (+0.15 C over 30 min, then flat) -> rejected
    def _mid_warming(m):
        if m <= 30:
            return 18.0
        if m <= 60:
            return 18.0 + 0.15 * ((m - 30) / 30.0)
        return 18.15 - 0.15 * ((m - 60) / 30.0)

    assert (
        _run_brake_session(model, t_night + timedelta(days=4), 90, _mid_warming)
        is False
    )
    assert model.last_session_status == "external_heat_suspected"
    assert model.external_heat_rejections == 2

    # 3. Anomalous flatness / partial stove against established k_robust
    # (predicted ~1.1 C drop over 150 min, actual 0.40 C -> ratio 0.36 < 0.45 -> rejected)
    assert (
        _run_brake_session(
            model,
            t_night + timedelta(days=5),
            150,
            lambda m: 18.0 - 0.40 * (m / 150.0),
            outdoor=0.0,
        )
        is False
    )
    assert model.last_session_status == "external_heat_suspected"
    assert model.external_heat_rejections == 3
    # k_robust stayed completely uncorrupted
    assert model.k_robust == pytest.approx(0.025, abs=0.003)


def test_multisensor_spatial_divergence_catches_localized_stove():
    model = ThermalModel()
    t0 = datetime(2026, 12, 7, 17, 0, tzinfo=timezone.utc)

    # Synthetic evening stove scenario: weighted indoor drops slightly (-0.1 C),
    # upper_floor cools -0.2 C, office -0.3 C, while ground_floor (near stove) rises +1.0 C!
    def _weighted_in(m):
        return 18.3 - 0.1 * (m / 240.0)

    def _sensors(m):
        frac = m / 240.0
        return {
            "upper_floor": 18.3 - 0.2 * frac,
            "office": 18.3 - 0.3 * frac,
            "ground_floor": 18.8 + 1.0 * frac,
        }

    accepted = _run_brake_session(
        model, t0, 240, _weighted_in, outdoor=1.0, sensors_fn=_sensors
    )
    assert accepted is False
    assert model.last_session_status == "localized_external_heat"
    assert model.external_heat_rejections == 1
    assert model.clean_session_count == 0


def test_solar_high_excluded_and_daytime_downweighted():
    model = ThermalModel()
    # 3 clean night sessions at k=0.030 (tau=33.3h), 1 solar_high daytime session at k=0.005
    t_night = datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc)
    for i in range(3):
        assert _run_brake_session(
            model,
            t_night + timedelta(days=i),
            60,
            lambda m: 18.0 - 0.030 * 18.0 * (m / 60.0),
            outdoor=0.0,
        )
    t_day = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    # Moderate solar reduction (k_eff=0.015): excluded explicitly as solar_gain_suspected
    assert not _run_brake_session(
        model,
        t_day,
        60,
        lambda m: 18.0 - 0.015 * 18.0 * (m / 60.0),
        outdoor=0.0,
        solar_high=True,
    )
    assert model.last_session_status == "solar_gain_suspected"
    assert model.clean_session_count == 3
    assert model.k_robust == pytest.approx(0.030, abs=0.003)

    # Normal daytime session without solar_high gets weight 0.5 (vs 1.0 at night)
    assert _run_brake_session(
        model,
        t_day + timedelta(days=1),
        60,
        lambda m: 18.0 - 0.025 * 18.0 * (m / 60.0),
        outdoor=0.0,
        solar_high=False,
    )
    assert model.clean_session_count == 4
    assert model.export_clean_sessions()[-1][2] == 0.5


def test_active_heps_thermal_coupling_and_fallback(request, monkeypatch):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    # Misconfigured prior: house_inertia=1.0 (tau_prior = 20h)
    sensor._config_entry.options["house_inertia"] = 1.0
    prices = [2.50] * 8 + [1.20] * 16 + [0.40] * 8 + [2.50] * 16
    _set_intervals(sensor, prices, clock[0])
    states["sensor.indoor"].state = "21.2"

    # Before learning (>=3 clean sessions, confidence >= 0.5), fallback to static prior
    clock[0] += timedelta(minutes=5)
    for name in ("sensor.indoor", "sensor.outdoor"):
        states[name].last_reported = clock[0]
        states[name].last_changed = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor._attributes["heps_thermal_active"] is False
    assert sensor._attributes["heps_tau_active_hours"] == pytest.approx(20.0)
    assert sensor._attributes["heps_tau_prior_hours"] == pytest.approx(20.0)

    # Seed learned slow house (k=0.0125 -> tau_learned = 80h) with validated confidence > 0.5
    t_seed = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)
    for i in range(4):
        assert _run_brake_session(
            sensor._thermal_model,
            t_seed + timedelta(days=i),
            90,
            lambda m: 21.0 - 0.0125 * 19.0 * (m / 60.0),
            outdoor=2.0,
        )
    assert sensor._thermal_model.fit() is True
    assert _run_brake_session(
        sensor._thermal_model,
        t_seed + timedelta(days=4),
        90,
        lambda m: 21.0 - 0.0125 * 19.0 * (m / 60.0),
        outdoor=2.0,
    )
    assert sensor._thermal_model.confidence >= 0.5

    # Default upgrade parity: with heps_thermal_coupling_enabled absent (False), HEPS keeps prior
    clock[0] += timedelta(minutes=5)
    for name in ("sensor.indoor", "sensor.outdoor"):
        states[name].last_reported = clock[0]
        states[name].last_changed = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor._attributes["heps_thermal_active"] is False
    assert sensor._attributes["heps_thermal_stage"] == "learning"
    assert sensor._attributes["heps_tau_active_hours"] == pytest.approx(20.0)

    # Explicit opt-in couples learned 80h time constant cleanly
    sensor._config_entry.options["heps_thermal_coupling_enabled"] = True
    clock[0] += timedelta(minutes=5)
    for name in ("sensor.indoor", "sensor.outdoor"):
        states[name].last_reported = clock[0]
        states[name].last_changed = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor._attributes["heps_thermal_active"] is True
    assert sensor._attributes["heps_thermal_stage"] == "influencing"
    assert sensor._attributes["heps_tau_prior_hours"] == pytest.approx(20.0)
    assert sensor._attributes["heps_tau_active_hours"] > 50.0
    assert sensor._attributes["thermal_clean_sessions"] >= 4
    assert sensor._attributes["thermal_tau_learned_hours"] == pytest.approx(
        80.0, abs=8.0
    )

    # Thermodynamically asymmetric tau check: fast learned tau (15h) on high prior (80h)
    # must NOT weaken braking recovery weighting (tau_brake stays 80h), while preheat horizon
    # adapts to shorter tau_preheat.
    from custom_components.pumpsteer.price_planner import plan_heps_step, PriceInterval

    t_plan = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    # Moderate spread: 1.05 SEK now vs 0.65 SEK 6h later (ratio 1.05 / (0.65/0.88) = 1.42)
    # At tau=80h: exp(7/80)=1.091 -> eff=0.709 -> rec_cost=0.806 < 1.05 -> braking!
    # At symmetric tau=15h: exp(7/15)=1.595 -> eff=1.037 -> rec_cost=1.178 > 1.05 -> would falsely drop brake!
    asym_prices = [1.05] * 4 + [1.05] * 20 + [0.65] * 8 + [2.0] * 16
    asym_ivs = [
        PriceInterval(
            start=t_plan + timedelta(minutes=15 * i),
            end=t_plan + timedelta(minutes=15 * (i + 1)),
            price=p,
        )
        for i, p in enumerate(asym_prices)
    ]
    d_asym = plan_heps_step(
        asym_ivs,
        t_plan,
        target_temp=21.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        tau_hours_override=15.0,
    )
    assert d_asym.action == "braking"


def test_restore_backwards_compatibility_and_clean_session_persistence():
    # Old beta.1/beta.2 restore_diagnostics without clean_sessions works cleanly
    old = ThermalModel()
    old.restore_k(0.015)
    old.restore_diagnostics(sample_count=120, learning_sessions=5, validated_sessions=2)
    assert old.clean_session_count == 0
    assert old.k_robust is None

    # New roundtrip preserves clean sessions & rejections
    model = ThermalModel()
    t0 = datetime(2026, 12, 2, 22, 0, tzinfo=timezone.utc)
    for i in range(3):
        _run_brake_session(
            model, t0 + timedelta(days=i), 60, lambda m: 20.0 - 0.02 * 20.0 * (m / 60.0)
        )
    _run_brake_session(
        model, t0 + timedelta(days=3), 60, lambda m: 20.0 + 0.2 * (m / 60.0)
    )

    exported = model.export_clean_sessions()
    assert len(exported) == 3

    restored = ThermalModel()
    restored.restore_k(0.02)
    restored.restore_diagnostics(
        sample_count=60,
        clean_sessions=json.loads(json.dumps(exported)),
        external_heat_rejections=model.external_heat_rejections,
        last_session_status=model.last_session_status,
    )
    assert restored.clean_session_count == 3
    assert restored.external_heat_rejections == 1
    assert restored.last_session_status == "external_heat_suspected"
    assert restored.k_robust == pytest.approx(model.k_robust)


def test_thermal_model_active_hp_rejection_bounds_quartiles_and_oos_validation():
    t0 = datetime(2026, 12, 3, 22, 0, tzinfo=timezone.utc)

    # 1. Active HP (>25% samples with sh_power_kw >= 0.25) is rejected;
    # low power (<0.25 kW) overrides a stuck compressor_on=True sensor and labels verified_passive_cooling.
    model = ThermalModel()
    model.set_prior_tau_hours(20.0)
    model.start_validation_session(t0, 20.0, 0.0, sh_power_kw=0.90, compressor_on=True)
    for m in range(1, 61):
        model.update_validation_session(
            t0 + timedelta(minutes=m),
            20.0 - 0.1 * (m / 60.0),
            0.0,
            sh_power_kw=0.90,
            compressor_on=True,
        )
    assert model.end_validation_session(t0 + timedelta(minutes=60), 19.9) is False
    assert model.last_session_status == "heatpump_active_during_brake"
    assert model.clean_session_count == 0

    # Feed 4 genuine passive cooling sessions (tau=60h, k=1/60=0.01667, stuck compressor=True but power=0.08kW)
    for day in range(1, 5):
        s_t = t0 + timedelta(days=day)
        model.reset_temp_history(s_t, 18.0)
        model.start_validation_session(
            s_t,
            18.0,
            0.0,
            target_temp=18.0,
            fake_temp=5.0,
            solar_wm2=0.0,
            sh_power_kw=0.08,
            compressor_on=True,
        )
        for m in range(1, 121):
            ind = 18.0 - (18.0 / 60.0) * (m / 60.0)
            t_cur = s_t + timedelta(minutes=m)
            model.record_temp(t_cur, ind)
            model.update_validation_session(
                t_cur,
                ind,
                0.0,
                target_temp=18.0,
                fake_temp=5.0,
                solar_wm2=0.0,
                sh_power_kw=0.08,
                compressor_on=True,
            )
        assert (
            model.end_validation_session(
                s_t + timedelta(minutes=120), 18.0 - 2.0 * (18.0 / 60.0)
            )
            is True
        )

    # Must use gross dT (NOT fake_temp=5.0 proxy!), label verified_passive_cooling, pass OOS vs prior=20h
    assert model.tau_learned_hours == pytest.approx(60.0, abs=4.0)
    assert model.tau_basis == "verified_passive_cooling"
    assert (
        model.tau_iqr_low_hours <= model.tau_learned_hours <= model.tau_iqr_high_hours
    )
    assert model.tau_at_bound is False
    assert model.clean_oos_validated_sessions == 3
    assert model.clean_oos_mae_c < model.clean_oos_prior_mae_c
    assert model.tau_valid is True

    # Without HP telemetry, basis must honestly report observed_brake_cooling
    no_tel = ThermalModel()
    for day in range(3):
        s_t = t0 + timedelta(days=day)
        _run_brake_session(
            no_tel, s_t, 90, lambda m: 18.0 - (18.0 / 50.0) * (m / 60.0), outdoor=0.0
        )
    assert no_tel.tau_basis == "observed_brake_cooling"

    # Boundary-saturated sessions (tau >= 150h) set tau_at_bound=True and keep tau_valid=False
    bound_model = ThermalModel()
    for day in range(4):
        s_t = t0 + timedelta(days=day)
        _run_brake_session(
            bound_model, s_t, 120, lambda m: 18.0 - 0.15 * (m / 120.0), outdoor=-2.0
        )
    assert bound_model.tau_at_bound is True
    assert bound_model.tau_valid is False

    # Wildly inconsistent sessions fail both IQR and OOS -> tau_valid becomes False
    noisy = ThermalModel()
    for day, k_val in enumerate((0.010, 0.075, 0.010, 0.075)):
        s_t = t0 + timedelta(days=day)
        _run_brake_session(
            noisy,
            s_t,
            60,
            lambda m, kv=k_val: 18.0 - kv * 18.0 * (m / 60.0),
            outdoor=0.0,
        )
    assert noisy.tau_uncertainty_pct > 45.0
    assert noisy.tau_valid is False


def test_solar_irradiance_estimator_learning_gate_and_preheat_suppression():
    from custom_components.pumpsteer.price_planner import (
        PriceInterval,
        effective_window_solar_wm2,
        estimate_solar_wm2,
        plan_heps_step,
    )

    # Central Sweden (59.33N, 18.07E): midnight = 0 W/m2, sunny spring noon > cloudy noon
    t_night = datetime(2026, 4, 15, 0, 0, tzinfo=timezone.utc)
    t_noon = datetime(2026, 4, 15, 11, 0, tzinfo=timezone.utc)
    assert estimate_solar_wm2(t_night, 59.33, 18.07, 0.0) == 0.0
    ghi_clear = estimate_solar_wm2(t_noon, 59.33, 18.07, 0.0)
    ghi_cloudy = estimate_solar_wm2(t_noon, 59.33, 18.07, 95.0)
    assert ghi_clear > 400.0
    assert ghi_cloudy < ghi_clear * 0.4
    assert effective_window_solar_wm2(ghi_clear, t_noon, 59.33, 18.07) > 250.0

    # Solar-aware ThermalModel rejects high-solar session (>= 150 W/m2) as solar_gain_suspected
    model = ThermalModel()
    s_t = datetime(2026, 4, 15, 11, 0, tzinfo=timezone.utc)
    model.start_validation_session(s_t, 18.0, 6.0, solar_wm2=240.0)
    for m in range(1, 61):
        model.update_validation_session(
            s_t + timedelta(minutes=m), 18.0 - 0.1 * (m / 60.0), 6.0, solar_wm2=240.0
        )
    assert model.end_validation_session(s_t + timedelta(minutes=60), 17.9) is False
    assert model.last_session_status == "solar_gain_suspected"
    assert model.external_heat_rejections == 1

    # Solar-aware preheat suppression: expensive block 2h ahead has 12 C + 800 W/m2 solar
    # (eff outdoor = 12 + 6.4 = 18.4 >= target 18.0 -> passive solar covers it -> skip preheat!)
    t_base = datetime(2026, 4, 15, 8, 0, tzinfo=timezone.utc)
    prices = [0.40] * 8 + [4.00] * 8 + [0.60] * 16
    ivs_dark = [
        PriceInterval(
            start=t_base + timedelta(minutes=15 * i),
            end=t_base + timedelta(minutes=15 * (i + 1)),
            price=p,
            outdoor_temp=12.0,
            solar_wm2=0.0,
        )
        for i, p in enumerate(prices)
    ]
    ivs_sunny = [
        PriceInterval(
            start=t_base + timedelta(minutes=15 * i),
            end=t_base + timedelta(minutes=15 * (i + 1)),
            price=p,
            outdoor_temp=12.0,
            solar_wm2=800.0 if 8 <= i < 16 else 0.0,
        )
        for i, p in enumerate(prices)
    ]
    d_dark = plan_heps_step(
        ivs_dark,
        t_base,
        target_temp=18.0,
        outdoor_now=12.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
    )
    d_sunny = plan_heps_step(
        ivs_sunny,
        t_base,
        target_temp=18.0,
        outdoor_now=12.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
    )
    assert d_dark.action == "preheating"
    assert d_sunny.action == "normal"

    # Also verify sunny zero-demand 4.00 block is NOT merged into adjacent dark 1.20 block
    prices_mixed = [0.40] * 8 + [4.00] * 8 + [1.20] * 16
    ivs_mixed = [
        PriceInterval(
            start=t_base + timedelta(minutes=15 * i),
            end=t_base + timedelta(minutes=15 * (i + 1)),
            price=p,
            outdoor_temp=12.0,
            solar_wm2=800.0 if 8 <= i < 16 else 0.0,
        )
        for i, p in enumerate(prices_mixed)
    ]
    d_mixed = plan_heps_step(
        ivs_mixed,
        t_base,
        target_temp=18.0,
        outdoor_now=12.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
    )
    assert d_mixed.preheat_block_price == pytest.approx(1.20)


def test_post_stove_negative_pi_unwind_without_overshoot():
    from custom_components.pumpsteer.control import PIController

    t0 = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)
    pi_base = PIController()
    pi_heps = PIController()
    for ctrl in (pi_base, pi_heps):
        ctrl._integral = -3.2
        ctrl._last_time = t0

    # When house cools below target (error = +0.5 C), HEPS unwinds 2.5x faster than Base
    r_b = pi_base.compute(
        18.0,
        17.5,
        0.0,
        1.0,
        t0 + timedelta(minutes=20),
        kp=2.4,
        ki=0.035,
        neg_unwind_gain=1.0,
    )
    r_h = pi_heps.compute(
        18.0,
        17.5,
        0.0,
        1.0,
        t0 + timedelta(minutes=20),
        kp=2.4,
        ki=0.035,
        neg_unwind_gain=2.5,
    )
    assert r_b.i_term == pytest.approx(-3.2 + 0.035 * 0.5 * 20.0)
    assert r_h.i_term == pytest.approx(-3.2 + 0.035 * 2.5 * 0.5 * 20.0)
    assert r_h.i_term > r_b.i_term

    # Single large step never overshoots 0.0 during negative unwind
    r_cap = pi_heps.compute(
        18.0,
        10.0,
        0.0,
        1.0,
        t0 + timedelta(minutes=120),
        kp=2.4,
        ki=0.035,
        neg_unwind_gain=2.5,
    )
    assert r_cap.i_term == 0.0
