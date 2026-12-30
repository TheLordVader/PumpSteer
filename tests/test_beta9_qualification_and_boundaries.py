"""Targeted regression tests for PumpSteer 3.7.0-beta.9 fixes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from itertools import permutations

import ha_test_stubs  # noqa: F401
import pytest
from test_beta8_prestart_followup import _run
from test_response_rooms import START, restored

from custom_components.pumpsteer.response import ResponseHistory
from custom_components.pumpsteer.thermal_model import ThermalModel

T0 = datetime(2026, 1, 1, tzinfo=UTC)
TS = 1800000000


def _feed_day(tm: ThermalModel, day: int, drops: dict[str, float]) -> None:
    rooms = {rid: rid for rid in drops}
    for m in range(0, 100, 5):
        dt = T0 + timedelta(days=day, minutes=m)
        temps = {rid: 20.0 - m / 90.0 * drop for rid, drop in drops.items()}
        tm.observe(
            active=m < 95,
            now=dt,
            indoor=sum(temps.values()) / len(temps),
            outdoor=0.0,
            sensor_temps=temps,
            room_ids=rooms,
            room_reports={rid: dt.timestamp() for rid in rooms},
            basis="verified_idle",
        )


def test_qualification_is_permutation_invariant_across_room_ids() -> None:
    """Identical physical series must produce identical validity across room-ID orders."""
    summaries = []
    for ids in permutations(("a", "b", "c")):
        tm = ThermalModel()
        for day in range(6):
            _feed_day(
                tm,
                day,
                {ids[0]: 0.30, ids[1]: 0.30, ids[2]: 0.72 if day % 2 == 0 else 0.75},
            )
        before = tm.building_summary({k: k for k in ids})
        reborn = ThermalModel()
        reborn.restore_state(json.loads(json.dumps(tm.export_state())))
        after = reborn.building_summary({k: k for k in ids})
        assert before == after
        summaries.append((before["valid"], before["tau_learned_hours"]))
    assert len(set(summaries)) == 1


def test_retired_room_excluded_and_missing_forward_errors_invalidates() -> None:
    tm = ThermalModel()
    for day in range(4):
        _feed_day(tm, day, {"a": 0.30, "b": 0.30, "old": 1.50})
    for day in range(4, 10):
        _feed_day(tm, day, {"a": 0.30, "b": 0.30, "c": 0.30})
    assert tm.building_summary({"a": "a", "b": "b", "c": "c"})["valid"] is True

    saved = json.loads(json.dumps(tm.export_state()))
    del saved["forward_errors"]
    reborn = ThermalModel()
    reborn.restore_state(saved)
    assert reborn.building_summary({"a": "a", "b": "b", "c": "c"})["valid"] is False


def test_stale_start_rejected_peer_preserved_and_deferred_room_reanchors() -> None:
    """Stale pre-idle readings never create fake cooling; fresh mid-idle reports can start."""
    tm = ThermalModel()
    rooms = {"a": "a", "b": "b"}
    for m in range(0, 145, 5):
        dt = T0 + timedelta(minutes=m)
        # Room 'a' is fresh and cools; room 'b' starts stale (5h old) and stays flat after refresh.
        rep_b = dt.timestamp() - 18000 if m == 0 else dt.timestamp()
        temp_b = 18.5 if m == 0 else 18.1
        temp_a = 18.5 - 0.4 * min(1.0, m / 130.0)
        tm.observe(
            active=m < 140,
            now=dt,
            indoor=(temp_a + temp_b) / 2.0,
            outdoor=3.0,
            sensor_temps={"a": temp_a, "b": temp_b},
            room_ids=rooms,
            room_reports={"a": dt.timestamp(), "b": rep_b},
            basis="verified_idle",
        )
    summary = tm.room_summary(rooms)
    assert "a" in summary
    assert "b" not in summary

    # Room 'c' starts stale, then sends fresh reports and cools genuinely for 90 min.
    tm2 = ThermalModel()
    for m in range(0, 105, 5):
        dt = T0 + timedelta(minutes=m)
        if m == 0:
            temp_c = 19.0
            rep_c = dt.timestamp() - 18000
        else:
            temp_c = 18.6 - 0.005 * (m - 5)
            rep_c = dt.timestamp()
        tm2.observe(
            active=m < 100,
            now=dt,
            indoor=temp_c,
            outdoor=0.0,
            sensor_temps={"c": temp_c},
            room_ids={"c": "c"},
            room_reports={"c": rep_c},
            basis="verified_idle",
        )
    assert "c" in tm2.room_summary({"c": "c"})


@pytest.mark.parametrize("kind", ["release", "high"])
@pytest.mark.parametrize("late", [120, 140])
def test_late_confirmation_does_not_double_count_target_recovery(
    kind: str, late: int
) -> None:
    r = ResponseHistory()
    for sec in range(-300, 265 * 60 + 1, 30):
        m = sec / 60
        t = TS + sec
        v = 17.9 if m < 160 else 18.0
        brake = (m < 0 or 125 <= m < 135) and kind == "release"
        load = "low" if m < 0 or 120 < m < 135 else "high"
        r.observe(
            t,
            key="physical",
            indoor=v,
            outdoor=0.0,
            target=18.0,
            load=load,
            braking=brake,
            floor=17.5,
            requested=brake,
            clean=True,
            rooms={"a": v, "b": v, "c": v},
            room_weights={"a": 60, "b": 25, "c": 15},
            reports={"a": TS if 0 <= m < late else t, "b": t, "c": t},
        )
    reread = restored(r)
    pairs = [
        (
            e.kind,
            (e.start - TS) / 60,
            e.recovered,
            e.rooms.get("a", {}).get("rt"),
            e.rooms.get("b", {}).get("rt"),
        )
        for e in r.events
        if e.kind == kind
    ]
    assert pairs == [
        (
            e.kind,
            (e.start - TS) / 60,
            e.recovered,
            e.rooms.get("a", {}).get("rt"),
            e.rooms.get("b", {}).get("rt"),
        )
        for e in reread.events
        if e.kind == kind
    ]
    s = r.summary()
    field = ("release" if kind == "release" else "restart") + "_recovery_target_min"
    assert len(pairs) == 2
    assert sum(a is not None for _, _, _, a, _ in pairs) == 1
    assert s["rooms"]["a"].get(field) == s["rooms"]["b"].get(field) == s["recovery_min"]


@pytest.mark.parametrize("tail", [240, 270, 300])
def test_300s_prestart_pulse_with_tail_creates_no_false_restart(tail: int) -> None:
    b = 4800
    rows = [
        (0, False, 110),
        (b, True, 110),
        (b + 300, True, 250),
        (b + 330, True, 110),
        (b + 330 + tail, False, 110),
    ]
    r = _run(rows, target_start=6660, end=14400)
    assert not [e for e in r.events if e.kind == "high"]


def test_short_bounce_and_established_high_survive_kb_tail() -> None:
    # Genuine bounce within 300 s still records one restart.
    b = 4800
    bounce = _run(
        [
            (0, False, 110),
            (b, True, 110),
            (b + 30, True, 250),
            (b + 60, True, 240),
            (b + 90, True, 1400),
        ],
        target_start=b + 90,
        end=14400,
    )
    highs = [e for e in bounce.events if e.kind == "high"]
    assert len(highs) == 1 and highs[0].start == START + b + 90

    # Established heating cycle survives a 60 s KB post-run tail.
    tail = _run(
        [
            (0, False, 110),
            (4740, True, 110),
            (4800, True, 1400),
            (6600, True, 110),
            (6660, False, 110),
        ],
        target_start=4800,
        end=13000,
    )
    assert tail.summary()["high_full"] == 1
