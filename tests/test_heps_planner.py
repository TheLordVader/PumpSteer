"""Unit tests for HEPS-v4 pure economic planner (price_planner.py)."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from custom_components.pumpsteer.control_ramps import slew_rate_step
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


def test_preheat_accumulated_budget_caps_rising_and_v_shaped_prices():
    # Rising prices before a 1h expensive block (4 x 15 min = 60 min -> budget = 60 min)
    rising = [0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1] + [5.0] * 4 + [1.5] * 16
    ivs = _intervals(rising)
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
    pre_slots = [
        i for i, row in enumerate(plan[:8]) if row["planned_action"] == "preheating"
    ]
    assert len(pre_slots) <= 4  # 4 x 15 min = 60 min budget

    # V-shaped dip before a 1h expensive block: must still cap at 60 min total
    v_shape = [0.2, 0.6, 1.0, 0.8, 0.3, 0.7, 0.9, 1.0] + [5.0] * 4 + [1.5] * 16
    plan_v = build_heps_price_plan(
        _intervals(v_shape),
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
        weather_available=True,
    )
    assert sum(1 for row in plan_v[:8] if row["planned_action"] == "preheating") <= 4

    # Direct step check: once 60 min is spent on the overlapping block, planner stops preheating
    block_start = T0 + timedelta(minutes=15 * 8)
    block_end = block_start + timedelta(minutes=60)
    d_exhausted = plan_heps_step(
        ivs[4:],
        T0 + timedelta(minutes=60),
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
        weather_available=True,
        preheat_used=(block_start, block_end, 60.0),
    )
    assert d_exhausted.action == "normal"
    assert d_exhausted.reason == "preheat_budget_reached"

    # A later non-overlapping expensive block gets a fresh budget
    two_blocks = [0.5] * 4 + [5.0] * 4 + [1.5] * 16 + [0.5] * 4 + [5.0] * 4 + [1.5] * 16
    plan_two = build_heps_price_plan(
        _intervals(two_blocks),
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
        weather_available=True,
    )
    assert any(row["planned_action"] == "preheating" for row in plan_two[:4])
    assert any(row["planned_action"] == "preheating" for row in plan_two[24:28])


def test_slew_rate_step_cadence_cap_and_zero_crossing():
    # 5-minute polling with ramp_in=15 min reaches 1.0 in exactly 3 steps (matches offline)
    cur = 0.0
    last = T0
    for step in range(1, 4):
        cur, last = slew_rate_step(
            cur, 1.0, last, T0 + timedelta(minutes=5 * step), 15.0, 15.0
        )
    assert abs(cur - 1.0) < 1e-9

    # 30-second polling with ramp_in=15 min advances 1/30 per step (not throttled)
    cur_30s, last_30s = slew_rate_step(
        0.0, 1.0, T0, T0 + timedelta(seconds=30), 15.0, 15.0
    )
    assert abs(cur_30s - (30.0 / 900.0)) < 1e-9
    assert last_30s == T0 + timedelta(seconds=30)

    # Long gap (> 300s) is capped at 300s
    cur_gap, _ = slew_rate_step(0.0, 1.0, T0, T0 + timedelta(hours=2), 15.0, 15.0)
    assert abs(cur_gap - (300.0 / 900.0)) < 1e-9

    # Backwards/duplicate timestamp does not advance ramp
    cur_back, last_back = slew_rate_step(
        0.4, 1.0, T0, T0 - timedelta(seconds=10), 15.0, 15.0
    )
    assert cur_back == 0.4
    assert last_back == T0


def test_short_spike_t_plus_9s_and_active_brake_hysteresis():
    # Reproduce overnight dip/spike edge case at T0 + 9s:
    # Two 15-min slots [00:30-00:45]=0.97, [00:45-01:00]=0.886 before a 15-min dip 0.511,
    # followed by [01:15-03:15] ~0.85, and recovery [03:30-05:30]=0.45.
    prices = [
        0.970,
        0.886,
        0.511,
        0.912,
        0.834,
        0.840,
        0.651,
        0.806,
        0.825,
        0.591,
        0.988,
        0.958,
        0.745,
        0.467,
        0.401,
        0.401,
        0.497,
        0.494,
        0.374,
        0.447,
    ] + [2.2] * 24
    ivs = _intervals(prices)

    # At T0 + 9 seconds (00:30:09), unclipped profitable block is 30 min -> must brake, NOT short_spike
    d_9s = plan_heps_step(
        ivs,
        T0 + timedelta(seconds=9),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=False,
    )
    assert d_9s.action == "braking"
    assert 29.5 <= d_9s.profitable_minutes < 30.0
    assert d_9s.scheduled_block_minutes >= 30.0

    # At 00:45:09 (second 15-min slot of the 30-min block), currently_braking=True keeps braking
    d_cont = plan_heps_step(
        ivs,
        T0 + timedelta(minutes=15, seconds=9),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=True,
    )
    assert d_cont.action == "braking"

    # When NOT already braking and only 15 min remains before dip, short_spike still gates entry
    d_fresh_15m = plan_heps_step(
        ivs[1:],
        T0 + timedelta(minutes=15, seconds=9),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=False,
    )
    assert d_fresh_15m.action == "normal"
    assert d_fresh_15m.reason == "short_spike"

    # build_heps_price_plan mirrors active-brake hysteresis on slot 1 (00:45-01:00)
    plan = build_heps_price_plan(
        ivs,
        T0,
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
    )
    assert plan[0]["planned_action"] in ("braking", "recovery_hold")
    assert plan[1]["planned_action"] in ("braking", "recovery_hold")
    assert plan[2]["planned_action"] == "normal"

    # Slot-0 UI parity: when currently_braking=True on the last 15-min slot before dip,
    # build_heps_price_plan matches live controller and shows braking/recovery_hold at slot 0.
    plan_cont = build_heps_price_plan(
        ivs[1:],
        T0 + timedelta(minutes=15, seconds=9),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=True,
    )
    assert plan_cont[0]["planned_action"] in ("braking", "recovery_hold")

    # Zero-crossing uses ramp_out to reach 0 and ramp_in beyond 0:
    # From +0.1 with ramp_out=15m (rate=1/900) and ramp_in=30m (rate=1/1800) over 300s:
    # 90s to reach 0.0, then 210s * (1/1800) = -0.116666...
    crossed, _ = slew_rate_step(0.1, -1.0, T0, T0 + timedelta(seconds=300), 30.0, 15.0)
    assert abs(crossed - (-210.0 / 1800.0)) < 1e-9


def test_late_entry_14min_into_30min_block_rejected_and_continuation_preserved():
    prices = [0.75, 0.75, 0.45] + [0.75] * 10 + [0.45] * 8 + [1.2] * 20
    ivs = _intervals(prices)

    d_14m = plan_heps_step(
        ivs,
        T0 + timedelta(minutes=14),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=False,
    )
    assert d_14m.action == "normal"
    assert d_14m.reason == "short_spike"
    assert d_14m.profitable_minutes == 16.0
    assert d_14m.scheduled_block_minutes == 30.0

    d_4m59 = plan_heps_step(
        ivs,
        T0 + timedelta(minutes=4, seconds=59),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=False,
    )
    assert d_4m59.action == "braking"
    assert 25.0 <= d_4m59.profitable_minutes < 26.0
    assert d_4m59.scheduled_block_minutes == 30.0

    d_cont = plan_heps_step(
        ivs,
        T0 + timedelta(minutes=15, seconds=9),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=True,
    )
    assert d_cont.action == "braking"
    assert d_cont.profitable_minutes == 14.85


def test_afterheat_forecast_limits_saturated_request_by_source():
    from custom_components.pumpsteer.price_planner import _gain_at

    def step(curves, later=1.5):
        return plan_heps_step(
            _intervals([0.5] * 4 + [5.0] * 8 + [later] * 20),
            T0,
            target_temp=18,
            outdoor_now=2,
            summer_threshold=15,
            house_inertia=2,
            aggressiveness=3,
            preheat_enabled=True,
            preheat_headroom_c=0.7,
            heat_curves=curves,
            external_heat_gain_c=sum(g for g, _ in curves),
            external_heat_remaining_hours=max((t for _, t in curves), default=0),
        )

    assert step((), 0.25).action == "braking"
    assert step((), 0.5).action == "normal"
    assert step(()).desired_strength == -1
    short = ((0.6, 0.25), (0.4, 3.0))
    assert _gain_at(1, short) == _gain_at(1, short[1:])
    assert step(short) == step(short[::-1])
    assert -1 < step(short).desired_strength < step(((1.0, 3.0),)).desired_strength < 0
    assert step(((2.0, 4.0),)).action == "normal"


def test_short_recovery_and_equal_rate_before_short_peak():
    for after in ([0.5] * 4, [1.0] * 8):
        decision = plan_heps_step(
            _intervals([1.0] + [8.0] * 4 + after),
            T0,
            target_temp=18,
            outdoor_now=2,
            summer_threshold=15,
            house_inertia=2,
            aggressiveness=3,
            preheat_enabled=True,
        )
        assert decision.action != "preheating", after


def test_plan_uses_original_tail_time_constant():
    from custom_components.pumpsteer.price_planner import _compute_reference_price

    ivs = _intervals([0.5] * 8 + [5.0] * 8 + [1.0] * 20)
    plan = build_heps_price_plan(
        ivs,
        T0,
        target_temp=18,
        outdoor_now=2,
        summer_threshold=15,
        house_inertia=2,
        aggressiveness=3,
        external_heat_gain_c=1.4,
        external_heat_remaining_hours=2,
    )
    for i in [4, 8, 10]:
        ref = _compute_reference_price(
            ivs[i:],
            18,
            True,
            now=T0,
            fallback_outdoor=2,
            external_heat_gain_c=1.4,
            external_heat_remaining_hours=2,
        )
        assert plan[i]["reference_price"] == round(ref, 4)


def test_reference_does_not_switch_units_when_heat_decays():
    prices = [2.0] + [3.2] * 9 + [1.5] * 86

    def decide(weather, gain):
        return plan_heps_step(
            _intervals(prices, outdoor=weather),
            T0,
            target_temp=18,
            outdoor_now=2,
            summer_threshold=15,
            house_inertia=2,
            aggressiveness=3,
            preheat_enabled=False,
            solar_gain_c_per_100wm2=0,
            external_heat_gain_c=gain,
            external_heat_remaining_hours=1,
            heat_curves=((gain, 1),) if gain else (),
        )

    for gain in (0.0001, 0.1, 1):
        explicit = decide(2, gain)
        for weather in (None, [None, 2] * 48):
            d = decide(weather, gain)
            assert abs(d.reference_price - explicit.reference_price) < 1e-8
            assert abs(d.desired_strength - 0.155097) < 1e-5
    assert abs(decide(None, 0).reference_price - 1.664583) < 1e-6


def test_reference_price_consistent_on_partial_weather_and_solar_horizons():
    from custom_components.pumpsteer.price_planner import _compute_reference_price

    # First 4q at 2.00, 4q recovery at 1.00, 40q at 3.20 (with weather), 48q at 0.80 (beyond forecast).
    prices = [2.00] * 4 + [1.00] * 4 + [3.20] * 40 + [0.80] * 48
    ivs_full = _intervals(prices, outdoor=2.0)
    ivs_partial = _intervals(
        prices, outdoor=[2.0 if i < 48 else None for i in range(96)]
    )

    d_full = plan_heps_step(
        ivs_full,
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        price_scale=1.0,
        weather_available=True,
    )
    d_partial = plan_heps_step(
        ivs_partial,
        T0,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        price_scale=1.0,
        weather_available=True,
    )
    assert d_full.reason == "economic_brake"
    assert d_partial.reason == "economic_brake"
    assert abs(d_partial.reference_price - d_full.reference_price) < 1e-9
    assert abs(d_partial.desired_strength - d_full.desired_strength) < 1e-9

    # Without explicit fallback_outdoor, mean available forecast temperature avoids 16x jumps.
    ref_no_fb = _compute_reference_price(
        ivs_partial, 18.0, use_weather=True, now=T0, fallback_outdoor=None
    )
    assert abs(ref_no_fb - d_full.reference_price) < 1e-9

    # Partial solar_wm2=0.0 on the first half must match full 2.0C weighting.
    step = timedelta(minutes=15)
    ivs_solar_partial = [
        PriceInterval(
            start=T0 + step * i,
            end=T0 + step * (i + 1),
            price=float(prices[i]),
            outdoor_temp=None,
            solar_wm2=0.0 if i < 48 else None,
        )
        for i in range(96)
    ]
    ref_solar = _compute_reference_price(
        ivs_solar_partial,
        18.0,
        use_weather=True,
        now=T0,
        fallback_outdoor=2.0,
        solar_gain_c_per_100wm2=0.5,
    )
    assert abs(ref_solar - d_full.reference_price) < 1e-9

    # Constant prices remain invariant across partial weather, solar, and negative values.
    for constant in (1.5, -0.4):
        const_ivs = _intervals(
            [constant] * 96, outdoor=[2.0 if i < 48 else None for i in range(96)]
        )
        ref_const = _compute_reference_price(
            const_ivs, 18.0, use_weather=True, now=T0, fallback_outdoor=2.0
        )
        assert abs(ref_const - constant) < 1e-9

    # Weather-free, solar-free, external-heat-free horizons stay uniformly weighted.
    ivs_none = _intervals(prices, outdoor=None)
    ref_none = _compute_reference_price(
        ivs_none,
        18.0,
        use_weather=True,
        now=T0,
        fallback_outdoor=2.0,
        solar_gain_c_per_100wm2=0.0,
    )
    assert abs(ref_none - sum(prices) / len(prices)) < 1e-9

    # Warm weather clamps demand_w smoothly at 0.5 (with solar/ext) or 1.0 (without).
    ivs_warm = _intervals(
        [2.0] * 48 + [1.0] * 48,
        outdoor=[18.0 if i < 48 else None for i in range(96)],
    )
    ref_warm = _compute_reference_price(
        ivs_warm, 18.0, use_weather=True, now=T0, fallback_outdoor=18.0
    )
    assert abs(ref_warm - 1.5) < 1e-9
