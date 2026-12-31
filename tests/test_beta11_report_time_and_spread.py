"""Regression tests for PumpSteer 3.7.0-beta.11.

Covers:
1. Unified TemperatureInputs.room_observations and single-pass room_readings()
   (identical SHA256 room IDs, zero redundant HA-state reads, legacy fallback).
2. Fresh unchanged reports (new last_reported, frozen last_updated) accepted;
   duplicate and backward report timestamps add zero new evidence.
3. Actual report timestamps in ExternalHeatTracker._record_room_spread_step()
   preventing silence gaps from polluting room_spread or shared spread_ratio,
   without additive stacking against HA's indoor max-age setting.
4. Separation of amplitude continuity (30 min) and timing precision (15 min):
   sparse 22–30 min reports keep amplitude without fabricating lag/half-life.
5. Two consecutive fires at 30 s cadence (half.py sensitivity): silence, loss,
   and healthy-peers-only replacement produce identical fire #2 control signals.
6. Zero-approved-rooms guard (ChatGPT _finalize_room_episode motprov): when
   per-room tracking was active and clean_rids is empty, never fall back to
   dirty peak_indoor - start_indoor; fresh profiles initialize cleanly on the
   next valid fire; legacy scalar callers remain supported.
7. Peak/end dropout, real unavailable, mid-fire reweighting, mid-fire restart
   with legacy profile, and RoomSpreadProfile/ExternalSourceProfile round-trips.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.pumpsteer import price_planner as pp, sensor as sm, strategy
from custom_components.pumpsteer.external_heat import (
    ExternalHeatTracker,
    ExternalSourceProfile,
    RoomSourceReading,
    RoomSpreadProfile,
    _RoomEpisode,
)
from custom_components.pumpsteer.temperature_inputs import (
    TemperatureInputs,
    observation_reports,
    read_inputs,
    report_cutoff,
    room_readings,
)
from homeassistant.util import dt as dt_util

T0 = datetime(2026, 12, 20, tzinfo=timezone.utc)


def _st(val, reported, updated=None):
    upd = reported if updated is None else updated
    return SimpleNamespace(
        state=str(val),
        attributes={"unit_of_measurement": "°C"},
        last_reported=reported,
        last_changed=upd,
        last_updated=upd,
    )


def _make_sensor(monkeypatch, age=120, wt=(60, 25, 15), enabled=True):
    states: dict = {}
    calls = {"get": 0}

    def get_state(eid):
        calls["get"] += 1
        return states.get(eid)

    hass = SimpleNamespace(
        states=SimpleNamespace(get=get_state, async_entity_ids=lambda *a: list(states)),
        data={},
        services=SimpleNamespace(
            async_call=AsyncMock(), has_service=lambda *a, **kw: False
        ),
        config=SimpleNamespace(
            currency="SEK", language="sv", time_zone="Europe/Stockholm"
        ),
        bus=SimpleNamespace(async_listen=lambda *a, **kw: lambda: None),
        async_create_task=lambda coro: coro,
    )
    cfg = {
        "control_strategy": "heps",
        "target_temperature": 18.0,
        "real_outdoor_entity": "sensor.out",
        "summer_threshold": 15.0,
        "house_inertia": 2.0,
        "aggressiveness": 3,
        "temperature_report_max_age_minutes": age,
        "eco_setback_c": 0.5,
        "max_comfort_drop_c": 1.0,
        "max_preheat_rise_c": 1.5,
        "heps_external_heat_control_enabled": enabled,
        "external_heat_sources": [
            {"id": "fire", "kind": "fireplace", "temp_entity": "sensor.stove"}
        ],
    }
    for j, v in enumerate(wt):
        cfg["indoor_temp_entity" + ("" if not j else f"_{j + 1}")] = (
            f"sensor.{'abc'[j]}"
        )
        cfg[f"indoor_temp_weight_{j + 1}"] = v
    entry = SimpleNamespace(
        entry_id="lab",
        title="lab",
        data={},
        options=cfg,
        add_update_listener=lambda cb: lambda: None,
    )
    s = sm.PumpSteerSensor(hass, entry)
    s.async_write_ha_state = lambda: None
    s._helper_value_with_fallback = lambda helper_key, cfg, default: cfg.get(
        helper_key, default
    )

    async def weather(*args, **kwargs):
        return [float(states["sensor.out"].state)] * 24

    s._forecast_temps = weather
    s._current_price_unit = "SEK/kWh"
    monkeypatch.setattr(strategy, "build_heps_price_plan", lambda *a, **kw: [])
    for name in ("preheat", "holiday"):
        states[f"switch.{name}"] = SimpleNamespace(
            state="off", attributes={}, last_reported=T0, last_updated=T0
        )
    return s, states, cfg, calls


def _tick(monkeypatch, states, m, outdoor, stove, rooms, *, unchanged_since=None):
    now = T0 + timedelta(minutes=m)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    for k, v in zip(("out", "stove", "a", "b", "c"), [outdoor, stove, *rooms]):
        if v is not None:
            upd = unchanged_since if (k == "b" and unchanged_since is not None) else now
            states[f"sensor.{k}"] = _st(v, now, updated=upd)
    return now


def _set_price(s, now, prices):
    iv = [
        pp.PriceInterval(
            now + timedelta(minutes=15 * i), now + timedelta(minutes=15 * (i + 1)), p
        )
        for i, p in enumerate(prices)
    ]

    async def fn(cfg, cur):
        s._current_price = prices[0]
        s._heps_intervals = iv
        return prices, ["normal"] * len(prices), 15, 0

    s._get_prices = fn


def _room_id(entity: str, members=()) -> str:
    return hashlib.sha256(
        json.dumps((entity, list(members)), sort_keys=True).encode()
    ).hexdigest()[:16]


def test_unified_room_readings_zero_extra_reads_and_exact_id(monkeypatch):
    now = T0 + timedelta(minutes=10)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    states = {
        "sensor.a": _st(18.2, now - timedelta(minutes=2)),
        "sensor.b": _st(18.0, now - timedelta(minutes=5)),
        "sensor.out": _st(1.0, now - timedelta(minutes=1)),
    }
    reads = {"n": 0}

    def get_state(eid):
        reads["n"] += 1
        return states.get(eid)

    hass = SimpleNamespace(states=SimpleNamespace(get=get_state))
    cfg = {
        "indoor_temp_entity": "sensor.a",
        "indoor_temp_entity_2": "sensor.b",
        "indoor_temp_weight_1": 60,
        "indoor_temp_weight_2": 40,
        "real_outdoor_entity": "sensor.out",
        "temperature_report_max_age_minutes": 120,
    }
    cutoff = report_cutoff(cfg, now, None, outdoor=False, require_age=True)
    out_cutoff = report_cutoff(cfg, now, None, outdoor=True, require_age=True)
    inputs = read_inputs(hass, cfg, cutoff, out_cutoff)
    assert len(inputs.room_observations) == 2

    reads["n"] = 0
    rids, rweights = sm.room_identities(hass, inputs)
    assert rids == {
        "sensor.a": _room_id("sensor.a"),
        "sensor.b": _room_id("sensor.b"),
    }
    assert rweights == {"sensor.a": 60.0, "sensor.b": 40.0}
    strict_cutoff = now - timedelta(minutes=3)
    rr = room_readings(hass, inputs, strict_cutoff)
    assert rr[0].reported_at is not None
    assert rr[1].reported_at is None
    assert observation_reports(hass, inputs, strict_cutoff, per_room=True) == {
        "sensor.a": (now - timedelta(minutes=2)).timestamp(),
        "sensor.b": None,
    }
    assert observation_reports(hass, inputs, strict_cutoff, per_room=False) == {}
    # Cached path performs zero extra hass.states.get() calls.
    assert reads["n"] == 0

    # Manual TemperatureInputs without room_observations still falls back cleanly.
    manual = TemperatureInputs(
        indoor=18.2,
        outdoor=1.0,
        rows=(("sensor.a", 60.0, 18.2),),
        configured=1,
        outdoor_entity="sensor.out",
        source_identity=(),
        primary_good=True,
        backup_good=False,
    )
    rr_fb = room_readings(hass, manual, strict_cutoff)
    assert len(rr_fb) == 1
    assert rr_fb[0].room_id == _room_id("sensor.a")
    assert rr_fb[0].reported_at == (now - timedelta(minutes=2)).timestamp()


def test_duplicate_and_backward_report_timestamps_add_no_evidence():
    ep = _RoomEpisode(
        start_ts=1000.0,
        start_indoor=18.0,
        peak_excess=2.0,
        peak_ts=1000.0,
        peak_indoor=18.0,
        firing=True,
    )
    ExternalHeatTracker._record_room_spread_step(
        ep, {"r1": 18.0}, 1000.0, room_report_times={"r1": 1000.0}, is_start=True
    )
    # Duplicate report timestamp with mutated temperature must be ignored.
    ExternalHeatTracker._record_room_spread_step(
        ep, {"r1": 19.5}, 1600.0, room_report_times={"r1": 1000.0}
    )
    # Backward report timestamp must be ignored.
    ExternalHeatTracker._record_room_spread_step(
        ep, {"r1": 20.0}, 1660.0, room_report_times={"r1": 900.0}
    )
    assert ep.room_peak["r1"] == 18.0
    assert ep.room_last_ts["r1"] == 1000.0
    assert "r1" not in ep.room_onset_min
    assert "r1" not in ep.room_dirty
    # Once staleness crosses the 30 min amplitude bound, room becomes dirty.
    ExternalHeatTracker._record_room_spread_step(
        ep, {"r1": 18.0}, 2801.0, room_report_times={"r1": 1000.0}
    )
    assert "r1" in ep.room_dirty


@pytest.mark.parametrize("age", [120, 360])
def test_90min_silence_excluded_and_healthy_peers_kept(monkeypatch, age):
    async def run():
        s, states, _cfg, _ = _make_sensor(monkeypatch, age=age)
        age_at_127 = None
        for m in range(361):
            h = max(0.0, min(1.0, (m - 30) / 50.0)) * 2 ** (-max(0.0, m - 115) / 36.0)
            b = (
                None
                if 38 < m < 128
                else (18.0 if m < 128 else 18.0 + 2 ** (-(m - 128) / 36.0))
            )
            now = _tick(
                monkeypatch,
                states,
                m,
                1.0,
                20.0 + 5.0 * h,
                [18.0 + 0.2 * h, b, 18.0 + 0.5 * h],
            )
            if m % 15 == 0:
                _set_price(s, now, [2.0] * 32)
            await s.async_update()
            if m == 127:
                ep = s._external_heat._rooms["fire"].episode
                age_at_127 = {
                    k: (now.timestamp() - v) / 60.0 for k, v in ep.room_last_ts.items()
                }
        return s, age_at_127

    s, age_at_127 = asyncio.run(run())
    rid_a, rid_b, rid_c = (
        _room_id("sensor.a"),
        _room_id("sensor.b"),
        _room_id("sensor.c"),
    )
    assert age_at_127[rid_b] == pytest.approx(89.0)
    assert age_at_127[rid_a] == pytest.approx(0.0)
    assert age_at_127[rid_c] == pytest.approx(0.0)
    spread = s._external_heat.room_spread_summary()["fire"]
    assert rid_b not in spread
    assert rid_a in spread and rid_c in spread
    # Shared spread_ratio excludes silent room B (uses A and C only).
    prof = s._external_heat.profiles["fire"]
    assert prof.spread_ratio == pytest.approx(0.15, abs=0.01)


@pytest.mark.parametrize(
    "gap,kept,has_timing",
    [
        (25, True, False),
        (35, False, False),
        (44, False, False),
        (45, False, False),
        (46, False, False),
        (90, False, False),
    ],
)
def test_no_additive_stacking_age30_gap_matrix(monkeypatch, gap, kept, has_timing):
    async def run():
        s, states, _cfg, _ = _make_sensor(monkeypatch, age=30)
        for m in range(361):
            h = max(0.0, min(1.0, (m - 30) / 50.0)) * 2 ** (-max(0.0, m - 115) / 36.0)
            b = (
                None
                if 128 - gap < m < 128
                else (18.0 if m < 128 else 18.0 + 2 ** (-(m - 128) / 36.0))
            )
            now = _tick(
                monkeypatch,
                states,
                m,
                1.0,
                20.0 + 5.0 * h,
                [18.0 + 0.2 * h, b, 18.0 + 0.5 * h],
            )
            if m % 15 == 0:
                _set_price(s, now, [2.0] * 32)
            await s.async_update()
        return s

    s = asyncio.run(run())
    spread = s._external_heat.room_spread_summary()["fire"]
    rid_b = _room_id("sensor.b")
    assert (rid_b in spread) is kept
    if kept:
        assert (spread[rid_b].get("onset_lag_min") is not None) is has_timing
        # Peak itself arrived across the 25-min gap (>15 min), so half-life stays unknown too.
        assert (spread[rid_b].get("afterheat_half_life_min") is not None) is has_timing


def test_fresh_unchanged_reports_preserved_and_sparse_30min_cadence(monkeypatch):
    async def run(mode):
        s, states, _cfg, _ = _make_sensor(monkeypatch, age=120)
        for m in range(361):
            h = max(0.0, min(1.0, (m - 30) / 50.0)) * 2 ** (-max(0.0, m - 115) / 36.0)
            unch = None
            if mode == "unchanged":
                if 38 < m < 128:
                    b = 18.0 if m % 10 == 0 else None
                    unch = T0 + timedelta(minutes=38) if b is not None else None
                else:
                    b = 18.0 if m < 128 else 18.0 + 2 ** (-(m - 128) / 36.0)
            elif mode == "sparse30":
                if 40 < m < 130:
                    b = 18.0 if m % 30 == 0 else None
                else:
                    b = 18.0 if m < 130 else 18.0 + 2 ** (-(m - 130) / 36.0)
            elif mode == "hiddenDecay":
                if 38 < m < 128:
                    b = 18.0 if m % 10 == 0 else None
                elif 128 < m < 164:
                    b = None
                else:
                    b = 18.0 if m < 128 else 18.0 + 2 ** (-(m - 128) / 36.0)
            else:
                # 22-minute gap across half-decay crossing (m=164) keeps amplitude & onset, leaves half-life None.
                if 150 < m < 172:
                    b = None
                else:
                    b = 18.0 if m < 128 else 18.0 + 2 ** (-(m - 128) / 36.0)
            now = _tick(
                monkeypatch,
                states,
                m,
                1.0,
                20.0 + 5.0 * h,
                [18.0 + 0.2 * h, b, 18.0 + 0.5 * h],
                unchanged_since=unch,
            )
            if m % 15 == 0:
                _set_price(s, now, [2.0] * 32)
            await s.async_update()
        return s._external_heat.room_spread_summary()["fire"]

    rid_b = _room_id("sensor.b")
    sp_unch = asyncio.run(run("unchanged"))
    assert rid_b in sp_unch and sp_unch[rid_b]["typical_rise_c"] == pytest.approx(
        1.0, abs=0.05
    )
    assert sp_unch[rid_b]["onset_lag_min"] is not None
    assert sp_unch[rid_b]["afterheat_half_life_min"] is not None

    sp_sparse = asyncio.run(run("sparse30"))
    assert rid_b in sp_sparse and sp_sparse[rid_b]["typical_rise_c"] == pytest.approx(
        1.0, abs=0.05
    )

    sp_hidden = asyncio.run(run("hiddenDecay"))
    assert rid_b not in sp_hidden

    sp_partial = asyncio.run(run("partialDecay22"))
    assert rid_b in sp_partial
    assert sp_partial[rid_b]["onset_lag_min"] is not None
    assert "afterheat_half_life_min" not in sp_partial[rid_b]


def test_half_py_30s_two_fire_parity_silence_loss_replace(monkeypatch):
    async def pair(mode):
        s, states, _cfg, _ = _make_sensor(monkeypatch, age=360)
        rows = []
        for step in range(1600):
            m = step / 2
            n = m % 400
            h = max(0.0, min(1.0, (n - 30) / 50.0)) * 2 ** (-max(0.0, n - 115) / 36.0)
            b = (
                None
                if 38 < m < 128
                else (18.0 if m < 128 or m >= 400 else 18.0 + 2 ** (-(m - 128) / 36.0))
            )
            if b is None and mode == "loss":
                b = "unavailable"
            now = _tick(
                monkeypatch,
                states,
                m,
                1.0,
                20.0 + (2.5 if m < 400 else 5.0) * h,
                [18.0 + 0.2 * h, b, 18.0 + 0.5 * h],
            )
            if m % 15 == 0:
                _set_price(s, now, [2.0] * 32)
            if m == 400:
                prof = s._external_heat.profiles["fire"]
                if mode == "replace":
                    prof.spread_ratio = max(0.15, (0.2 + 0.5) / 2 / prof.typical_peak_c)
            await s.async_update()
            if m >= 400:
                e = s._last_external_heat_state
                a = s.extra_state_attributes
                rows.append(
                    (e.control_guard, e.learning_blocked, s.state, a.get("pi_i_term"))
                )
        return s._external_heat.profiles["fire"].spread_ratio, rows

    r_sil, rows_sil = asyncio.run(pair("silence"))
    r_loss, rows_loss = asyncio.run(pair("loss"))
    r_rep, rows_rep = asyncio.run(pair("replace"))
    assert r_sil == pytest.approx(r_loss, abs=1e-9)
    assert r_sil == pytest.approx(r_rep, abs=1e-9)
    # silence and replace share identical fire #1 PI inputs, so fire #2 is 100% identical.
    assert rows_sil == rows_rep
    # loss sets sensor.b='unavailable' during fire #1 (different PI input), yet spread_ratio still matches.
    assert [x[0] for x in rows_sil] == [x[0] for x in rows_loss]


@pytest.mark.parametrize("peak_indoor", [18.0, 19.0, 20.0])
def test_chatgpt_zero_approved_rooms_preserves_prior_spread_ratio(peak_indoor):
    tracker = ExternalHeatTracker()
    prof = ExternalSourceProfile(
        source_id="fire",
        source_kind="fireplace",
        episodes=3,
        typical_peak_c=2.0,
        typical_duration_min=45.0,
        spread_ratio=0.35,
        afterheat_half_life_min=60.0,
        profile_basis="learned",
    )
    ep = _RoomEpisode(
        start_ts=0.0,
        start_indoor=18.0,
        peak_excess=2.0,
        peak_ts=900.0,
        peak_indoor=peak_indoor,
        firing=False,
        room_start={"r1": 18.0},
        room_peak={"r1": 20.0},
        room_peak_ts={"r1": 900.0},
        room_last_ts={"r1": 5400.0},
        room_dirty={"r1"},
        has_room_tracking=True,
    )
    tracker._finalize_room_episode(prof, ep, 5400.0)
    assert prof.spread_ratio == pytest.approx(0.35)
    assert prof.spread_samples == 3
    assert prof.episodes == 4
    restored = ExternalSourceProfile.from_dict(json.loads(json.dumps(prof.to_dict())))
    assert restored is not None
    assert restored.spread_ratio == pytest.approx(0.35)
    assert restored.spread_samples == 3
    assert restored.to_dict() == prof.to_dict()


def test_fresh_profile_spreadless_first_fire_then_clean_second_fire():
    tracker = ExternalHeatTracker()
    prof = tracker._get_profile("fire", "fireplace")
    assert prof.spread_ratio == pytest.approx(0.45)
    ep1 = _RoomEpisode(
        start_ts=0.0,
        start_indoor=18.0,
        peak_excess=2.0,
        peak_ts=900.0,
        peak_indoor=20.0,
        firing=False,
        room_start={},
        room_dirty={"r1"},
        has_room_tracking=True,
    )
    tracker._finalize_room_episode(prof, ep1, 5400.0)
    # Heuristic 0.45 preserved and spread_samples recorded as 0.
    assert prof.spread_ratio == pytest.approx(0.45)
    assert prof.spread_samples == 0
    assert prof.episodes == 1

    # Second fire with clean room initializes spread_ratio directly from observation (not blended with 0.45).
    ep2 = _RoomEpisode(
        start_ts=10000.0,
        start_indoor=18.0,
        peak_excess=2.0,
        peak_ts=10900.0,
        peak_indoor=18.6,
        firing=False,
        room_start={"r1": 18.0},
        room_peak={"r1": 18.6},
        room_peak_ts={"r1": 10900.0},
        room_last_ts={"r1": 15400.0},
        has_room_tracking=True,
    )
    tracker._finalize_room_episode(prof, ep2, 15400.0)
    assert prof.spread_ratio == pytest.approx(0.30)
    assert prof.spread_samples == 1
    assert prof.episodes == 2


def test_legacy_scalar_caller_still_updates_spread_ratio():
    tracker = ExternalHeatTracker()
    prof = ExternalSourceProfile(
        source_id="fire",
        source_kind="fireplace",
        episodes=3,
        typical_peak_c=2.0,
        spread_ratio=0.35,
        profile_basis="learned",
    )
    ep = _RoomEpisode(
        start_ts=0.0,
        start_indoor=18.0,
        peak_excess=2.0,
        peak_ts=900.0,
        peak_indoor=19.0,
        firing=False,
    )
    tracker._finalize_room_episode(prof, ep, 5400.0)
    # Legacy scalar path: 0.65 * 0.35 + 0.35 * (1.0 / 2.0) = 0.4025
    assert prof.spread_ratio == pytest.approx(0.4025)
    assert prof.spread_samples is None


def test_reweight_mid_fire_dropout_and_serialization_round_trip(monkeypatch):
    async def run(reweight):
        s, states, cfg, _ = _make_sensor(monkeypatch, age=120)
        for m in range(361):
            if reweight and m == 101:
                cfg["indoor_temp_weight_2"] = 20
                cfg["indoor_temp_weight_3"] = 20
            h = max(0.0, min(1.0, (m - 30) / 50.0)) * 2 ** (-max(0.0, m - 115) / 36.0)
            b = (
                None
                if 38 < m < 128
                else (18.0 if m < 128 else 18.0 + 2 ** (-(m - 128) / 36.0))
            )
            now = _tick(
                monkeypatch,
                states,
                m,
                1.0,
                20.0 + 5.0 * h,
                [18.0 + 0.2 * h, b, 18.0 + 0.5 * h],
            )
            if m % 15 == 0:
                _set_price(s, now, [2.0] * 32)
            await s.async_update()
        return s._external_heat.profiles["fire"].to_dict()

    p1 = asyncio.run(run(False))
    p2 = asyncio.run(run(True))
    assert p1 == p2
    assert ExternalSourceProfile.from_dict(json.loads(json.dumps(p1))).to_dict() == p1

    # RoomSpreadProfile backward compatibility when onset_samples omitted in older JSON.
    legacy_rs = {
        "episodes": 3,
        "typical_rise_c": 0.8,
        "spread_ratio": 0.25,
        "onset_lag_min": 20.0,
        "afterheat_half_life_min": 65.0,
        "afterheat_samples": 1,
    }
    parsed = RoomSpreadProfile.from_dict(legacy_rs)
    assert parsed is not None
    assert parsed.onset_samples == 1
    assert parsed.afterheat_samples == 1


def test_real_unavailable_and_dropout_at_end_excluded(monkeypatch):
    async def run(kind):
        s, states, _cfg, _ = _make_sensor(monkeypatch, age=120)
        for m in range(361):
            h = max(0.0, min(1.0, (m - 30) / 50.0)) * 2 ** (-max(0.0, m - 115) / 36.0)
            b = 18.0 if m < 128 else 18.0 + 2 ** (-(m - 128) / 36.0)
            if kind == "peak" and 55 < m < 95:
                b = "unavailable"
            elif kind == "end" and m > 170:
                b = None
            now = _tick(
                monkeypatch,
                states,
                m,
                1.0,
                20.0 + 5.0 * h,
                [18.0 + 0.2 * h, b, 18.0 + 0.5 * h],
            )
            if m % 15 == 0:
                _set_price(s, now, [2.0] * 32)
            await s.async_update()
        return s._external_heat.room_spread_summary()["fire"]

    rid_b = _room_id("sensor.b")
    assert rid_b not in asyncio.run(run("peak"))
    assert rid_b not in asyncio.run(run("end"))


def test_mid_fire_restart_with_legacy_profile_preserves_prior_spread():
    t0 = ExternalHeatTracker()
    t0.restore_profiles(
        {
            "eldstad_kok": {
                "source_id": "eldstad_kok",
                "source_kind": "fireplace",
                "episodes": 2,
                "typical_peak_c": 4.0,
                "typical_duration_min": 60.0,
                "spread_ratio": 0.28,
                "afterheat_half_life_min": 80.0,
                "profile_basis": "learned",
            }
        }
    )
    t0.observe_composition(("hall", "kontor", "vardagsrum"))
    rooms = {"vardagsrum": 18.2, "kontor": 18.0, "hall": 17.6}
    for m, wh in ((0, 20.0), (15, 24.0), (30, 24.5)):
        t0.update(
            T0 + timedelta(minutes=m),
            indoor_temp=18.0,
            room_sources=[
                RoomSourceReading(
                    "eldstad_kok",
                    wh,
                    10.0,
                    60.0,
                    source_kind="fireplace",
                    entity_id="sensor.wh45",
                )
            ],
            room_temps=rooms,
            room_report_times={
                k: (T0 + timedelta(minutes=m)).timestamp() for k in rooms
            },
        )
    saved = t0.export_observations()
    t1 = ExternalHeatTracker()
    t1.restore_profiles(t0.export_profiles())
    t1.observe_composition(("hall", "kontor", "vardagsrum"))
    t1.restore_observations(saved, T0 + timedelta(minutes=32))
    for m in range(35, 360, 5):
        now = T0 + timedelta(minutes=m)
        wh = 20.0 + 4.5 * (0.5 ** ((m - 30) / 60.0))
        t1.update(
            now,
            indoor_temp=18.0,
            room_sources=[
                RoomSourceReading(
                    "eldstad_kok",
                    wh,
                    10.0,
                    60.0,
                    source_kind="fireplace",
                    entity_id="sensor.wh45",
                    reported_at=now.timestamp() - 10.0,
                )
            ],
            indoor_report=now.timestamp() - 10.0,
            room_temps={"vardagsrum": 19.0, "kontor": 19.0, "hall": 19.5},
            room_report_times={
                k: now.timestamp() - 10.0 for k in ("vardagsrum", "kontor", "hall")
            },
        )
    assert t1.profiles["eldstad_kok"].spread_ratio == pytest.approx(0.28)
    assert t1.profiles["eldstad_kok"].episodes == 2
    assert t1.room_spread_summary() == {}
