"""Passive measurements must not depend on comfort preferences."""

from copy import deepcopy
from datetime import timedelta
import asyncio
import json
from test_safe_mode_output import setup_sensor  # noqa:F401
import pytest

from custom_components.pumpsteer.response import ResponseHistory
from custom_components.pumpsteer.temperature_inputs import INDOOR_WEIGHT_KEYS
from test_response import START, DAY, release
from test_heps_integration import _setup_heps, _set_intervals

OLD, NEW = (60, 25, 15), (60, 20, 20)


def point(r, m, values, w=OLD, *, brake=False, load=None, held=(), clean=True):
    ts = START + m * 60
    r.observe(
        ts,
        key="physical",
        indoor=sum(i * j for i, j in zip(w, values)) / 100,
        outdoor=0.0,
        target=18.0,
        load=load,
        braking=brake,
        requested=brake,
        floor=17.5,
        clean=clean,
        rooms=dict(zip("abc", values)),
        room_weights=dict(zip("abc", w)),
        reports={k: START if k in held else ts for k in "abc"},
    )


def restored(r):
    data = json.loads(json.dumps(r.export()))
    fresh = ResponseHistory()
    fresh.restore(data)
    assert fresh.export() == data
    return fresh


@pytest.mark.parametrize("weights", [OLD, NEW])
def test_real_sensor_low_load_independent_of_weights(request, monkeypatch, weights):
    asyncio.run(low_sensor(request, monkeypatch, weights))


async def low_sensor(request, monkeypatch, weights):
    s, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    opts = s._config_entry.options
    opts.update(
        target_temperature=18.0,
        eco_setback_c=0.5,
        max_comfort_drop_c=1.0,
        indoor_temp_entity_2="sensor.b",
        indoor_temp_entity_3="sensor.c",
        heatpump_power_entity="sensor.meter",
    )
    opts.update(zip(INDOOR_WEIGHT_KEYS, weights))
    for k in ("b", "c", "meter"):
        states["sensor." + k] = deepcopy(states["sensor.indoor"])
    states["sensor.meter"].attributes = {"unit_of_measurement": "W"}
    for m in range(0, 126, 5):
        h = min(m / 50, 1)
        now = clock[0] = clock[0] + timedelta(minutes=5)
        for k, v in (
            ("indoor", 18 + 0.5 * h),
            ("b", 18 + 0.3 * h),
            ("c", 18 - 0.1 * h),
            ("outdoor", 0),
            ("meter", 110),
        ):
            u = states["sensor." + k]
            u.state = str(v)
            u.last_reported = u.last_updated = u.last_changed = now
        _set_intervals(s, [1.0] * 26, now)
        await s.async_update()
    summary = s._response.summary()
    assert summary["rooms"]["sensor.c"]["cooling_1h"] == -0.1
    assert "cooling_1h" not in summary["rooms"]["sensor.indoor"]
    assert summary["low_full"] == 0


@pytest.mark.parametrize("w", [OLD, NEW])
def test_room_watch_outlives_weighted_period(w):
    r = ResponseHistory()
    for m in range(-10, 161, 5):
        values = (
            (18, 18, 18)
            if m <= 0 or m >= 135
            else ((18.1, 18.0, 17.65) if m >= 60 else (17.95, 17.95, 17.6))
        )
        point(r, m, values, w, brake=m == -5, load="high")
    s = r.summary()
    assert s["rooms"]["c"]["release_recovery_target_min"] == 130
    assert s["rooms"]["c"]["release_recovery_start_min"] == 130
    assert s["period"]["minutes"] == (125 if w == OLD else 140)
    restored(r)


@pytest.mark.parametrize("simultaneous,expected", [(True, 0.2), (False, 0.12)])
def test_release_between_checkpoints_survives_reweight(simultaneous, expected):
    r = ResponseHistory()
    for m in range(-10, 121, 5):
        point(
            r,
            m,
            [
                17.8 if m == i else 18
                for i in ([45] * 3 if simultaneous else [35, 40, 45])
            ],
            brake=m < 0,
        )
    r = restored(r)
    point(r, 140, [18] * 3, NEW)
    assert r.summary()["drop"] == expected
    assert r.summary()["minimum_min"] == (45 if simultaneous else 35)
    assert r._pred_rows("release")[0].outcome == expected
    assert not r.summary()["verified"]


def test_reproject_every_horizon_and_settled():
    r = ResponseHistory()
    for m in range(0, 121, 5):
        point(r, m, (18, 18, 18 - m / 200), load="low")
    r = restored(r)
    point(r, 150, [18] * 3, NEW)
    s = r.summary()
    assert (s["low_15"], s["low_60"], s["settled_60"]) == (-0.015, -0.06, -0.06)


def test_weight_switch_does_not_create_outcome_or_discard_next_projection():
    r = ResponseHistory()
    for m in range(0, 61, 5):
        point(r, m, (20, 18, 16), OLD if m < 25 else NEW)
    assert all(e.drop == 0 and not any(e.changes) for e in r.events)
    r = ResponseHistory()
    for m in range(0, 181, 5):
        point(r, m, (19.0, 18.0, 15.0 + m / 200), (60, 30, 10))
    for m in range(185, 246, 5):
        point(r, m, (19.0, 18.0, 15.90), NEW)
    assert r.active["pi"].prediction == -0.0603
    assert r.summary()["pi"]["verified"] == 1


@pytest.mark.parametrize("silence", [(0, 5), (15, 20)])
def test_meter_return_observes_only_verified_suffix(silence):
    r = ResponseHistory()
    for m in range(0, 131, 5):
        point(
            r,
            m,
            [18] * 3,
            load="unknown_meter" if silence[0] <= m < silence[1] else "low",
        )
    assert r.summary()["low_full"] == 1
    assert not r.summary()["high"]
    assert (
        next(e for e in r.events if e.kind == "low" and e.checked).start
        == START + 60 * silence[1]
    )


def test_worse_than_perfect_reference_is_not_a_tie():
    r = ResponseHistory()
    for d, temp in enumerate((5, -6, 5, -6, 5, -6)):
        release(r, START + d * DAY, 0.10, out=temp)
    q = r.summary()
    assert not q["qualified"] and q["reason"] == "reference"
    assert q["mae"] == 0.06 and q["reference_mae"] == 0


def test_legacy_unknown_weights_never_qualify_or_seed_current_projection():
    r = ResponseHistory()
    for d in range(10):
        release(r, START + d * DAY, 0.10, out=0)
    r = restored(r)
    for e in r.events:
        e.key = "physical"
    point(r, 14400, [18] * 3)
    assert not r.summary()["verified"]
    assert not r._pred_rows("release")
    assert len(r.events) == 10


def test_changed_late_report_never_confirms_previous_hour_or_blocks_a_peer():
    r = ResponseHistory()
    for m in range(0, 126, 5):
        held = [k for k, due in (("a", 65), ("b", 70)) if m < due]
        point(r, m, [18.0 - 0.1 * (m >= 65), 18.0, 18.0], load="low", held=held)
    rooms = restored(r)
    point(rooms, 130, [17.90, 18.0, 18.0])
    s = rooms.summary()
    assert not s["low_full"]
    assert s["rooms"]["c"]["cooling_1h"] == 0.0
    assert s["rooms"]["b"]["cooling_1h"] == 0.0
    assert "cooling_1h" not in s["rooms"].get("a", {})


def test_separated_minima_cannot_add_up_after_weight_change():
    r = ResponseHistory()
    for m in range(-10, 125, 5):
        point(r, m, [18, 18 - 0.3 * (m == 35), 18 - 0.4 * (m == 45)], brake=m < 0)
    r = restored(r)
    point(r, 125, [18] * 3, NEW)
    s = r.summary()
    assert s["drop"] == 0.08 and s["minimum_min"] == 45
    assert not s["verified"] and not s["period"]


def test_reweight_and_back_during_ongoing_release_is_not_a_drop():
    r = ResponseHistory()
    for m in range(-10, 181, 5):
        point(r, m, (19, 18, 16), NEW if 15 <= m < 95 else OLD, brake=m < 0)
    assert not any(e.kind == "release" for e in r.events)
    assert r.summary()["pi_change"] == 0.0


def test_slow_house_return_cannot_delay_other_rooms_pi_evidence():
    histories = []
    for weights in (OLD, NEW):
        r = ResponseHistory()
        for m in range(-10, 190, 5):
            values = [18, 18, 18] if m <= 0 else [18.1, 18, 17.65]
            point(r, m, values, weights, brake=m < 0)
        histories.append(r.summary()["rooms"])
    assert histories[0]["a"]["count"] == histories[1]["a"]["count"] == 1


def test_new_low_can_start_after_release_even_when_power_stays_low():
    r = ResponseHistory()
    for m in range(-10, 195, 5):
        point(r, m, [18.0] * 3, brake=m < 0, load="low")
    assert r.summary()["low_full"] == 1
    assert not r.summary()["high"]
    assert next(e for e in r.events if e.kind == "low").start > START + 120 * 60


def test_completed_room_forecasts_do_not_change_when_future_data_arrive():
    r = ResponseHistory()
    for m in range(0, 121, 5):
        point(r, m, [18.0 - min(60, m) / 600] * 3)
    result = r.events[1].snapshot()
    assert result.rooms["a"]["m"] == 0.1
    assert result.rooms["a"]["p"] == pytest.approx(0.0994)
    for m in range(125, 246, 5):
        point(r, m, [17.90 + (m - 120) / 350] * 3)
    assert restored(r).events[1] == result


def test_repeated_pauses_do_not_recompute_history_or_retain_qualification(monkeypatch):
    r = ResponseHistory()
    for m in range(0, 61, 5):
        point(r, m, [18.0] * 3)
    before = r.summary()
    assert before["pi_hours"] == 1
    monkeypatch.setattr(r, "_history_summary", lambda: pytest.fail("unnecessary scan"))
    for _ in range(5):
        r.interrupt("external_heat")
        after = r.summary()
        assert after["sampling_paused"] is True
        assert after["pause_reason"] == "external_heat"
        assert after["pi"]["reason"] == before["pi"]["reason"] == "evidence"
    assert before["sampling_paused"] is False


@pytest.mark.parametrize("late,confirmed", [(18.0, True), (18.1, False)])
def test_early_report_cannot_verify_last_segment_or_block_peer(late, confirmed):
    r = ResponseHistory()
    for m in range(0, 66, 5):
        ts = START + 60 * m
        r.observe(
            ts,
            key="physical",
            indoor=18.0,
            outdoor=0.0,
            target=18.0,
            load="low",
            braking=False,
            floor=17.5,
            clean=True,
            rooms={"a": 18.0 if m < 65 else late, "b": 18.0},
            reports={"a": START + min(m, 5) * 60 if m < 65 else ts, "b": ts},
        )
        if m == 60:
            rooms = r.summary()["rooms"]
            assert "cooling_1h" not in rooms.get("a", {})
            assert rooms["b"]["cooling_1h"] == 0.0
    assert ("cooling_1h" in r.summary()["rooms"].get("a", {})) == confirmed


def test_paused_room_display_uses_physical_identity_without_polluting_history():
    r = ResponseHistory()
    for m in range(0, 65, 5):
        point(r, m, [18, 18, 18 - 0.1 * (m >= 55)], load="low")
    r = restored(r)
    r.interrupt("dhw")
    ids = {"hall": "c"}
    s = r.summary(room_ids=ids)
    assert s["rooms"]["hall"]["cooling_1h"] == -0.1
    s["rooms"]["hall"]["fire_spread"] = {"x": 1}
    assert "fire_spread" not in r.summary(room_ids=ids)["rooms"]["hall"]
    assert "hall" not in r.summary(room_ids={"office": "b"})["rooms"]


@pytest.mark.parametrize(
    "age,end,expected", [(60, 17.8, False), (60, 18.0, True), (1, 17.9, True)]
)
def test_two_hour_delta_is_not_an_hourly_change(age, end, expected):
    r = ResponseHistory()
    for m in range(0, 61, 5):
        ts = START + 60 * m
        r.observe(
            ts,
            key="same",
            indoor=18.0,
            outdoor=0.0,
            target=18.0,
            load=None,
            braking=False,
            requested=False,
            floor=17.5,
            clean=True,
            rooms={"slow": 18.0 if m < 60 else end, "fast": 18.0},
            reports={"slow": START - age * 60 if m < 60 else ts, "fast": ts},
        )
    rooms = r.summary()["rooms"]
    assert rooms["fast"]["count"] == 1
    assert bool(rooms.get("slow", {}).get("count")) == expected
