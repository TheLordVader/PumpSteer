"""PumpSteer 3.7.0-beta.5: per-room weight-independent inertia, E-H, and cooling diagnostics."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_heps_integration import _set_intervals, _setup_heps
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.response import ResponseHistory
from custom_components.pumpsteer.sensor import room_identities
from custom_components.pumpsteer.temperature_inputs import INDOOR_WEIGHT_KEYS
from custom_components.pumpsteer.thermal_model import ThermalModel

START = 1800000000
START_DT = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
OLD, NEW = (60, 25, 15), (60, 20, 20)
ROOMS = ("a", "b", "c")


def _point(h, m, values, *, held=False, brake=False, w=OLD, load=None):
    t = START + m * 60
    h.observe(
        t,
        key="physical",
        indoor=sum(a * b for a, b in zip(w, values)) / sum(w),
        outdoor=0.0,
        target=18.0,
        load=load,
        braking=brake,
        requested=brake,
        floor=17.5,
        clean=True,
        rooms=dict(zip(ROOMS, values)),
        room_weights=dict(zip(ROOMS, w)),
        reports={"a": START if held else t, "b": t, "c": t},
    )


def _rebuild(h: ResponseHistory) -> ResponseHistory:
    fresh = ResponseHistory()
    fresh.restore(json.loads(json.dumps(h.export())))
    return fresh


def test_thermal_model_identical_across_comfort_weights():
    async def run_one(weights):
        with pytest.MonkeyPatch.context() as mp:
            req = NS(getfixturevalue=lambda _: setup_sensor.__wrapped__(mp))
            s, states, clock = _setup_heps(req, mp, preheat_on=False)
            opts = s._config_entry.options
            opts.update(
                target_temperature=18.0,
                eco_setback_c=0.5,
                max_comfort_drop_c=1.0,
                indoor_temp_entity_2="sensor.b",
                indoor_temp_entity_3="sensor.c",
                ohmigo_interval_minutes=5,
                temperature_report_max_age_minutes=360,
                heatpump_power_entity="sensor.sum",
                heps_thermal_coupling_enabled=False,
            )
            opts.update(zip(INDOOR_WEIGHT_KEYS, weights))
            for k in ("b", "c", "sum"):
                states["sensor." + k] = deepcopy(states["sensor.indoor"])
            states["sensor.sum"].attributes = {"unit_of_measurement": "W"}
            for i in range(0, 360 * 4, 5):
                m = i % 360
                now = clock[0] = clock[0] + timedelta(minutes=5)
                f = min(m / 100, 1.0, (360 - m) / 220)
                a = b = 18.5 - 0.2 * f
                c = 18.5 - 1.2 * f
                for k, v in (
                    ("indoor", a),
                    ("b", b),
                    ("c", c),
                    ("outdoor", 3.0),
                    ("sum", 110 if m < 140 else 1400),
                ):
                    u = states["sensor." + k]
                    u.state = str(round(v, 3))
                    u.last_reported = u.last_updated = u.last_changed = now
                first = max(0, 8 - m // 15)
                _set_intervals(s, [5.0] * first + [1.0] * (28 - first), now)
                await s.async_update()
            model = s._thermal_model
            rids, rweights = room_identities(s.hass, s._temperature_cycle)
            detail = s._attributes["response_detail"]
            assert detail["building_inertia"]["weight_independent"] is True
            assert "inertia" in detail["rooms"]["sensor.c"]
            return (
                model.tau_learned_hours,
                model.tau_hours,
                model.confidence,
                model.tau_valid,
                model.clean_session_count,
                model.projected_tau_hours(rweights, rids),
            )

    results = [
        asyncio.run(run_one(weights))
        for weights in ((60, 30, 10), (60, 25, 15), (60, 20, 20))
    ]
    assert results[0][:5] == results[1][:5] == results[2][:5]
    assert results[0][3] is True
    # Derived comfort-weighted projection differs as expected without mutating state.
    assert results[0][5] > results[1][5] > results[2][5]


def test_per_room_thermal_isolation_and_legacy_rollback_preservation():
    model = ThermalModel()
    legacy = [
        [START - 86400 * (25 - i), 90.0, 0.025, 18.0, 0.65, 1.0] for i in range(24)
    ]
    model.restore_state(
        {
            "sessions": legacy,
            "thermal_k_restore": 0.025,
            "thermal_k_valid": True,
            "validation_prior_hours": 40.0,
        }
    )
    assert model.clean_session_count == 24

    # Room r1 warms >0.35 C mid-segment; clean room r2 finishes and is kept.
    rids = {"sensor.r1": "r1", "sensor.r2": "r2"}
    for m in range(0, 95, 5):
        t = START_DT + timedelta(minutes=m)
        r1 = 20.0 - 0.004 * m + (0.5 if m >= 40 else 0.0)
        r2 = 20.0 - 0.006 * m
        model.observe(
            active=True,
            now=t,
            indoor=(r1 + r2) / 2,
            outdoor=0.0,
            sensor_temps={"sensor.r1": r1, "sensor.r2": r2},
            room_ids=rids,
        )
    model.observe(
        active=False,
        now=START_DT + timedelta(minutes=95),
        indoor=19.5,
        outdoor=0.0,
        sensor_temps={"sensor.r1": 20.1, "sensor.r2": 19.4},
        room_ids=rids,
    )
    summary = model.room_summary(rids)
    assert "sensor.r2" in summary and summary["sensor.r2"]["sessions"] == 1
    assert "sensor.r1" not in summary

    # Legacy 24 sessions are preserved verbatim for beta.10 rollback.
    exported = model.export_state()
    assert len(exported["sessions"]) == 24
    assert "r2" in exported["room_sessions"] and "r1" not in exported["room_sessions"]

    restored = ThermalModel()
    restored.restore_state(json.loads(json.dumps(exported)))
    assert restored.room_tau_hours("r2") == model.room_tau_hours("r2")
    assert len(restored.export_state()["sessions"]) == 24


@pytest.mark.parametrize("step", [30, 300])
def test_beta5_recovery_and_boundary_fixes_e_to_h(step):
    times = [t / 60 for t in range(60 * -10, 60 * 200 + 1, step)]

    # E: late room minimum updates recovery clock without changing frozen 2h drop.
    h_e = ResponseHistory()
    for m in times:
        temp = 18.0 if m < 45 or m >= 190 else 17.8 if m < 140 else 17.6
        _point(h_e, m, [temp] * 3, brake=m < 0)
    s_e = h_e.summary()
    assert s_e["period"]["observed"] == 0.2
    assert s_e["period"]["final_min"] == 140.0
    assert (
        s_e["recovery_min"] == s_e["rooms"]["c"]["release_recovery_target_min"] == 50.0
    )

    # F: overlapping restarts credit a single return to target per room.
    h_f = ResponseHistory()
    for t in range(0, 60 * 365 + 1, step):
        m = t / 60
        c = 18.0 if m < 70 or m >= 330 else 17.8 if m < 230 else 17.6
        _point(h_f, m, [c] * 3, load="low" if (m < 50 or 175 <= m < 220) else "high")
    cycles = [e for e in h_f.events if e.kind == "high"]
    assert [e.recovered for e in cycles if e.recovered is not None] == [100.0]
    assert [e.rooms["c"]["rt"] for e in cycles if "rt" in e.rooms["c"]] == [100.0]
    assert h_f.summary()["rooms"]["c"]["restart_recovery_target_min"] == 100.0

    # G: late unchanged confirmation keeps Pareto path for re-projection after restore.
    h_g = ResponseHistory()
    for t in range(-600, 60 * 130 + 1, step):
        m = t / 60
        _point(
            h_g,
            m,
            [18.0, 18.0, 17.8 if 45 <= m < 50 else 18.0],
            brake=m < 0,
            held=0 <= m < 125,
        )
    assert h_g.summary()["drop"] == 0.03
    h_g = _rebuild(h_g)
    _point(h_g, 140, [18.0] * 3, w=NEW)
    assert h_g.summary()["drop"] == 0.04
    assert h_g.summary()["rooms"]["c"]["release_drop"] == 0.2

    # H: fresh peer keeps boundary cooling outcome when another room is held at low->high.
    h_h = ResponseHistory()
    for t in range(0, 60 * 80 + 1, step):
        m = t / 60
        _point(
            h_h,
            m,
            [18.0, 18.0, 17.9 if m >= 45 else 18.0],
            held=m < 65,
            load="high" if m >= 60 else "low",
        )
    assert h_h.summary()["rooms"]["c"]["cooling_1h"] == -0.1
    assert h_h.summary()["low_full"] == 0


def test_cooling_diagnostics_honest_without_fabrication():
    h = ResponseHistory()
    for m in range(0, 45, 5):
        _point(h, m, [18.0] * 3, load="unknown_meter")
    for m in range(45, 75, 5):
        _point(h, m, [18.0] * 3, load="low", brake=False)
    for m in range(75, 85, 5):
        _point(h, m, [18.0] * 3, load="high", brake=False)
    for m in range(85, 110, 5):
        _point(h, m, [18.0] * 3, load="low", brake=True)
    diag = h.summary()["cooling_diag"]
    assert diag["has_load_telemetry"] is True
    assert diag["meter_silent_steps"] == 9
    assert diag["braking_low_steps"] == 5
    assert diag["low_short_events"] >= 1
    assert h.summary()["low_full"] == 0
