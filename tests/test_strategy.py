"""Unit tests for extracted strategy.py pure helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.pumpsteer.strategy import (
    apply_heps_overlay,
    compute_heps_strength,
    effective_factor,
    resolve_heps_thermal_tau,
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
        model, True, 2.0, 15.0, 15.0
    )
    assert tau_prior == tau_active == 40.0 and not active and stage == "observing"

    model.clean_session_count = 6
    model.tau_valid = True
    model.tau_learned_hours = 60.0
    model.tau_uncertainty_pct = 20.0
    _, tau_active2, r_in, _, active2, stage2 = resolve_heps_thermal_tau(
        model, True, 2.0, 15.0, 15.0
    )
    assert active2 and stage2 == "influencing" and tau_active2 > 40.0 and r_in > 15.0


def test_compute_heps_strength_blocks_at_comfort_floor():
    t0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    decision = SimpleNamespace(
        desired_strength=0.6,
        reason="economic_brake",
        preheat_block_start=t0 + timedelta(hours=1),
    )
    applied, last_t, reason, cleared = compute_heps_strength(
        decision=decision,
        prev_applied=0.4,
        last_t=t0 - timedelta(minutes=1),
        now=t0,
        cfg={},
        indoor=16.5,
        comfort_floor=16.5,
        headroom_factor=1.0,
        preheat_enabled=False,
        supplied=False,
        comfort_factor=0.0,
        ramp_in=15.0,
        ramp_out=15.0,
        fallback_preheat_start=None,
    )
    assert cleared is True and applied == 0.0 and last_t is None
    assert reason == "comfort_floor"
