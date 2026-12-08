"""Tests for complementary external-heat observations, fault guards, and adaptive profiles."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import voluptuous as vol
from test_heps_integration import _set_intervals, _setup_heps
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.const import STRATEGY_BASE
from custom_components.pumpsteer.control import PIController
from custom_components.pumpsteer.external_heat import (
    AuxApplianceReading,
    ExternalHeatTracker,
    RoomSourceReading,
)
from custom_components.pumpsteer.options_flow import PumpSteerOptionsFlowHandler
from custom_components.pumpsteer.price_planner import (
    PriceInterval,
    build_heps_price_plan,
    plan_heps_step,
)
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

    # Turn off -> short afterheat tail, then clear & learn LLVP profile (~15 min half-life)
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
    assert st_tail.afterheat is True
    assert st_tail.afterheat_half_life_hours <= 0.5

    st_done = tracker.update(
        t0 + timedelta(minutes=65),
        indoor_temp=18.9,
        aux_sources=[
            AuxApplianceReading(
                source_id="sensor.aux_hp_power",
                power_w=0.0,
                climate_state="off",
                hvac_action="off",
                age_seconds=10.0,
                valid=True,
            )
        ],
    )
    assert st_done.active is False
    assert st_done.afterheat is False
    prof = tracker.profiles["sensor.aux_hp_power"]
    assert prof.episodes == 1
    assert prof.typical_peak_kw == pytest.approx(1.315, abs=0.01)
    assert prof.afterheat_half_life_min == pytest.approx(15.0, abs=1.0)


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
    def _run_room_episode(sid: str, peak_m: int, peak_c: float, half_m: int, end_m: int):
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

    _run_room_episode("sensor.kitchen_stove_temp", peak_m=60, peak_c=4.0, half_m=45, end_m=240)
    # Heavy kakelugn in salon: peaks slowly at 120 min, long ~240 min half-decay
    _run_room_episode("sensor.masonry_stove_temp", peak_m=120, peak_c=4.5, half_m=240, end_m=900)

    p_stove = tracker.profiles["sensor.kitchen_stove_temp"]
    p_kak = tracker.profiles["sensor.masonry_stove_temp"]
    assert p_stove.episodes == 1
    assert p_kak.episodes == 1
    assert p_kak.afterheat_half_life_min > p_stove.afterheat_half_life_min * 2.5

    # Roundtrip profile serialization
    restored = ExternalHeatTracker()
    restored.restore_profiles(json.loads(json.dumps(tracker.export_profiles())))
    assert restored.profiles["sensor.masonry_stove_temp"].afterheat_half_life_min == pytest.approx(
        p_kak.afterheat_half_life_min, abs=0.5
    )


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
        ivs, now, target_temp=18.0, outdoor_now=2.0, summer_threshold=15.0,
        house_inertia=2.0, aggressiveness=3, preheat_enabled=True,
    )
    d_ext = plan_heps_step(
        ivs, now, target_temp=18.0, outdoor_now=2.0, summer_threshold=15.0,
        house_inertia=2.0, aggressiveness=3, preheat_enabled=True,
        external_heat_active=True, external_heat_gain_c=2.5, external_heat_remaining_hours=4.0,
    )
    assert d_norm.action == "preheating"
    assert d_ext.action == "normal"
    assert d_ext.reason == "external_heat_active"

    # Build 24h plan with strong decaying afterheat -> near-term slots suppressed cleanly
    plan = build_heps_price_plan(
        ivs, now, target_temp=18.0, outdoor_now=2.0, summer_threshold=15.0,
        house_inertia=2.0, aggressiveness=3, preheat_enabled=True,
        external_heat_active=True, external_heat_gain_c=2.5, external_heat_remaining_hours=3.0,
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
            18.0, 20.0, 0.0, 1.0, t, kp=2.4, ki=0.035, integral_clamp=6.0,
            neg_unwind_gain=2.5, neg_integral_clamp=-1.5,
        )
        r_b = pi_base.compute(
            18.0, 20.0, 0.0, 1.0, t, kp=2.4, ki=0.035, integral_clamp=6.0,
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
    assert model.end_validation_session(t0 + timedelta(days=1, minutes=30), 17.40) is True
    assert model.clean_session_count == 1

    # Explicit external_heat_observed flag rejects even a flat/dropping session
    model.reset_temp_history(t0 + timedelta(days=2), 18.0)
    model.start_validation_session(t0 + timedelta(days=2), 18.0, 0.0, external_heat_observed=True)
    for m in range(1, 61):
        model.record_temp(t0 + timedelta(days=2, minutes=m), 17.8)
        model.update_validation_session(t0 + timedelta(days=2, minutes=m), 17.8, 0.0, external_heat_observed=True)
    assert model.end_validation_session(t0 + timedelta(days=2, minutes=60), 17.8) is False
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
        sensor._thermal_model.start_validation_session(ts, 18.0, 0.0)
        for m in range(1, 31):
            val = 18.0 - 0.60 * (m / 30.0)
            sensor._thermal_model.update_validation_session(ts + timedelta(minutes=m), val, 0.0)
        sensor._thermal_model.end_validation_session(ts + timedelta(minutes=30), 17.40)

    assert sensor._thermal_model.is_valid is False
    assert sensor._thermal_model.tau_valid is True

    # First quiet baseline update at kok=21.0, then stove lit (+3.2 C -> 24.2) 20 min later
    _set_intervals(sensor, [0.40] * 8 + [3.50] * 8 + [1.20] * 16, clock[0])
    asyncio.run(sensor.async_update())
    assert sensor._attributes["external_heat_active"] is False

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
    assert sensor._attributes["heps_tau_active_hours"] < 80.0
    assert sensor._attributes["external_heat_active"] is True
    assert sensor._attributes["heps_reason"] == "external_heat_active"
    assert sensor._attributes["external_heat_sensor_health"]["sensor.kok"] == "ok"


def test_options_flow_accepts_optional_external_heat_entities(monkeypatch):
    class _Flow(PumpSteerOptionsFlowHandler):
        @property
        def config_entry(self):
            return self.entry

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
        for k in ("sensor.room", "sensor.out", "sensor.price", "sensor.kok", "sensor.hp_kw")
    }
    flow.hass = SimpleNamespace(
        states=states,
        services=SimpleNamespace(async_services=lambda: {}),
        config_entries=SimpleNamespace(async_update_entry=Mock()),
    )
    if not hasattr(vol, "Marker"):
        for name in ("Optional", "Required"):
            monkeypatch.setattr(vol, name, lambda key, **kwargs: key)

    res = asyncio.run(
        flow.async_step_init(
            {
                "external_heat_sources": {
                    "aux_temp_entity_1": "sensor.kok",
                    "heatpump_power_entity": "sensor.hp_kw",
                }
            }
        )
    )
    assert res["data"]["aux_temp_entity_1"] == "sensor.kok"
    assert res["data"]["heatpump_power_entity"] == "sensor.hp_kw"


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
        sensor1._thermal_model.update_validation_session(ts + timedelta(minutes=m), val, 0.0)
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
    base2.hass.bus = SimpleNamespace(async_listen_once=lambda ev, cb: (lambda: None))
    asyncio.run(base2.async_added_to_hass())
    base2.hass.is_running = True
    assert base2._thermal_model.clean_session_count == 1
    assert base2._external_heat.profiles["sensor.kok"].afterheat_half_life_min == pytest.approx(95.0)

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
