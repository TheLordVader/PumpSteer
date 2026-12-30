"""Focused unit tests for the unified clean RC cooling ThermalModel (3.6.0-beta.1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.pumpsteer.thermal_model import (
    MAX_CLEAN_SESSIONS,
    MIN_VALID_SESSIONS,
    ThermalModel,
)


def _feed_segment(
    model: ThermalModel,
    start: datetime,
    *,
    duration_min: int,
    step_min: int = 5,
    start_indoor: float = 20.0,
    outdoor: float = 0.0,
    k: float = 0.025,
    solar_wm2: float | None = None,
    sh_power_kw: float | None = None,
    compressor_on: bool | None = None,
    external_heat_observed: bool = False,
    external_afterheat_observed: bool = False,
    close: bool = True,
) -> None:
    for m in range(0, duration_min + 1, step_min):
        indoor = start_indoor - k * (start_indoor - outdoor) * (m / 60.0)
        model.observe(
            active=True,
            now=start + timedelta(minutes=m),
            indoor=indoor,
            outdoor=outdoor,
            solar_wm2=solar_wm2,
            sh_power_kw=sh_power_kw,
            compressor_on=compressor_on,
            external_heat_observed=external_heat_observed,
            external_afterheat_observed=external_afterheat_observed,
        )
    if close:
        model.observe(
            active=False,
            now=start + timedelta(minutes=duration_min + step_min),
            indoor=start_indoor - k * (start_indoor - outdoor) * (duration_min / 60.0),
            outdoor=outdoor,
        )


def test_clean_idle_cooling_learns_accurate_k_and_tau():
    model = ThermalModel()
    model.set_prior_tau_hours(40.0)
    t0 = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    target_k = 1.0 / 32.0
    for d in range(MIN_VALID_SESSIONS):
        _feed_segment(
            model,
            t0 + timedelta(days=d),
            duration_min=90,
            start_indoor=20.0,
            outdoor=0.0,
            k=target_k,
        )
    assert model.clean_session_count == MIN_VALID_SESSIONS
    assert model.tau_valid is True
    assert model.tau_learned_hours == pytest.approx(32.0, rel=0.05)
    # Bayesian shrinkage keeps blended tau between prior (40h) and learned (32h).
    assert 32.0 < model.tau_hours < 40.0
    assert model.confidence > 0.0


def test_rejects_short_flat_and_small_delta_t_segments():
    model = ThermalModel()
    t0 = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)

    _feed_segment(model, t0, duration_min=35, k=0.025)
    assert model.clean_session_count == 0
    assert model.last_session_status == "too_short"

    _feed_segment(model, t0 + timedelta(hours=4), duration_min=60, k=0.0)
    assert model.clean_session_count == 0
    assert model.last_session_status == "no_cooling"

    _feed_segment(
        model, t0 + timedelta(hours=8), duration_min=60, start_indoor=18.0, outdoor=16.0
    )
    assert model.clean_session_count == 0
    assert model.last_session_status == "small_delta_t"


def test_brief_hp_pulse_restarts_only_current_segment():
    model = ThermalModel()
    t0 = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)

    # First 25 min idle (too short)
    _feed_segment(
        model, t0, duration_min=25, sh_power_kw=0.05, compressor_on=True, close=False
    )
    # Brief 10 min DHW / space-heating pulse >= 0.25 kW
    for m in (30, 35):
        model.observe(
            active=True,
            now=t0 + timedelta(minutes=m),
            indoor=19.8,
            outdoor=0.0,
            sh_power_kw=1.8,
            compressor_on=False,
        )
    assert model.segment_active is False
    assert model.clean_session_count == 0
    assert model.last_session_status == "heatpump_active_during_brake"

    # Next 50 min uninterrupted idle cooling within the same brake block MUST qualify
    _feed_segment(
        model,
        t0 + timedelta(minutes=40),
        duration_min=50,
        start_indoor=19.9,
        outdoor=0.0,
        k=0.025,
        sh_power_kw=0.02,
    )
    assert model.clean_session_count == 1
    assert model.last_session_status == "clean"

    # Fallback compressor_on=True without sh_power_kw also restarts the segment
    model.observe(
        active=True,
        now=t0 + timedelta(hours=3),
        indoor=19.5,
        outdoor=0.0,
        sh_power_kw=None,
        compressor_on=True,
    )
    assert model.segment_active is False
    assert model.last_session_status == "heatpump_active_during_brake"


def test_rejects_solar_and_external_heat_and_caps_sessions():
    model = ThermalModel()
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

    # Mild diffuse solar (150-250 W/m2) is downweighted (0.4x) rather than discarded.
    _feed_segment(model, t0, duration_min=60, solar_wm2=180.0, k=0.025)
    assert model.clean_session_count == 1
    assert model.export_state()
    model = ThermalModel()

    # Strong solar (>= 250 W/m2) is rejected cleanly.
    _feed_segment(model, t0, duration_min=60, solar_wm2=260.0)
    assert model.clean_session_count == 0
    assert model.last_session_status == "solar_disturbance"

    _feed_segment(
        model, t0 + timedelta(hours=4), duration_min=60, external_heat_observed=True
    )
    assert model.clean_session_count == 0
    assert model.external_heat_rejections >= 1

    _feed_segment(
        model,
        t0 + timedelta(hours=8),
        duration_min=60,
        external_afterheat_observed=True,
    )
    assert model.clean_session_count == 0

    for i in range(MAX_CLEAN_SESSIONS + 5):
        _feed_segment(
            model,
            t0 + timedelta(days=2, hours=i * 3),
            duration_min=60,
            k=0.020 + (i % 3) * 0.002,
        )
    assert model.clean_session_count == MAX_CLEAN_SESSIONS


def test_beta6_restore_state_compatibility():
    t0 = datetime(2026, 12, 1, 22, 0, tzinfo=UTC).timestamp()
    # Exact legacy beta.6 format: [k_session, duration_min, weight, drop_c, verified, at_bound]
    # mixed with one 3.6 row, one too-short row, and one bound-censored row.
    legacy_payload = {
        "thermal_clean_sessions_json": json.dumps(
            [
                [0.025, 60.0, 0.5, 0.45, 0, 0],
                [0.025, 30.0, 0.5, 0.22, 0, 0],  # too short for 3.6 -> ignored
                [0.005, 60.0, 0.5, 0.10, 0, 1],  # at_bound=1 -> ignored
                [0.030, 75.0, 1.0, 0.65, 1, 0],
                [t0 + 259200, 90.0, 0.028, 18.0, 0.75],  # new 3.6 5-element format
            ]
        ),
        "thermal_k_restore": 0.027,
        "thermal_k_valid": True,
        "thermal_external_heat_rejections": 2,
        "thermal_last_session_status": "clean",
    }
    model = ThermalModel()
    model.restore_state(legacy_payload)
    assert model.clean_session_count == 3
    assert model.tau_valid is False  # Imported data has no forward score
    assert model.external_heat_rejections == 2
    assert model.tau_learned_hours == pytest.approx(1.0 / 0.028, rel=0.05)

    # Seeded k without sessions still provides an initial estimate and restores cleanly
    seeded = ThermalModel()
    seeded.restore_state({"thermal_k_restore": 0.020, "thermal_k_valid": True})
    assert seeded.clean_session_count == 0
    assert seeded.tau_valid is False
    assert seeded.k == pytest.approx(0.020)
    assert seeded.confidence == pytest.approx(0.25)


def test_rejects_non_finite_duplicate_and_below_resolution_samples():
    model = ThermalModel()
    t0 = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)

    # Start valid segment then hit non-finite reading -> cancels cleanly
    model.observe(active=True, now=t0, indoor=20.0, outdoor=0.0)
    model.observe(
        active=True, now=t0 + timedelta(minutes=5), indoor=float("nan"), outdoor=0.0
    )
    assert model.segment_active is False
    assert model.last_session_status == "invalid_input"

    # Real 0.0 C indoor reading IS retained (when outdoor is -10 C -> delta_t=10)
    t1 = t0 + timedelta(hours=1)
    model.observe(active=True, now=t1, indoor=0.0, outdoor=-10.0)
    assert model.segment_active is True
    model.cancel_segment("done")

    # Duplicate timestamp does not corrupt sample_count or drop
    t2 = t0 + timedelta(hours=2)
    model.observe(active=True, now=t2, indoor=20.0, outdoor=0.0)
    model.observe(active=True, now=t2, indoor=19.0, outdoor=0.0)
    assert "_single" in model._segments and model._segments["_single"].sample_count == 1
    assert model._segments["_single"].last_temp == 20.0
    model.cancel_segment("done")

    # 45 min with tiny 0.06 C quantization drop is rejected as below_resolution
    _feed_segment(
        model,
        t0 + timedelta(hours=4),
        duration_min=45,
        k=0.0067,
        start_indoor=18.0,
        outdoor=14.0,
    )
    assert model.clean_session_count == 0
    assert model.last_session_status == "below_resolution"


def test_guards_against_intra_warming_and_localized_heat():
    model = ThermalModel()
    t0 = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)

    # Unconfigured heat warms weighted indoor +0.40 C mid-segment -> aborted
    model.observe(active=True, now=t0, indoor=20.0, outdoor=0.0)
    model.observe(active=True, now=t0 + timedelta(minutes=10), indoor=19.9, outdoor=0.0)
    model.observe(
        active=True, now=t0 + timedelta(minutes=20), indoor=20.30, outdoor=0.0
    )
    assert model.segment_active is False
    assert model.last_session_status == "disturbed_warming"

    # Multi-sensor spatial divergence: room2 warms +0.6 while room1 cools -0.3 (weighted still cools)
    t1 = t0 + timedelta(hours=2)
    model.observe(
        active=True,
        now=t1,
        indoor=20.0,
        outdoor=0.0,
        sensor_temps={"r1": 20.0, "r2": 20.0},
    )
    model.observe(
        active=True,
        now=t1 + timedelta(minutes=15),
        indoor=19.8,
        outdoor=0.0,
        sensor_temps={"r1": 19.7, "r2": 20.6},
    )
    assert model.segment_active is False
    assert model.last_session_status == "localized_heat"


def test_outlier_resistance_bound_saturation_and_timestep_invariance():
    # Wildly spread or bound-saturated sessions cannot set tau_valid=True
    t0 = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    for bad_ks in ((0.0052, 0.072, 0.0052), (0.010, 0.030, 0.060)):
        bad = ThermalModel()
        for d, k in enumerate(bad_ks):
            _feed_segment(
                bad,
                t0 + timedelta(days=d),
                duration_min=90,
                k=k,
                start_indoor=22.0,
                outdoor=0.0,
            )
        assert bad.clean_session_count == 3
        assert bad.tau_valid is False

    # Step-size invariance: 60s vs 300s vs 900s cadence yields the same tau_learned_hours
    learned = []
    for step in (1, 5, 15):
        m = ThermalModel()
        _feed_segment(
            m,
            t0,
            duration_min=60,
            step_min=step,
            start_indoor=20.0,
            outdoor=0.0,
            k=0.025,
        )
        learned.append(m.tau_learned_hours)
    assert learned[0] == pytest.approx(learned[1], rel=1e-4)
    assert learned[1] == pytest.approx(learned[2], rel=1e-4)

    # Weighted median resists one bad outlier among consistent sessions
    rob = ThermalModel()
    rob.set_prior_tau_hours(80)  # distinguish learning from the default 40 h
    for d, k in enumerate((0.025, 0.025, 0.026, 0.068, 0.024)):
        _feed_segment(rob, t0 + timedelta(days=d), duration_min=90, k=k)
    assert rob.clean_session_count == 5
    assert rob.tau_valid is True
    assert rob.tau_learned_hours == pytest.approx(40.0, rel=0.06)


def test_telemetry_compressor_fallback() -> None:
    """Fallback to heatpump_observations['compressor'] when no explicit comp entity is set."""
    from types import SimpleNamespace

    from custom_components.pumpsteer.telemetry import (
        HEATPUMP_POWER_ENTITY,
        read_heatpump_power_and_compressor,
    )

    states_map = {
        "binary_sensor.obs_comp": SimpleNamespace(state="on", attributes={}),
        "binary_sensor.explicit_comp": SimpleNamespace(state="off", attributes={}),
        "sensor.hp_power": SimpleNamespace(
            state="1850", attributes={"unit_of_measurement": "W"}
        ),
    }
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda eid: states_map.get(eid)))

    # Passive observation fallback works with no power entity
    pwr, comp = read_heatpump_power_and_compressor(
        hass, {"heatpump_observations": {"compressor": "binary_sensor.obs_comp"}}
    )
    assert pwr is None
    assert comp is True

    # Explicit compressor entity wins over heatpump_observations
    pwr2, comp2 = read_heatpump_power_and_compressor(
        hass,
        {
            HEATPUMP_POWER_ENTITY: "sensor.hp_power",
            "heatpump_compressor_entity": "binary_sensor.explicit_comp",
            "heatpump_observations": {"compressor": "binary_sensor.obs_comp"},
        },
    )
    assert pwr2 == pytest.approx(1.85)
    assert comp2 is False
