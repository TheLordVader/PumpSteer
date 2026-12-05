"""Regression tests for conservative disturbance handling in adaptive learning."""

import pytest

from custom_components.pumpsteer.adaptive import RecoveryExperience
from custom_components.pumpsteer.preheat_experience import PreheatExperience


def test_recovery_ignores_braking_when_room_warms_during_brake():
    """External heat gain (stove/solar) warming the house during brake is excluded."""
    rec = RecoveryExperience()
    for minute in range(0, 65, 5):
        now = 100_000 + minute * 60
        mode = "braking" if minute < 20 else "normal"
        # Room warms from +0.2 to +0.5 while braking -> external disturbance.
        margin = 0.2 + (0.015 * minute if minute < 20 else 0.3)
        sent = {"ohmigo": (16.0, 6.0) if mode == "braking" else (6.0, 6.0)}
        rec.begin(now, "disturbed")
        rec.observe(now, mode, 0.0, now, sent, margin=margin)

    assert len(rec.history) == 0


def test_recovery_accepts_normal_cooling_or_flat_brake():
    """Undisturbed braking that cools or holds flat still records recovery."""
    rec = RecoveryExperience()
    for minute in range(0, 65, 5):
        now = 100_000 + minute * 60
        mode = "braking" if minute < 20 else "normal"
        margin = 0.2 - (0.01 * minute if minute < 20 else 0.2)
        sent = {"ohmigo": (16.0, 6.0) if mode == "braking" else (6.0, 6.0)}
        rec.begin(now, "clean")
        rec.observe(now, mode, 0.2, now, sent, margin=margin)

    assert len(rec.history) == 1


def test_recovery_tolerates_small_quantization_jitter_during_brake():
    """A small <= 0.1 C sensor step during braking must not discard recovery."""
    rec = RecoveryExperience()
    for minute in range(0, 65, 5):
        now = 100_000 + minute * 60
        mode = "braking" if minute < 20 else "normal"
        # Tiny +0.05 C quantization step during brake, then cools below target.
        margin = 0.25 if 5 <= minute < 20 else (0.20 if minute == 0 else -0.20)
        sent = {"ohmigo": (16.0, 6.0) if mode == "braking" else (6.0, 6.0)}
        rec.begin(now, "jitter")
        rec.observe(now, mode, 0.2, now, sent, margin=margin)

    assert len(rec.history) == 1


def test_preheat_experience_rejects_external_warming_with_heating_off_or_at_ceiling():
    """Warming while above target with heating off or at ceiling is rejected."""
    # 1. Measured heat pump off / water <= 0 while indoor rises above target.
    exp = PreheatExperience()
    for minute in range(0, 65, 5):
        now = 100_000 + minute * 60
        exp.begin(now, "stove")
        exp.observe(
            now,
            0.3 + 0.004 * minute,
            2.0,
            0.0,
            True,
            now,
            paths={"ohmigo"},
            sent={"ohmigo"},
            headroom=0.7,
            heating_off=True,
        )
    assert len(exp.hours) == 0

    # 2. Already at/above preheat ceiling (headroom=0.7) and still rising.
    exp_ceil = PreheatExperience()
    for minute in range(0, 65, 5):
        now = 200_000 + minute * 60
        exp_ceil.begin(now, "ceiling")
        exp_ceil.observe(
            now,
            0.75 + 0.003 * minute,
            2.0,
            None,
            True,
            now,
            paths={"ohmigo"},
            sent={"ohmigo"},
            headroom=0.7,
        )
    assert len(exp_ceil.hours) == 0


def test_preheat_experience_preserves_normal_thermal_inertia_coasting():
    """Warming below headroom with active heating (or no pump telemetry) is kept."""
    exp = PreheatExperience()
    for minute in range(0, 65, 5):
        now = 100_000 + minute * 60
        exp.begin(now, "inertia")
        exp.observe(
            now,
            0.2 + 0.003 * minute,
            2.0,
            3.5,
            True,
            now,
            paths={"ohmigo"},
            sent={"ohmigo"},
            headroom=0.7,
            heating_off=False,
        )
    assert len(exp.hours) == 1
    assert exp.hours[0].change == pytest.approx(0.18)
