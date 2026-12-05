"""Regression tests for adaptive learning under sparse/change-only sensors."""

from custom_components.pumpsteer.adaptive import (
    MAX_REPORT_AGE_SECONDS,
    RecoveryExperience,
)
from custom_components.pumpsteer.preheat_experience import PreheatExperience


def test_sonoff_30min_reporting_learns_pi_hour_and_recovery():
    """Sensors with ~30 min report intervals complete PI hours and recoveries."""
    exp = PreheatExperience()
    rec = RecoveryExperience()

    # Brake phase with 30-min reports, then release to normal PI.
    for minute in range(0, 125, 5):
        now = 100_000 + minute * 60
        last_30m = 100_000 + (minute // 30) * 1800
        mode = "braking" if minute < 20 else "normal"
        sent = {"ohmigo": (16.0, 6.0) if mode == "braking" else (6.0, 6.0)}
        rec.begin(now, "sonoff")
        rec.observe(now, mode, 0.2, last_30m, sent)

        exp.begin(now, "sonoff")
        exp.observe(
            now,
            0.3 if minute < 80 else 0.2,
            1.0,
            None,
            mode == "normal",
            last_30m,
            paths={"ohmigo"},
            sent={"ohmigo"},
        )

    assert len(rec.history) == 1
    assert len(exp.hours) == 1


def test_weighted_sensors_with_one_silent_stable_sensor_still_learn():
    """One unchanged sensor (3h flat) must not block weighted PI/recovery learning."""
    exp = PreheatExperience()
    rec = RecoveryExperience()
    silent_stamp = 100_000

    for minute in range(0, 120, 5):
        now = 100_000 + minute * 60
        moving_stamp = 100_000 + (minute // 30) * 1800
        mode = "braking" if minute < 15 else "normal"
        sent = {"ohmigo": (15.0, 5.0) if mode == "braking" else (5.0, 5.0)}

        rec.begin(now, "weighted")
        rec.observe(now, mode, 0.1, moving_stamp, sent, oldest_reported_at=silent_stamp)

        exp.begin(now, "weighted")
        exp.observe(
            now,
            0.2,
            2.0,
            None,
            mode == "normal",
            moving_stamp,
            paths={"ohmigo"},
            sent={"ohmigo"},
            oldest_reported_at=silent_stamp,
        )

    assert len(rec.history) == 1
    assert len(exp.hours) == 1


def test_flat_stable_single_sensor_records_one_zero_rate_hour_only():
    """A completely flat, live sensor records 1 stable 0.0 C/h hour, not repeats."""
    exp = PreheatExperience()
    start_report = 100_000
    for minute in range(0, 260, 5):
        now = start_report + minute * 60
        exp.begin(now, "flat")
        exp.observe(
            now,
            0.2,
            2.0,
            None,
            True,
            start_report,
            paths={"ohmigo"},
            sent={"ohmigo"},
        )

    assert len(exp.hours) == 1
    assert exp.hours[0].change == 0.0


def test_frozen_sensor_beyond_max_age_is_rejected():
    """Sensors stale beyond MAX_REPORT_AGE_SECONDS never qualify (even if available)."""
    exp = PreheatExperience()
    rec = RecoveryExperience()
    frozen_report = 100_000

    # Recovery fails if oldest report exceeds 6h at due time.
    base = frozen_report + MAX_REPORT_AGE_SECONDS - 10 * 60
    rec.begin(base, "stale")
    rec.observe(base, "braking", 0.2, frozen_report, {"ohmigo": (15.0, 5.0)})
    rec.begin(base + 300, "stale")
    rec.observe(base + 300, "normal", 0.2, frozen_report, {"ohmigo": (5.0, 5.0)})
    due = base + 300 + 1800
    rec.begin(due, "stale")
    rec.observe(
        due,
        "normal",
        0.2,
        due,
        {"ohmigo": (5.0, 5.0)},
        oldest_reported_at=frozen_report,
    )
    assert len(rec.history) == 0

    # PreheatExperience rejects frozen sensors older than 6h.
    for minute in range(0, 70, 5):
        now = frozen_report + MAX_REPORT_AGE_SECONDS + minute * 60
        exp.begin(now, "stale")
        exp.observe(
            now,
            0.2,
            2.0,
            None,
            True,
            frozen_report,
            paths={"ohmigo"},
            sent={"ohmigo"},
        )
    assert len(exp.hours) == 0
