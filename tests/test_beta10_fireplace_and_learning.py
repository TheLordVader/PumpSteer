"""Targeted tests for PumpSteer 3.7.0-beta.10 simplifications and weight-independent learning."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from test_heps_integration import _set_intervals, _setup_heps
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer import price_planner as pp
from custom_components.pumpsteer.external_heat import (
    ExternalHeatState,
    ExternalHeatTracker,
    ExternalSourceProfile,
    RoomSourceReading,
    RoomSpreadProfile,
)
from custom_components.pumpsteer.response import ResponseHistory
from custom_components.pumpsteer.thermal_model import CleanSession, ThermalModel

T0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _fire_scenario(weights_fn, *, drop_room_at: dict[int, str] | None = None):
    """Run a realistic 3-room fireplace + afterheat episode through ExternalHeatTracker."""
    tracker = ExternalHeatTracker()
    tracker.observe_composition(("hall", "kontor", "vardagsrum"))
    events = []
    for m in range(0, 480, 2):
        now = T0 + timedelta(minutes=m)
        w = weights_fn(m)
        if m < 30:
            wh = 20.0
            rooms = {"vardagsrum": 18.2, "kontor": 18.0, "hall": 17.6}
        elif m < 100:
            prog = (m - 30) / 70.0
            wh = 20.0 + 4.8 * prog
            rooms = {
                "vardagsrum": 18.2 + 0.25 * max(0.0, (m - 50) / 50.0),
                "kontor": 18.0 + 0.45 * max(0.0, (m - 44) / 56.0),
                "hall": 17.6 + 1.15 * max(0.0, (m - 36) / 64.0),
            }
        else:
            dt_h = (m - 100) / 60.0
            decay = 0.5 ** (dt_h / 1.2)
            wh = 20.0 + 4.8 * decay
            rooms = {
                "vardagsrum": 18.2 + 0.25 * decay,
                "kontor": 18.0 + 0.45 * decay,
                "hall": 17.6 + 1.15 * decay,
            }
        if drop_room_at and m in drop_room_at:
            rooms.pop(drop_room_at[m], None)
        tot_w = sum(w[r] for r in rooms if w.get(r, 0) > 0)
        weighted_indoor = (
            sum(w[r] * rooms[r] for r in rooms if w.get(r, 0) > 0) / tot_w
            if tot_w > 0
            else sum(rooms.values()) / len(rooms)
        )
        st = tracker.update(
            now,
            indoor_temp=weighted_indoor,
            room_sources=[
                RoomSourceReading(
                    "eldstad_kok", wh, 20.0, 60.0, source_kind="fireplace"
                )
            ],
            room_temps=rooms,
        )
        events.append(
            (m, st.active, st.afterheat, st.learning_blocked, st.estimated_gain_c)
        )
    return tracker, events


def test_weight_invariance_and_mid_fire_reweighting():
    w_60_30_10 = {"vardagsrum": 0.60, "kontor": 0.30, "hall": 0.10}
    w_60_25_15 = {"vardagsrum": 0.60, "kontor": 0.25, "hall": 0.15}
    w_60_20_20 = {"vardagsrum": 0.60, "kontor": 0.20, "hall": 0.20}
    w_hall_only = {"vardagsrum": 0.0, "kontor": 0.0, "hall": 1.0}

    t_ref, ev_ref = _fire_scenario(lambda _m: w_60_25_15)
    for fn in (
        lambda _m: w_60_30_10,
        lambda _m: w_60_20_20,
        lambda _m: w_hall_only,
        lambda m: w_60_25_15 if m < 64 else w_60_20_20,
    ):
        t_alt, ev_alt = _fire_scenario(fn)
        assert ev_alt == ev_ref
        assert t_alt.room_spread_summary() == t_ref.room_spread_summary()
        assert (
            t_alt.profiles["eldstad_kok"].to_dict()
            == t_ref.profiles["eldstad_kok"].to_dict()
        )

    spread = t_ref.room_spread_summary()["eldstad_kok"]
    assert set(spread) == {"hall", "kontor", "vardagsrum"}
    assert spread["hall"]["typical_rise_c"] > spread["kontor"]["typical_rise_c"]
    assert spread["kontor"]["typical_rise_c"] > spread["vardagsrum"]["typical_rise_c"]
    assert spread["hall"]["onset_lag_min"] is not None
    assert spread["hall"]["episodes"] == 1
    assert spread["hall"]["afterheat_half_life_min"] >= 10.0


def test_single_and_two_sensor_and_dropout_mid_fire():
    # 1-sensor minimal install
    t1 = ExternalHeatTracker()
    states_1 = []
    for m in range(0, 220, 4):
        temp = 18.0 + (1.0 if 30 <= m < 90 else 0.2 if 90 <= m < 150 else 0.0)
        wh = 19.5 + (4.5 if 30 <= m < 90 else 1.5 if 90 <= m < 150 else 0.0)
        st = t1.update(
            T0 + timedelta(minutes=m),
            indoor_temp=temp,
            room_sources=[
                RoomSourceReading("stove", wh, 30.0, 60.0, source_kind="fireplace")
            ],
            room_temps={"only_room": temp},
        )
        states_1.append((st.active, st.afterheat))
    assert any(a for a, _ in states_1)

    # 2-sensor install
    t2 = ExternalHeatTracker()
    for m in range(0, 220, 4):
        r1 = 18.0 + (0.3 if 30 <= m < 100 else 0.0)
        r2 = 17.8 + (0.9 if 30 <= m < 100 else 0.0)
        wh = 19.5 + (4.5 if 30 <= m < 100 else 0.0)
        t2.update(
            T0 + timedelta(minutes=m),
            indoor_temp=0.7 * r1 + 0.3 * r2,
            room_sources=[
                RoomSourceReading("stove", wh, 30.0, 60.0, source_kind="fireplace")
            ],
            room_temps={"r1": r1, "r2": r2},
        )
    assert t2.profiles["stove"].episodes >= 1

    # Single-room dropout mid-fire does not crash or corrupt episode
    drop_map = {m: "hall" for m in range(60, 80, 2)}
    t_drop, ev_drop = _fire_scenario(
        lambda _m: {"vardagsrum": 0.60, "kontor": 0.25, "hall": 0.15},
        drop_room_at=drop_map,
    )
    assert any(a for _, a, _, _, _ in ev_drop)
    assert t_drop.profiles["eldstad_kok"].episodes == 1


def test_frozen_sensor_check_is_weight_independent():
    def run_frozen(weights):
        tr = ExternalHeatTracker()
        rooms = {"r1": 18.0, "r2": 15.0}
        indoor = sum(weights[k] * rooms[k] for k in rooms)
        return tr.update(
            T0,
            indoor_temp=indoor,
            room_sources=[
                RoomSourceReading(
                    "stove",
                    18.1,
                    age_seconds=10.0,
                    unchanged_seconds=100000.0,
                    source_kind="fireplace",
                )
            ],
            room_temps=rooms,
        ).sensor_health["stove"]

    # Unweighted ref_indoor = 16.5 -> 18.1 - 16.5 = 1.6 > _ROOM_FROZEN_MIN_DELTA_C (1.2)
    assert run_frozen({"r1": 0.99, "r2": 0.01}) == "frozen"
    assert run_frozen({"r1": 0.01, "r2": 0.99}) == "frozen"


def test_legacy_upgrade_and_room_spread_rollback_safety():
    legacy_payload = {
        "source_id": "eldstad_kok",
        "source_kind": "fireplace",
        "episodes": 3,
        "typical_duration_min": 85.0,
        "spread_ratio": 0.25,
        "afterheat_half_life_min": 110.0,
        "recovery_shortfall_c": 0.4,
        "typical_peak_kw": 2.1,
        "profile_basis": "learned",
    }
    prof = ExternalSourceProfile.from_dict(legacy_payload)
    assert prof is not None
    assert prof.episodes == 3
    assert prof.spread_ratio == 0.25
    assert not hasattr(prof, "recovery_shortfall_c")
    assert not hasattr(prof, "typical_peak_kw")
    exported = prof.to_dict()
    assert "recovery_shortfall_c" not in exported
    assert "typical_peak_kw" not in exported
    assert "room_spread" not in exported

    # Add room_spread and verify roundtrip
    prof.room_spread["hall"] = RoomSpreadProfile(
        episodes=2,
        typical_rise_c=0.85,
        spread_ratio=0.18,
        onset_lag_min=28.0,
        afterheat_half_life_min=95.0,
    )
    roundtrip = ExternalSourceProfile.from_dict(prof.to_dict())
    assert roundtrip is not None
    assert roundtrip.room_spread["hall"].episodes == 2
    assert roundtrip.room_spread["hall"].typical_rise_c == 0.85
    assert roundtrip.room_spread["hall"].onset_lag_min == 28.0


def test_removed_symbols_and_factor_14_absent():
    assert not hasattr(pp, "HeatCurves")
    assert not hasattr(pp, "_gain_at")
    assert not hasattr(pp, "_decaying_external_gain")
    assert not hasattr(ExternalHeatTracker, "observe_recovery")
    assert not hasattr(ExternalHeatState, "heat_curves")
    tracker = ExternalHeatTracker()
    assert not hasattr(tracker, "_replacement_recovery")
    assert hasattr(ExternalHeatState, "learning_blocked")


def test_tau_source_honest_states():
    m = ThermalModel()
    assert m.tau_source == "prior"
    assert m.clean_session_count == 0
    assert not m.tau_valid

    # Legacy-only sessions
    legacy_row = CleanSession(0.0, 120.0, 0.02, 18.0, 0.72, 1.0)
    m._legacy_sessions = [legacy_row]
    assert m.tau_source == "legacy"

    # Preliminary room sessions
    m._legacy_sessions = []
    m._room_sessions = {"r1": [legacy_row]}
    m._active_room_ids = {"r1"}
    assert m.tau_source == "preliminary"
    assert not m.tau_valid


def test_sampling_paused_preserves_verified_response_and_reason():
    r = ResponseHistory()
    for day in range(6):
        for m in range(-10, 121, 5):
            drop = 0.6 if day == 0 else 0.1
            ts = T0.timestamp() + (1440 * day + m) * 60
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
    before = r.summary()
    r.interrupt("external_afterheat")
    after = r.summary()
    assert after["sampling_paused"] is True
    assert after["pause_reason"] == "external_afterheat"
    assert after["verified"] == before["verified"]
    assert after["qualified"] == before["qualified"]


def test_beta10_heps_preserves_clamp_and_preheat_pause_without_relief(
    request, monkeypatch
):
    s, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    s._config_entry.options.update(
        heps_external_heat_control_enabled=True,
        external_heat_sources=[
            {"id": "stove", "kind": "fireplace", "temp_entity": "sensor.stove"}
        ],
    )
    start = clock[0]

    def step_at(minute, indoor, stove):
        now = clock[0] = start + timedelta(minutes=minute)
        for key, val in (("indoor", indoor), ("outdoor", 2.0), ("stove", stove)):
            states["sensor." + key] = NS(
                state=str(val),
                attributes={},
                last_reported=now,
                last_updated=now,
                last_changed=now,
            )
        _set_intervals(s, [0.5] * 6 + [5.0] * 8 + [1.0] * 20, now)
        asyncio.run(s.async_update())
        return dict(s.extra_state_attributes)

    # Normal cheap window: preheat active
    base = step_at(0, 21.0, 21.0)
    assert base["preheat_boost_c"] > 0

    # Active fire: NO direct external_heat_relief_c, preheating paused, neg integral clamped at -1.5
    s._pi.restore_integral(-1.5)
    fire = step_at(20, 22.0, 25.0)
    assert fire["external_heat_active"] is True
    assert "external_heat_relief_c" not in fire
    assert fire["preheat_boost_c"] == 0
    assert s._pi.integral == -1.5
