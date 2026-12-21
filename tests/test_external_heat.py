"""Tests for complementary external-heat observations, fault guards, and adaptive profiles."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import voluptuous as vol
from test_heps_integration import _set_intervals, _setup_heps
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.const import STRATEGY_BASE, STRATEGY_HEPS
from custom_components.pumpsteer.control import PIController
from custom_components.pumpsteer.external_heat import (
    AuxApplianceReading,
    ExternalHeatTracker,
    RoomSourceReading,
    normalize_external_heat_sources,
)
from custom_components.pumpsteer.options_flow import PumpSteerOptionsFlowHandler
from custom_components.pumpsteer.price_planner import (
    PriceInterval,
    build_heps_price_plan,
    effective_window_solar_wm2,
    estimate_solar_wm2,
    plan_heps_step,
)
from custom_components.pumpsteer.sensor import PumpSteerSensor
from custom_components.pumpsteer.thermal_model import ThermalModel


def test_llvp_crankcase_heater_filtered_and_heating_learned():
    tracker = ExternalHeatTracker()
    t0 = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)

    # 143 W crankcase heater when climate=off must NEVER trigger external heat
    st_off = tracker.update(
        t0,
        indoor_temp=18.5,
        aux_sources=[
            AuxApplianceReading(
                source_id="sensor.aux_hp_power",
                power_w=143.0,
                climate_state="off",
                hvac_action="off",
                age_seconds=30.0,
                valid=True,
            )
        ],
    )
    assert st_off.active is False
    assert st_off.afterheat is False
    assert st_off.learning_inhibited is False
    assert st_off.sensor_health["sensor.aux_hp_power"] == "ok"

    # Active heating at 1315 W across 40 min -> triggers active, then short ~15m tail after shutoff
    for m in range(5, 45, 5):
        st_on = tracker.update(
            t0 + timedelta(minutes=m),
            indoor_temp=18.6,
            aux_sources=[
                AuxApplianceReading(
                    source_id="sensor.aux_hp_power",
                    power_w=1315.0,
                    climate_state="heat",
                    hvac_action="heating",
                    age_seconds=15.0,
                    valid=True,
                )
            ],
        )
        assert st_on.active is True
        assert st_on.learning_inhibited is True
        assert st_on.estimated_gain_c > 1.0

    # Turn off -> air-to-air heat pump (LLVP) emits NO synthetic 15-min afterheat tail
    st_tail = tracker.update(
        t0 + timedelta(minutes=45),
        indoor_temp=19.0,
        aux_sources=[
            AuxApplianceReading(
                source_id="sensor.aux_hp_power",
                power_w=15.0,
                climate_state="off",
                hvac_action="off",
                age_seconds=10.0,
                valid=True,
            )
        ],
    )
    assert st_tail.active is False
    assert st_tail.afterheat is False
    assert st_tail.afterheat_half_life_hours == 0.0
    assert st_tail.estimated_gain_c == 0.0
    assert st_tail.primary_profile_basis == "partial_learned"

    prof = tracker.profiles["sensor.aux_hp_power"]
    assert prof.episodes == 1
    assert prof.profile_basis == "partial_learned"
    assert prof.typical_peak_kw == pytest.approx(1.315, abs=0.01)
    assert prof.afterheat_half_life_min == 0.0


def test_frozen_sensor_and_mid_firing_dropout_handled_gracefully():
    tracker = ExternalHeatTracker()
    t0 = datetime(2026, 11, 20, 17, 0, tzinfo=timezone.utc)

    # Frozen battery-dead salon sensor stuck at 22.5 C for > 12 hours above 18.5 C house mean
    st = tracker.update(
        t0,
        indoor_temp=18.5,
        room_sources=[
            RoomSourceReading(
                source_id="sensor.living_room_frozen_temp",
                temp_c=22.5,
                age_seconds=3600.0,
                unchanged_seconds=50000.0,
                valid=True,
            ),
            RoomSourceReading(
                source_id="sensor.living_room_trv_temp",
                temp_c=18.6,
                age_seconds=60.0,
                unchanged_seconds=120.0,
                valid=True,
            ),
        ],
    )
    assert st.active is False
    assert st.afterheat is False
    assert st.sensor_health["sensor.living_room_frozen_temp"] == "frozen"
    assert st.sensor_health["sensor.living_room_trv_temp"] == "ok"

    # Mid-firing dropout on kitchen stove -> safely marks unavailable without getting stuck
    for m in (0, 15, 30):
        st_fire = tracker.update(
            t0 + timedelta(minutes=m),
            indoor_temp=18.5 + 0.1 * (m / 30.0),
            room_sources=[
                RoomSourceReading(
                    source_id="sensor.stove_room_temp",
                    temp_c=19.0 + 3.0 * (m / 30.0),
                    age_seconds=30.0,
                    unchanged_seconds=30.0,
                    valid=True,
                )
            ],
        )
    assert st_fire.active is True

    st_drop = tracker.update(
        t0 + timedelta(minutes=35),
        indoor_temp=18.7,
        room_sources=[
            RoomSourceReading(
                source_id="sensor.stove_room_temp",
                temp_c=None,
                age_seconds=600.0,
                unchanged_seconds=600.0,
                valid=False,
            )
        ],
    )
    assert st_drop.active is False
    assert st_drop.learning_inhibited is False
    assert st_drop.sensor_health["sensor.stove_room_temp"] == "unavailable"


def test_distinct_profiles_learned_for_wood_stove_vs_heavy_kakelugn():
    tracker = ExternalHeatTracker()
    t_base = datetime(2026, 11, 15, 16, 0, tzinfo=timezone.utc)

    # Kitchen wood stove: peaks in 60 min (+4.0 C excess), half-decay in ~45 min
    def _run_room_episode(
        sid: str, peak_m: int, peak_c: float, half_m: int, end_m: int
    ):
        for m in range(0, end_m + 5, 5):
            if m <= peak_m:
                ex = peak_c * (m / peak_m)
            else:
                decay_steps = (m - peak_m) / max(5.0, float(half_m))
                ex = peak_c * (0.5**decay_steps)
            indoor = 18.5 + 0.3 * min(1.0, ex / peak_c)
            tracker.update(
                t_base + timedelta(minutes=m),
                indoor_temp=indoor,
                room_sources=[
                    RoomSourceReading(
                        source_id=sid,
                        temp_c=indoor + ex,
                        age_seconds=30.0,
                        unchanged_seconds=30.0,
                        valid=True,
                    )
                ],
            )

    _run_room_episode(
        "sensor.kitchen_stove_temp", peak_m=60, peak_c=4.0, half_m=45, end_m=240
    )
    # Heavy kakelugn in salon: peaks slowly at 120 min, long ~240 min half-decay
    _run_room_episode(
        "sensor.masonry_stove_temp", peak_m=120, peak_c=4.5, half_m=240, end_m=900
    )

    p_stove = tracker.profiles["sensor.kitchen_stove_temp"]
    p_kak = tracker.profiles["sensor.masonry_stove_temp"]
    assert p_stove.episodes == 1
    assert p_kak.episodes == 1
    assert p_kak.afterheat_half_life_min > p_stove.afterheat_half_life_min * 2.5

    # Roundtrip profile serialization
    restored = ExternalHeatTracker()
    restored.restore_profiles(json.loads(json.dumps(tracker.export_profiles())))
    assert restored.profiles[
        "sensor.masonry_stove_temp"
    ].afterheat_half_life_min == pytest.approx(p_kak.afterheat_half_life_min, abs=0.5)


def test_preheat_suppressed_by_active_or_afterheat_external_source():
    now = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
    prices = [0.40] * 8 + [3.80] * 12 + [1.10] * 12
    ivs = [
        PriceInterval(
            start=now + timedelta(minutes=15 * i),
            end=now + timedelta(minutes=15 * (i + 1)),
            price=p,
            outdoor_temp=2.0,
        )
        for i, p in enumerate(prices)
    ]

    d_norm = plan_heps_step(
        ivs,
        now,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
    )
    d_ext = plan_heps_step(
        ivs,
        now,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
        external_heat_active=True,
        external_heat_gain_c=2.5,
        external_heat_remaining_hours=4.0,
    )
    assert d_norm.action == "preheating"
    assert d_ext.action == "normal"
    assert d_ext.reason == "external_heat_active"

    # Build 24h plan with strong decaying afterheat -> near-term slots suppressed cleanly
    plan = build_heps_price_plan(
        ivs,
        now,
        target_temp=18.0,
        outdoor_now=2.0,
        summer_threshold=15.0,
        house_inertia=2.0,
        aggressiveness=3,
        preheat_enabled=True,
        external_heat_active=True,
        external_heat_gain_c=2.5,
        external_heat_remaining_hours=3.0,
    )
    assert plan[0]["planned_action"] == "normal"


def test_pi_external_heat_clamp_without_base_change():
    t0 = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
    pi_heps = PIController()
    pi_base = PIController()

    # Extended +2 C overheating from wood stove over 3 hours:
    # With neg_integral_clamp=-1.5 (HEPS during active external heat), integral stops winding at -1.5;
    # without clamp (Base), it winds all the way down to -6.0!
    for m in range(1, 181, 5):
        t = t0 + timedelta(minutes=m)
        r_h = pi_heps.compute(
            18.0,
            20.0,
            0.0,
            1.0,
            t,
            kp=2.4,
            ki=0.035,
            integral_clamp=6.0,
            neg_unwind_gain=2.5,
            neg_integral_clamp=-1.5,
        )
        r_b = pi_base.compute(
            18.0,
            20.0,
            0.0,
            1.0,
            t,
            kp=2.4,
            ki=0.035,
            integral_clamp=6.0,
        )
    assert r_h.i_term == pytest.approx(-1.5)
    assert r_b.i_term == pytest.approx(-6.0)
    # P-term still lowers output cleanly when hot
    assert r_h.p_term == pytest.approx(-4.8)


def test_quantized_short_session_guard_and_decoupled_tau_coupling(request, monkeypatch):
    # 30-min flat session (0.00 C quantized drop) MUST NOT pollute clean_sessions
    model = ThermalModel()
    t0 = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)
    model.reset_temp_history(t0, 18.0)
    model.start_validation_session(t0, 18.0, 0.0, external_heat_observed=False)
    for m in range(1, 31):
        model.record_temp(t0 + timedelta(minutes=m), 18.0)
        model.update_validation_session(t0 + timedelta(minutes=m), 18.0, 0.0)
    assert model.end_validation_session(t0 + timedelta(minutes=30), 18.0) is True
    assert model.clean_session_count == 0

    # Fast 15h house dropping >= 0.20 C in 30 min STILL learns cleanly!
    model.reset_temp_history(t0 + timedelta(days=1), 18.0)
    model.start_validation_session(t0 + timedelta(days=1), 18.0, 0.0)
    for m in range(1, 31):
        val = 18.0 - 0.60 * (m / 30.0)
        model.record_temp(t0 + timedelta(days=1, minutes=m), val)
        model.update_validation_session(t0 + timedelta(days=1, minutes=m), val, 0.0)
    assert (
        model.end_validation_session(t0 + timedelta(days=1, minutes=30), 17.40) is True
    )
    assert model.clean_session_count == 1

    # Explicit external_heat_observed flag rejects even a flat/dropping session
    model.reset_temp_history(t0 + timedelta(days=2), 18.0)
    model.start_validation_session(
        t0 + timedelta(days=2), 18.0, 0.0, external_heat_observed=True
    )
    for m in range(1, 61):
        model.record_temp(t0 + timedelta(days=2, minutes=m), 17.8)
        model.update_validation_session(
            t0 + timedelta(days=2, minutes=m), 17.8, 0.0, external_heat_observed=True
        )
    assert (
        model.end_validation_session(t0 + timedelta(days=2, minutes=60), 17.8) is False
    )
    assert model.last_session_status == "external_heat_observed"

    # Sensor integration: decoupled tau_valid activates heps_thermal_active even when legacy fit() hasn't run,
    # and Base strategy never activates external-heat PI clamp or changes output.
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    sensor._config_entry.options.update(
        {
            "house_inertia": 4.0,  # prior 80h
            "aux_temp_entity_1": "sensor.kok",
            "heatpump_power_entity": "sensor.hp_pwr",
            "heatpump_compressor_entity": "binary_sensor.comp",
        }
    )
    states["sensor.kok"] = SimpleNamespace(
        state="21.0",
        attributes={"unit_of_measurement": "°C"},
        last_reported=clock[0],
        last_updated=clock[0],
        last_changed=clock[0],
    )
    states["sensor.hp_pwr"] = SimpleNamespace(
        state="110",
        attributes={"unit_of_measurement": "W"},
        last_reported=clock[0],
        last_updated=clock[0],
        last_changed=clock[0],
    )
    states["binary_sensor.comp"] = SimpleNamespace(state="on", attributes={})

    # Seed 3 clean sessions with tau_learned ~ 15h WITHOUT calling legacy fit() (is_valid stays False!)
    for d in range(3):
        ts = datetime(2026, 12, 1 + d, 22, 0, tzinfo=timezone.utc)
        sensor._thermal_model.start_validation_session(
            ts, 18.0, 0.0, sh_power_kw=0.11, compressor_on=True
        )
        for m in range(1, 31):
            val = 18.0 - 0.60 * (m / 30.0)
            sensor._thermal_model.update_validation_session(
                ts + timedelta(minutes=m),
                val,
                0.0,
                sh_power_kw=0.11,
                compressor_on=True,
            )
        sensor._thermal_model.end_validation_session(ts + timedelta(minutes=30), 17.40)

    assert sensor._thermal_model.is_valid is False
    assert sensor._thermal_model.tau_valid is True
    assert sensor._thermal_model.tau_basis == "verified_passive_cooling"

    # Without opt-in flags, thermal coupling and external heat control stay strictly passive
    _set_intervals(sensor, [0.40] * 8 + [3.50] * 8 + [1.20] * 16, clock[0])
    asyncio.run(sensor.async_update())
    assert sensor._attributes["external_heat_active"] is False
    assert sensor._attributes["heps_thermal_active"] is False
    assert sensor._attributes["heps_thermal_stage"] == "learning"

    # Opt-in both thermal coupling and external-heat control, then ignite stove
    sensor._config_entry.options.update(
        {
            "heps_thermal_coupling_enabled": True,
            "heps_external_heat_control_enabled": True,
        }
    )
    clock[0] += timedelta(minutes=20)
    states["sensor.kok"].state = "24.2"
    states["sensor.kok"].last_changed = clock[0]
    for eid in ("sensor.indoor", "sensor.outdoor", "sensor.kok", "sensor.hp_pwr"):
        states[eid].last_reported = clock[0]
        states[eid].last_updated = clock[0]
        if eid != "sensor.kok":
            states[eid].last_changed = clock[0]

    asyncio.run(sensor.async_update())
    assert sensor._attributes["heps_thermal_active"] is True
    assert sensor._attributes["heps_thermal_stage"] == "influencing"
    assert sensor._attributes["heps_tau_active_hours"] < 80.0
    assert sensor._attributes["external_heat_active"] is True
    assert sensor._attributes["heps_reason"] == "external_heat_active"
    assert sensor._attributes["external_heat_sensor_health"]["sensor.kok"] == "ok"


def test_options_flow_accepts_optional_external_heat_entities(monkeypatch):
    class _Flow(PumpSteerOptionsFlowHandler):
        @property
        def config_entry(self):
            return self.entry

        def async_show_menu(self, **kwargs):
            return kwargs

        def async_show_form(self, **kwargs):
            return kwargs

    flow = _Flow()
    entry = SimpleNamespace(
        data={
            "indoor_temp_entity": "sensor.room",
            "real_outdoor_entity": "sensor.out",
            "electricity_price_entity": "sensor.price",
        },
        options={},
    )
    flow.entry = entry
    flow.async_create_entry = lambda **kwargs: kwargs
    states = {
        k: SimpleNamespace(state="18.0", attributes={"unit_of_measurement": "°C"})
        for k in (
            "sensor.room",
            "sensor.out",
            "sensor.price",
            "sensor.kok",
            "sensor.hp_kw",
        )
    }
    flow.hass = SimpleNamespace(
        states=states,
        services=SimpleNamespace(async_services=lambda: {}),
        config_entries=SimpleNamespace(async_update_entry=Mock()),
    )
    if not hasattr(vol, "Marker"):
        for name in ("Optional", "Required"):
            monkeypatch.setattr(vol, name, lambda key, **kwargs: key)

    res_adv = asyncio.run(
        flow.async_step_advanced_optimization(
            {
                "control_strategy": STRATEGY_HEPS,
                "heatpump_power_entity": "sensor.hp_kw",
            }
        )
    )
    assert res_adv["data"]["control_strategy"] == STRATEGY_HEPS
    assert res_adv["data"]["heatpump_power_entity"] == "sensor.hp_kw"

    res_ext = asyncio.run(
        flow.async_step_add_external_heat(
            {
                "name": "Köksspis",
                "kind": "fireplace",
                "temp_entity": "sensor.kok",
            }
        )
    )
    source_id = res_ext["data"]["external_heat_sources"][0]["id"]
    assert len(source_id) == 32
    assert res_ext["data"]["external_heat_sources"] == [
        {
            "id": source_id,
            "name": "Köksspis",
            "kind": "fireplace",
            "temp_entity": "sensor.kok",
        }
    ]


def test_sparse_trv_quiescent_llvp_restore_and_base_invariance(request, monkeypatch):
    # (a) Sparse 6h Zigbee TRV and (b) 48h quiescent 0W LLVP both remain "ok"
    tracker = ExternalHeatTracker()
    t0 = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)
    st = tracker.update(
        t0,
        indoor_temp=18.5,
        room_sources=[
            RoomSourceReading(
                source_id="sensor.living_room_trv_temp",
                temp_c=18.7,
                age_seconds=21600.0,
                unchanged_seconds=21600.0,
                valid=True,
            )
        ],
        aux_sources=[
            AuxApplianceReading(
                source_id="sensor.aux_hp_power",
                power_w=0.0,
                climate_state="off",
                hvac_action="off",
                age_seconds=172800.0,
                valid=True,
            )
        ],
    )
    assert st.active is False
    assert st.sensor_health["sensor.living_room_trv_temp"] == "ok"
    assert st.sensor_health["sensor.aux_hp_power"] == "ok"

    # (c) RestoreEntity roundtrips external_heat_profiles_json & clean_sessions even when thermal_k_valid is False
    sensor1, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    sensor1._external_heat.restore_profiles(
        {
            "sensor.kok": {
                "source_id": "sensor.kok",
                "source_kind": "room_heat_source",
                "episodes": 3,
                "typical_peak_c": 4.2,
                "typical_duration_min": 75.0,
                "spread_ratio": 0.4,
                "afterheat_half_life_min": 95.0,
            }
        }
    )
    ts = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)
    sensor1._thermal_model.start_validation_session(ts, 18.0, 0.0)
    for m in range(1, 31):
        val = 18.0 - 0.60 * (m / 30.0)
        sensor1._thermal_model.update_validation_session(
            ts + timedelta(minutes=m), val, 0.0
        )
    sensor1._thermal_model.end_validation_session(ts + timedelta(minutes=30), 17.40)
    assert sensor1._thermal_model.is_valid is False

    from homeassistant.helpers import restore_state

    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    extra_data = sensor1.extra_restore_state_data.as_dict()
    thermal_dump = extra_data["thermal_model"]
    assert thermal_dump["thermal_k_valid"] is False
    assert len(json.loads(thermal_dump["thermal_clean_sessions_json"])) == 1
    assert "sensor.kok" in json.loads(thermal_dump["external_heat_profiles_json"])

    # Simulate HA restart restoring onto fresh sensor2
    base2, states2, clock2 = _setup_heps(request, monkeypatch, preheat_on=False)
    base2._config_entry.add_update_listener = lambda f: lambda: None

    async def _get_last_state():
        return None

    async def _get_last_extra():
        return SimpleNamespace(as_dict=lambda: extra_data)

    base2.async_get_last_state = _get_last_state
    base2.async_get_last_extra_data = _get_last_extra
    base2.hass.is_running = False
    base2.hass.bus = SimpleNamespace(async_listen_once=lambda ev, cb: lambda: None)
    asyncio.run(base2.async_added_to_hass())
    base2.hass.is_running = True
    assert base2._thermal_model.clean_session_count == 1
    assert base2._external_heat.profiles[
        "sensor.kok"
    ].afterheat_half_life_min == pytest.approx(95.0)

    # (d) Base strategy completely ignores external heat clamping and leaves PI unaffected
    base_only, s_b, c_b = _setup_heps(request, monkeypatch, preheat_on=False)
    base_only.hass.is_running = True
    base_only._config_entry.options.update(
        {
            "control_strategy": STRATEGY_BASE,
            "aux_temp_entity_1": "sensor.kok",
        }
    )
    s_b["sensor.indoor"].state = "22.0"
    s_b["sensor.kok"] = SimpleNamespace(
        state="26.0",
        attributes={"unit_of_measurement": "°C"},
        last_reported=c_b[0],
        last_updated=c_b[0],
        last_changed=c_b[0],
    )
    base_only._pi._integral = -4.0
    base_only._pi._last_time = c_b[0] - timedelta(minutes=5)
    base_only._control_strategy = STRATEGY_BASE
    _set_intervals(base_only, [1.0] * 24, c_b[0])
    asyncio.run(base_only.async_update())
    assert "external_heat_active" not in base_only._attributes
    assert base_only._attributes["pi_i_term"] < -4.0


def test_unlimited_sources_afterheat_pi_clamp_solar_recorder_and_cache(
    request, monkeypatch
):
    # 1. Legacy flat keys migrate seamlessly via normalize_external_heat_sources
    legacy_norm = normalize_external_heat_sources(
        {"aux_temp_entity_1": "sensor.kok", "aux_heat_power_entity": "sensor.lvp"}
    )
    assert len(legacy_norm) == 2
    assert legacy_norm[0]["temp_entity"] == "sensor.kok"
    assert legacy_norm[1]["power_entity"] == "sensor.lvp"

    # 2. Five+ simultaneous complementary sources + 20-source scalability without errors
    many_sources = [
        {
            "id": f"r_{i}",
            "name": f"Rum {i}",
            "kind": "fireplace",
            "temp_entity": f"sensor.t_{i}",
        }
        for i in range(1, 16)
    ] + [
        {
            "id": f"a_{i}",
            "name": f"LLVP {i}",
            "kind": "aux_heatpump",
            "power_entity": f"sensor.p_{i}",
            "climate_entity": f"climate.c_{i}",
        }
        for i in range(1, 6)
    ]
    assert (
        len(normalize_external_heat_sources({"external_heat_sources": many_sources}))
        == 20
    )

    # 3. Afterheat maintains learning_inhibited when significant (>0.35 C) and clamps HEPS PI integral (when opted in)
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor._config_entry.options.update(
        {
            "heps_external_heat_control_enabled": True,
            "external_heat_sources": [
                {
                    "id": "kamin",
                    "name": "Kamin",
                    "kind": "fireplace",
                    "temp_entity": "sensor.kamin_temp",
                },
                {
                    "id": "llvp",
                    "name": "Hall LLVP",
                    "kind": "aux_heatpump",
                    "power_entity": "sensor.llvp_pwr",
                    "climate_entity": "climate.llvp",
                },
            ],
        }
    )
    states["sensor.indoor"].state = "19.0"
    states["sensor.kamin_temp"] = SimpleNamespace(
        state="19.5",
        attributes={},
        last_reported=clock[0],
        last_updated=clock[0],
        last_changed=clock[0],
    )
    states["sensor.llvp_pwr"] = SimpleNamespace(
        state="15",
        attributes={"unit_of_measurement": "W"},
        last_reported=clock[0],
        last_updated=clock[0],
        last_changed=clock[0],
    )
    states["climate.llvp"] = SimpleNamespace(
        state="off",
        attributes={"hvac_action": "off"},
        last_reported=clock[0],
        last_updated=clock[0],
        last_changed=clock[0],
    )
    _set_intervals(sensor, [1.5] * 32, clock[0])

    # Recorder hygiene: external_heat_profiles_json NEVER in HA state attributes; health IS unrecorded
    assert "external_heat_sensor_health" in PumpSteerSensor._unrecorded_attributes
    asyncio.run(sensor.async_update())
    assert "external_heat_profiles_json" not in sensor._attributes
    assert sensor._attributes["external_heat_sources_count"] == 2

    # Ignite wood stove (+4.5 C peak excess), then enter cooling afterheat while indoor stays +1.5 C hot
    for m in range(15, 75, 15):
        clock[0] += timedelta(minutes=15)
        states["sensor.kamin_temp"].state = f"{19.5 + 4.5 * (m / 60.0):.2f}"
        for eid in (
            "sensor.indoor",
            "sensor.outdoor",
            "sensor.kamin_temp",
            "sensor.llvp_pwr",
            "climate.llvp",
        ):
            states[eid].last_reported = clock[0]
            states[eid].last_updated = clock[0]
            states[eid].last_changed = clock[0]
        asyncio.run(sensor.async_update())
    assert sensor._attributes["external_heat_active"] is True
    assert sensor._attributes["external_heat_source_name"] == "Kamin"

    # Drop stove temp partially -> enters afterheat phase, indoor stays 20.5 (target 21? lower target to 19.0 -> overheated)
    sensor._config_entry.options["target_temperature"] = 18.0
    states["sensor.indoor"].state = "19.5"
    for m in range(15, 75, 15):
        clock[0] += timedelta(minutes=15)
        states["sensor.kamin_temp"].state = f"{23.5 - 0.5 * (m / 60.0):.2f}"
        for eid in (
            "sensor.indoor",
            "sensor.outdoor",
            "sensor.kamin_temp",
            "sensor.llvp_pwr",
            "climate.llvp",
        ):
            states[eid].last_reported = clock[0]
            states[eid].last_updated = clock[0]
            states[eid].last_changed = clock[0]
        asyncio.run(sensor.async_update())
    assert sensor._attributes["external_heat_afterheat"] is True
    # PI integral stayed clamped at >= -1.5 through active fire + afterheat (never wound to -6.0)
    assert sensor._attributes["pi_i_term"] >= -1.5 - 1e-6

    # 4. Solar physics check: Nov pyranometer (80 W/m2) catches clear low sun (>=150 W/m2),
    # while 80% overcast estimate stays below 150 W/m2
    dt_nov = datetime(2026, 11, 17, 10, 45, tzinfo=timezone.utc)
    assert effective_window_solar_wm2(80.0, dt_nov, 59.3, 18.0) >= 150.0
    ghi_overcast = estimate_solar_wm2(dt_nov, 59.3, 18.0, 80.0)
    assert (
        effective_window_solar_wm2(
            ghi_overcast, dt_nov, 59.3, 18.0, cloud_coverage=80.0
        )
        < 150.0
    )
    dt_spring = datetime(2026, 4, 15, 11, 0, tzinfo=timezone.utc)
    ghi_spring = estimate_solar_wm2(dt_spring, 59.3, 18.0, 10.0)
    assert (
        effective_window_solar_wm2(
            ghi_spring, dt_spring, 59.3, 18.0, cloud_coverage=10.0
        )
        >= 300.0
    )

    # 5. Hourly 24h plan cache avoids rebuilding across 15m slots while pruning expired slots
    from custom_components.pumpsteer import sensor as sensor_mod

    calls = 0
    orig_builder = sensor_mod.build_heps_price_plan

    def _counting_builder(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_builder(*args, **kwargs)

    monkeypatch.setattr(sensor_mod, "build_heps_price_plan", _counting_builder)
    sensor._heps_plan_cache_key = None
    for _ in range(3):
        clock[0] += timedelta(minutes=1)
        for eid in ("sensor.indoor", "sensor.outdoor", "sensor.kamin_temp"):
            states[eid].last_reported = clock[0]
            states[eid].last_updated = clock[0]
        asyncio.run(sensor.async_update())
    assert calls == 1  # computed once, cached on next 2 1-min ticks
    initial_plan_len = len(sensor._price_plan)

    # Cross 15-minute slot boundary within same hour -> no rebuild, expired slot pruned
    clock[0] += timedelta(minutes=15)
    for eid in ("sensor.indoor", "sensor.outdoor", "sensor.kamin_temp"):
        states[eid].last_reported = clock[0]
        states[eid].last_updated = clock[0]
    asyncio.run(sensor.async_update())
    assert calls == 1
    assert len(sensor._price_plan) == initial_plan_len - 1

    # Advance to next hour -> invalidates hourly cache bucket
    clock[0] += timedelta(minutes=45)
    for eid in ("sensor.indoor", "sensor.outdoor", "sensor.kamin_temp"):
        states[eid].last_reported = clock[0]
        states[eid].last_updated = clock[0]
    asyncio.run(sensor.async_update())
    assert calls == 2

    sensor._config_entry.options["target_temperature"] = 19.0
    clock[0] += timedelta(minutes=1)
    states["sensor.indoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert calls == 3  # invalidated immediately on target change


def test_aux_classification_strict_precedence_and_per_signal_freshness():
    tracker = ExternalHeatTracker()
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    # 1. climate_state="heat" with missing hvac_action must NOT classify as active heat
    st_setpoint_only = tracker.update(
        t0,
        indoor_temp=20.0,
        aux_sources=[
            AuxApplianceReading(
                source_id="llvp_1",
                climate_state="heat",
                hvac_action=None,
                power_w=0.0,
                age_seconds=30.0,
                power_age_seconds=30.0,
                climate_age_seconds=30.0,
                valid=True,
            )
        ],
    )
    assert st_setpoint_only.active is False
    assert st_setpoint_only.learning_inhibited is False
    assert st_setpoint_only.primary_profile_basis == "heuristic_default"

    # 2. Explicit fresh hvac_action="idle" overrides stale or anomalous high power (900 W)
    st_idle_override = tracker.update(
        t0 + timedelta(minutes=5),
        indoor_temp=20.0,
        aux_sources=[
            AuxApplianceReading(
                source_id="llvp_1",
                climate_state="heat",
                hvac_action="idle",
                power_w=900.0,
                age_seconds=18000.0,
                power_age_seconds=30.0,
                climate_age_seconds=30.0,
                valid=True,
            )
        ],
    )
    assert st_idle_override.active is False

    # 3. Fresh non-active climate status (age=60s) must NOT keep a 5h-old power spike (900W) alive
    st_stale_power = tracker.update(
        t0 + timedelta(minutes=10),
        indoor_temp=20.0,
        aux_sources=[
            AuxApplianceReading(
                source_id="llvp_1",
                climate_state="heat",
                hvac_action=None,
                power_w=900.0,
                age_seconds=18000.0,
                power_age_seconds=18000.0,
                climate_age_seconds=60.0,
                valid=True,
            )
        ],
    )
    assert st_stale_power.active is False
    assert st_stale_power.sensor_health["llvp_1"] == "stale"

    # 4. Quiescent 0W / off remains "ok" even after 24h unchanged
    st_quiescent = tracker.update(
        t0 + timedelta(minutes=15),
        indoor_temp=20.0,
        aux_sources=[
            AuxApplianceReading(
                source_id="llvp_1",
                climate_state="off",
                hvac_action="off",
                power_w=0.0,
                age_seconds=86400.0,
                power_age_seconds=86400.0,
                climate_age_seconds=86400.0,
                valid=True,
            )
        ],
    )
    assert st_quiescent.active is False
    assert st_quiescent.sensor_health["llvp_1"] == "ok"


def test_stale_climate_does_not_override_fresh_power():
    for state, action in (("heat", "idle"), ("off", None), ("heat", "heating")):
        tracker = ExternalHeatTracker()
        t0 = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        reading = AuxApplianceReading(
            source_id="aux",
            climate_state=state,
            hvac_action=action,
            power_w=900.0,
            climate_age_seconds=86400.0,
            power_age_seconds=0.0,
        )
        result = tracker.update(t0, indoor_temp=20.0, aux_sources=[reading])
        assert result.active, (state, action)


def test_two_channels_share_one_gain_and_keep_independent_learning(monkeypatch):
    tracker = ExternalHeatTracker()
    profile = tracker._get_profile("stove", "fireplace")
    profile.profile_basis = "learned"
    profile.episodes = 5
    channel = tracker.room_channel("stove", True)
    assert tracker.room_channel("stove", False) == channel
    assert tracker.profiles[channel].episodes == 5
    monkeypatch.setattr(
        tracker, "_update_room", lambda *args: ("ok", True, False, 2, 1, 1)
    )
    monkeypatch.setattr(
        tracker, "_update_aux", lambda *args: ("ok", True, False, 1, 1, 1)
    )
    result = tracker.update(
        datetime.now(timezone.utc),
        20,
        [
            RoomSourceReading(
                channel, 22, 0, 0, source_kind="fireplace", physical_source_id="stove"
            )
        ],
        [
            AuxApplianceReading("stove", source_kind="fireplace"),
            AuxApplianceReading("second"),
        ],
    )
    assert result.estimated_gain_c == 3
    assert result.heat_curves == ((1, 1), (2, 1))
    assert result.source_profile_basis[channel] == "learned"
    assert result.source_profile_basis["stove"] == "heuristic_default"
    assert result.source_activity == {
        channel: "active",
        "stove": "active",
        "second": "active",
    }


def test_replacement_budget_and_observed_recovery():
    from dataclasses import replace
    from custom_components.pumpsteer.external_heat import NEUTRAL_EXTERNAL_HEAT_STATE

    tracker = ExternalHeatTracker()
    now = datetime.now(timezone.utc)
    for minute, temp in [(0, 20), (10, 23)]:
        now += timedelta(minutes=minute)
        heat = tracker.update(
            now, 20, [RoomSourceReading("stove", temp, 0, 0, source_kind="fireplace")]
        )
    assert heat.active

    def adjust(state, indoor, demand=0):
        return tracker.replacement_offset(state, now, indoor, 20, 2, demand, 1, 10)

    assert adjust(heat, 20) == 0
    assert adjust(heat, 20.25) == pytest.approx(0.5)
    assert adjust(heat, 20.25, -10) == 0
    assert adjust(replace(heat, fireplace_gains_c={}), 20.25) == 0
    tail = replace(heat, active=False, afterheat=True)
    assert adjust(tail, 20.15) == pytest.approx(0.3)
    idle = replace(NEUTRAL_EXTERNAL_HEAT_STATE, sensor_health={"stove": "ok"})
    assert adjust(idle, 19.8) == 0
    assert adjust(heat, 20.25) == pytest.approx(0.1)
    restored = ExternalHeatTracker()
    restored.restore_profiles(tracker.export_profiles())
    assert restored.profiles["stove"].recovery_shortfall_c == pytest.approx(0.2)


@pytest.mark.parametrize("with_power", [False, True])
def test_fireplace_replacement_through_detector_and_pi(
    request, monkeypatch, with_power
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    options = sensor._config_entry.options
    options.update(
        {
            "heps_external_heat_control_enabled": True,
            "indoor_temp_entity_2": "sensor.cool",
            "external_heat_sources": [
                {
                    "id": "stove",
                    "kind": "fireplace",
                    "temp_entity": "sensor.stove",
                    "power_entity": "sensor.fan" if with_power else None,
                }
            ],
        }
    )
    _set_intervals(sensor, [1.5] * 32, clock[0])

    def cycle(warm, cool, stove, fan, contributors=None):
        clock[0] += timedelta(minutes=10)
        for entity, value in (
            ("indoor", warm),
            ("cool", cool),
            ("outdoor", 2),
            ("stove", stove),
            ("fan", fan),
        ):
            states[f"sensor.{entity}"] = SimpleNamespace(
                state=str(value),
                attributes={"unit_of_measurement": "W" if entity == "fan" else "°C"},
                last_reported=clock[0],
                last_updated=clock[0],
                last_changed=clock[0],
            )
        if contributors:
            states["sensor.indoor"].attributes["source_weights"] = contributors
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes["heps_replacement_offset_c"]

    assert cycle(21.3, 20.7, 21, 0) == 0
    assert cycle(21.3, 20.7, 24, 900) == 0
    assert cycle(21.6, 21.0, 25, 900) > 0
    assert sensor.extra_state_attributes["heps_reason"] == "fireplace_replacement"

    # Lose comfort while the stove is still giving off heat.
    for _ in range(6):
        cycle(21.6, 21.0, 25, 900)
    assert cycle(21.1, 20.5, 22.8, 0) == 0
    assert cycle(21.1, 20.5, 22.4, 0) == 0
    assert sensor.extra_state_attributes["external_heat_afterheat"]
    profile = sensor._external_heat.profiles["stove:temp" if with_power else "stove"]
    assert profile.recovery_shortfall_c == pytest.approx(0.2)
    cycle(21.4, 20.8, 22.6, 0)
    assert profile.recovery_shortfall_c == pytest.approx(0.2)

    # Apparent jumps in the weighted mean are not heat spread.
    assert cycle(21.4, "unavailable", 25, 900) == 0
    assert cycle(21.4, 20.8, 25, 900) == 0
    options["indoor_temp_weight_1"] = 5
    assert cycle(21.4, 20.8, 25, 900) == 0
    assert cycle(21.8, 20.8, 26, 900, {"sensor.a": 1, "sensor.b": 1}) == 0
    assert cycle(22.0, 20.8, 27, 900, {"sensor.b": 1}) == 0


@pytest.mark.parametrize("afterheat", [False, True])
def test_switch_replacement_during_fire(request, monkeypatch, afterheat):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    entry = sensor._config_entry
    entry.options.update(
        {
            "external_heat_sources": [
                {"id": "stove", "kind": "fireplace", "temp_entity": "sensor.stove"}
            ],
            "indoor_temp_entity_2": "sensor.second",
        }
    )
    _set_intervals(sensor, [1.5] * 40, clock[0])

    def cycle(indoor, stove, *, enabled=None, sources=("a", "b")):
        clock[0] += timedelta(minutes=10)
        for key, value in (
            ("indoor", indoor),
            ("second", indoor),
            ("stove", stove),
            ("outdoor", 2),
        ):
            states["sensor." + key] = SimpleNamespace(
                state=str(value),
                attributes={"source_weights": dict.fromkeys(sources, 1)}
                if key == "indoor"
                else {},
                last_reported=clock[0],
                last_updated=clock[0],
                last_changed=clock[0],
            )
        if enabled is None:
            asyncio.run(sensor.async_update())
        else:
            entry.options["heps_external_heat_control_enabled"] = enabled
            asyncio.run(sensor.async_options_update_listener(sensor.hass, entry))
        return sensor.extra_state_attributes["heps_replacement_offset_c"]

    cycle(21, 21)
    for _ in range(7):
        assert cycle(21, 25) == 0
    stove = 24 if afterheat else 25
    assert cycle(21.3, stove) == 0
    phase = "external_heat_afterheat" if afterheat else "external_heat_active"
    assert sensor.extra_state_attributes[phase]
    assert cycle(21.3, stove, enabled=True) == 0
    assert sensor.extra_state_attributes[phase]
    if not afterheat:
        stove += 1
    assert cycle(21.5, stove) > 0
    assert cycle(21.5, stove, enabled=False) == 0
    assert sensor.extra_state_attributes[phase]
    observed_episode = sensor._external_heat._rooms["stove"].episode
    assert observed_episode is not None
    assert cycle(21.65, stove, sources=("b",)) == 0
    assert sensor._external_heat._rooms["stove"].episode is not observed_episode
    assert cycle(21.55, stove) == 0
    assert cycle(21.55, stove, enabled=True) == 0
    assert cycle(21.55, stove) == 0
    # Further warming on the same inputs can justify replacement again.
    cycle(21.55, stove + 2)
    assert cycle(21.75, stove + 2.5) > 0


@pytest.mark.parametrize("tail", [False, True])
@pytest.mark.parametrize("staggered", [True, False])
@pytest.mark.parametrize("valid_memory", [True, False])
def test_fire_restart_requalifies_live_heat_and_retains_reference(
    request, monkeypatch, tail, valid_memory, staggered
):
    from homeassistant.helpers import restore_state
    from test_adaptive_storage import boot

    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    entry = sensor._config_entry
    entry.options.update(
        {
            "external_heat_sources": [
                {"id": "stove", "kind": "fireplace", "temp_entity": "sensor.stove"}
            ],
            "heps_external_heat_control_enabled": True,
        }
    )
    _set_intervals(sensor, [1.5] * 40, clock[0])

    if staggered:
        entry.options["indoor_temp_entity_2"] = "sensor.other"

    def cycle(indoor, stove, *, report=True, partial=False):
        clock[0] += timedelta(minutes=5)
        for key, value in (("indoor", indoor), ("stove", stove), ("outdoor", 2)):
            if key == "stove" and not report:
                continue
            states["sensor." + key] = SimpleNamespace(
                state=str(value),
                attributes={},
                last_reported=clock[0],
                last_updated=clock[0],
                last_changed=clock[0],
            )
        if staggered:
            states["sensor.other"] = SimpleNamespace(
                state="unavailable" if partial else str(indoor),
                attributes={},
                last_reported=clock[0],
                last_changed=clock[0],
                last_updated=clock[0],
            )
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    cycle(21, 21)
    for _ in range(14):
        cycle(21, 25)
    stove = 24 if tail else 26
    phase = "external_heat_afterheat" if tail else "external_heat_active"
    before = cycle(21.3, stove)
    assert before[phase] and before["heps_replacement_offset_c"] > 0
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    data = json.loads(json.dumps(sensor.extra_restore_state_data.as_dict()))
    if not valid_memory:
        data["control_basis"] = "changed"
    sensor = PumpSteerSensor(sensor.hass, entry)
    _set_intervals(sensor, [1.5] * 40, clock[0])
    clock[0] += timedelta(minutes=1)
    if tail:
        callbacks = {}

        def listen(event, callback):
            callbacks[event] = callback
            return lambda: callbacks.pop(event)

        sensor.hass.is_running = False
        sensor.hass.bus = SimpleNamespace(async_listen_once=listen)
        entry.add_update_listener = lambda callback: lambda: None
        sensor.async_get_last_extra_data = AsyncMock(
            return_value=SimpleNamespace(as_dict=lambda: data)
        )
        sensor.async_get_last_state = AsyncMock(return_value=None)
        sensor.async_write_ha_state = lambda: None
        asyncio.run(sensor.async_added_to_hass())
        sensor.hass.is_running = True
        asyncio.run(
            callbacks["homeassistant_started"](SimpleNamespace(time_fired=clock[0]))
        )
        assert (
            sensor.extra_state_attributes["safe_mode_reason"] == "missing_temperatures"
        )
        assert not sensor._external_heat._replacement_recovery
    else:
        boot(sensor, monkeypatch, data)
    waiting = cycle(21.4, stove, report=staggered, partial=staggered)
    assert (
        not waiting["external_heat_active"] and not waiting["external_heat_afterheat"]
    )
    assert waiting["heps_replacement_offset_c"] == 0
    assert sensor._external_heat.awaiting_observations
    pending = json.loads(json.dumps(sensor.extra_restore_state_data.as_dict()))
    assert (
        pending["thermal_model"]["room_observations_v1"]["stove"]["last"]
        == data["thermal_model"]["room_observations_v1"]["stove"]["last"]
    )
    resumed = cycle(21.4, stove)
    assert resumed[phase]
    if valid_memory:
        assert resumed["heps_replacement_offset_c"] == pytest.approx(0.96)
        assert resumed["pi_i_term"] <= before["pi_i_term"]
    else:
        assert resumed["heps_replacement_offset_c"] == 0
        assert resumed["heps_replacement_reason"] == "spread"
    assert not sensor._external_heat.awaiting_observations
    assert sensor._external_heat._replacement_recovery
    assert cycle(21.55, stove)["heps_replacement_offset_c"] > 0
    cycle(20.8, 22.8)
    profile = sensor._external_heat.profiles["stove"]
    assert profile.recovery_shortfall_c == pytest.approx(0.2)
    cycle(21, 21)
    assert profile.episodes == 0  # No full firing duration or spread across the outage.


@pytest.mark.parametrize(
    "change", ["expired", "clock", "composition", "entity", "corrupt", "legacy"]
)
def test_restart_discards_unusable_fire_observation(change):
    source = RoomSourceReading(
        "stove", 21, 0, 0, source_kind="fireplace", entity_id="sensor.stove"
    )
    from dataclasses import replace

    now = datetime.now(timezone.utc)
    first = ExternalHeatTracker()
    first.observe_composition(("room",))
    first.update(now, 21, [source])
    now += timedelta(minutes=10)
    first.update(now, 21, [replace(source, temp_c=24)])
    rows = first.export_observations()
    restored = ExternalHeatTracker()
    restored.restore_profiles(first.export_profiles())
    if change == "corrupt":
        rows["stove"]["peak_ts"] = "broken"
    if change == "legacy":
        rows = None
    if change == "clock":
        now -= timedelta(minutes=5)
    if change == "expired":
        now += timedelta(hours=4)
    restored.restore_observations(rows, now)
    restored.observe_composition(("other",) if change == "composition" else ("room",))
    now += timedelta(seconds=1)
    result = restored.update(
        now,
        21,
        [
            replace(
                source,
                temp_c=22,
                entity_id="sensor.other" if change == "entity" else source.entity_id,
                reported_at=now.timestamp(),
            )
        ],
        indoor_report=now.timestamp(),
    )
    assert not restored.awaiting_observations
    assert not result.active and not result.afterheat
    assert restored.profiles["stove"].episodes == 0


def test_interrupted_appliance_cycle_does_not_replace_learned_duration():
    tracker = ExternalHeatTracker()
    tracker.restore_profiles(
        {
            "aux": {
                "source_id": "aux",
                "source_kind": "aux_heatpump",
                "episodes": 4,
                "typical_duration_min": 70,
            }
        }
    )
    now = datetime.now(timezone.utc)
    for minute, watts in ((0, 900), (20, 900), (25, 0)):
        tracker.update(
            now + timedelta(minutes=minute),
            20,
            aux_sources=[AuxApplianceReading("aux", power_w=watts)],
        )
    assert tracker.profiles["aux"].episodes == 4
    assert tracker.profiles["aux"].typical_duration_min == 70


def test_restart_resumes_comfort_watch_after_fire_has_ended():
    from dataclasses import replace

    source = RoomSourceReading(
        "stove", 21, 0, 0, source_kind="fireplace", entity_id="sensor.stove"
    )
    tracker = ExternalHeatTracker()
    now = datetime.now(timezone.utc)

    def cycle(indoor, stove):
        nonlocal now
        now += timedelta(minutes=5)
        tracker.observe_composition(("room",))
        result = tracker.update(
            now,
            indoor,
            [replace(source, temp_c=stove, reported_at=now.timestamp())],
            indoor_report=now.timestamp(),
        )
        return tracker.replacement_offset(result, now, indoor, 21, 2, 0, 2, 10)

    cycle(21, 21)
    cycle(21, 24)
    assert cycle(21.3, 25) > 0
    assert cycle(21.3, 21.3) == 0
    assert tracker._rooms["stove"].episode is None
    profiles, observations = tracker.export_profiles(), tracker.export_observations()
    tracker = ExternalHeatTracker()
    tracker.restore_profiles(profiles)
    tracker.restore_observations(observations, now)
    assert cycle(21.2, 21.2) == 0
    assert cycle(20.8, 20.8) == 0
    assert tracker.profiles["stove"].recovery_shortfall_c == pytest.approx(0.2)


def test_overlapping_fireplaces_share_one_budget_and_keep_recovery():
    tracker = ExternalHeatTracker()
    now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)

    def cycle(indoor, kitchen, lounge, *, demand=0, limit=10):
        nonlocal now
        now += timedelta(minutes=5)
        rooms = [
            RoomSourceReading(
                name, temp, 0, 0, source_kind="fireplace", entity_id=f"sensor.{name}"
            )
            for name, temp in (("kitchen", kitchen), ("lounge", lounge))
        ]
        heat = tracker.update(now, indoor, rooms)
        offset = tracker.replacement_offset(
            heat, now, indoor, 18, 2.4, demand, 2, limit
        )
        return heat, offset

    cycle(18.5, 18.5, 18.5)
    cycle(18.5, 22, 18.5)
    assert cycle(18.6, 23, 18.5)[1] == pytest.approx(0.24)
    heat, offset = cycle(18.7, 23, 25, demand=-1.5)
    assert heat.primary_source == "lounge"
    assert offset == pytest.approx(0.48)
    assert cycle(18.7, 23, 25, demand=-10)[1] == 0
    assert cycle(18.7, 23, 25, limit=0)[1] == 0
    for _ in range(10):
        cycle(18.7, 23, 25, demand=-1.5)
    cycle(18.65, 22.8, 24.7, demand=-1.5)
    cycle(18.65, 22.5, 24, demand=-1.5)
    heat, offset = cycle(18.6, 22, 23, demand=-1.5)
    assert heat.afterheat
    assert offset == pytest.approx(0.24)
    assert cycle(17.8, 21, 22)[1] == 0
    assert all(p.recovery_shortfall_c >= 0.19 for p in tracker.profiles.values())
    assert cycle(17.8, 17.8, 17.8)[1] == 0


@pytest.mark.parametrize("limit", [2.5, 3.0, 25.0])
def test_heps_applies_shared_fireplace_replacement_only_during_neutral_pricing(
    request, monkeypatch, limit
):
    sensor, states, clock = _setup_heps(
        request, monkeypatch, preheat_on=False, adaptive_on=True
    )
    sensor._config_entry.options.update(
        {
            "heps_external_heat_control_enabled": True,
            "max_simulated_outdoor_temperature": limit,
            "external_heat_sources": [
                {"id": name, "kind": "fireplace", "temp_entity": f"sensor.{name}"}
                for name in ("kitchen", "lounge")
            ],
        }
    )

    def cycle(indoor, kitchen, lounge, prices):
        clock[0] += timedelta(minutes=5)
        _set_intervals(sensor, prices, clock[0])
        for name, value in (
            ("indoor", indoor),
            ("outdoor", 2),
            ("kitchen", kitchen),
            ("lounge", lounge),
        ):
            states[f"sensor.{name}"] = SimpleNamespace(
                state=str(value),
                attributes={},
                last_reported=clock[0],
                last_updated=clock[0],
                last_changed=clock[0],
            )
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    flat = [1.5] * 40
    cycle(21, 21, 21, flat)
    cycle(21, 25, 21, flat)
    shared = cycle(21.3, 25, 26, flat)
    assert shared["external_heat_source_activity"] == {
        "kitchen": "active",
        "lounge": "active",
    }
    if limit < 25:
        assert sensor.state == limit
        assert shared["signal_limited"]
        assert shared["price_offset_c"] == 0
        if limit == 2.5:
            assert shared["heps_replacement_offset_c"] == 0
            assert not sensor._external_heat._replacement_recovery
        else:
            assert 0 < shared["heps_replacement_offset_c"] <= 0.25
        return
    assert shared["heps_replacement_offset_c"] > 0
    assert shared["price_offset_c"] == 0
    braking = cycle(21.4, 25, 26, [5.0] * 8 + [1.0] * 32)
    assert braking["price_offset_c"] > 0
    assert braking["heps_replacement_offset_c"] == 0
    assert set(sensor._external_heat._replacement_recovery) == {"kitchen", "lounge"}

    saved = sensor._external_heat.export_observations()
    assert all(saved[name]["recovery"] for name in ("kitchen", "lounge"))
    sensor._config_entry.options["heps_external_heat_control_enabled"] = False
    passive = cycle(21.4, 25, 26, flat)
    assert passive["heps_replacement_offset_c"] == 0
    assert not sensor._external_heat._replacement_recovery


@pytest.mark.parametrize("reverse", [True, False])
def test_fireplace_catchup_and_independent_second_fire(reverse):
    tracker = ExternalHeatTracker()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def sample(minute, warm, cold):
        rooms = [
            RoomSourceReading(key, temp, 0, 0, source_kind="fireplace")
            for key, temp in (("a", warm), ("b", cold))
        ]
        return tracker.update(
            start + timedelta(minutes=minute), 20, rooms[::-1] if reverse else rooms
        )

    sample(0, 21, 19.2)
    assert sample(20, 21.6, 19.2).source_activity["a"] == "active"
    # Both rise. The colder room has merely approached the building mean.
    heat = sample(40, 22, 19.9)
    assert heat.source_activity == {"a": "active", "b": "idle"}
    assert "b" not in heat.fireplace_gains_c
    assert tracker.profiles["b"].episodes == 0
    assert sample(45, 22.3, 20.4).source_activity == {"a": "active", "b": "active"}


def test_cold_fireplace_can_still_ignite_below_house_mean():
    tracker = ExternalHeatTracker()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for minute, temp in [(0, 18.5), (20, 19.7)]:
        state = tracker.update(
            start + timedelta(minutes=minute),
            20,
            [RoomSourceReading("cold", temp, 0, 0, source_kind="fireplace")],
        )
    assert state.active


def test_cold_room_rebound_preserves_afterheat_until_real_reignition():
    tracker = ExternalHeatTracker()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def report(minute, temp):
        return tracker.update(
            start + timedelta(minutes=minute),
            20,
            [RoomSourceReading("room", temp, 0, 0, source_kind="fireplace")],
        )

    assert not report(0, 18.9).active
    assert report(20, 20.5).active
    assert report(60, 19.5).afterheat
    ep = tracker._rooms["room"].episode
    assert ep.half_decayed_min == 40
    assert report(80, 19.5).afterheat
    assert report(100, 19.5).afterheat
    assert report(146, 19.5).afterheat
    # Slope over the last 20 min exceeds 0.75 while still below the house mean.
    assert report(166, 19.8).afterheat
    assert ep.half_decayed_min == 40
    assert report(171, 20.3).active
    assert ep.half_decayed_min is None


@pytest.mark.parametrize("integral,local", [(0.0, 22.4), (1.0, 22.8)])
def test_afterheat_with_and_without_residual_pi_demand(
    request, monkeypatch, integral, local
):
    s, states, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    s._config_entry.options.update(
        heps_external_heat_control_enabled=True,
        external_heat_sources=[dict(id="a", kind="fireplace", temp_entity="sensor.a")],
    )
    start = clock[0]

    def run(m, t, room):
        now = clock[0] = start + timedelta(minutes=m)
        for key, v in (("indoor", t), ("outdoor", 2), ("a", room)):
            states["sensor." + key] = SimpleNamespace(
                state=str(v),
                attributes={},
                last_reported=now,
                last_updated=now,
                last_changed=now,
            )
        _set_intervals(s, [0.5] * (8 - m // 15) + [5] * 8 + [1] * 20, now)
        asyncio.run(s.async_update())
        return s.extra_state_attributes

    assert run(0, 21, 21)["preheat_boost_c"] > 0
    active = run(20, 21, 23)
    assert active["external_heat_active"] and active["price_offset_c"] == 0
    s._pi._integral = integral
    tail = run(70, 21.2, local)
    assert tail["external_heat_afterheat"] and 0 < tail["external_heat_gain_c"] < 1.5
    assert tail["price_offset_c"] == 0
    assert tail["heps_replacement_offset_c"] > 0
    assert s._price_plan[0]["planned_action"] == "normal"
    s._config_entry.options["heps_external_heat_control_enabled"] = False
    assert run(75, 21.2, local)["preheat_boost_c"] > 0


@pytest.mark.parametrize(
    "slope,excess,expected",
    [(0.65, 0.9, False), (0, 3.5, True), (0.5, 2.5, True), (-0.5, 2.5, False)],
)
def test_afterheat_relight_needs_consistent_rising_evidence(
    monkeypatch, slope, excess, expected
):
    tracker = ExternalHeatTracker()
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def report(m, delta):
        return tracker.update(
            t0 + timedelta(minutes=m),
            20,
            [RoomSourceReading("room", 20 + delta, 0, 0, source_kind="fireplace")],
        )

    report(0, 0)
    assert report(20, 4).active
    assert report(70, 3 if slope < 0 else 0.7).afterheat
    if slope:
        monkeypatch.setattr(tracker, "_compute_slope", lambda *_: slope)
    assert report(140, excess).active is expected
    if not expected:
        assert report(145, excess).afterheat


def test_cooling_house_cannot_relight_unchanged_fireplace():
    tracker = ExternalHeatTracker()
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def report(m, indoor, local):
        return tracker.update(
            t0 + timedelta(minutes=m),
            indoor,
            [RoomSourceReading("room", local, 0, 0, source_kind="fireplace")],
        )

    report(0, 20, 20)
    assert report(20, 20, 24).active
    assert report(70, 20, 22).afterheat
    assert report(110, 19, 22).afterheat
    assert report(130, 19, 24).active


def test_heat_spread_does_not_start_or_train_second_fireplace():
    tracker = ExternalHeatTracker()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    for step in range(0, 361):
        minute = step * 0.5
        indoor = 18.5 + (0.3 * min(minute, 120.0) / 120.0)
        if minute < 15:
            primary = 19.5
        elif minute < 90:
            primary = 19.5 + (22.0 - 19.5) * (minute - 15) / 75.0
        else:
            primary = max(19.5, 22.0 - (22.0 - 19.5) * (minute - 90) / 90.0)
        if minute < 30:
            secondary = 18.3
        elif minute < 90:
            secondary = 18.3 + (19.7 - 18.3) * (minute - 30) / 60.0
        else:
            secondary = max(18.6, 19.7 - (19.7 - 18.6) * (minute - 90) / 90.0)
        state = tracker.update(
            start + timedelta(minutes=minute),
            indoor,
            [
                RoomSourceReading(
                    "a", round(primary, 1), 0, 0, source_kind="fireplace"
                ),
                RoomSourceReading(
                    "b", round(secondary, 1), 0, 0, source_kind="fireplace"
                ),
            ],
        )
        assert state.source_activity["b"] in ("idle", "unknown")
        assert "b" not in state.fireplace_gains_c

    assert tracker.profiles["a"].episodes == 1
    assert tracker.profiles["b"].episodes == 0


def test_primary_dropout_and_delayed_transport_never_train_secondary():
    tracker = ExternalHeatTracker()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def report(minute, primary, secondary):
        now = start + timedelta(minutes=minute)
        readings = [
            RoomSourceReading(
                sid,
                t,
                0,
                0,
                source_kind="other",
                valid=t is not None,
                entity_id=f"sensor.{sid}",
                reported_at=now.timestamp(),
            )
            for sid, t in (("primary", primary), ("secondary", secondary))
        ]
        return tracker.update(now, 20, readings, indoor_report=now.timestamp())

    report(0, 20, 20)
    assert report(20, 25, 20).source_activity["primary"] == "active"
    report(40, 25, 22)
    assert report(40.5, None, 22).source_activity == {
        "primary": "unknown",
        "secondary": "unknown",
    }
    assert report(41, 25, 22).source_activity == {
        "primary": "active",
        "secondary": "unknown",
    }
    saved = tracker.export_observations()
    restored = ExternalHeatTracker()
    restored.restore_profiles(tracker.export_profiles())
    restored.restore_observations(saved, start + timedelta(minutes=42))
    tracker = restored
    assert report(43, None, 22.7).source_activity["secondary"] == "unknown"
    assert report(44, 25, 22.7).source_activity["primary"] == "active"
    report(60, 20, 22.7)
    result = report(61, 20, 22.6)
    assert not result.active and result.learning_inhibited
    assert not result.fireplace_gains_c
    report(90, 20, 20)
    assert tracker.profiles["secondary"].episodes == 0
    assert tracker.profiles["primary"].episodes == 0


def test_competing_tail_expires_and_allows_secondary_fire_and_baseline():
    tracker = ExternalHeatTracker()
    tracker.observe_composition(("indoor",))
    start = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)

    for step in range(0, 240):
        minute = step * 0.5
        now = start + timedelta(minutes=minute)
        a = (
            18.5
            if minute < 10
            else (
                min(24.0, 18.5 + (minute - 10) * 0.3)
                if minute < 60
                else max(18.5, 24.0 - (minute - 60) * 0.12)
            )
        )
        b = 18.5 if minute < 20 else min(19.6, 18.5 + (minute - 20) * 0.03)
        st = tracker.update(
            now,
            18.5,
            [
                RoomSourceReading(
                    "kitchen",
                    round(a, 1),
                    0,
                    0,
                    source_kind="fireplace",
                    entity_id="sensor.kitchen",
                    reported_at=now.timestamp(),
                ),
                RoomSourceReading(
                    "salon",
                    round(b, 1),
                    0,
                    0,
                    source_kind="fireplace",
                    entity_id="sensor.salon",
                    reported_at=now.timestamp(),
                ),
            ],
            indoor_report=now.timestamp(),
        )

    assert st.source_activity == {"kitchen": "idle", "salon": "unknown"}
    assert st.reason == "source_uncertain"
    assert st.learning_inhibited is True
    assert tracker._rooms["salon"].baseline == 0.0

    # Within the 2 h tail, a clear +0.8 C new local fire breaks out safely.
    saved = tracker.export_observations()
    assert saved["salon"]["competing_peak"] > 0
    assert saved["salon"]["competing_until"] > saved["salon"]["last"]
    tail_tracker = ExternalHeatTracker()
    tail_tracker.observe_composition(("indoor",))
    tail_tracker.restore_profiles(tracker.export_profiles())
    tail_tracker.restore_observations(saved, start + timedelta(minutes=121))
    for step in range(0, 10):
        now = start + timedelta(minutes=122 + step * 2)
        b_temp = 19.6 + step * 0.1
        tail_st = tail_tracker.update(
            now,
            18.5,
            [
                RoomSourceReading(
                    "kitchen",
                    18.5,
                    0,
                    0,
                    source_kind="fireplace",
                    entity_id="sensor.kitchen",
                    reported_at=now.timestamp(),
                ),
                RoomSourceReading(
                    "salon",
                    round(b_temp, 1),
                    0,
                    0,
                    source_kind="fireplace",
                    entity_id="sensor.salon",
                    reported_at=now.timestamp(),
                ),
            ],
            indoor_report=now.timestamp(),
        )
    assert tail_st.source_activity["salon"] == "active"
    assert tail_tracker._rooms["salon"].episode.interrupted is True

    # Without a new fire, the 2 h tail expires, baseline adapts, and a later fire works.
    for minute in range(5, 240, 5):
        now = start + timedelta(minutes=120 + minute)
        st = tracker.update(
            now,
            18.5,
            [
                RoomSourceReading("kitchen", 18.5, 0, 0, source_kind="fireplace"),
                RoomSourceReading("salon", 19.1, 0, 0, source_kind="fireplace"),
            ],
        )
    assert st.source_activity == {"kitchen": "idle", "salon": "idle"}
    assert st.learning_inhibited is False
    assert tracker._rooms["salon"].baseline > 0.0

    for step in range(1, 31):
        now = start + timedelta(hours=48, minutes=step)
        st = tracker.update(
            now,
            18.5,
            [
                RoomSourceReading("kitchen", 18.5, 0, 0, source_kind="fireplace"),
                RoomSourceReading(
                    "salon", round(19.1 + step * 0.3, 1), 0, 0, source_kind="fireplace"
                ),
            ],
        )
    assert st.source_activity["salon"] == "active"
    assert "salon" in st.fireplace_gains_c


def test_source_uncertain_pauses_thermal_model_without_clamping_pi(
    request, monkeypatch
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor._config_entry.options.update(
        control_strategy="heps",
        target_temperature=18.0,
        heps_external_heat_control_enabled=True,
        external_heat_sources=[
            {"id": "kitchen", "kind": "fireplace", "temp_entity": "sensor.kitchen"},
            {"id": "salon", "kind": "fireplace", "temp_entity": "sensor.salon"},
        ],
    )
    t0 = clock[0]

    def cycle(minute, indoor, kitchen, salon):
        now = clock[0] = t0 + timedelta(minutes=minute)
        _set_intervals(sensor, [1.5] * 40, now)
        for eid, val in (
            ("sensor.indoor", indoor),
            ("sensor.outdoor", 2.0),
            ("sensor.kitchen", kitchen),
            ("sensor.salon", salon),
        ):
            states[eid] = SimpleNamespace(
                state=str(val),
                attributes={},
                last_reported=now,
                last_updated=now,
                last_changed=now,
            )
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    observed_flags = []
    orig = sensor._update_thermal_learning

    def spy(*args, **kwargs):
        observed_flags.append(kwargs.get("external_heat_observed"))
        return orig(*args, **kwargs)

    monkeypatch.setattr(sensor, "_update_thermal_learning", spy)

    for step in range(0, 200):
        m = step * 0.5
        if m < 10:
            a, b = 18.5, 18.5
        elif m < 35:
            a = min(24.0, 18.5 + (m - 10) * 0.3)
            b = 18.5 if m < 20 else min(19.2, 18.5 + 0.70 * (m - 20) / 65.0)
        elif m < 100:
            a = max(18.5, 24.0 - (m - 35) * 0.09)
            b = min(19.2, 18.5 + 0.70 * (m - 20) / 65.0)
        else:
            a, b = 18.5, 19.2
        cycle(m, 18.5, round(a, 1), round(b, 1))

    # Continue with cold kitchen and warm uncertain salon for 100 more minutes.
    for step in range(200, 400):
        attrs = cycle(step * 0.5, 18.5, 18.5, 19.2)

    assert attrs["external_heat_reason"] == "source_uncertain"
    assert attrs["external_heat_source_activity"] == {
        "kitchen": "idle",
        "salon": "unknown",
    }
    assert attrs["pi_i_term"] < -1.5
    assert observed_flags[-1] is True


def test_solo_fireplace_survives_composition_change_and_early_sparse_jump():
    tracker = ExternalHeatTracker()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    tracker.observe_composition(("s1", "s2", "s3"))
    for minute, temp in ((0, 18.5), (15, 24.5), (30, 24.5)):
        before = tracker.update(
            start + timedelta(minutes=minute),
            18.5,
            [RoomSourceReading("kitchen", temp, 0, 0, source_kind="fireplace")],
        )
    assert before.source_activity["kitchen"] == "active"

    tracker.observe_composition(("s1", "s2"))
    after = tracker.update(
        start + timedelta(minutes=30.5),
        18.5,
        [RoomSourceReading("kitchen", 24.5, 0, 0, source_kind="fireplace")],
    )
    assert after.source_activity["kitchen"] == "active"
    assert tracker._rooms["kitchen"].episode.interrupted is True

    early = ExternalHeatTracker()
    for step in range(0, 61):
        minute = step * 0.5
        temp = 18.5 if minute < 10 else 19.8
        st = early.update(
            start + timedelta(minutes=minute),
            18.5,
            [RoomSourceReading("kitchen", temp, 0, 0, source_kind="fireplace")],
        )
    assert st.active is True


@pytest.mark.parametrize("poll_seconds", [10, 30])
@pytest.mark.parametrize("rate", [0.5, 0.75])
def test_quantized_slow_relight_before_profile_timeout(poll_seconds, rate):
    tracker = ExternalHeatTracker()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def report(sec, temp):
        return tracker.update(
            start + timedelta(seconds=sec),
            20,
            [RoomSourceReading("a", temp, 0, 0, source_kind="fireplace")],
        )

    report(0, 20)
    p = tracker.profiles["a"]
    p.episodes, p.afterheat_half_life_min = 2, 45
    assert report(900, 24).active
    assert report(4200, 22).afterheat
    for sec in range(4200 + poll_seconds, 4200 + 7200, poll_seconds):
        value = 22 + round(rate * (sec - 4200) / 3600, 1)
        if report(sec, value).active:
            break
    else:
        pytest.fail("No quantized relight during the original episode")
    assert p.episodes == 2


def test_continuous_30s_cooling_and_relight_keeps_single_episode():
    tracker = ExternalHeatTracker()
    start = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)
    tracker.restore_profiles(
        {
            "a": {
                "source_id": "a",
                "source_kind": "fireplace",
                "episodes": 2,
                "typical_peak_c": 4.0,
                "typical_duration_min": 40.0,
                "spread_ratio": 0.45,
                "afterheat_half_life_min": 45.0,
                "profile_basis": "learned",
            }
        }
    )
    relit_at = None
    for step in range(0, 600):
        minute = step * 0.5
        if minute < 5:
            temp = 19.5
        elif minute < 25:
            temp = 19.5 + 5.0 * (minute - 5) / 20.0
        elif minute < 110:
            temp = 24.5 - 3.5 * (minute - 25) / 85.0
        elif minute < 230:
            temp = 21.0 + 0.75 * (minute - 110) / 60.0
        else:
            temp = max(19.5, 22.5 - 3.0 * (minute - 230) / 70.0)
        st = tracker.update(
            start + timedelta(minutes=minute),
            18.5,
            [RoomSourceReading("a", round(temp, 1), 0, 0, source_kind="fireplace")],
        )
        if minute >= 110 and st.source_activity["a"] == "active" and relit_at is None:
            relit_at = minute
    assert relit_at is not None and relit_at < 165
    assert tracker.profiles["a"].episodes == 3


def test_relight_rejects_small_noise_and_widely_spaced_bumps():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    # Single 0.1 C quantized bounce during cooling.
    tr1 = ExternalHeatTracker()
    for m, ind, t in (
        (0, 18.5, 19.5),
        (20, 18.7, 24.0),
        (75, 19.0, 23.0),
        (130, 19.0, 22.1),
        (145, 19.0, 22.0),
        (146, 18.7, 22.1),
    ):
        st1 = tr1.update(
            start + timedelta(minutes=m),
            ind,
            [RoomSourceReading("a", t, 0, 0, source_kind="fireplace")],
        )
    assert st1.afterheat and not st1.active

    # Two +0.01 C steps on a 0.01 C precision sensor while house cools.
    tr2 = ExternalHeatTracker()
    for m, ind, t in (
        (0, 18.5, 19.5),
        (20, 18.7, 24.0),
        (75, 19.0, 23.0),
        (130, 19.0, 22.10),
        (145, 19.0, 22.00),
        (145.5, 18.8, 22.01),
        (146.0, 18.7, 22.02),
    ):
        st2 = tr2.update(
            start + timedelta(minutes=m),
            ind,
            [RoomSourceReading("a", t, 0, 0, source_kind="fireplace")],
        )
    assert st2.afterheat and not st2.active

    # Two +0.1 C bumps 40 minutes apart while house cools.
    tr3 = ExternalHeatTracker()
    for m, ind, t in (
        (0, 18.5, 19.5),
        (20, 18.7, 24.0),
        (75, 19.0, 23.0),
        (130, 19.0, 22.1),
        (145, 19.0, 22.0),
        (146, 18.9, 22.1),
        (160, 18.8, 22.1),
        (185, 18.5, 22.1),
        (186, 18.4, 22.2),
    ):
        st3 = tr3.update(
            start + timedelta(minutes=m),
            ind,
            [RoomSourceReading("a", t, 0, 0, source_kind="fireplace")],
        )
    assert st3.afterheat and not st3.active


def test_relight_half_degree_sparse_step_binary_roundoff_and_hot_peer():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    tracker = ExternalHeatTracker()
    for m, t in ((0, 14), (20, 18), (80, 15.9)):
        st = tracker.update(
            start + timedelta(minutes=m),
            14,
            [RoomSourceReading("a", t, 0, 0, source_kind="fireplace")],
        )
    assert st.afterheat
    assert tracker.update(
        start + timedelta(minutes=150),
        14,
        [RoomSourceReading("a", 16.4, 0, 0, source_kind="fireplace")],
    ).active

    peer = ExternalHeatTracker()
    for m, a, b in ((0, 20, 20), (20, 23, 24), (80, 23, 22)):
        st = peer.update(
            start + timedelta(minutes=m),
            20,
            [
                RoomSourceReading(s, t, 0, 0, source_kind="fireplace")
                for s, t in (("a", a), ("b", b))
            ],
        )
    assert st.source_activity["b"] == "afterheat"
    assert (
        peer.update(
            start + timedelta(minutes=130),
            20,
            [
                RoomSourceReading("a", 23, 0, 0, source_kind="fireplace"),
                RoomSourceReading("b", 25, 0, 0, source_kind="fireplace"),
            ],
        ).source_activity["b"]
        == "active"
    )


def test_weak_second_fire_with_independent_appliance_status():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def observe(confirmed):
        tracker = ExternalHeatTracker()
        for m, a, b in ((0, 20, 20), (20, 25, 20), (55, 25, 20.9)):
            result = tracker.update(
                start + timedelta(minutes=m),
                20,
                [
                    RoomSourceReading(
                        sid,
                        temp,
                        0,
                        0,
                        source_kind="fireplace",
                        physical_source_id=sid.split(":")[0],
                    )
                    for sid, temp in (("primary", a), ("second:temp", b))
                ],
                [
                    AuxApplianceReading(
                        "second",
                        source_kind="fireplace",
                        active_binary=confirmed and m == 55,
                    )
                ],
            )
        return result

    ambiguous = observe(False)
    assert ambiguous.source_activity["second:temp"] == "unknown"
    assert set(ambiguous.fireplace_gains_c) == {"primary"}
    independent = observe(True)
    assert independent.source_activity["second:temp"] == "active"
    assert set(independent.fireplace_gains_c) == {"primary", "second:temp"}
    assert len(independent.heat_curves) == 2


def test_coincident_weak_onsets_and_long_outage_history_reset():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    tracker = ExternalHeatTracker()
    for m, temps in (
        (0, (20, 20)),
        (35, (20.8, 20.9)),
        (70, (21.1, 21.2)),
        (120, (20, 20)),
    ):
        st = tracker.update(
            start + timedelta(minutes=m),
            20,
            [
                RoomSourceReading(k, t, 0, 0, source_kind="fireplace")
                for k, t in zip(("a", "b"), temps)
            ],
        )
        if m == 35:
            assert st.source_activity == {"a": "active", "b": "active"}
    assert all(p.episodes == 0 for p in tracker.profiles.values())

    outage = ExternalHeatTracker()
    outage.update(
        start, 18.5, [RoomSourceReading("a", 18.5, 0, 0, source_kind="fireplace")]
    )
    for h in range(1, 5):
        outage.update(
            start + timedelta(hours=h),
            18.5,
            [
                RoomSourceReading(
                    "a", None, 3600 * h, 3600 * h, valid=False, source_kind="fireplace"
                )
            ],
        )
    returned = outage.update(
        start + timedelta(hours=4, minutes=1),
        18.5,
        [RoomSourceReading("a", 20.3, 0, 0, source_kind="fireplace")],
    )
    # Long outage clears stale history so the resumed observation is marked
    # interrupted and can never fit a duration/spread profile across the gap.
    assert returned.active is True
    assert outage._rooms["a"].episode.interrupted is True
    outage.update(
        start + timedelta(hours=5),
        18.5,
        [RoomSourceReading("a", 18.5, 0, 0, source_kind="fireplace")],
    )
    assert outage.profiles["a"].episodes == 0


def test_frozen_primary_releases_competing_source_and_ttl_restore_respects_expiry():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    tracker = ExternalHeatTracker()
    tracker.observe_composition(("indoor",))
    for m, a, b in ((0, 18.5, 18.5), (20, 24.0, 18.5), (40, 24.0, 19.6)):
        now = start + timedelta(minutes=m)
        tracker.update(
            now,
            18.5,
            [
                RoomSourceReading(
                    "a",
                    a,
                    0,
                    0,
                    source_kind="fireplace",
                    entity_id="sensor.a",
                    reported_at=now.timestamp(),
                ),
                RoomSourceReading(
                    "b",
                    b,
                    0,
                    0,
                    source_kind="fireplace",
                    entity_id="sensor.b",
                    reported_at=now.timestamp(),
                ),
            ],
            indoor_report=now.timestamp(),
        )
    now_frozen = start + timedelta(minutes=50)
    st_frozen = tracker.update(
        now_frozen,
        18.5,
        [
            RoomSourceReading(
                "a",
                24.0,
                0,
                50000,
                source_kind="fireplace",
                entity_id="sensor.a",
                reported_at=now_frozen.timestamp(),
            ),
            RoomSourceReading(
                "b",
                19.6,
                0,
                0,
                source_kind="fireplace",
                entity_id="sensor.b",
                reported_at=now_frozen.timestamp(),
            ),
        ],
        indoor_report=now_frozen.timestamp(),
    )
    assert st_frozen.sensor_health["a"] == "frozen"
    assert tracker._rooms["a"].episode is None

    # Expired competing_until must not restore a stale uncertain lock after restart,
    # while keeping the residual-warmth attribution barrier until cooldown.
    saved = tracker.export_observations()
    saved["b"]["competing_until"] = saved["b"]["last"] + 10
    restored = ExternalHeatTracker()
    restored.observe_composition(("indoor",))
    restored.restore_profiles(tracker.export_profiles())
    restored.restore_observations(saved, start + timedelta(minutes=55))
    now_after = start + timedelta(minutes=56)
    st_after = restored.update(
        now_after,
        18.5,
        [
            RoomSourceReading(
                "b",
                19.6,
                0,
                0,
                source_kind="fireplace",
                entity_id="sensor.b",
                reported_at=now_after.timestamp(),
            )
        ],
        indoor_report=now_after.timestamp(),
    )
    assert st_after.source_activity["b"] == "idle"
    assert st_after.reason == "none"
    assert st_after.learning_inhibited is False
    assert restored._rooms["b"].competing_peak > 0.0
    now_bounce = start + timedelta(minutes=57)
    st_bounce = restored.update(
        now_bounce,
        18.5,
        [
            RoomSourceReading(
                "b",
                19.7,
                0,
                0,
                source_kind="fireplace",
                entity_id="sensor.b",
                reported_at=now_bounce.timestamp(),
            )
        ],
        indoor_report=now_bounce.timestamp(),
    )
    assert st_bounce.source_activity["b"] == "idle"
    now_cool = start + timedelta(minutes=58)
    restored.update(
        now_cool,
        18.5,
        [
            RoomSourceReading(
                "b",
                18.5,
                0,
                0,
                source_kind="fireplace",
                entity_id="sensor.b",
                reported_at=now_cool.timestamp(),
            )
        ],
        indoor_report=now_cool.timestamp(),
    )
    assert restored._rooms["b"].competing_peak == 0.0


def test_residual_spread_does_not_train_after_competing_tail_expiry():
    tracker = ExternalHeatTracker()
    start = datetime(2026, 12, 19, tzinfo=timezone.utc)
    # Synthetic truth: only A is fired; B warms through heat spread.
    # B remains warm well beyond primary episode end, then has one 0.1 C bounce.
    points = [
        (0, 20, 20),
        (20, 24, 20),
        (60, 23.5, 20.4),
        (100, 23, 20.9),
        (140, 22.4, 21.4),
        (180, 21.5, 21.9),
        (220, 20.4, 21.9),
        (330, 20.4, 21.9),
        (331, 20.4, 22),
        (360, 20.4, 21.9),
        (400, 20.3, 21.5),
        (450, 20.2, 20.3),
        (500, 20, 20),
    ]
    b_active = []
    for (m0, a0, b0), (m1, a1, b1) in zip(points, points[1:]):
        for i in range(round((m1 - m0) * 2)):
            m = m0 + i / 2
            f = (m - m0) / (m1 - m0)
            a, b = round(a0 + (a1 - a0) * f, 1), round(b0 + (b1 - b0) * f, 1)
            now = start + timedelta(minutes=m)
            readings = [
                RoomSourceReading(
                    s,
                    t,
                    0,
                    0,
                    source_kind="fireplace",
                    entity_id="sensor." + s,
                    reported_at=now.timestamp(),
                )
                for s, t in (("a", a), ("b", b))
            ]
            state = tracker.update(now, 20.0, readings, indoor_report=now.timestamp())
            if state.source_activity["b"] == "active":
                b_active.append(m)
    assert tracker.profiles["b"].episodes == 0
    assert not b_active


def _run_weak_afterheat_case(request, monkeypatch, spread):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor._config_entry.options.update(
        control_strategy="heps",
        target_temperature=18.0,
        heps_external_heat_control_enabled=True,
        external_heat_sources=[
            {"id": s, "kind": "fireplace", "temp_entity": "sensor." + s}
            for s in ("a", "b")
        ],
    )
    sensor._external_heat.restore_profiles(
        {
            "a": {
                "source_id": "a",
                "source_kind": "fireplace",
                "episodes": 2,
                "typical_peak_c": 3,
                "typical_duration_min": 30,
                "spread_ratio": 0.15,
                "afterheat_half_life_min": 90,
                "profile_basis": "learned",
            }
        }
    )
    observed = []
    orig = sensor._update_thermal_learning

    def spy(*args, **kwargs):
        observed.append(
            (
                kwargs.get("external_heat_observed"),
                kwargs.get("external_afterheat_observed"),
            )
        )
        return orig(*args, **kwargs)

    monkeypatch.setattr(sensor, "_update_thermal_learning", spy)
    t0 = clock[0]
    for step in range(181):
        m = step * 0.5
        a = 18.5 + 3 * m / 20 if m <= 20 else max(20.0, 21.5 - 2 * (m - 20) / 40)
        b = 18.5 + 0.8 * min(40, max(0, m - 20)) / 40 if spread else 18.5
        now = clock[0] = t0 + timedelta(minutes=m)
        _set_intervals(sensor, [1.5] * 40, now)
        for k, t in (
            ("indoor", 18.5),
            ("outdoor", 2),
            ("a", round(a, 1)),
            ("b", round(b, 1)),
        ):
            states["sensor." + k] = SimpleNamespace(
                state=str(t),
                attributes={},
                last_reported=now,
                last_updated=now,
                last_changed=now,
            )
        # Same initial PI state at minute 50 isolates the following 40 minutes.
        if step == 100:
            sensor._pi._integral = -1.5
        asyncio.run(sensor.async_update())
    return sensor.state, dict(sensor.extra_state_attributes), observed[-1]


@pytest.mark.parametrize("spread", [False, True])
def test_uncertainty_does_not_change_pi_with_weak_confirmed_afterheat(
    request, monkeypatch, spread
):
    state, attrs, thermal_flags = _run_weak_afterheat_case(request, monkeypatch, spread)
    assert attrs["external_heat_afterheat"]
    assert not attrs["external_heat_active"]
    assert attrs["external_heat_gain_c"] < 0.35
    assert attrs["pi_i_term"] < -1.5
    if spread:
        assert attrs["external_heat_source_activity"]["b"] == "unknown"
        assert thermal_flags == (True, False)
    else:
        assert attrs["external_heat_source_activity"]["b"] == "idle"
        assert thermal_flags == (False, False)


def test_weak_afterheat_pi_parity_with_and_without_spread(request, monkeypatch):
    state_no, attrs_no, _ = _run_weak_afterheat_case(request, monkeypatch, False)
    state_sp, attrs_sp, _ = _run_weak_afterheat_case(request, monkeypatch, True)
    assert attrs_sp["pi_i_term"] == attrs_no["pi_i_term"]
    assert state_sp == state_no


def test_restart_after_tail_expiry_keeps_residual_spread_barrier_without_uncertain_lock():
    tracker = ExternalHeatTracker()
    tracker.observe_composition(("indoor",))
    start = datetime(2026, 12, 19, tzinfo=timezone.utc)
    points = [
        (0, 20, 20),
        (20, 24, 20),
        (60, 23.5, 20.4),
        (100, 23, 20.9),
        (140, 22.4, 21.4),
        (180, 21.5, 21.9),
        (220, 20.4, 21.9),
        (330, 20.4, 21.9),
    ]
    for (m0, a0, b0), (m1, a1, b1) in zip(points, points[1:]):
        for i in range(round((m1 - m0) * 2)):
            m = m0 + i / 2
            f = (m - m0) / (m1 - m0)
            a, b = round(a0 + (a1 - a0) * f, 1), round(b0 + (b1 - b0) * f, 1)
            now = start + timedelta(minutes=m)
            tracker.update(
                now,
                20.0,
                [
                    RoomSourceReading(
                        s,
                        t,
                        0,
                        0,
                        source_kind="fireplace",
                        entity_id="sensor." + s,
                        reported_at=now.timestamp(),
                    )
                    for s, t in (("a", a), ("b", b))
                ],
                indoor_report=now.timestamp(),
            )
    saved = tracker.export_observations()
    assert saved["b"]["competing_peak"] > 0
    assert saved["b"]["competing_until"] < saved["b"]["last"]

    restored = ExternalHeatTracker()
    restored.observe_composition(("indoor",))
    restored.restore_profiles(tracker.export_profiles())
    restored.restore_observations(saved, start + timedelta(minutes=335))

    def step(minute, b_temp):
        now = start + timedelta(minutes=minute)
        return restored.update(
            now,
            20.0,
            [
                RoomSourceReading(
                    s,
                    t,
                    0,
                    0,
                    source_kind="fireplace",
                    entity_id="sensor." + s,
                    reported_at=now.timestamp(),
                )
                for s, t in (("a", 20.4), ("b", b_temp))
            ],
            indoor_report=now.timestamp(),
        )

    st_idle = step(336, 21.9)
    assert st_idle.source_activity["b"] == "idle"
    assert st_idle.reason == "none"
    assert st_idle.learning_inhibited is False
    assert step(337, 22.0).source_activity["b"] == "idle"
    assert restored.profiles["b"].episodes == 0
    for minute, temp in ((340, 22.2), (344, 22.4), (348, 22.7)):
        st_fire = step(minute, temp)
    assert st_fire.source_activity["b"] == "active"
    assert restored._rooms["b"].episode.interrupted is True


def test_own_afterheat_timeout_flat_plateau_bounce_does_not_start_second_episode():
    tracker = ExternalHeatTracker()
    start = datetime(2026, 12, 19, tzinfo=timezone.utc)
    tracker.restore_profiles(
        {
            "a": {
                "source_id": "a",
                "source_kind": "fireplace",
                "episodes": 2,
                "typical_peak_c": 4.0,
                "typical_duration_min": 30.0,
                "spread_ratio": 0.45,
                "afterheat_half_life_min": 45.0,
                "profile_basis": "learned",
            }
        }
    )

    def report(minute, temp):
        return tracker.update(
            start + timedelta(minutes=minute),
            20.0,
            [RoomSourceReading("a", temp, 0, 0, source_kind="fireplace")],
        )

    report(0, 20.0)
    assert report(20, 24.0).active
    assert report(60, 22.0).afterheat
    # max_ah_h = max(2.0, 2.5 * 0.75) = 2.0 h -> expires at minute 140
    assert not report(145, 22.0).active
    assert tracker.profiles["a"].episodes == 3
    bounce = report(146, 22.1)
    assert bounce.source_activity["a"] == "idle"
    assert not bounce.active
    assert tracker.profiles["a"].episodes == 3


def test_post_competing_cooldown_restores_clean_profile_learning_and_blocks_small_drift():
    tracker = ExternalHeatTracker()
    start = datetime(2026, 12, 19, tzinfo=timezone.utc)

    def report(minute, a, b):
        return tracker.update(
            start + timedelta(minutes=minute),
            20.0,
            [
                RoomSourceReading(s, t, 0, 0, source_kind="fireplace")
                for s, t in (("a", a), ("b", b))
            ],
        )

    report(0, 20.0, 20.0)
    assert report(20, 21.1, 20.0).source_activity["a"] == "active"
    assert report(60, 20.0, 21.0).source_activity["a"] == "idle"
    # Exceeds small primary peak (1.1) with only +0.2 drift (< +0.80 breakout): must stay blocked.
    st_drift = report(70, 20.0, 21.2)
    assert st_drift.source_activity["b"] in ("idle", "unknown")
    assert tracker.profiles["b"].episodes == 0
    # Cool below 0.55 C to clear barrier cleanly, then a real fire learns cleanly.
    report(120, 20.0, 20.2)
    assert tracker._rooms["b"].competing_peak == 0.0
    for minute, temp in ((200, 20.0), (220, 23.0), (260, 21.5), (320, 20.1)):
        report(minute, 20.0, temp)
    assert tracker.profiles["b"].episodes == 1
