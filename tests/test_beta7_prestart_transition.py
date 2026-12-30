"""PumpSteer 3.7.0-beta.7: brine-pump (run_prerequisite) pre-start transition tests."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest
from test_heps_integration import _set_intervals, _setup_heps
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer import telemetry
from custom_components.pumpsteer.temperature_inputs import INDOOR_WEIGHT_KEYS


async def _run_kb_case(
    case: str,
    *,
    step: int = 30,
    single_phase_pulse: bool = False,
    double_bounce: bool = False,
    stuck_seconds: int = 0,
    post_run: bool = False,
    false_alarm: bool = False,
    count_assess: bool = False,
):
    assess_calls = 0
    real_assess = telemetry.assess_plant_state

    def wrapped_assess(*args, **kwargs):
        nonlocal assess_calls
        assess_calls += 1
        return real_assess(*args, **kwargs)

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
            heatpump_observations={
                "run_prerequisite": "binary_sensor.kb",
                "valve": "binary_sensor.vv",
                "valve_heat_state": "off",
                "auxiliary": "sensor.aux",
            },
        )
        opts.update(zip(INDOOR_WEIGHT_KEYS, (60, 25, 15)))
        for eid in (
            "sensor.b",
            "sensor.c",
            "sensor.sum",
            "sensor.l1",
            "sensor.l2",
            "sensor.l3",
            "binary_sensor.kb",
            "sensor.aux",
            "binary_sensor.vv",
        ):
            states[eid] = deepcopy(states["sensor.indoor"])
        for key in ("sum", "l1", "l2", "l3"):
            states["sensor." + key].attributes = {"unit_of_measurement": "W"}
        states["sensor.sum"].attributes["entity_id"] = [
            "sensor.l1",
            "sensor.l2",
            "sensor.l3",
        ]
        states["sensor.aux"].attributes = {"unit_of_measurement": "%"}

        cycles = 0
        cut = 80 * 60
        lead = 0 if case == "simultaneous" else 64
        start = cut - lead
        if stuck_seconds:
            end_pre = cut + stuck_seconds
        else:
            end_pre = cut

        ctx = (
            patch.object(telemetry, "assess_plant_state", wrapped_assess)
            if count_assess
            else patch.object(telemetry, "assess_plant_state", real_assess)
        )
        with ctx:
            total_s = 200 * 60 + (stuck_seconds if stuck_seconds else 0)
            for t in range(0, total_s, step):
                cycles += 1
                now = clock[0] = clock[0] + timedelta(seconds=step)
                f = min(t / 4800, 1.0, (21600 - t) / 16800)
                a = b = 18.15 - 0.38 * f
                c = 18.0 - 0.55 * f

                if post_run:
                    if t < 45 * 60:
                        kb, watts = True, 1400
                    elif t < 45 * 60 + 60:
                        kb, watts = True, 110
                    else:
                        kb, watts = False, 110
                elif false_alarm:
                    if start <= t < cut:
                        kb, watts = True, 110
                    else:
                        kb, watts = False, 110
                else:
                    kb = t >= start
                    watts = 110 if t < end_pre else 1400
                    if case == "pulse" and t == cut - 60:
                        watts = 250
                    if case == "pulse" and t == cut - 30:
                        watts = 240
                    if double_bounce:
                        if t == cut - 120:
                            kb, watts = True, 250
                        elif t == cut - 90:
                            kb, watts = True, 240
                        elif t == cut - 60:
                            kb, watts = True, 255
                        elif t == cut - 30:
                            kb, watts = True, 235
                        elif t >= cut:
                            kb, watts = True, 1400
                        else:
                            kb, watts = False, 110
                    if single_phase_pulse:
                        if t == cut - 60:
                            watts = 260
                        elif t == cut - 30:
                            watts = 240
                    if case == "no_start":
                        watts = 110

                valve = "on" if (case == "dhw" and kb) else "off"
                aux = "1.0" if (case == "aux" and kb) else "0.0"
                if case == "no_power" and kb:
                    watts = "unavailable"
                if watts == "unavailable":
                    p1 = p2 = p3 = "unavailable"
                elif watts == 1400:
                    p1 = p2 = 470
                    p3 = 460
                else:
                    p1 = p2 = 0
                    p3 = watts

                quiet_zero_now = (
                    (0 < t < start and not post_run)
                    or (post_run and t > 45 * 60 + 60)
                    or (false_alarm and t >= cut)
                    or (single_phase_pulse and t < cut)
                    or (double_bounce and t < cut)
                )
                for k, v in (
                    ("sensor.indoor", round(a, 2)),
                    ("sensor.b", round(b, 2)),
                    ("sensor.c", round(c, 2)),
                    ("sensor.outdoor", 3.0),
                    ("sensor.sum", watts),
                    ("sensor.l1", p1),
                    ("sensor.l2", p2),
                    ("sensor.l3", p3),
                    ("binary_sensor.kb", "on" if kb else "off"),
                    ("binary_sensor.vv", valve),
                    ("sensor.aux", aux),
                ):
                    u = states[k]
                    u.state = str(v)
                    if quiet_zero_now and k in ("sensor.l1", "sensor.l2"):
                        continue
                    if (
                        0 < t < start
                        and not post_run
                        and not double_bounce
                        and k == "sensor.sum"
                    ):
                        continue
                    u.last_reported = u.last_updated = u.last_changed = now
                _set_intervals(s, [1.0] * 28, now)
                await s.async_update()

        q = s._response.summary()
        return (
            q["low_30"],
            q["low_full"],
            s._thermal_model.clean_session_count,
            q["high_full"],
            q["cooling_diag"]["meter_silent_steps"],
            assess_calls,
            cycles,
        )


@pytest.mark.parametrize(
    "case", ["simultaneous", "pre_run", "pulse", "no_start", "dhw", "aux", "no_power"]
)
def test_beta7_kb_matrix_30s(case):
    low30, low60, tm, high60, silent, _, _ = asyncio.run(_run_kb_case(case))
    assert (low30, low60) == (1, 1)
    if case in ("simultaneous", "pre_run", "pulse"):
        assert (tm, high60) == (1, 1)
        assert silent == 0
    else:
        assert high60 == 0


def test_beta7_single_phase_pulse_and_double_bounce():
    res_single = asyncio.run(_run_kb_case("pre_run", single_phase_pulse=True))
    assert res_single[:5] == (1, 1, 1, 1, 0)

    res_bounce = asyncio.run(_run_kb_case("pre_run", double_bounce=True))
    assert res_bounce[:5] == (1, 1, 1, 1, 0)


def test_beta7_stuck_prestart_postrun_false_alarm_and_single_assess():
    stuck = asyncio.run(_run_kb_case("pre_run", stuck_seconds=330))
    assert stuck[3] == 0  # expired > 300 s pre-start must not fabricate a restart

    post = asyncio.run(_run_kb_case("pre_run", post_run=True))
    assert post[3] == 0  # KB post-run after high -> low is not a restart
    assert post[1] == 1  # clean subsequent idle period still captured

    false = asyncio.run(_run_kb_case("pre_run", false_alarm=True, count_assess=True))
    assert false[3] == 0  # low -> starting 60 s -> low is not a restart
    assert false[5] == false[6]  # assess_plant_state called exactly once per cycle
