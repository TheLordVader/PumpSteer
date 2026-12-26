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

    _feed_segment(model, t0, duration_min=60, solar_wm2=180.0)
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
    assert model.tau_valid is True
    assert model.external_heat_rejections == 2
    assert model.tau_learned_hours == pytest.approx(1.0 / 0.028, rel=0.05)

    # Seeded k without sessions still provides an initial estimate and restores cleanly
    seeded = ThermalModel()
    seeded.restore_state({"thermal_k_restore": 0.020, "thermal_k_valid": True})
    assert seeded.clean_session_count == 0
    assert seeded.tau_valid is False
    assert seeded.k == pytest.approx(0.020)
    assert seeded.confidence == pytest.approx(0.25)
