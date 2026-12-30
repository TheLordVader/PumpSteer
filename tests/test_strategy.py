"""Unit tests for extracted strategy.py pure helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.pumpsteer.strategy import (
    CycleContext,
    apply_heps_overlay,
    compute_heps_strength,
    effective_factor,
    resolve_heps_thermal_tau,
    should_precool,
)


def test_effective_factor_scales_under_ceiling():
    assert effective_factor(1.0, 12.0, 5.0, 15.0) == 1.0
    assert effective_factor(1.0, 18.0, 10.0, 14.0) == pytest.approx(0.5)
    assert effective_factor(1.0, 16.0, 16.0, 15.0) == 0.0


def test_apply_heps_overlay_braking_and_preheat():
    fake_b, boost_b = apply_heps_overlay(0.5, 2.0, 0.0, 2.0, 10.0)
    assert fake_b == pytest.approx(5.0) and boost_b == 0.0

    fake_p, boost_p = apply_heps_overlay(-1.0, 2.0, 0.0, 2.0, 10.0)
    assert boost_p > 0.0 and fake_p < 0.0


def test_resolve_heps_thermal_tau_stages():
    model = SimpleNamespace(
        tau_learned_hours=None,
        tau_valid=False,
        tau_uncertainty_pct=None,
        clean_session_count=0,
    )
    tau_prior, tau_active, _, _, active, stage = resolve_heps_thermal_tau(
        model, 2.0, 15.0, 15.0
    )
    assert tau_prior == tau_active == 40.0 and not active and stage == "observing"

    model.clean_session_count = 6
    model.tau_valid = True
    model.tau_learned_hours = 60.0
    model.tau_uncertainty_pct = 20.0
    model.confidence = 0.8
    _, tau_active2, r_in, _, active2, stage2 = resolve_heps_thermal_tau(
        model, 2.0, 15.0, 15.0
    )
    assert active2 and stage2 == "influencing" and tau_active2 > 40.0 and r_in > 15.0


def test_should_precool():
    assert should_precool(15.0, None) is False
    assert should_precool(15.0, [17.9]) is False
    assert should_precool(15.0, [18.0]) is True


def test_compute_heps_strength_blocks_at_comfort_floor():
    t0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    decision = SimpleNamespace(
        desired_strength=0.6,
        reason="economic_brake",
        preheat_block_start=t0 + timedelta(hours=1),
    )
    ctx = CycleContext(
        cfg={},
        now=t0,
        target=18.0,
        indoor=16.5,
        outdoor=2.0,
        summer_threshold=15.0,
        aggressiveness=3,
        house_inertia=2.0,
        comfort_floor=16.5,
        ramp_in=15.0,
        ramp_out=15.0,
        current_cat="expensive",
        holiday=False,
        weather_available=True,
        signal_cap=25.0,
        forecast_temps=None,
        outlook_points=[],
        prices=[],
        categories=[],
        interval_minutes=15,
        current_slot=0,
        preheat_dt_seconds=60.0,
        preheat_enabled=False,
        preheat_headroom=0.7,
        headroom_factor=1.0,
    )
    applied, last_t, reason, cleared = compute_heps_strength(
        decision,
        0.4,
        t0 - timedelta(minutes=1),
        ctx,
        supplied=False,
        comfort_factor=0.0,
        fallback_preheat_start=None,
    )
    assert cleared is True and applied == 0.0 and last_t is None
    assert reason == "comfort_floor"


@pytest.mark.parametrize("configured", [0.0, 0.5, 1.5])
def test_direct_step_resolves_missing_headroom(monkeypatch, configured):
    """Standalone control must match the HA-prepared comfort band."""
    from custom_components.pumpsteer import strategy
    from dataclasses import replace

    ctx = CycleContext(
        cfg={"max_preheat_rise_c": configured},
        now=datetime(2026, 1, 1, tzinfo=UTC),
        target=18.0,
        indoor=18.0,
        outdoor=0,
        summer_threshold=15,
        aggressiveness=3,
        house_inertia=2,
        comfort_floor=17,
        ramp_in=15,
        ramp_out=15,
        current_cat="normal",
        holiday=False,
        weather_available=False,
        signal_cap=15,
        forecast_temps=None,
        outlook_points=[],
        prices=[1],
        categories=["normal"],
        interval_minutes=15,
        current_slot=0,
        preheat_dt_seconds=30,
    )
    host = SimpleNamespace(
        _cold_limit=False,
        _preheat_enabled=lambda cfg: True,
        _preheat_headroom_factor=lambda x, t, h: float(h > 0),
    )
    monkeypatch.setattr(strategy, "evaluate_heps_step", lambda host, ctx, resumed: ctx)

    def step(context):
        return strategy.evaluate_control_step(
            host, context, strategy="heps", resumed=None
        )

    assert step(ctx) == step(replace(ctx, preheat_headroom=configured))
