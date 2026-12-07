"""Unit tests for HEPS-v4 pure economic planner (price_planner.py)."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from custom_components.pumpsteer.price_planner import (
    PriceInterval,
    build_heps_price_plan,
    plan_heps_step,
    shifted_cost,
)

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)


def _intervals(prices, *, start=T0, minutes=15, outdoor=2.0):
    step = timedelta(minutes=minutes)
    return [
        PriceInterval(
            start=start + step * i,
            end=start + step * (i + 1),
            price=float(p),
            outdoor_temp=outdoor[i] if isinstance(outdoor, list) else outdoor,
        )
        for i, p in enumerate(prices)
    ]


def test_codex_counterexamples_no_impossible_or_single_slot_brake():
    # 1. Flat future 2.00 -> no cheaper future recovery -> normal
    d1 = plan_heps_step(
        _intervals([2.0] * 16),
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
    )
    assert d1.action == "normal"
    assert d1.desired_strength == 0.0
    assert d1.reason == "below_margin"

    # 2. 13:00 publication adding 4.00 after 4h while 0..15 remain 2.00 -> normal
    d2 = plan_heps_step(
        _intervals([2.0] * 16 + [4.0] * 32),
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
    )
    assert d2.action == "normal"
    assert d2.desired_strength == 0.0

    # 3. Single 15-min dip to 0.50 inside 2.00 plateau cannot host 2h recovery -> normal
    d3 = plan_heps_step(
        _intervals([2.0, 2.0, 0.5] + [2.0] * 9),
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
    )
    assert d3.action == "normal"
    assert d3.desired_strength == 0.0


def test_conservative_8h_completion_window_rejects_window_ending_after_8h():
    # 32 quarters (8h) at 5.0 followed by 8 quarters (2h) at 1.0 -> ends at 10h > 8h -> no_recovery_window
    ivs_outside = _intervals([5.0] * 32 + [1.0] * 8)
    d_out = plan_heps_step(
        ivs_outside,
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
    )
    assert d_out.action == "normal"
    assert d_out.reason in ("no_recovery_window", "below_margin")

    # 24 quarters (6h) at 5.0 followed by 8 quarters (2h) at 1.0 -> completes at 8h -> braking
    ivs_inside = _intervals([5.0] * 24 + [1.0] * 8)
    d_in = plan_heps_step(
        ivs_inside,
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
    )
    assert d_in.action == "braking"
    assert d_in.desired_strength > 0.0
    assert d_in.recovery_window is not None
    assert d_in.recovery_window.end <= T0 + timedelta(hours=8)


def test_equal_zero_prices_preheat_only_budgeted_closest_quarters():
    prices = [0.0] * 12 + [5.0] * 4 + [1.5] * 16
    ivs = _intervals(prices)
    chosen = []
    for k in range(12):
        step_now = T0 + timedelta(minutes=15 * k)
        d = plan_heps_step(
            ivs[k:],
            step_now,
            target_temp=18.0,
            outdoor_now=2.0,
            summer_threshold=15.0,
            house_inertia=2.0,
            aggressiveness=3,
            preheat_enabled=True,
            weather_available=True,
        )
        if d.action == "preheating":
            chosen.append(k)
    assert chosen == [8, 9, 10, 11]


def test_negative_and_all_negative_prices():
    # All-negative day: never brake
    all_neg = _intervals([-0.50] * 16 + [-0.05] * 16 + [-0.30] * 16)
    for k in range(48):
        d = plan_heps_step(
            all_neg[k:],
            T0 + timedelta(minutes=15 * k),
            target_temp=18.0,
            outdoor_now=2.0,
            summer_threshold=15.0,
            house_inertia=2.0,
            aggressiveness=3,
            preheat_enabled=True,
        )
        assert d.action == "normal"

    # Mixed negative -> positive peak: never brake at <= 0
    mixed = _intervals([-0.40] * 12 + [5.0] * 4 + [1.5] * 16)
    for k in range(12):
        d = plan_heps_step(
            mixed[k:],
            T0 + timedelta(minutes=15 * k),
            target_temp=18.0,
            outdoor_now=2.0,
            summer_threshold=15.0,
            house_inertia=2.0,
            aggressiveness=3,
            preheat_enabled=True,
        )
        assert d.action != "braking"


def test_ore_currency_scaling_and_60min_intervals_and_dst():
    # 200 öre vs 100 öre should behave identically to 2.00 SEK vs 1.00 SEK
    sek = plan_heps_step(
        _intervals([2.0] * 6 + [1.0] * 18, minutes=60),
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        price_scale=1.0,
    )
    ore = plan_heps_step(
        _intervals([200.0] * 6 + [100.0] * 18, minutes=60),
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        price_scale=0.01,
    )
    assert sek.action == ore.action == "braking"
    assert abs(sek.desired_strength - ore.desired_strength) < 1e-6

    # DST 25-hour day (2026-10-25 Europe/Stockholm) with real UTC intervals
    sthlm = ZoneInfo("Europe/Stockholm")
    day_start = datetime(2026, 10, 25, 0, 0, tzinfo=sthlm).astimezone(timezone.utc)
    dst_ivs = _intervals([4.0] * 8 + [1.0] * 92, start=day_start, minutes=15)
    assert len(dst_ivs) == 100
    d_dst = plan_heps_step(
        dst_ivs,
        day_start,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
    )
    assert d_dst.action == "braking"


def test_saving_level_monotonicity_and_missing_weather_gating():
    ivs = _intervals([3.0] * 8 + [1.5] * 16)
    strengths = []
    for level in range(6):
        d = plan_heps_step(
            ivs,
            T0,
            target_temp=18.0,
            outdoor_now=2.0,
            summer_threshold=15.0,
            house_inertia=2.0,
            aggressiveness=level,
        )
        strengths.append(d.desired_strength)
    assert strengths[0] == 0.0
    assert all(strengths[i] <= strengths[i + 1] for i in range(5))

    # Missing weather forecast disables preheating when preheat_on_missing_forecast=False
    pre_ivs = _intervals([1.0] * 8 + [5.0] * 8 + [1.5] * 16)
    d_no_wx = plan_heps_step(
        pre_ivs,
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
        weather_available=False,
        preheat_on_missing_forecast=False,
    )
    assert d_no_wx.action != "preheating"


def test_build_heps_price_plan_and_shifted_cost():
    assert shifted_cost(-0.40, 0.88) == -0.40
    assert abs(shifted_cost(1.0, 0.88) - (1.0 / 0.88)) < 1e-9

    ivs = _intervals([1.0] * 8 + [5.0] * 8 + [2.2] * 8 + [1.0] * 16)
    plan = build_heps_price_plan(
        ivs,
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
        weather_available=True,
    )
    assert len(plan) == len(ivs)
    actions = {row["planned_action"] for row in plan}
    assert "braking" in actions
    assert "preheating" in actions
    assert all("planned_strength" in row and "reference_price" in row for row in plan)
