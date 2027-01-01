"""Comprehensive tests for PumpSteer 3.7.0-beta.2 architecture & self-learning."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

from custom_components.pumpsteer.price_planner import (
    EconomicIntent,
    PriceInterval,
    plan_economic_step,
)
from custom_components.pumpsteer.response import ResponseHistory, _Event
from custom_components.pumpsteer.response_metrics import (
    _quality,
    project_event,
    weighted_event_changes,
)
from custom_components.pumpsteer.savings import integrate_tariff_interval
from custom_components.pumpsteer.strategy import CycleContext, _capacity_headroom_factor
from custom_components.pumpsteer.telemetry import assess_plant_state
from custom_components.pumpsteer.thermal_model import ThermalModel

DAY = 86400
START = 1800000000


def _obs(
    r: ResponseHistory,
    m: int,
    *,
    indoor: float,
    outdoor: float = -3.0,
    target: float = 18.0,
    load: str | None = "high",
    braking: bool = False,
    requested: bool = False,
    floor: float | None = 17.5,
    clean: bool = True,
    rooms: dict[str, float] | None = None,
    room_ids: dict[str, str] | None = None,
    room_weights: dict[str, float] | None = None,
    key: str = "phys_key",
    tariff=None,
    power_kw: float | None = None,
    day: int = 0,
) -> None:
    ts = START + day * DAY + m * 60
    rms = rooms if rooms is not None else {"living": indoor}
    rids = room_ids if room_ids is not None else {k: f"id_{k}" for k in rms}
    r.observe(
        ts,
        key=key,
        indoor=indoor,
        outdoor=outdoor,
        target=target,
        load=load,
        braking=braking,
        requested=requested,
        floor=floor,
        clean=clean,
        rooms=rms,
        reports={k: ts for k in rms},
        room_ids=rids,
        room_weights=room_weights,
        indoor_report=ts,
        tariff=tariff,
        power_kw=power_kw,
    )


def test_per_room_tracks_all_four_event_types_and_survives_weight_changes():
    r = ResponseHistory()
    rids = {"living": "id_liv", "office": "id_off", "hall": "id_hal"}

    # Day 0: ordinary PI hour, low-load cooling, natural restart, brake release
    w1 = {"living": 0.60, "office": 0.30, "hall": 0.10}
    # 1) PI hour (0..60)
    for m in range(0, 61, 5):
        frac = m / 60.0
        rms = {
            "living": round(18.0 - 0.05 * frac, 3),
            "office": round(17.9 - 0.08 * frac, 3),
            "hall": round(17.6 - 0.18 * frac, 3),
        }
        ind = sum(w1[k] * rms[k] for k in rms)
        _obs(r, m, indoor=ind, load="high", rooms=rms, room_ids=rids, room_weights=w1)

    # 2) Low-load cooling (65..185)
    for m in range(65, 190, 5):
        frac = (m - 65) / 120.0
        rms = {
            "living": round(18.0 - 0.12 * frac, 3),
            "office": round(17.9 - 0.18 * frac, 3),
            "hall": round(17.6 - 0.36 * frac, 3),
        }
        ind = sum(w1[k] * rms[k] for k in rms)
        _obs(r, m, indoor=ind, load="low", rooms=rms, room_ids=rids, room_weights=w1)

    # 3) Natural restart (190..310)
    for m in range(190, 315, 5):
        frac = (m - 190) / 120.0
        rms = {
            "living": round(17.88 + 0.18 * frac, 3),
            "office": round(17.72 + 0.28 * frac, 3),
            "hall": round(17.24 + 0.60 * frac, 3),
        }
        ind = sum(w1[k] * rms[k] for k in rms)
        _obs(r, m, indoor=ind, load="high", rooms=rms, room_ids=rids, room_weights=w1)

    # 4) Brake release with overshoot & recovery (320..470)
    for m in range(320, 475, 5):
        braking = m < 350
        req = m < 340
        if m < 350:
            drop_f = 0.0
        elif m <= 390:
            drop_f = (m - 350) / 40.0
        else:
            drop_f = max(0.0, 1.0 - (m - 390) / 60.0)
        rms = {
            "living": round(18.05 - 0.10 * drop_f, 3),
            "office": round(18.00 - 0.15 * drop_f, 3),
            "hall": round(17.80 - 0.35 * drop_f, 3),
        }
        ind = sum(w1[k] * rms[k] for k in rms)
        _obs(
            r,
            m,
            indoor=ind,
            load="low" if braking else "high",
            braking=braking,
            requested=req,
            rooms=rms,
            room_ids=rids,
            room_weights=w1,
        )

    s_before = r.summary(START + 475 * 60)
    assert s_before["pi_hours"] >= 1
    assert s_before["low"] >= 1
    assert s_before["high"] >= 1
    assert s_before["releases"] >= 1
    # EVERY event kind stores per-room data!
    kinds_with_rooms = {e.kind for e in r.events if e.rooms}
    assert {"pi", "low", "high", "release"} <= kinds_with_rooms
    assert s_before["rooms"]["hall"]["cooling_1h"] < -0.10
    assert s_before["rooms"]["hall"]["restart_1h"] > 0.10
    assert s_before["rooms"]["hall"]["release_drop"] >= 0.30
    assert s_before["rooms"]["hall"]["release_recovery_start_min"] is not None

    # Change weights 60/30/10 -> 60/25/15 -> 60/20/20 (SAME physical key!)
    w2 = {"living": 0.60, "office": 0.25, "hall": 0.15}
    w3 = {"living": 0.60, "office": 0.20, "hall": 0.20}
    _obs(
        r,
        480,
        indoor=17.9,
        rooms={"living": 18.0, "office": 17.9, "hall": 17.6},
        room_ids=rids,
        room_weights=w2,
    )
    s_w2 = r.summary(START + 480 * 60)
    assert s_w2["pi_hours"] == s_before["pi_hours"]
    assert s_w2["low"] == s_before["low"]
    assert s_w2["high"] == s_before["high"]
    assert s_w2["releases"] == s_before["releases"]

    _obs(
        r,
        485,
        indoor=17.85,
        rooms={"living": 18.0, "office": 17.9, "hall": 17.6},
        room_ids=rids,
        room_weights=w3,
    )
    s_w3 = r.summary(START + 485 * 60)
    assert s_w3["releases"] == s_before["releases"]
    # Higher hall weight increases reconstructed simultaneous weighted drop!
    assert s_w3["weighted_release_drop"] > s_w2["weighted_release_drop"]

    # Round-trip JSON stays valid & bounded
    raw = json.dumps(r.export())
    r2 = ResponseHistory()
    r2.restore(json.loads(raw), START + 486 * 60)
    assert len(r2.events) == len(r.events)


def test_simultaneous_weighted_reconstruction_never_sums_staggered_worst_cases():
    # Three rooms each dip -0.40 C at DIFFERENT horizons:
    # simultaneous weighted drop at 60/25/15 MUST be 0.24 C, NOT 0.40 C!
    e = _Event(
        "k",
        "release",
        START,
        18.0,
        0.0,
        rooms={
            "id_l": {"c": [-0.40, 0.0, 0.0, 0.0, 0.0], "d": 0.40},
            "id_o": {"c": [0.0, -0.40, 0.0, 0.0, 0.0], "d": 0.40},
            "id_h": {"c": [0.0, 0.0, -0.40, 0.0, 0.0], "d": 0.40},
        },
        changes=[-0.24, -0.10, -0.06, 0.0, 0.0],
        drop=0.24,
        end=START + 7200,
        checked=True,
    )
    rids = {"l": "id_l", "o": "id_o", "h": "id_h"}
    w = {"l": 0.60, "o": 0.25, "h": 0.15}
    ch = weighted_event_changes(e, w, rids)
    assert ch == [-0.24, -0.1, -0.06, 0.0, 0.0]
    # Missing synchronous samples in older records must not imply a
    # precisely reconstructed minimum. Add the joint samples in room-id order.
    for room in e.rooms.values():
        room["s"] = 18.0
    assert project_event(e, w, rids, "new") is None
    e.path = [[15, 0, -0.40, 0], [30, 0, 0, -0.40], [60, -0.40, 0, 0]]
    projected = project_event(e, w, rids, "new")
    assert (projected.drop, projected.bottom) == (0.24, 15)


def test_silent_power_meter_preserves_temperature_learning_without_fake_transitions():
    now = datetime.fromtimestamp(START, UTC)
    stale = now - timedelta(minutes=25)
    states = {
        "meter": NS(
            state="900",
            attributes={"unit_of_measurement": "W"},
            last_reported=stale,
        ),
        "valve": NS(state="off", attributes={}, last_reported=now),
        "aux": NS(state="off", attributes={}, last_reported=now),
    }
    hass = NS(states=NS(get=states.get))
    cfg = {
        "heatpump_power_entity": "meter",
        "heatpump_observations": {
            "valve": "valve",
            "valve_heat_state": "off",
            "auxiliary": "aux",
        },
    }
    plant = assess_plant_state(hass, cfg, now)
    assert plant.load == "unknown_meter"
    assert plant.disturbed is False
    assert plant.power_kw is None

    # Active DHW valve MUST still flag disturbed=True!
    states["valve"] = NS(state="on", attributes={}, last_reported=now)
    water = assess_plant_state(hass, cfg, now)
    assert water.disturbed is True and water.load == "unknown"

    # Inside ResponseHistory, unknown_meter keeps PI tracking alive & marks ledger unmetered
    r = ResponseHistory()
    for m in range(0, 65, 5):
        _obs(
            r,
            m,
            indoor=round(18.0 - 0.05 * (m / 60.0), 3),
            load="unknown_meter" if (20 <= m <= 40) else "high",
            power_kw=None if (20 <= m <= 40) else 1.1,
        )
    s = r.summary(START + 65 * 60)
    assert s["pi_hours"] == 1
    assert s["low"] == 0 and s["high"] == 0


def test_eco_floor_tweak_mid_recovery_preserves_watch_and_ledger():
    r = ResponseHistory()
    for i in range(60):
        m = i * 5
        braking = 2 <= i < 8
        req = 2 <= i < 6
        ind = 18.0 if i < 2 else (17.7 if i < 12 else (17.4 if i < 28 else 18.05))
        flr = 17.5 if i < 20 else 17.4
        ts = START + m * 60
        slot_s = ts - (ts % 3600)
        _obs(
            r,
            m,
            indoor=ind,
            load="low" if braking else "high",
            braking=braking,
            requested=req,
            floor=flr,
            tariff=(2.0 if braking else 1.0, "SEK/kWh", slot_s, slot_s + 3600),
            power_kw=1.2,
        )
        if i == 19:
            assert r.ledger is not None
        if i == 20:
            # 0.1 C eco_floor tweak must NOT wipe active ledger!
            assert r.ledger is not None


def test_three_tier_qualification_fixes_catch22_and_preserves_safety_tail():
    evs = []
    for d in range(14):
        dt = 12.0 + (d % 7) * 2.0
        out_val = 0.14 + (0.005 if d % 2 else -0.005)
        e = _Event(
            "k",
            "release",
            START + d * DAY,
            18.0,
            18.0 - dt,
            prediction=0.14,
            reference=0.14,
            changes=[0, -0.05, -out_val, -out_val, -out_val],
            drop=out_val,
            end=START + d * DAY + 7200,
            checked=True,
            method="median",
        )
        evs.append(e)
    q = _quality(evs, 18.0, 2.0)
    assert q["forecast_reliable"] is True
    assert q["qualified"] is True
    assert q["beats_reference"] is False
    assert q["reason"] == "ready_simple"

    # Intraday miss > 0.10 C MUST still trigger reason="under"!
    evs[-1].drop = 0.30
    q_bad = _quality(evs, 18.0, 2.0)
    assert q_bad["forecast_reliable"] is False
    assert q_bad["reason"] == "under"


def test_unified_economic_intent_and_shared_tariff_integrator():
    base_exp = plan_economic_step(
        "base",
        base_category="EXPENSIVE",
        base_reference=1.0,
        price_now=2.0,
        min_brake_price=1.5,
    )
    assert isinstance(base_exp, EconomicIntent)
    assert base_exp.action == "braking" and base_exp.desired_strength == 1.0

    base_floor = plan_economic_step(
        "base",
        base_category="EXPENSIVE",
        base_reference=1.0,
        price_now=1.2,
        min_brake_price=1.5,
    )
    assert base_floor.action == "normal"

    now = datetime.fromtimestamp(START, UTC)
    ivs = [
        PriceInterval(
            start=now + timedelta(hours=i),
            end=now + timedelta(hours=i + 1),
            price=2.5 if i == 0 else 0.8,
            outdoor_temp=0.0,
        )
        for i in range(12)
    ]
    heps_int = plan_economic_step(
        "heps",
        intervals=ivs,
        now=now,
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=16.0,
        house_inertia=3.0,
        aggressiveness=3,
    )
    assert heps_int.policy == "heps"
    assert heps_int.action in ("braking", "normal", "preheating")

    ok, parts = integrate_tariff_interval(
        START + 1800,
        START + 5400,
        (2.0, "SEK/kWh", START, START + 3600),
        (1.0, "SEK/kWh", START + 3600, START + 7200),
    )
    assert ok is True
    assert parts == [(1800, 2.0), (1800, 1.0)]


def test_capacity_headroom_factor_dimensionless_no_hardcoded_cold_cutoff():
    now = datetime.fromtimestamp(START, UTC)
    # Well-sized pump at -15 C (low demand 5.0 / clamp 12.0 -> sat 0.42): NO throttle!
    host_ok = NS(
        _heps_intervals=[
            PriceInterval(
                start=now + timedelta(hours=i),
                end=now + timedelta(hours=i + 1),
                price=1.0,
                outdoor_temp=-15.0,
            )
            for i in range(18)
        ]
    )
    ctx_ok = CycleContext(
        now=now,
        indoor=18.0,
        outdoor=-15.0,
        target=18.0,
        summer_threshold=16.0,
        house_inertia=3.0,
        aggressiveness=3,
        signal_cap=15.0,
        comfort_floor=17.0,
        eco_floor=17.5,
        holiday=False,
        preheat_enabled=False,
        preheat_headroom=0.0,
        headroom_factor=0.0,
        preheat_dt_seconds=300.0,
        ramp_in=10.0,
        ramp_out=20.0,
        cfg={"pid_output_clamp": 12.0},
        categories=[],
        prices=[],
        current_cat=None,
        current_slot=0,
        interval_minutes=60,
        min_brake_price=None,
        weather_available=True,
        forecast_temps=[],
        outlook_points=[],
    )
    hc_ok = NS(preview_demand=5.0)
    assert _capacity_headroom_factor(host_ok, ctx_ok, hc_ok) == 1.0

    # Borderline pump approaching saturation (demand 11.4 / clamp 12.0 -> sat 0.95): throttled!
    hc_sat = NS(preview_demand=11.4)
    f_sat = _capacity_headroom_factor(host_ok, ctx_ok, hc_sat)
    assert 0.0 <= f_sat < 0.25

    # Steep relative heat-loss jump (5 C -> -10 C: grad 13 -> 28 = 2.15x) with indoor < target
    host_jump = NS(
        _heps_intervals=[
            PriceInterval(
                start=now + timedelta(hours=i),
                end=now + timedelta(hours=i + 1),
                price=1.0,
                outdoor_temp=5.0 if i < 2 else -10.0,
            )
            for i in range(18)
        ]
    )
    ctx_jump = CycleContext(**{**ctx_ok.__dict__, "outdoor": 5.0, "indoor": 17.7})
    hc_mild = NS(preview_demand=4.0)
    assert _capacity_headroom_factor(host_jump, ctx_jump, hc_mild) < 0.5


def test_legacy_beta1_pi_room_pair_and_beta10_low_load_roundtrip():
    r = ResponseHistory()
    legacy = {
        "events": [
            {
                "key": "phys",
                "kind": "pi",
                "start": START,
                "indoor": 18.0,
                "outdoor": 0.0,
                "changes": [0.0, -0.05, -0.10],
                "drop": 0.10,
                "bottom": 60.0,
                "end": START + 3600,
                "checked": True,
                "rooms": {"id_h": [-0.10, -0.20]},
            }
        ]
    }
    r.restore(legacy, START + 4000)
    assert len(r.events) == 1
    r.room_ids = {"hall": "id_h"}
    s = r.summary(START + 4000)
    assert s["rooms"]["hall"]["change"] == -0.10
    assert s["rooms"]["hall"]["offset"] == -0.20

    tm = ThermalModel()
    tm.restore_state(
        {
            "prior_tau_hours": 50.0,
            "low_load_v1": [[START, 3600.0, 0.1, 15.0, 0.08, None]],
        }
    )
    assert "low_load_v1" in tm.export_state()
