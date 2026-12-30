"""PumpSteer 3.7.0-beta.6: unified PlantState, weight-independent selection, 30m cooling & recovery."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_heps_integration import _set_intervals, _setup_heps
from test_response_rooms import point
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.response import ResponseHistory
from custom_components.pumpsteer.telemetry import assess_plant_state
from custom_components.pumpsteer.temperature_inputs import INDOOR_WEIGHT_KEYS
from custom_components.pumpsteer.thermal_model import ThermalModel

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


def _st(val: str, unit: str = "", age_s: int = 0, attrs: dict | None = None):
    t = NOW - timedelta(seconds=age_s)
    a = {"unit_of_measurement": unit, **(attrs or {})}
    return NS(state=val, attributes=a, last_reported=t, last_updated=t, last_changed=t)


@pytest.mark.parametrize(
    "aux_val,aux_unit,expected_disturbed",
    [
        ("off", "", False),
        ("0.0", "%", False),
        ("0", "W", False),
        ("0.0", "kW", False),
        ("0.5", "%", True),
        ("-1.0", "%", True),
        ("on", "", True),
        ("unknown", "%", True),
        ("unavailable", "%", True),
        ("0.0", "°C", True),
    ],
)
def test_auxiliary_numeric_zero_and_invalid_states(
    aux_val, aux_unit, expected_disturbed
):
    states = {
        "m": _st("0.11", "kW"),
        "v": _st("off"),
        "a": _st(aux_val, aux_unit),
    }
    cfg = {
        "heatpump_power_entity": "m",
        "heatpump_observations": {
            "valve": "v",
            "valve_heat_state": "off",
            "auxiliary": "a",
        },
    }
    ps = assess_plant_state(NS(states=NS(get=states.get)), cfg, NOW)
    assert ps.disturbed is expected_disturbed
    assert ps.load == ("unknown" if expected_disturbed else "low")


def test_run_prerequisite_corroborates_quiet_zero_phases_only_with_meter():
    states = {
        "m": _st("0.11", "kW", age_s=1800, attrs={"entity_id": ["p1", "p2", "p3"]}),
        "p1": _st("0", "W", age_s=1800),
        "p2": _st("0", "W", age_s=1800),
        "p3": _st("110", "W", age_s=10),
        "kb": _st("off", "", age_s=10),
    }
    cfg = {
        "heatpump_power_entity": "m",
        "heatpump_observations": {"run_prerequisite": "kb"},
    }
    hass = NS(states=NS(get=states.get))
    ok = assess_plant_state(hass, cfg, NOW)
    assert ok.load == "low" and ok.confirmed_idle is True
    assert ok.reason == "verified_idle"

    # Active run_prerequisite=on with a healthy reporting meter enters bounded
    # transitional "starting" (never idle, never silent-meter conflict).
    states["kb"] = _st("on", "", age_s=10)
    prestart = assess_plant_state(hass, cfg, NOW)
    assert (
        prestart.load == "starting"
        and prestart.confirmed_idle is False
        and prestart.reason == "run_prerequisite_prestart"
    )

    # Invalid/unavailable run_prerequisite still fails closed to unknown_meter.
    states["kb"] = _st("unavailable", "", age_s=10)
    invalid = assess_plant_state(hass, cfg, NOW)
    assert invalid.load == "unknown_meter" and invalid.confirmed_idle is False

    # run_prerequisite alone without power meter or compressor stays Tier-0 (None).
    tier0 = assess_plant_state(
        hass, {"heatpump_observations": {"run_prerequisite": "kb"}}, NOW
    )
    assert tier0.load is None and tier0.has_telemetry is False


def test_selection_weight_independent_in_async_update_and_disturbance_consistency():
    async def run_weights(w, disturbance=None):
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
            if disturbance:
                states["binary_sensor.flag"] = deepcopy(states["sensor.indoor"])
                opts["heatpump_observations"] = {
                    disturbance: "binary_sensor.flag",
                    "valve_heat_state": "off",
                }
            opts.update(zip(INDOOR_WEIGHT_KEYS, w))
            for k in ("b", "c", "sum"):
                states["sensor." + k] = deepcopy(states["sensor.indoor"])
            states["sensor.sum"].attributes = {"unit_of_measurement": "W"}
            for tick in range(0, 360 * 4 * 60, 300):
                m = (tick / 60) % 360
                now = clock[0] = clock[0] + timedelta(seconds=300)
                f = min(m / 100, 1.0, (360 - m) / 220)
                a = b = 18.15 - 0.2 * f
                c = 18.0 - 0.55 * f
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
                if disturbance:
                    fl = states["binary_sensor.flag"]
                    fl.state = "on"
                    fl.last_reported = fl.last_updated = fl.last_changed = now
                first = max(0, 8 - int(m // 15))
                _set_intervals(s, [5.0] * first + [1.0] * (28 - first), now)
                await s.async_update()
            return (
                s._thermal_model.tau_learned_hours,
                s._thermal_model.clean_session_count,
            )

    r1 = asyncio.run(run_weights((60, 30, 10)))
    r2 = asyncio.run(run_weights((60, 25, 15)))
    r3 = asyncio.run(run_weights((60, 20, 20)))
    assert r1 == r2 == r3
    assert r1[0] is not None and r1[1] >= 4

    for dist in ("valve", "auxiliary"):
        assert asyncio.run(run_weights((60, 25, 15), disturbance=dist)) == (None, 0)


def test_legacy_flag_active_room_scoping_and_stale_room_rejection():
    tm = ThermalModel()
    legacy = [
        [1800000000 - 86400 * (25 - i), 90.0, 0.02, 18.0, 0.54, 1.0] for i in range(24)
    ]
    tm.restore_state(
        {
            "sessions": legacy,
            "validation_prior_hours": 40.0,
            "thermal_k_valid": True,
            "forward_errors": [[0.05, 0.54, 0.12]] * 23,
        }
    )
    bi = tm.building_summary({"sensor.a": "ra", "sensor.b": "rb"})
    assert bi["weight_independent"] is False
    assert bi["basis"] == "legacy_weighted"

    # Populate 3 active rooms, then swap sensor.c -> sensor.d: coverage drops & valid=False.
    rids = {"sensor.a": "ra", "sensor.b": "rb", "sensor.c": "rc"}
    t0 = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    for day in range(4):
        base = t0 + timedelta(days=day)
        for m in range(0, 95, 5):
            now = base + timedelta(minutes=m)
            temps = {
                "sensor.a": 20.0 - 0.004 * m,
                "sensor.b": 20.0 - 0.004 * m,
                "sensor.c": 20.0 - 0.01 * m,
            }
            reps = {k: now.timestamp() for k in temps}
            tm.observe(
                active=True,
                now=now,
                indoor=19.8,
                outdoor=0.0,
                sensor_temps=temps,
                room_ids=rids,
                room_reports=reps,
                basis="verified_idle",
            )
        tm.observe(
            active=False,
            now=base + timedelta(minutes=95),
            indoor=19.5,
            outdoor=0.0,
            sensor_temps={"sensor.a": 19.6, "sensor.b": 19.6, "sensor.c": 19.0},
            room_ids=rids,
            basis="verified_idle",
        )
    full = tm.building_summary(rids)
    assert (
        full["full_coverage"] is True
        and full["weight_independent"] is True
        and full["valid"] is True
    )

    swapped = {"sensor.a": "ra", "sensor.b": "rb", "sensor.d": "rd"}
    partial = tm.building_summary(swapped)
    assert partial["rooms_covered"] == 2 and partial["rooms_total"] == 3
    assert partial["full_coverage"] is False and partial["valid"] is False

    # 110-min silent room report gap is rejected cleanly as stale_room_sensor.
    tm2 = ThermalModel()
    st_ids = {"sensor.h": "rh"}
    for m in range(0, 140, 5):
        now = t0 + timedelta(minutes=m)
        rep = t0.timestamp() + (20 if m < 130 else m) * 60
        tm2.observe(
            active=True,
            now=now,
            indoor=18.0 - 0.005 * m,
            outdoor=0.0,
            sensor_temps={"sensor.h": 18.0 - 0.005 * m},
            room_ids=st_ids,
            room_reports={"sensor.h": rep},
            basis="verified_idle",
        )
    tm2.observe(
        active=False,
        now=t0 + timedelta(minutes=140),
        indoor=17.3,
        outdoor=0.0,
        room_ids=st_ids,
    )
    assert (
        tm2.clean_session_count == 0 and tm2.last_session_status == "stale_room_sensor"
    )


def test_preliminary_30m_cooling_separated_from_60m():
    h = ResponseHistory()
    for m in range(0, 40, 5):
        point(h, m, [18.0, 18.0, 18.0 - 0.002 * m], load="low")
    point(h, 40, [18.0, 18.0, 17.92], load="high")
    sm = h.summary()
    assert sm["low_30"] == 1
    assert sm["low_full"] == 0
    assert sm["rooms"]["c"]["low_30_count"] == 1
    assert "low_count" not in sm["rooms"]["c"]
    assert "cooling_1h" not in sm["rooms"]["c"]


def test_observation_reports_handles_missing_state():
    from custom_components.pumpsteer.temperature_inputs import observation_reports

    hass = NS(states=NS(get=lambda _eid: None))
    cycle = NS(rows=[("sensor.missing", 1.0, 18.0)])
    cutoff = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    assert observation_reports(hass, cycle, cutoff) == {}
