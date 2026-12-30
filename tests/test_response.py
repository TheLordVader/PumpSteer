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
            assert key
            for day in range(12):
                out = (-6, 6)[day % 2]
                for m in range(-30, 121, 5):
                    s._response.observe(
                        clock[0].timestamp() - (13 - day) * DAY + 60 * m,
                        key=key,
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
                (s.state, {k: v for k, v in a.items() if k != "thermal_response"})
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
    from custom_components.pumpsteer.telemetry import response_load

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
    assert response_load(hass, cfg, now, False) == expected
    states["meter"].last_reported = now.replace(year=2025)
    assert response_load(hass, cfg, now, False) == "unknown"
    assert response_load(hass, {}, now, False) is None
