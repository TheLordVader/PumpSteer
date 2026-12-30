"""Blind outcome, migration and side-effect counterexamples for 3.7."""

import json
import pytest

from custom_components.pumpsteer.response import ResponseHistory, _quality, _Event
from test_response import START, DAY, cycle, release, sample


def test_pi_only_full_hour_is_measured_even_without_power_or_releases():
    r = ResponseHistory()
    for m in range(0, 181, 5):
        cycle(
            r,
            m,
            x=18 - m / 600,
            load=None,
            rooms={"hall": 18 - m / 600},
            reports={"hall": START + 60 * m},
        )
    s = r.summary()
    assert s["pi_hours"] == 3 and s["pi"]["verified"] == 1
    assert s["rooms"]["hall"]["change"] == -0.1
    assert not (s["high"] or s["low"] or s["qualified"])
    assert not s["recovered"] and not s["unresolved"]
    old = json.loads(json.dumps(r.export()))
    u = ResponseHistory()
    u.restore(old, START + 181 * 60)
    assert u.export() == old
    # The same room continues under new weights. A mixed aggregate cannot.
    u.observe(
        START + 182 * 60,
        key="new",
        indoor=18,
        outdoor=0,
        target=18,
        load="high",
        braking=False,
        floor=17.5,
        clean=True,
        rooms={"hall": 18},
        reports={"hall": START + 182 * 60},
    )
    assert not u.summary()["pi_hours"]
    assert u.summary()["rooms"]["hall"]["count"] == 3


def test_inverter_without_idle_and_sparse_reporting_never_invents_a_stop():
    r = ResponseHistory()
    for m in range(0, 181, 5):
        cycle(
            r,
            m,
            load="high",
            rooms={"a": 18, "b": 18},
            reports={"a": START + 60 * m, "b": START},
        )
    assert not r.summary()["pi_hours"]
    assert not r.summary()["high"]
    assert not r.summary()["low"]
    assert r.summary()["rooms"]["a"]["count"] == 3
    assert "b" not in r.summary()["rooms"]
    cycle(
        r,
        185,
        load="high",
        rooms={"a": 18, "b": 18},
        reports={"a": START + 60 * 185, "b": START + 60 * 184},
    )
    assert r.summary()["pi_hours"] == 3
    assert r.summary()["rooms"]["b"]["count"] == 3
    assert not r.summary()["pi"]["verified"]  # no forecast existed at origin


@pytest.mark.parametrize("m0,expected", [(59, 0), (60, 1), (61, 1)])
def test_end_before_next_load(m0, expected):
    r = ResponseHistory()
    for m in range(-1, m0 + 1):
        cycle(r, m, load="low" if 0 <= m < m0 else "high")
    assert r.summary()["low_full"] == expected


def test_do_not_extend_old_load_to_next_late_sample():
    r = ResponseHistory()
    for m in [*range(-5, 60, 5), 65]:
        cycle(r, m, load="low" if 0 <= m < 60 else "high")
    assert not r.summary()["low_full"]


def test_release_two_clocks_and_censored_return():
    r = ResponseHistory()
    for m in range(-5, 211, 5):
        cycle(
            r,
            m,
            x=18 if m < 5 or m >= 210 else 17.9 if m < 125 else 17.7,
            brake=m < 0,
            request=m < 0,
        )
    s = r.summary()
    assert s["minimum_min"] == 5 and s["recovery_min"] == 85
    assert s["return_min"] == 210 and s["last_minimum_min"] == 125
    assert s["drop"] == 0.1 and s["last_drop"] == 0.3
    restored = ResponseHistory()
    restored.restore(r.export(), START + 200 * 60)
    sample(restored, START + 201 * 60)
    assert not restored.summary()["recovered"]


def test_simple_tie_is_reliable_simple_without_claiming_extra_skill():
    r = ResponseHistory()
    for d in range(10):
        release(r, START + d * DAY, 0.10)
    s = r.summary()
    # 3.7.0-beta.2 separates forecast reliability from beating simple rules:
    # an accurate simple median is verified (`ready_simple`), NOT self-disqualified!
    assert s["verified"] >= 5 and s["mae"] == 0
    assert s["forecast_reliable"] is True
    assert s["beats_reference"] is False
    assert s["reason"] == "ready_simple"
    assert s["qualified"] is True
    assert s["control_benefit"]["proven"] is False


def test_old_miss_is_not_a_season_veto_and_recent_ones_are_counted():
    rows = []
    for i in range(18):
        x = 0.07 if i % 2 else 0.04
        rows.append(
            _Event(
                "a",
                "release",
                START + i * DAY,
                18,
                0,
                x,
                0.055,
                [0] * 5,
                0.31 if not i else x,
                60,
                None,
                START + i * DAY + 7200,
                checked=True,
            )
        )
    assert _quality(rows, 18, 0.01)["qualified"]
    rows[-1].drop = 0.31
    assert _quality(rows, 18, 0)["reason"] == "under"
    assert not _quality(rows, 18, -20)["qualified"]


def test_incomplete_shadow_does_not_count_as_a_decision():
    r = ResponseHistory()
    for d in range(12):
        out = (-6, 6)[d % 2]
        release(r, START + d * DAY, 0.01 * (18 - out), out)
    t = START + 12 * DAY
    sample(r, t - 15 * 60)
    for m in range(-10, 121, 5):
        sample(r, t + 60 * m, 17.6, brake=m < 0, out=-22 if m == -5 else 0)
    assert r.summary()["evaluated"] == 0
    assert r.summary()["partial_brakes"] >= 1


def test_untrusted_event_extension_is_ignored_and_snapshot_does_not_alias():
    r = ResponseHistory()
    for m in range(0, 61, 5):
        cycle(r, m, rooms={"hall": 18}, reports={"hall": START + 60 * m})
    snap = r.export()
    snap["events"][0]["rooms"]["hall"]["c"][0] = float("nan")
    assert r.summary()["rooms"]["hall"]["change"] == 0
    n = ResponseHistory()
    n.restore(snap)
    assert not n.events


def test_brake_price_boundaries_and_continuing_recovery():
    r = ResponseHistory()
    # Brake for 10 minutes, ramp 10 minutes, target 180 min after decision.
    # An interval straddles the tariff boundary. Power is a measured 2 kW.
    cycle(r, -20)
    for m in range(-10, 181, 5):
        boundary = START + 12 * 60
        tariff = (
            (2.0, "EUR/kWh", START - 3600, boundary)
            if m < 12
            else (0.5, "EUR/kWh", boundary, START + 20000)
        )
        cycle(
            r,
            m,
            18 if m < 0 or m >= 180 else 17.4,
            brake=m < 10,
            request=m < 0,
            tariff=tariff,
            power_kw=2,
        )
    s = r.summary()["period"]
    assert s["minutes"] == 190 and s["below_min"] == 180 and s["cheap_min"] == 168
    assert s["cost"] == pytest.approx((2 * 22 + 0.5 * 168) / 30, abs=0.00051)
    assert s["energy"] == pytest.approx(190 / 30, abs=0.00051)
    assert s["returned"] == 180 and s["ramp"] == 10
    assert not r.summary()["evaluated"]
    assert r.summary()["partial_brakes"] == 1
    n = ResponseHistory()
    n.restore(json.loads(json.dumps(r.export())), START + 181 * 60)
    cycle(n, 185)
    assert n.summary()["period"] == s


@pytest.mark.parametrize("missing", ["power", "slot", "unit", "skip"])
def test_cost_never_fills_missing_power_or_price_coverage(missing):
    r = ResponseHistory()
    cycle(r, -20)
    for m in range(-15, 126, 5):
        kw = 1.0
        price = (2.0, "EUR/kWh", START - 3600, START + 20000)
        if m == 10:
            if missing == "power":
                kw = None
            elif missing == "slot":
                price = None
            elif missing == "unit":
                price = (200.0, "ct/kWh", price[2], price[3])
            else:
                price = (0.5, "EUR/kWh", START + 720, price[3])
        cycle(r, m, 18, brake=m < 0, request=m < 0, tariff=price, power_kw=kw)
    period = r.summary()["period"]
    assert "cost" not in period and "energy" not in period
    assert ("cheap_min" in period) == (missing == "power")
    assert period["observed"] == 0


def test_a_missed_start_never_credits_an_alternative():
    r = ResponseHistory()
    for d in range(12):
        out = (-6, 6)[d % 2]
        release(r, START + d * DAY, 0.01 * (18 - out), out)
    t = START + DAY * 12
    previous = r.summary()["partial_brakes"]
    sample(r, t, 17.6, brake=True)
    sample(r, t + 60, 17.6, brake=True)
    sample(r, t + 120, 17.6, brake=False)
    assert (
        not r.summary()["evaluated"] and r.summary()["partial_brakes"] == previous + 1
    )
    assert not r.summary()["proposed_min"]


def test_complete_room_trace_is_not_reapplied_to_a_replacement_sensor():
    r = ResponseHistory()
    for m in range(0, 61, 5):
        cycle(
            r,
            m,
            rooms={"hall": 18},
            reports={"hall": START + 60 * m},
            room_ids={"hall": "old"},
        )
    assert r.summary()["rooms"]["hall"]["count"] == 1
    cycle(
        r,
        65,
        rooms={"hall": 18},
        reports={"hall": START + 65 * 60},
        room_ids={"hall": "new"},
    )
    assert not r.summary()["rooms"]


def test_legacy_observations_roundtrip_and_updates_do_not_mutate_saved_data():
    r = ResponseHistory()
    release(r, START, 0.2)
    snap = r.export()
    row = snap["events"][0]
    for k in (
        "return_min",
        "late_min",
        "late_drop",
        "rooms",
        "method",
        "normalized",
        "trend",
        "bill",
    ):
        row.pop(k, None)
    r.restore(snap)
    assert len(r.events) == 1 and r.events[0].drop == 0.2
    assert r.events[0].checked and r.events[0].return_min is None
    release(r, START + DAY, 0.3)
    assert r.summary()["verified"] == 1 and r.summary()["releases"] == 2


def test_frozen_prediction_never_includes_current_outcome():
    h = ResponseHistory()
    for d in range(10):
        release(h, START + d * DAY, 0.15 + d / 100)
    for x in [0.01, 0.88]:
        n = ResponseHistory()
        n.restore(h.export())
        release(n, START + DAY * 11, x)
        if x == 0.01:
            first = n.events[-1].prediction
        else:
            assert n.events[-1].prediction == first


def test_a_room_can_be_cold_behind_a_comfortable_weighted_mean():
    r = ResponseHistory()
    for m in range(0, 61, 5):
        cycle(
            r,
            m,
            load=None,
            rooms={"hall": 17.1, "study": 18.9},
            reports={"hall": START + 60 * m, "study": START + 60 * m},
        )
    outcome = r.summary()["rooms"]
    assert outcome["hall"]["below"] == 1 and outcome["hall"]["comparable"] == 1
    assert outcome["study"]["below"] == 0 and outcome["study"]["offset"] == 0.9
    assert not r.summary()["qualified"] and not r.shadow


def test_pre_37_shadow_does_not_count_as_verified():
    r = ResponseHistory()
    r.restore({"events": [], "shadow": [["a", START, 90.0]]}, START + 10)
    cycle(r, 5)
    assert r.summary()["partial_brakes"] == 1
    assert not r.summary()["earlier"] and not r.summary()["evaluated"]


def test_restore_bound_and_compaction_on_three_months_of_ordinary_heat():
    r = ResponseHistory()
    for d in range(90):
        for m in range(0, 181, 15):
            t = START + DAY * d + 60 * m
            r.observe(
                t,
                key="a",
                indoor=18.0,
                outdoor=0.0,
                target=18.0,
                load=None,
                braking=False,
                floor=17.5,
                clean=True,
                rooms={"room": 18},
                reports={"room": t},
            )
    data = r.export()
    assert len(data["events"]) == 72
    n = ResponseHistory()
    n.restore(json.loads(json.dumps(data)), t)
    assert data == n.export()
    assert len(json.dumps(data)) < 40000


def test_one_confirmed_room_updates_without_false_aggregate_confirmation():
    r = ResponseHistory()
    for m in range(0, 61, 5):
        cycle(r, m, rooms={"a": 18, "b": 18}, reports={"a": START + 60 * m, "b": START})
    assert r.summary()["pi_hours"] == 0 and len(r.summary()["rooms"]) == 1
    cycle(
        r,
        65,
        rooms={"a": 18, "b": 18.1},
        reports={"a": START + 3900, "b": START + 3900},
    )
    assert not r.summary()["pi_hours"]


def test_late_unchanged_report_cannot_travel_back_in_time():
    r = ResponseHistory()
    for m in range(0, 71, 5):
        cycle(r, m, rooms={"a": 18}, reports={"a": START if m < 70 else START + 60 * m})
    assert r.summary()["pi_hours"] == 1
    n = ResponseHistory()
    n.restore(r.export(), START + 65 * 60)
    assert not n.events


def test_live_detail_is_not_written_on_each_recorder_sample():
    from custom_components.pumpsteer.sensor import PumpSteerSensor

    assert "response_detail" in PumpSteerSensor._unrecorded_attributes
    assert "thermal_response" not in PumpSteerSensor._unrecorded_attributes
