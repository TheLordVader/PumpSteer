"""Regression tests for PumpSteer 3.7.0-beta.3 (all 7 ChatGPT motprov findings + unification)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.util import dt as dt_util
from custom_components.pumpsteer import telemetry
from custom_components.pumpsteer.price_planner import (
    EconomicIntent,
    HEPSDecision,
    PriceInterval,
    plan_economic_step,
)
from custom_components.pumpsteer.response import ResponseHistory
from custom_components.pumpsteer.response_metrics import (
    _BrakePeriod,
    room_forecast,
    summarize_room_tracks,
)
from custom_components.pumpsteer.sensor import PumpSteerSensor
from custom_components.pumpsteer.strategy import CycleContext, _capacity_headroom_factor
from custom_components.pumpsteer.temperature_inputs import (
    INDOOR_KEYS,
    INDOOR_WEIGHT_KEYS,
    read_inputs,
)
from test_heps_integration import _set_intervals, _setup_heps, setup_sensor  # noqa: F401

START = datetime(2026, 12, 30, 1, 0, tzinfo=UTC)


def _st(val, now, attrs=None):
    return NS(
        state=str(val),
        attributes=attrs or {},
        last_reported=now,
        last_updated=now,
        last_changed=now,
    )


def test_finding1_capacity_taper_is_continuous_across_integral_and_kp():
    """Zero discontinuous jumps across I=0..12 (incl. 5.99 vs 6.00) and Kp presets."""
    intervals = [
        PriceInterval(
            start=START + timedelta(hours=i),
            end=START + timedelta(hours=i + 1),
            price=5.0 if i < 2 else 1.0,
            outdoor_temp=-15.0,
        )
        for i in range(18)
    ]
    host = NS(_heps_intervals=intervals)
    for kp in (1.0, 2.4, 4.0):
        ctx = CycleContext(
            cfg={"pid_output_clamp": 12.0, "pid_kp": kp},
            now=START,
            target=18.0,
            indoor=18.0,
            outdoor=-15.0,
            summer_threshold=16.0,
            aggressiveness=3,
            house_inertia=3.0,
            comfort_floor=17.0,
            eco_floor=17.5,
            ramp_in=10.0,
            ramp_out=20.0,
            current_cat="expensive",
            holiday=False,
            weather_available=True,
            signal_cap=15.0,
            forecast_temps=[-15.0] * 18,
            outlook_points=[],
            prices=[],
            categories=[],
            interval_minutes=60,
            current_slot=0,
            preheat_dt_seconds=300.0,
        )
        vals = [
            _capacity_headroom_factor(
                host, ctx, NS(preview_demand=i * 0.01, eco_floor=17.5)
            )
            for i in range(500, 1201)
        ]
        max_step = max(abs(b - a) for a, b in zip(vals, vals[1:]))
        assert max_step < 0.01, f"Discontinuous jump {max_step} at kp={kp}"
        assert vals[99] == pytest.approx(vals[100], abs=0.01)  # I=5.99 vs 6.00
        assert vals[-1] == 0.0


def test_finding1_full_sensor_cold_step_matches_smooth_behavior():
    async def run(i0: float, step_down: bool = False):
        with pytest.MonkeyPatch.context() as mp:
            req = NS(getfixturevalue=lambda _: setup_sensor.__wrapped__(mp))
            sensor, states, clock = _setup_heps(req, mp, preheat_on=False)
            sensor._config_entry.options.update(
                target_temperature=18.0,
                eco_setback_c=0.5,
                max_comfort_drop_c=1.0,
                max_simulated_outdoor_temperature=15.0,
                ohmigo_interval_minutes=5,
            )
            states["sensor.indoor"].state = "18.0"
            states["sensor.outdoor"].state = "-15.0"
            sensor._forecast_temps = AsyncMock(return_value=[-15.0] * 24)
            _set_intervals(sensor, [5.0] * 8 + [1.0] * 16, clock[0])
            sensor._pi.restore_integral(i0)
            for i in range(41):
                clock[0] += timedelta(seconds=30)
                if step_down and i == 40:
                    states["sensor.indoor"].state = "17.9"
                for k in ("sensor.indoor", "sensor.outdoor"):
                    states[k].last_reported = clock[0]
                await sensor.async_update()
            return float(sensor.state), sensor.extra_state_attributes["mode"]

    s599, m599 = asyncio.run(run(5.99))
    s600, m600 = asyncio.run(run(6.00))
    s_drop, _ = asyncio.run(run(5.99, step_down=True))
    assert abs(s599 - s600) < 0.5
    assert m599 == m600 == "braking"
    assert s_drop < -10.0 and s_drop > -16.0  # smooth transition, never -20 cliff


def test_finding2_real_read_inputs_weight_switch_and_sensor_swap():
    cfg = dict(zip(INDOOR_KEYS, ("sensor.living", "sensor.office", "sensor.hall")))
    cfg["real_outdoor_entity"] = "sensor.out"
    states = {}
    hass = NS(states=NS(get=states.get))
    s = NS(
        hass=hass,
        _entry_options=lambda: cfg,
        _assess_plant=lambda c, n: telemetry.assess_plant_state(hass, c, n),
        _get_external_heat_sources=lambda c: [],
        _external_heat=NS(awaiting_observations=False),
        _current_solar_wm2=lambda c, n: (None, None),
        _control_strategy="heps",
        _temperature_reported_after=None,
        _current_price=None,
        _response=ResponseHistory(),
    )

    def feed(minute, weights, temps, indoor_ids=None):
        now = START + timedelta(minutes=minute)
        cfg.update(zip(INDOOR_WEIGHT_KEYS, weights))
        if indoor_ids is not None:
            cfg.update(zip(INDOOR_KEYS, indoor_ids))
        for k, x in zip(
            (*[cfg[k] for k in INDOOR_KEYS], "sensor.out"),
            temps,
        ):
            states[k] = _st(x, now)
        with patch.object(dt_util, "now", return_value=now):
            inputs = read_inputs(hass, cfg, None, None)
            PumpSteerSensor._observe_response(
                s, now, inputs, {"target_temperature": 18.0, "eco_floor_c": 17.5}
            )
        return s._response.key, s._response.summary(now.timestamp())

    # 3 distinct room trajectories: living flat, office -0.1/h, hall -0.3/h
    key_a = None
    for m in range(0, 181, 5):
        h = m / 60.0
        key_a, su_a = feed(m, (60, 25, 15), [18.0, 19.0 - 0.1 * h, 17.0 - 0.3 * h, 0.0])
    assert su_a["pi_hours"] == 3
    key_b, su_b = feed(185, (60, 20, 20), [18.0, 18.7, 16.1, 0.0])
    assert key_b == key_a
    assert su_b["pi_hours"] == 3
    assert su_b["rooms"]["sensor.hall"]["count"] == 3
    # Reweighted 1h change reflects active weights (more weight on cooling hall)
    assert su_b["pi_change"] < su_a["pi_change"]
    # First new PI event started AFTER weight switch MUST immediately get a reweighted prediction
    s._response.interrupt()
    feed(190, (60, 20, 20), [18.0, 18.7, 16.1, 0.0])
    active_pi = s._response.active.get("pi")
    assert active_pi is not None and active_pi.prediction is not None
    # Old-weight frozen predictions are NOT reused as new-weight qualification
    assert su_b["pi"]["verified"] == 0
    # Real physical sensor swap MUST change key
    key_swap, _ = feed(
        195,
        (60, 20, 20),
        [18.0, 18.7, 16.1, 0.0],
        indoor_ids=("sensor.living", "sensor.office", "sensor.hall_new"),
    )
    assert key_swap != key_a


def test_finding2_room_uses_own_start_gradient_and_evaluates_restarts():
    r = ResponseHistory()
    # Living room starts at 20 C (ΔT=10), hall starts at 16 C (ΔT=6)
    for d in range(3):
        for m in range(0, 121, 5):
            ts = START.timestamp() + d * 86400 + m * 60
            liv = 20.0 - 0.05 * (m / 60.0)
            hall = 16.0 - 0.30 * (m / 60.0)
            r.observe(
                ts,
                key="phys",
                indoor=0.5 * (liv + hall),
                outdoor=10.0,
                target=18.0,
                load="high" if m == 0 else "low",
                braking=False,
                floor=17.5,
                clean=True,
                rooms={"liv": liv, "hall": hall},
                room_weights={"liv": 0.5, "hall": 0.5},
                reports={"liv": ts, "hall": ts},
            )
    # Check stored room "s" uses room's own start temperature at low onset (m=5)
    low_evs = [e for e in r.events if e.kind == "low"]
    assert low_evs and low_evs[0].rooms["hall"]["s"] == pytest.approx(15.975, abs=0.002)
    assert low_evs[0].rooms["liv"]["s"] == pytest.approx(19.996, abs=0.002)
    # Summarize room tracks must reflect hall's own cooling gradient
    tracks = summarize_room_tracks(r.events, {"liv": "liv", "hall": "hall"})
    assert tracks["hall"]["cooling_eval"]["checked"] == 2


def test_finding3_eval_room_forecast_never_raises_on_sparse_gradient():
    # No usable historical gradient. Freeze the available median instead.
    from custom_components.pumpsteer.response import _Event

    e = _Event("k", "pi", 1, 18, 15.1, rooms={"hall": {"s": 18, "c": [0, 0, -0.1]}})
    assert room_forecast([], "hall", 3.1) == {}
    for gradient in (2.5, 3.1):
        assert room_forecast([e], "hall", gradient) == {"p": 0.1, "m": 0.1}


def test_finding4_zero_drops_and_dual_recovery_targets():
    r = ResponseHistory()
    for day in range(3):
        for m in range(-10, 151, 5):
            x = 17.6 if day < 2 or m <= 0 or m >= 90 else (17.4 if m < 60 else 17.5)
            if day == 2 and m >= 150:
                x = 18.0
            ts = START.timestamp() + (1440 * day + m) * 60
            r.observe(
                ts,
                key="phys",
                indoor=x,
                outdoor=0.0,
                target=18.0,
                load=None,
                braking=m < 0,
                requested=m < 0,
                floor=17.5,
                clean=True,
                rooms={"room": x},
                room_weights={"room": 1.0},
                reports={"room": ts},
            )
    rm = r.summary()["rooms"]["room"]
    assert rm["release_count"] == 3
    assert rm["release_drop"] == 0.0
    assert rm["release_bottom_min"] == 5.0
    assert rm["release_recovery_start_min"] == 85.0
    assert rm["release_recovery_target_min"] == 145.0


def test_finding5_stale_aggregate_rejected_matching_aggregate_accepted():
    members = ["sensor.a", "sensor.b", "sensor.c"]
    states = {
        "sensor.sum": _st(
            3000,
            START - timedelta(hours=3),
            {"unit_of_measurement": "W", "entity_id": members},
        )
    }
    cfg = {telemetry.HEATPUMP_POWER_ENTITY: "sensor.sum"}
    hass = NS(states=NS(get=states.get))
    period = _BrakePeriod(START.timestamp(), 17.5)
    for m in range(61):
        now = START + timedelta(minutes=m)
        for k, x in zip(members, (0, 200, 300)):
            states[k] = _st(x, now, {"unit_of_measurement": "W"})
        plant = telemetry.assess_plant_state(hass, cfg, now)
        t = now.timestamp()
        slot = t - t % 900
        period.add(
            t,
            18.0,
            True,
            (2.0, "SEK/kWh", slot, slot + 900),
            plant.power_kw if plant.load in ("low", "high") else None,
        )
    assert (
        plant.load == "unknown_meter"
        and plant.disturbed is False
        and plant.power_kw is None
    )
    assert "cost" not in period.finish() and "energy" not in period.finish()

    # Matching stale aggregate (110 W vs 110 + 0 W live) remains valid
    states["sensor.sum"] = _st(
        110,
        START - timedelta(hours=1),
        {"unit_of_measurement": "W", "entity_id": ["sensor.a", "sensor.b"]},
    )
    states["sensor.a"] = _st(110, START, {"unit_of_measurement": "W"})
    states["sensor.b"] = _st(0, START, {"unit_of_measurement": "W"})
    assert telemetry.recent_witness(hass, "sensor.sum", START, power=True) is True


def test_finding6_paused_resets_forecast_reliable():
    r = ResponseHistory()
    for day in range(6):
        for m in range(-10, 121, 5):
            drop = 0.6 if day == 0 else 0.1
            ts = START.timestamp() + (1440 * day + m) * 60
            x = 18.0 - (drop if m > 0 else 0.0)
            r.observe(
                ts,
                key="phys",
                indoor=x,
                outdoor=-12.0 if day == 0 else 13.0,
                target=18.0,
                load=None,
                braking=m < 0,
                requested=m < 0,
                floor=17.5,
                clean=True,
                rooms={"room": x},
                room_weights={"room": 1.0},
                reports={"room": ts},
            )
    assert r.quality["method"] == "gradient"
    prev_qualified = r.quality["qualified"]
    prev_reliable = r.quality["forecast_reliable"]
    prev_reason = r.quality["reason"]
    r.interrupt("external_heat")
    # beta.10: pausing sampling preserves prior verified qualification state
    # and reports sampling_paused + pause_reason separately.
    assert r.sampling_paused is True
    assert r.pause_reason == "external_heat"
    assert r.quality["qualified"] is prev_qualified
    assert r.quality["forecast_reliable"] is prev_reliable
    assert r.quality["reason"] == prev_reason


def test_finding7_sparse_unchanged_room_confirmed_across_all_kinds():
    r = ResponseHistory()
    t0 = START.timestamp()
    for m in range(0, 121, 5):
        t = t0 + 60 * m
        rooms = {"a": 18.0, "b": 18.0 - m * 0.001}
        r.observe(
            t,
            key="physical",
            indoor=sum(rooms.values()) / 2,
            outdoor=0.0,
            target=18.0,
            load="low",
            braking=False,
            requested=False,
            floor=17.5,
            clean=True,
            rooms=rooms,
            room_weights={"a": 0.5, "b": 0.5},
            reports={"a": t0 if m < 65 else t, "b": t},
        )
    low_evs = [e for e in r.events if e.kind == "low"]
    assert len(low_evs) == 1
    assert low_evs[0].checked is True
    assert sorted(low_evs[0].rooms) == ["a", "b"]


def test_unified_economic_intent_is_heps_decision():
    assert EconomicIntent is HEPSDecision
    b = plan_economic_step(
        "base", base_category="EXPENSIVE", price_now=2.0, min_brake_price=1.5
    )
    assert isinstance(b, HEPSDecision)
    assert b.policy == "base" and b.action == "braking" and b.block_start is None
    ivs = [
        PriceInterval(
            start=START + timedelta(hours=i),
            end=START + timedelta(hours=i + 1),
            price=3.0 if i < 2 else 0.5,
            outdoor_temp=0.0,
        )
        for i in range(12)
    ]
    h = plan_economic_step(
        "heps",
        intervals=ivs,
        now=START,
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=16.0,
        house_inertia=3.0,
        aggressiveness=3,
    )
    assert isinstance(h, HEPSDecision) and h.policy == "heps"
