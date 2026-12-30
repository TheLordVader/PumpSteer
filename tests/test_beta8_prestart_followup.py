"""PumpSteer 3.7.0-beta.8: prior idle preservation, KB post-run tail, pulse rejection & fault separation."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from test_heps_integration import _set_intervals, _setup_heps
from test_response_rooms import START, point
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer import telemetry
from custom_components.pumpsteer.response import ResponseHistory

CFG = {
    "heatpump_power_entity": "meter",
    "heatpump_observations": {
        "run_prerequisite": "kb",
        "valve": "vv",
        "valve_heat_state": "off",
        "auxiliary": "aux",
    },
}


def _plant(t: float, kb: bool, watts: int) -> telemetry.PlantState:
    now = datetime.fromtimestamp(START + t, timezone.utc)

    def st(value, **attrs):
        return NS(
            state=str(value),
            attributes=attrs,
            last_reported=now,
            last_changed=now,
            last_updated=now,
        )

    a = 450 if watts == 1400 else 0
    hass = NS(
        states={
            "kb": st("on" if kb else "off"),
            "vv": st("off"),
            "aux": st("0.0", unit_of_measurement="%"),
            "meter": st(watts, unit_of_measurement="W", entity_id=["x", "y", "z"]),
            "x": st(a, unit_of_measurement="W"),
            "y": st(a, unit_of_measurement="W"),
            "z": st(watts - 2 * a, unit_of_measurement="W"),
        }
    )
    return telemetry.assess_plant_state(hass, CFG, now)


def _run(
    events, *, target_start: int = 4800, brake_at: int | None = None, end: int = 13000
) -> ResponseHistory:
    r = ResponseHistory()
    for t in range(0, end + 1, 30):
        _, kb, watts = next(row for row in reversed(events) if row[0] <= t)
        p = _plant(t, kb, watts)
        f = min(
            t / 4800,
            target_start / 4800,
            (target_start - t) / 16800 + target_start / 4800,
        )
        x = round(18.15 - 0.38 * f, 2)
        point(
            r,
            t / 60,
            [x, x, round(18.0 - 0.55 * f, 2)],
            load=p.load,
            brake=brake_at is not None and brake_at <= t < brake_at + 900,
            clean=not p.disturbed,
        )
    return r


@pytest.mark.parametrize("length", [44, 45, 80])
@pytest.mark.parametrize("edge", ["direct", "pre", "bounce"])
def test_prior_verified_idle_preserved_across_prestart(length, edge):
    t = length * 60
    events = [(0, False, 110)]
    if edge == "direct":
        events.append((t, True, 1400))
    else:
        events.extend(
            [
                (t, True, 250 if edge == "bounce" else 110),
                (t + 30, True, 240),
                (t + 60, True, 1400),
            ]
        )
    r = _run(events, target_start=t + 60, brake_at=t + 8100, end=t + 16500)
    q = r.summary()
    assert q["high_full"] == 1 and q["releases"] == 1
    assert q["prior_pairs"] == int(length >= 45)


def test_aborted_pulse_rejected_and_does_not_shift_later_start():
    aborted = _run(
        [(0, False, 110), (4740, True, 110), (4770, True, 250), (4800, False, 110)]
    )
    assert aborted.summary()["high_full"] == 0

    base = [(0, False, 110)]
    later = [(6600, True, 110), (6660, True, 1400)]
    bad = [(4740, True, 110), (4770, True, 250), (4800, False, 110)]

    def stats(rows):
        r = _run(rows, target_start=6660, end=14400)
        return [
            (e.start - START, e.changes[2])
            for e in r.events
            if e.kind == "high" and len(e.changes) >= 3
        ]

    assert stats(base + bad + later) == stats(base + later)


def test_brine_postrun_tail_preserves_heating_followup():
    base = [(0, False, 110), (4740, True, 110), (4800, True, 1400)]
    direct = _run(base + [(6600, False, 110)])
    tail = _run(base + [(6600, True, 110), (6660, False, 110)])
    assert tail.summary()["high_full"] == direct.summary()["high_full"] == 1


def test_assessment_error_separated_from_silent_meter():
    async def run_case(fault: bool):
        with pytest.MonkeyPatch.context() as mp:
            req = NS(getfixturevalue=lambda _: setup_sensor.__wrapped__(mp))
            s, states, clock = _setup_heps(req, mp, preheat_on=False)
            opts = s._config_entry.options
            opts.update(
                target_temperature=18.0,
                eco_setback_c=0.5,
                max_comfort_drop_c=1.0,
                ohmigo_interval_minutes=5,
                temperature_report_max_age_minutes=360,
                heatpump_power_entity="sensor.sum",
                heps_thermal_coupling_enabled=False,
                heatpump_observations={
                    "run_prerequisite": "binary_sensor.kb",
                    "auxiliary": "sensor.aux",
                    "valve": "binary_sensor.vv",
                    "valve_heat_state": "off",
                },
            )
            for k in (
                "sensor.sum",
                "binary_sensor.kb",
                "sensor.aux",
                "binary_sensor.vv",
            ):
                states[k] = deepcopy(states["sensor.indoor"])
            states["sensor.sum"].attributes = {"unit_of_measurement": "W"}
            states["sensor.aux"].attributes = {"unit_of_measurement": "%"}
            if fault:

                def boom(*_a, **_kw):
                    raise RuntimeError("boom")

                mp.setattr(telemetry, "assess_plant_state", boom)
            outputs = []
            for t in range(0, 190 * 60, 30):
                now = clock[0] = clock[0] + timedelta(seconds=30)
                for k, v in (
                    ("sensor.indoor", 18.2),
                    ("sensor.outdoor", 3.0),
                    ("sensor.sum", 110),
                    ("binary_sensor.kb", "off"),
                    ("sensor.aux", "0.0"),
                    ("binary_sensor.vv", "on"),
                ):
                    u = states[k]
                    u.state = str(v)
                    u.last_reported = u.last_updated = u.last_changed = now
                _set_intervals(s, [1.0] * 28, now)
                await s.async_update()
                outputs.append((s.state, s.extra_state_attributes.get("mode")))
            q = s._response.summary()
            return (
                outputs,
                q["pi_hours"],
                s._thermal_model.clean_session_count,
                q["cooling_diag"]["meter_silent_steps"],
            )

    clean_out, clean_pi, clean_tm, clean_silent = asyncio.run(run_case(False))
    fault_out, fault_pi, fault_tm, fault_silent = asyncio.run(run_case(True))
    assert fault_out == clean_out
    assert (fault_pi, fault_tm, fault_silent) == (0, 0, 0)
    assert (clean_pi, clean_tm, clean_silent) == (0, 0, 0)


def test_equal_trough_rounding_and_flat_price():
    from test_response import cycle

    # Equal trough 18.1 -> 17.9 from min 10 to min 160 keeps recovery at 150 min.
    r = ResponseHistory()
    for m in range(-10, 166, 5):
        val = 18.1 if m <= 5 or m >= 160 else 17.9
        stamp = START + m * 60
        cycle(
            r,
            m,
            val,
            brake=m == -5,
            request=m == -5,
            rooms={"a": val},
            reports={"a": stamp},
            room_weights={"a": 100},
        )
    s = r.summary()
    assert s["period"]["final_min"] == s["period"]["bottom"] == 10.0
    assert s["recovery_min"] == s["rooms"]["a"]["release_recovery_target_min"] == 150.0

    # Equal price 1.61 SEK/kWh across brake & recovery reports zero fake cheap_min.
    pr = ResponseHistory()
    for sec in range(-1830, 7201, 30):
        stamp = START + sec
        slot = stamp - stamp % 900
        cycle(
            pr,
            sec / 60,
            18,
            brake=-1800 <= sec < 0,
            request=-1800 <= sec < 0,
            tariff=(1.61, "SEK/kWh", slot, slot + 900),
            power_kw=1.5,
        )
    assert pr.summary()["period"]["cheap_min"] == 0


def test_pending_low_dropped_before_confirm_and_late_watch_registered():
    # Pending "low" confirmation must not survive unknown_meter or load exit.
    for new_load in ("unknown_meter", "starting", "high"):
        h = ResponseHistory()
        for m in range(0, 71, 5):
            load = "low" if m <= 60 else new_load
            t = START + 60 * m
            h.observe(
                t,
                key="phys",
                indoor=18.0 - min(60, m) / 1200,
                outdoor=0.0,
                target=18.0,
                load=load,
                braking=False,
                floor=17.5,
                requested=False,
                clean=True,
                rooms={"a": 18.0, "b": 18.0 - min(60, m) / 600},
                room_weights={"a": 50, "b": 50},
                reports={"a": START if m < 70 else t, "b": t},
            )
        assert h.summary()["low_full"] == 0

    # Late confirmation at min 125 after terminal registers room_watch for min 130.
    w = ResponseHistory()
    for m in range(-5, 131, 5):
        t = START + 60 * m
        temp = 17.9 if m < 130 else 18.0
        w.observe(
            t,
            key="phys",
            indoor=temp,
            outdoor=0.0,
            target=18.0,
            load="low" if m < 0 else "high",
            braking=m < 0,
            floor=17.5,
            requested=m < 0,
            clean=True,
            rooms={"a": temp, "b": temp},
            room_weights={"a": 50, "b": 50},
            reports={"a": START if 0 <= m < 125 else t, "b": t},
        )
    sw = w.summary()
    assert sw["recovery_min"] == 130.0
    assert sw["rooms"]["a"]["release_recovery_target_min"] == 130.0


def test_thermal_room_scoping_scores_seed_and_basis():
    from custom_components.pumpsteer.thermal_model import ThermalModel

    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def day(tm, idx, drops, basis="verified_idle"):
        rooms = {k: k for k in drops}
        for m in range(0, 100, 5):
            dt = t0 + timedelta(days=idx, minutes=m)
            temps = {k: 20.0 - m / 90.0 * d for k, d in drops.items()}
            tm.observe(
                active=m < 95,
                now=dt,
                indoor=sum(temps.values()) / len(temps),
                outdoor=0.0,
                sensor_temps=temps,
                room_ids=rooms,
                room_reports={k: dt.timestamp() for k in rooms},
                basis=basis,
            )

    tm = ThermalModel()
    for i in range(4):
        day(tm, i, {"a": 0.72 if i % 2 == 0 else 0.75})
    assert tm.building_summary({"a": "a"})["valid"] is False
    for i in range(4, 8):
        day(tm, i, {"b": 0.21})
    assert tm.building_summary({"a": "a"})["valid"] is False

    # Unseen room must not inherit another room's seeded tau.
    fresh = ThermalModel()
    for i in range(4):
        day(fresh, i, {"a": 0.30}, basis="commanded_brake")
    b = fresh.building_summary({"b": "b"})
    assert b["tau_hours"] == fresh.tau_prior_hours and b["confidence_percent"] == 0.0

    # Aborted idle segment must not overwrite accepted basis.
    fresh.observe(
        active=True,
        now=t0 + timedelta(days=5),
        indoor=20.0,
        outdoor=0.0,
        sensor_temps={"a": 20.0},
        room_ids={"a": "a"},
        basis="verified_idle",
    )
    fresh.cancel_segment()
    assert fresh.building_summary({"a": "a"})["basis"] == "commanded_brake"

    # Lagging/None report at start skips only that room, preserving peer freshness.
    tm2 = ThermalModel()
    for m in range(0, 100, 5):
        dt = t0 + timedelta(minutes=m)
        tm2.observe(
            active=m < 95,
            now=dt,
            indoor=20.0 - 0.003 * m,
            outdoor=0.0,
            sensor_temps={"a": 20.0 - 0.003 * m, "b": 20.0 - 0.003 * m},
            room_ids={"a": "a", "b": "b"},
            room_reports={"a": dt.timestamp(), "b": None if m == 0 else dt.timestamp()},
            basis="verified_idle",
        )
    assert set(tm2.room_summary({"a": "a", "b": "b"})) == {"a"}
