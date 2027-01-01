"""Chronological, strictly observational response and HEPS shadow checks."""

import json
import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401
from custom_components.pumpsteer.response import ResponseHistory

DAY = 86400
START = 1800000000


def sample(r, t, x=18, mode="low", brake=False, key="a", out=0, floor=17.5, ok=True):
    return r.observe(
        t,
        key=key,
        indoor=x,
        outdoor=out,
        target=18,
        load=mode,
        braking=brake,
        floor=floor,
        clean=ok,
    )


def release(r, t, drop=0.20, out=0, x=18):
    for m in range(-30, 121, 5):
        sample(r, t + 60 * m, x - drop * max(0, m) / 120, brake=m < 0, out=out)


def test_short_and_interrupted_and_no_join_on_restart():
    r = ResponseHistory()
    for m in range(0, 51, 5):
        sample(r, START + m * 60, 18 - m / 300, mode="high" if m == 0 else "low")
    assert r.summary()["low"] == 1
    assert len(r.export()["events"][0]["changes"]) == 2
    r.interrupt()
    saved = r.export()
    n = ResponseHistory()
    n.restore(json.loads(json.dumps(saved)))
    sample(n, START + 55 * 60)
    assert n.export() == saved
    assert n.summary()["low"] == 1
    sample(n, START + 60 * 60, key="b")
    assert n.summary()["low"] == 0 and n.export() == saved


def test_forward_forecasts_and_real_restarts():
    r = ResponseHistory()
    release(r, START)
    release(r, START + DAY, 0.1)
    assert r.summary()["verified"] == 1
    assert r.summary()["mae"] == pytest.approx(0.1)
    assert not r.summary()["qualified"]
    for m in range(0, 41, 5):
        sample(r, START + 2 * DAY + 60 * m, 17.8 + m / 100, mode="high" if m else "low")
    assert r.summary()["recovered"] == 1
    assert r.summary()["recovery_min"] == 15


def test_weather_and_dequalification_and_no_duplicate_proposal():
    r = ResponseHistory()
    # Different gradients but identical normalized decline.
    for day in range(12):
        out = (-6, 6)[day % 2]
        release(r, START + day * DAY, 0.01 * (18 - out), out)
    t = START + 12 * DAY
    sample(r, t, 17.6, out=-18)
    assert not r.summary()["qualified"]
    sample(r, t + 300, 17.6)
    assert r.summary()["qualified"]
    release(r, t + 2400, 0.8, x=17.6)
    s = r.summary()
    assert s["earlier"] == 1 and s["proposed_min"] == 30
    assert not s["qualified"]
    assert s["reason"] == "under" or s["reason"] == "skill"
    sample(r, t + 45 * DAY)
    assert not r.summary()["earlier"] and not r.summary()["qualified"]


def test_no_release_across_fault_or_mixed_heat():
    r = ResponseHistory()
    release(r, START)
    for m in range(-30, 121, 5):
        sample(r, START + DAY + m * 60, brake=m < 0, ok=m != 40)
    assert r.summary()["releases"] == 1
    assert r.summary()["verified"] == 0
    assert r.summary()["evaluated"] == 0
    n = ResponseHistory()
    n.restore({"events": [{}, None], "shadow": ["bad"]})
    assert not n.export()["events"]


def test_release_shadow_has_no_control_side_effects(request, monkeypatch):
    from datetime import timedelta
    from test_heps_integration import _setup_heps
    from test_min_brake_price import step
    from custom_components.pumpsteer import sensor as integration, ohmigo
    from custom_components.pumpsteer.savings import SavingsSample

    def trace(trained):
        s, d, clock = _setup_heps(request, monkeypatch, preheat_on=False)
        s._config_entry.options.update(eco_setback_c=0.5, max_comfort_drop_c=1.0)
        s.hass.services.calls.clear()
        monkeypatch.setattr(ohmigo, "_modbus_last_push_by_entry", {})
        samples = []
        monkeypatch.setattr(
            integration,
            "async_dispatcher_send",
            lambda *a: (
                samples.append(a[-1]) if isinstance(a[-1], SavingsSample) else None
            ),
        )
        step(s, d, clock, [1.0] * 24)
        if trained:
            key = s._response.key
            ids = s._response.room_ids
            weights = s._response.room_weights
            assert key
            for day in range(12):
                out = (-6, 6)[day % 2]
                for m in range(-30, 121, 5):
                    s._response.observe(
                        clock[0].timestamp() - (13 - day) * DAY + 60 * m,
                        key=key,
                        rooms=dict.fromkeys(
                            ids, 21 - 0.03 * (21 - out) * max(0, m) / 120
                        ),
                        room_weights=weights,
                        room_ids=ids,
                        indoor=21 - 0.03 * (21 - out) * max(0, m) / 120,
                        outdoor=out,
                        load=None,
                        braking=m < 0,
                        clean=True,
                        target=21,
                        floor=None,
                    )
        rows = []
        for i in range(20):
            clock[0] += timedelta(minutes=1)
            a = step(
                s, d, clock, ([5.0] * 8 + [0.5] * 16) if 1 <= i < 10 else [1.0] * 24
            )
            rows.append(
                (
                    s.state,
                    {
                        k: v
                        for k, v in a.items()
                        if k not in ("thermal_response", "response_detail")
                    },
                )
            )
        snap = s.extra_restore_state_data.as_dict()
        snap.pop("response_v1")
        assert samples and s.hass.services.calls
        assert any(a["brake_factor"] > 0 for _, a in rows if "brake_factor" in a)
        return a["thermal_response"], (rows, samples, list(s.hass.services.calls), snap)

    blank, base = trace(False)
    shadow, replay = trace(True)
    assert (
        shadow["earlier"] == 1
        and shadow["proposed_min"] == 9
        and not blank["evaluated"]
    )
    assert replay == base


def test_new_context_does_not_inherit_certification_or_forecasts():
    r = ResponseHistory()
    for i in range(9):
        release(r, START + i * DAY, 0.01 * (24 if i % 2 else 12), -6 if i % 2 else 6)
    sample(r, START + 9 * DAY - 300)
    assert r.summary()["qualified"]
    sample(r, START + 9 * DAY, key="new weights")
    assert not r.summary()["verified"]
    assert not r.summary()["qualified"]


def test_short_observation_not_extended_by_external_disturbance():
    r = ResponseHistory()
    for m in range(0, 51, 5):
        r.observe(
            START + m * 60,
            key="one",
            indoor=18,
            outdoor=-3,
            load="low" if m else "high",
            clean=True,
            target=18,
            braking=False,
            floor=None,
            rooms={"x": 18, "y": 19 if m >= 25 else 18},
        )
    assert r.export()["events"][0]["changes"] == [0]


def test_no_complete_forecast_from_held_temperatures_and_no_future_training():
    r = ResponseHistory()
    for m in range(-5, 121, 5):
        r.observe(
            START + 60 * m,
            key="a",
            indoor=18,
            outdoor=0,
            target=18,
            load=None,
            braking=m < 0,
            floor=17.5,
            clean=True,
            indoor_report=START - 1,
        )
    assert len(r.export()["events"][0]["changes"]) == 4
    assert r.summary()["releases"] == 0
    restored = ResponseHistory()
    restored.restore(r.export(), START + 60)
    assert not restored.events
    # Unchanged temperature, newly reported by each contributor.
    for m in range(-5, 121, 5):
        r.observe(
            START + DAY + 60 * m,
            key="a",
            indoor=18,
            outdoor=0,
            target=18,
            load=None,
            braking=m < 0,
            floor=17.5,
            clean=True,
            indoor_report=START + DAY + 60 * m,
        )
    assert r.summary()["releases"] == 1 and r.summary()["drop"] == 0


@pytest.mark.parametrize(
    "valve,aux,expected",
    [
        ("off", "off", "high"),
        ("on", "off", "unknown"),
        ("off", "on", "unknown"),
        ("unavailable", "off", "unknown"),
    ],
)
def test_optional_telemetry_filters_observed_load(valve, aux, expected):
    from datetime import UTC, datetime
    from types import SimpleNamespace as NS
    from custom_components.pumpsteer.telemetry import assess_plant_state

    now = datetime.fromtimestamp(START, UTC)
    cfg = dict(
        heatpump_power_entity="meter",
        heatpump_observations=dict(valve="v", valve_heat_state="off", auxiliary="a"),
    )
    states = {
        k: NS(state=v, attributes={"unit_of_measurement": "W"}, last_reported=now)
        for k, v in [("meter", "450"), ("v", valve), ("a", aux)]
    }
    hass = NS(states=NS(get=states.get))
    assert assess_plant_state(hass, cfg, now).load == expected
    states["meter"].last_reported = now.replace(year=2025)
    assert assess_plant_state(hass, cfg, now).load == (
        "unknown_meter" if expected == "high" else "unknown"
    )
    assert assess_plant_state(hass, {}, now).load is None


def test_small_real_skill_without_impossible_one_sided_perfection():
    from custom_components.pumpsteer.response import _Event, _quality

    rows = []
    for i in range(10):
        drop = 0.075 if i % 2 else 0.045
        rows.append(
            _Event(
                "k",
                "release",
                START + i * DAY,
                18,
                0,
                drop - 0.003,
                0.06,
                [0] * 5,
                drop,
                60,
                None,
                START + i * DAY + 7200,
            )
        )
    assert _quality(rows, 18, 0)["qualified"]
    rows[-1].drop = 0.25
    assert _quality(rows, 18, 0)["reason"] == "under"


def cycle(r, m, x=18, load="high", brake=False, request=False, reports=None, **kw):
    r.observe(
        START + 60 * m,
        key="a",
        indoor=x,
        outdoor=kw.pop("out", 0),
        target=kw.pop("target", 18),
        load=load,
        braking=brake,
        floor=17.5,
        requested=request,
        clean=True,
        reports=reports,
        **kw,
    )


def test_taper_clock_starts_at_decision_and_ends_after_zero():
    r = ResponseHistory()
    for m in range(-10, 151, 5):
        cycle(r, m, 18 - min(0.30, max(0, m * 0.005)), brake=m < 30, request=m < 0)
    assert r.summary()["drop"] == 0.3
    assert r.summary()["minimum_min"] == 60
    assert r.summary()["ramp_min"] == 30
    assert r.events[0].start == START
    assert r.events[0].end == START + 150 * 60
    assert r.summary()["releases"] == 1
    s = ResponseHistory()
    s.restore(json.loads(json.dumps(r.export())))
    assert s.events == r.events


def test_taper_cancelled_does_not_create_two_releases():
    r = ResponseHistory()
    for m in range(-20, 151, 5):
        cycle(r, m, brake=m < 30, request=m < 0 or 10 <= m < 25)
    assert len(r.events) == 1 and r.events[0].start == START + 25 * 60


@pytest.mark.parametrize("wait", [357, 512, 1227])
def test_long_recovery_not_censored_at_two_hours(wait):
    r = ResponseHistory()
    for m in range(-10, wait + 30):
        cycle(r, m, 18 - max(0, min(m, 30)) * 0.01, brake=m < 0, request=m < 0)
    assert r.summary()["unresolved"] == 1 and r.summary()["recovered"] == 0
    cycle(r, 30 + wait)
    assert r.summary()["recovery_min"] == wait and not r.summary()["unresolved"]
    s = ResponseHistory()
    s.restore(r.export())
    cycle(s, wait + 32)
    assert s.summary()["recovery_min"] == wait


def test_aborted_watch_is_not_completed_by_next_brake():
    r = ResponseHistory()
    for m in range(-10, 160, 5):
        cycle(r, m, 17.7, brake=m < 0 or m >= 140, request=True)
    cycle(r, 160)
    assert r.summary()["unresolved"] == 1 and r.summary()["recovered"] == 0


@pytest.mark.parametrize("after,verified", [(18.0, 1), (18.1, 0)])
def test_sparse_report_requires_independent_confirmation(after, verified):
    r = ResponseHistory()
    for m in range(-5, 131, 5):
        cycle(
            r,
            m,
            brake=m < 0,
            request=m < 0,
            reports={"a": START - 360, "b": START + 60 * m},
            rooms={"a": 18.0, "b": 18.0},
        )
    assert r.summary()["releases"] == 0
    cycle(
        r,
        135,
        reports={"a": START + 60 * 135, "b": START + 60 * 130},
        rooms={"a": after, "b": 18.0},
    )
    assert r.summary()["releases"] == verified


def test_natural_tracks_can_qualify_without_a_single_price_event():
    r = ResponseHistory()
    for d in range(12):
        out = (-5, 5)[d % 2]
        for m in range(-5, 211, 5):
            x = 18 - 0.012 * (18 - out) * min(1, max(0, m / 60), max(0, (150 - m) / 60))
            cycle(r, d * 1440 + m, x, load="low" if 0 <= m < 90 else "high", out=out)
    cycle(r, 11 * 1440 + 215)
    s = r.summary()
    assert s["cooling"]["qualified"] and s["restart"]["qualified"]
    assert s["verified"] == 0 and not s["qualified"]
    assert not s["evaluated"]
    for m in range(-10, 121, 5):
        cycle(r, 12 * 1440 + m, brake=m < 0, request=m < 0)
    assert r.summary()["prior_pairs"] == 1 and r.summary()["verified"] == 0


def test_short_idle_does_not_seed_a_release_forecast():
    r = ResponseHistory()
    for m in range(-15, 125, 5):
        cycle(r, m, load="low" if m < 0 else "high")
    for m in range(140, 271, 5):
        cycle(r, m, brake=m < 150, request=m < 150)
    assert not r.summary()["prior_pairs"]


def test_month_of_mild_weather_retains_winter_evidence_without_extrapolation():
    r = ResponseHistory()
    for i in range(50):
        out = -10 if i < 6 else 4
        release(r, START + i * DAY, 0.01 * (18 - out), out)
    assert len(r.events) <= 30 and any(e.outdoor == -10 for e in r.events)
    sample(r, START + 52 * DAY, out=-18)
    assert not r.summary()["qualified"]
    sample(r, START + 232 * DAY)
    assert not r.summary()["verified"]


def test_boot_inside_taper_does_not_invent_release_or_shadow():
    r = ResponseHistory()
    for m in range(0, 161, 5):
        cycle(r, m, brake=m < 30, request=False)
    assert not r.events and not r.shadow
    release(r, START + DAY)
    assert r.summary()["releases"] == 1


def test_recovery_after_later_trough_keeps_scored_drop_and_counts_one_return():
    r = ResponseHistory()
    for m in range(-10, 481, 5):
        x = 18 if m <= 0 or m == 480 else 17.7 if m == 185 else 17.8
        cycle(
            r, m, x, brake=m < 0, request=m < 0, load="low" if 125 < m < 220 else "high"
        )
    assert r.summary()["drop"] == 0.2
    assert r.summary()["recovery_min"] == 295
    assert r.summary()["recovered"] == 1 and not r.summary()["tracking"]


def test_legacy_post_ramp_is_retained_but_not_verified_as_decision_forecast():
    r = ResponseHistory()
    release(r, START)
    data = r.export()
    for row in data["events"]:
        for key in ("checked", "prior", "target", "ramp", "long_idle"):
            del row[key]
    r.restore(data)
    sample(r, START + DAY)
    assert r.events[0].drop == 0.2 and not r.summary()["releases"]
    assert r.summary()["unverified"] == 1


def test_mixed_room_evidence_stale_and_interrupted_never_confirm():
    r = ResponseHistory()
    for m in range(-5, 125, 5):
        cycle(
            r,
            m,
            brake=m < 0,
            request=m < 0,
            rooms={"a": 18, "b": 18},
            reports={"a": START - 600, "b": START + 60 * m},
        )
    for m in (125, 130):
        cycle(
            r,
            m,
            rooms={"a": 18, "b": 18},
            reports={"a": 0 if m == 125 else START + 60 * m, "b": START + 60 * m},
        )
    assert not r.summary()["releases"] and r.summary()["unverified"] == 1


def test_sensor_context_does_not_discard_observations_on_ordinary_edits(
    request, monkeypatch
):
    from datetime import timedelta
    from test_heps_integration import _setup_heps
    from test_min_brake_price import step
    from copy import deepcopy

    s, d, clock = _setup_heps(request, monkeypatch, preheat_on=False)

    def tick(**kw):
        clock[0] += timedelta(seconds=30)
        s._config_entry.options.update(kw)
        step(s, d, clock, [1.0] * 24)
        return s._response.key

    initial = tick()
    assert initial
    assert (
        tick(target_temperature=20.0, eco_setback_c=0.5, max_comfort_drop_c=1.0)
        == initial
    )
    d["sensor.hall"] = deepcopy(d["sensor.indoor"])
    other = tick(
        indoor_temp_entity_2="sensor.hall",
        indoor_temp_weight_1=60,
        indoor_temp_weight_2=40,
    )
    assert other and other != initial
    # beta.3 (Finding 2): comfort-weight changes preserve the physical key
    # while sensor swaps still change it.
    assert tick(indoor_temp_weight_2=30) == other


def test_summary_is_not_mutated_by_a_later_interruption():
    r = ResponseHistory()
    cycle(r, 0)
    snapshot = r.summary()
    r.interrupt("external_afterheat")
    after = r.summary()
    assert (
        snapshot["sampling_paused"] is False
        and after["sampling_paused"] is True
        and after["pause_reason"] == "external_afterheat"
        and after["restart"]["reason"] == snapshot["restart"]["reason"] == "evidence"
    )
