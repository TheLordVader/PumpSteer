"""Offline regression probes for post-brake evidence. No physical actuator."""

from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from custom_components.pumpsteer.price_planner import PriceInterval
from custom_components.pumpsteer.response import ResponseHistory
from custom_components.pumpsteer.response_metrics import (
    _BrakePeriod,
    summarize_room_tracks,
)
from custom_components.pumpsteer.telemetry import RunStats
from test_response import START


def interval(begin, end, p):
    return PriceInterval(
        *(datetime.fromtimestamp(START + x * 60, timezone.utc) for x in (begin, end)), p
    )


def test_duration_mid_slot_negative_prices_and_no_lookahead():
    b = _BrakePeriod(START + 60 * 10, 17.5)
    future = [interval(0, 30, 3), interval(30, 60, 1), interval(60, 210, 2)]
    b.freeze(START + 60 * 30, future, [180], "high", "SEK", 1)
    future.clear()
    assert b.forecast["expected"] == 1.8333
    assert b.forecast["minutes"] == 180 and b.forecast["price"] == 3
    assert b.forecast["verdict"] == "possible"
    b = _BrakePeriod(START, 17.5)
    b.freeze(
        START + 900,
        [interval(0, 15, -0.5), interval(15, 135, -0.25)],
        [],
        "high",
        "EUR",
    )
    assert b.forecast["verdict"] == "pi"
    assert b.forecast["margin"] == -0.25


@pytest.mark.parametrize("at", [14, 16, 130])
def test_gap_overlap_or_short_horizon(at):
    b = _BrakePeriod(START, 17.5)
    b.freeze(START + 900, [interval(0, 15, 3), interval(at, 135, 1)], [], "high", "SEK")
    assert b.forecast is None


def trial(load="high", disturbed=None, price=1, plan=True):
    r = ResponseHistory()
    for i in range(-1, 136):
        t = START + i * 60
        slot = t - t % 900
        r.observe(
            t,
            key="only",
            indoor=18.0,
            outdoor=1.0,
            target=18.0,
            floor=17.5,
            rooms={"r": 18.0},
            reports={"r": t},
            clean=i != disturbed,
            load=load,
            braking=0 <= i < 15,
            requested=0 <= i < 15,
            power_kw=1.0 if load == "high" else None,
            tariff=(3 if i < 15 else price, "kr", slot, slot + 900),
            plan=(START + 900, [interval(0, 15, 3), interval(15, 135, 1)], 0.5)
            if plan
            else None,
        )
    return r


def test_freeze_is_passive_and_no_fabricated_measurement():
    r = trial(price=2)
    assert (
        r.audit["expected"] == 1
        and r.audit["window_error"] == 1
        and "plan_error" not in r.audit
    )
    assert r.audit["active_min"] == 15 and r.audit["high_share"] == 100
    assert r.audit["recovery_kwh"] == 2
    assert r.export() == trial(price=2, plan=False).export()
    assert trial(disturbed=12).audit is None
    r = trial(load=None)
    assert r.audit["verdict"] == "load" and "observed" not in r.audit
    assert "high_share" not in r.audit
    new = ResponseHistory()
    new.restore(r.export())
    assert new.audit is None and new.export() == r.export()


@pytest.mark.parametrize("bad", ["unknown_meter", "water", "gap"])
def test_split_runs_are_not_short_cycles(bad):
    stats = RunStats()
    for i, load in enumerate(["low", "high", "high", bad, "high", "low"]):
        stats.sample(
            i * 30 + (300 if bad == "gap" and i >= 3 else 0),
            i,
            SimpleNamespace(
                load="high" if load == "gap" else load, disturbed=load == "water"
            ),
        )
    assert stats.starts == 1 and stats.runs == stats.short == 0


def test_health_boundary_and_late_join():
    stats = RunStats()
    for i in range(66):
        stats.sample(
            30 * i,
            15 if i < 2 else 10,
            SimpleNamespace(
                load="low" if i in (1, 62, 65) else "high", disturbed=False
            ),
        )
    result = stats.report({})
    assert result["starts"] == result["runs"] == 2
    assert result["short"] == 1 and result["max_step"] == 5
    assert not result["compressor"] and not result["valve"]


def test_room_minimum_relative_to_usual_and_late_dip():
    pi = SimpleNamespace(
        kind="pi", rooms={"a": {"c": [0] * 3, "o": -0.6}}, checked=False, target=18
    )
    drop = SimpleNamespace(
        kind="release",
        rooms={"a": {"c": [0] * 5, "s": 17.4, "d": 0, "ld": 0.15}},
        target=18,
    )
    info = summarize_room_tracks([pi, drop], {"hall": "a"})["hall"]
    assert info["falls"] == 1 and info["returns"] == 0
    assert info["bottom_vs_usual"] == -0.15
    assert info["release_drop"] == 0


def run_trace(loads, compressor=False):
    stats = RunStats()
    for i, load in enumerate(loads):
        stats.sample(
            i * 30,
            0,
            SimpleNamespace(load=load, disturbed=load == "water"),
            compressor=compressor,
        )
    return stats


@pytest.mark.parametrize("lead", [0, 2])
def test_prestart_run_on_and_dip(lead):
    stats = run_trace(
        ["low"] + ["starting"] * lead + ["high"] * 100 + ["starting"] * 4 + ["low"]
    )
    assert (stats.starts, stats.runs, stats.minutes, stats.short) == (1, 1, 50, 0)
    stats = run_trace(
        ["low", "high", "high", "starting", "high", "high", "starting", "low"]
    )
    assert (stats.starts, stats.runs, stats.minutes) == (1, 1, 2)


def test_single_pulse_requires_direct_status():
    seq = ["low", "starting", "high", "starting", "low"]
    assert run_trace(seq).starts == 0
    assert run_trace(seq, True).minutes == 0.5
    assert run_trace(["low", "high", "high", "starting", "water", "low"]).runs == 0
    assert run_trace(["starting", "high", "high", "low"]).starts == 0


@pytest.mark.parametrize("forecast,follow", [(120, 180), (180, 120), (120, 120)])
@pytest.mark.parametrize("missing", ["brake", "recovery", "none"])
def test_period_coverage_and_like_for_like_prices(forecast, follow, missing):
    b = _BrakePeriod(START, 17.5)
    b.freeze(
        START + 900,
        [interval(0, 135, 1), interval(135, 195, 4)],
        [forecast],
        "high",
        "kr",
        1,
    )
    for i in range(2 * (15 + follow) + 1):
        t = START + i * 30
        slot = START + i // 30 * 900
        transition = (i == 8 and missing == "brake") or (
            i == 32 and missing == "recovery"
        )
        b.add(
            t,
            18,
            i < 30,
            (1 if i < 270 else 4, "kr", slot, slot + 900),
            None if transition else 1.25,
            "starting" if transition else "high",
        )
    a = b.audit()
    assert a["follow_min"] == follow and a["release_shift_min"] == 0
    assert ("energy" in b.finish()) == (missing == "none")
    assert a.get("window_error") == (0 if forecast <= follow else None)
    if missing == "recovery":
        assert "observed" not in a and "recovery_kwh" not in a
    else:
        assert a["recovery_kwh"] == 1.25 * follow / 60
        assert a["observed"] == (2 if follow == 180 else 1)


def test_same_tariff_different_energy_shape_and_late_release():
    b = _BrakePeriod(START, 17.5)
    b.freeze(
        START + 900, [interval(0, 75, 1), interval(75, 150, 3)], [], "high", "kr", 1
    )
    for i in range(11):
        t = START + i * 900
        b.add(
            t,
            18,
            i < 2,
            (1 if i < 5 else 3, "kr", t, t + 900),
            1 if i < 5 else 2,
            "high",
        )
    a = b.audit()
    assert a["release_shift_min"] == 15 and a["window_error"] == 0
    assert a["observed"] > a["window_price"] and "error" not in a


def test_price_gap_does_not_remove_energy_or_invent_price():
    b = _BrakePeriod(START, 17.5)
    b.freeze(START + 900, [interval(0, 135, 1)], [], "high", "kr")
    for i in range(10):
        t = START + i * 900
        tariff = None if i == 3 else (1, "kr", t, t + 900)
        b.add(t, 18, i == 0, tariff, 1.25, "high")
    result = b.audit()
    assert result["recovery_kwh"] == 2.5
    assert "observed" not in result and "window_error" not in result
    assert "cost" not in b.finish()
