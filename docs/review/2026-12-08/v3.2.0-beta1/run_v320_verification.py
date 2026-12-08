#!/usr/bin/env python3
"""Comprehensive verification, 22->40 GT reconciliation, upgrade parity, and HA resource benchmark for PumpSteer 3.1.0-beta.2 & 3.2.0-beta.1.

Evaluates feat/v3.2.0-beta.1 against fix/heps-v3.1.0-beta.2 and Base PI:
  BM 0: Beta.2 planner/savings checks, full 30d default-opt-in upgrade parity (beta.2 == 3.2.0), and aux counterexamples
  BM 1: Real 30d Reference House telemetry audit + active-HP rejection + 22->40 GT reconciliation + OOS ThermalModel metrics
  BM 2: Strict causal out-of-sample splits + staged opt-in comparison (defaults -> +thermal -> +solar -> +ext -> full)
  BM 3: Generalizability matrix (15h/45h/90h continuous & 0.1 C quantized + 5 simultaneous heat sources)
  BM 4: Sensor fault stress tests (dropout mid-firing, frozen 22.5 C, sparse 6h TRV, stuck compressor)
  BM 5: Solar-aware winter/spring planning with cloud-bounded direct beam projection
  BM 6: Post-external-heat PI recovery (clamp on learning_inhibited vs active-only vs beta.2 vs Base PI)
  BM 7: Real PumpSteerSensor CPU, tracemalloc RAM, and HA Recorder / RestoreEntity payload benchmark (0, 5, 20 sources)
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import json
import math
import multiprocessing
import os
import sys
import time
import tracemalloc
import types
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
DATA_FULL = Path(os.environ.get("PUMPSTEER_BENCH_DATA", str(HERE / "data" / "reference_house_30d.json")))
BETA2_REPO = Path(os.environ.get("PUMPSTEER_BETA2_REPO", "."))
V320_REPO = Path(os.environ.get("PUMPSTEER_V320_REPO", "."))

TZ_STHLM = ZoneInfo("Europe/Stockholm")
LAT_REF = float(os.environ.get("PUMPSTEER_BENCH_LAT", "59.33"))
LON_REF = float(os.environ.get("PUMPSTEER_BENCH_LON", "18.07"))
COP_NOMINAL = 3.8
SOLAR_GAIN_C_PER_100WM2 = 0.8

_DEFAULT_KEY_MAP: dict[str, str] = {}


def install_minimal_ha_stubs() -> None:
    if "homeassistant" in sys.modules:
        return
    ha = types.ModuleType("homeassistant")
    ha_core = types.ModuleType("homeassistant.core")
    ha_core.HomeAssistant = object
    ha_core.callback = lambda fn: fn
    ha_ce = types.ModuleType("homeassistant.config_entries")
    ha_ce.ConfigEntry = object
    ha_comp = types.ModuleType("homeassistant.components")
    ha_sensor = types.ModuleType("homeassistant.components.sensor")
    ha_sensor.SensorEntity = object
    ha_switch = types.ModuleType("homeassistant.components.switch")
    ha_switch.SwitchEntity = object
    ha_num = types.ModuleType("homeassistant.components.number")
    ha_num.NumberEntity = object
    ha_dt = types.ModuleType("homeassistant.components.datetime")
    ha_dt.DateTimeEntity = object
    ha_const = types.ModuleType("homeassistant.const")
    ha_const.Platform = types.SimpleNamespace(
        SENSOR="sensor", SWITCH="switch", NUMBER="number", DATETIME="datetime"
    )
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_disp = types.ModuleType("homeassistant.helpers.dispatcher")
    ha_disp.async_dispatcher_send = lambda *a, **kw: None
    ha_disp.async_dispatcher_connect = lambda *a, **kw: (lambda: None)
    ha_rs = types.ModuleType("homeassistant.helpers.restore_state")
    ha_rs.RestoreEntity = object
    ha_rs.ExtraStoredData = object
    ha_ent = types.ModuleType("homeassistant.helpers.entity")
    ha_ent.DeviceInfo = dict
    ha_typing = types.ModuleType("homeassistant.helpers.typing")
    ha_typing.StateType = Any
    ha_util = types.ModuleType("homeassistant.util")
    ha_dt_util = types.ModuleType("homeassistant.util.dt")
    ha_dt_util.now = lambda: datetime.now(timezone.utc)
    ha_dt_util.utcnow = lambda: datetime.now(timezone.utc)
    ha_dt_util.as_utc = lambda dt: dt.astimezone(timezone.utc)
    ha_dt_util.parse_datetime = datetime.fromisoformat
    for name, mod in [
        ("homeassistant", ha),
        ("homeassistant.core", ha_core),
        ("homeassistant.config_entries", ha_ce),
        ("homeassistant.components", ha_comp),
        ("homeassistant.components.sensor", ha_sensor),
        ("homeassistant.components.switch", ha_switch),
        ("homeassistant.components.number", ha_num),
        ("homeassistant.components.datetime", ha_dt),
        ("homeassistant.const", ha_const),
        ("homeassistant.helpers", ha_helpers),
        ("homeassistant.helpers.dispatcher", ha_disp),
        ("homeassistant.helpers.restore_state", ha_rs),
        ("homeassistant.helpers.entity", ha_ent),
        ("homeassistant.helpers.typing", ha_typing),
        ("homeassistant.util", ha_util),
        ("homeassistant.util.dt", ha_dt_util),
    ]:
        sys.modules[name] = mod


def load_pkg(repo: Path, alias: str, *, with_external: bool = False):
    install_minimal_ha_stubs()
    pkg = types.ModuleType(alias)
    pkg.__path__ = [str(repo / "custom_components" / "pumpsteer")]
    sys.modules[alias] = pkg
    ns = types.SimpleNamespace(
        const=importlib.import_module(f"{alias}.const"),
        settings=importlib.import_module(f"{alias}.settings"),
        control=importlib.import_module(f"{alias}.control"),
        control_ramps=importlib.import_module(f"{alias}.control_ramps"),
        electricity_price=importlib.import_module(f"{alias}.electricity_price"),
        price_planner=importlib.import_module(f"{alias}.price_planner"),
        thermal_model=importlib.import_module(f"{alias}.thermal_model"),
        savings=importlib.import_module(f"{alias}.savings"),
    )
    if with_external:
        ns.external_heat = importlib.import_module(f"{alias}.external_heat")
    return ns


@dataclass
class HEPSState:
    pi: Any
    thermal: Any
    ext_tracker: Any
    heps_applied: float = 0.0
    actively_braking: bool = False
    heps_last_t: Optional[datetime] = None
    had_preheat: bool = False
    preheat_block_start: Optional[datetime] = None
    preheat_block_end: Optional[datetime] = None
    preheat_used_minutes: float = 0.0
    preheat_budget_last_t: Optional[datetime] = None
    was_learning_active: bool = False
    was_braking_last_cycle: bool = False

    def clear_heps(self) -> None:
        self.heps_applied = 0.0
        self.actively_braking = False
        self.heps_last_t = None
        self.had_preheat = False


def parse_snapshots(
    snaps: list[dict[str, Any]], PriceInterval: Any, *, attach_solar_fn=None
) -> dict[int, list[Any]]:
    parsed: dict[int, list[Any]] = {}
    for sid, snap in enumerate(snaps):
        raw_all = list(snap.get("raw_today") or []) + list(snap.get("raw_tomorrow") or [])
        ivs: list[Any] = []
        for item in raw_all:
            if not isinstance(item, dict):
                continue
            try:
                s_dt = datetime.fromisoformat(str(item["start"])).astimezone(timezone.utc)
                e_dt = datetime.fromisoformat(str(item["end"])).astimezone(timezone.utc)
                p = float(item["value"])
            except (KeyError, TypeError, ValueError):
                continue
            if e_dt > s_dt and math.isfinite(p):
                if attach_solar_fn is not None:
                    ivs.append(
                        PriceInterval(
                            start=s_dt,
                            end=e_dt,
                            price=p,
                            outdoor_temp=None,
                            solar_wm2=attach_solar_fn(s_dt, e_dt),
                        )
                    )
                else:
                    ivs.append(
                        PriceInterval(start=s_dt, end=e_dt, price=p, outdoor_temp=None)
                    )
        ivs.sort(key=lambda iv: iv.start)
        parsed[sid] = ivs
    return parsed


def make_solar_fn(planner_mod, cloud_default: float = 80.0):
    def _solar(s_dt: datetime, e_dt: datetime, cloud: Optional[float] = None) -> float:
        mid = s_dt + (e_dt - s_dt) / 2
        ghi = planner_mod.estimate_solar_wm2(mid, LAT_REF, LON_REF, cloud)
        return planner_mod.effective_window_solar_wm2(
            ghi,
            mid,
            LAT_REF,
            LON_REF,
            cloud_coverage=(cloud if cloud is not None else cloud_default),
        )

    return _solar


# ══════════════════════════════════════════════════════════════════════════════
# BENCHMARK 0: Beta.2 Late-Entry/Savings, Full 30d Upgrade Parity & Aux Review Checks
# ══════════════════════════════════════════════════════════════════════════════
def _replay_real_sensor_repo(
    repo: Path,
    slots: list[dict[str, Any]],
    raw_snaps: list[dict[str, Any]],
    *,
    is_v320: bool,
    preheat_enabled: bool,
) -> list[tuple[Optional[float], str, float, Optional[str]]]:
    for k in list(sys.modules):
        if (
            k.startswith("homeassistant")
            or k in ("voluptuous", "numpy", "ha_test_stubs")
            or k.startswith("custom_components")
        ):
            sys.modules.pop(k, None)
    repo_str = str(repo)
    tests_str = str(repo / "tests")
    sys.path.insert(0, repo_str)
    sys.path.insert(0, tests_str)
    try:
        import ha_test_stubs  # noqa: F401
        import homeassistant.util.dt as ha_dt
        from custom_components.pumpsteer.const import CONTROL_STRATEGY_OPTION, STRATEGY_HEPS
        from custom_components.pumpsteer.price_planner import PriceInterval
        from custom_components.pumpsteer.sensor import PumpSteerSensor

        clock = [datetime.fromtimestamp(slots[0]["ts"], tz=timezone.utc)]
        old_now = ha_dt.now
        ha_dt.now = lambda: clock[0]
        try:
            states: dict[str, Any] = {
                "sensor.indoor": types.SimpleNamespace(
                    state="20.0",
                    attributes={"unit_of_measurement": "°C"},
                    last_reported=clock[0],
                    last_updated=clock[0],
                    last_changed=clock[0],
                ),
                "sensor.outdoor": types.SimpleNamespace(
                    state="1.0",
                    attributes={"unit_of_measurement": "°C"},
                    last_reported=clock[0],
                    last_updated=clock[0],
                    last_changed=clock[0],
                ),
                "sensor.price": types.SimpleNamespace(
                    state="1.2",
                    attributes={"raw_today": [], "raw_tomorrow": [], "unit_of_measurement": "SEK/kWh"},
                    last_reported=clock[0],
                    last_updated=clock[0],
                    last_changed=clock[0],
                ),
                "switch.preheat": types.SimpleNamespace(
                    state="on" if preheat_enabled else "off",
                    attributes={},
                    last_reported=clock[0],
                    last_updated=clock[0],
                    last_changed=clock[0],
                ),
            }
            if is_v320:
                states["sensor.aux_room"] = types.SimpleNamespace(
                    state="24.0",
                    attributes={"unit_of_measurement": "°C"},
                    last_reported=clock[0],
                    last_updated=clock[0],
                    last_changed=clock[0],
                )
            opts: dict[str, Any] = {
                CONTROL_STRATEGY_OPTION: STRATEGY_HEPS,
                "aggressiveness": 3,
                "target_temperature": 20.0,
                "summer_threshold": 15.0,
                "house_inertia": 2.0,
                "preheat_boost_enabled": preheat_enabled,
            }
            if is_v320:
                opts["external_heat_sources"] = [
                    {
                        "id": "aux_1",
                        "name": "Aux Room",
                        "kind": "fireplace",
                        "temp_entity": "sensor.aux_room",
                    }
                ]
            entry = types.SimpleNamespace(
                entry_id="parity_entry",
                title="Parity House",
                data={
                    "indoor_temp_entity": "sensor.indoor",
                    "real_outdoor_entity": "sensor.outdoor",
                    "electricity_price_entity": "sensor.price",
                },
                options=opts,
            )

            class _States:
                def get(self, eid):
                    return states.get(eid)

            hass = types.SimpleNamespace(
                states=_States(),
                is_running=True,
                config=types.SimpleNamespace(latitude=LAT_REF, longitude=LON_REF),
                config_entries=types.SimpleNamespace(),
            )
            sensor = PumpSteerSensor(hass, entry)

            if is_v320:
                # Seed a valid learned tau=70h to prove default coupling=False ignores it completely
                t_seed = datetime(2026, 11, 1, 22, 0, tzinfo=timezone.utc)
                sensor._thermal_model.set_prior_tau_hours(40.0)
                for d in range(4):
                    ts = t_seed + timedelta(days=d)
                    sensor._thermal_model.start_validation_session(ts, 20.0, 0.0, solar_wm2=0.0)
                    for m in range(1, 91):
                        val = 20.0 - (20.0 / 70.0) * (m / 60.0)
                        sensor._thermal_model.update_validation_session(
                            ts + timedelta(minutes=m), val, 0.0, solar_wm2=0.0
                        )
                    sensor._thermal_model.end_validation_session(
                        ts + timedelta(minutes=90), 20.0 - 1.5 * (20.0 / 70.0)
                    )

            async def _no_push(*a, **kw):
                return None

            sensor._push_validated_temperature = _no_push
            sensor._send_savings_sample = lambda *a, **kw: None
            forecast_pts = []

            async def _fc():
                base_hr = clock[0].astimezone(timezone.utc).replace(
                    minute=0, second=0, microsecond=0
                )
                sensor._last_forecast_points = [
                    types.SimpleNamespace(
                        timestamp=base_hr + timedelta(hours=h),
                        outdoor_temp=1.0,
                        cloud_coverage=0.0,
                    )
                    for h in range(48)
                ]
                return [1.0] * 24

            sensor._forecast_temps = _fc

            parsed_ivs: dict[int, list[PriceInterval]] = {}
            for sid, snap in enumerate(raw_snaps):
                arr = []
                for it in list(snap.get("raw_today") or []) + list(snap.get("raw_tomorrow") or []):
                    try:
                        s_d = datetime.fromisoformat(str(it["start"])).astimezone(timezone.utc)
                        e_d = datetime.fromisoformat(str(it["end"])).astimezone(timezone.utc)
                        arr.append(PriceInterval(start=s_d, end=e_d, price=float(it["value"])))
                    except Exception:
                        pass
                parsed_ivs[sid] = arr

            cur_slot_idx = [0]

            async def _snap_prices(cfg, now_dt):
                s = slots[cur_slot_idx[0]]
                ivs = parsed_ivs.get(s.get("price_snap_id") or 0, [])
                if ivs:
                    sensor._current_price = ivs[0].price
                    sensor._current_price_unit = "SEK/kWh"
                    sensor._price_reference = sum(x.price for x in ivs) / len(ivs)
                    if sensor._control_strategy == STRATEGY_HEPS:
                        sensor._heps_intervals = ivs
                    prices = [x.price for x in ivs]
                    return prices, ["normal"] * len(prices), 15, 0
                sensor._current_price = 1.2
                sensor._price_reference = 1.2
                return [1.2] * 24, ["normal"] * 24, 60, 0

            sensor._get_prices = _snap_prices

            async def _run_all():
                out = []
                for idx, s in enumerate(slots):
                    cur_slot_idx[0] = idx
                    clock[0] = datetime.fromtimestamp(s["ts"], tz=timezone.utc)
                    states["sensor.indoor"].state = str(s.get("indoor") if s.get("indoor") is not None else 20.0)
                    states["sensor.outdoor"].state = str(s.get("outdoor") if s.get("outdoor") is not None else 1.0)
                    if is_v320 and "sensor.aux_room" in states:
                        states["sensor.aux_room"].state = str(
                            s.get("aux_room1_temp") if s.get("aux_room1_temp") is not None else 24.0
                        )
                    for st_obj in states.values():
                        st_obj.last_reported = clock[0]
                        st_obj.last_updated = clock[0]
                        st_obj.last_changed = clock[0]
                    await sensor.async_update()
                    a = sensor.extra_state_attributes
                    out.append(
                        (
                            sensor.state,
                            str(a.get("mode")),
                            float(a.get("pi_i_term") or 0.0),
                            a.get("heps_reason"),
                        )
                    )
                return out

            return asyncio.run(_run_all())
        finally:
            ha_dt.now = old_now
    finally:
        for p in (repo_str, tests_str):
            if p in sys.path:
                sys.path.remove(p)


def _bm0_replay_pair(args: tuple[Path, Path, list[dict[str, Any]], list[dict[str, Any]], bool]) -> tuple[bool, dict[str, Any]]:
    beta2_repo, v320_repo, slim_slots, raw_snaps, pre = args
    b2_rows = _replay_real_sensor_repo(beta2_repo, slim_slots, raw_snaps, is_v320=False, preheat_enabled=pre)
    v3_rows = _replay_real_sensor_repo(v320_repo, slim_slots, raw_snaps, is_v320=True, preheat_enabled=pre)
    max_state_diff = max(
        abs(float(b[0]) - float(v[0])) if (b[0] is not None and v[0] is not None) else 0.0
        for b, v in zip(b2_rows, v3_rows)
    )
    max_i_diff = max(abs(b[2] - v[2]) for b, v in zip(b2_rows, v3_rows))
    mode_mismatch = sum(1 for b, v in zip(b2_rows, v3_rows) if b[1] != v[1])
    reason_mismatch = sum(1 for b, v in zip(b2_rows, v3_rows) if b[3] != v[3])
    return pre, {
        "ticks_compared": len(b2_rows),
        "max_abs_fake_temp_diff": round(max_state_diff, 6),
        "max_abs_pi_i_diff": round(max_i_diff, 6),
        "mode_mismatches": mode_mismatch,
        "heps_reason_mismatches": reason_mismatch,
    }


def run_bm0_review_checks(
    beta2_pkg: Any,
    v320_pkg: Any,
    slots: list[dict[str, Any]],
    snaps: list[dict[str, Any]],
) -> dict[str, Any]:
    # BM 0a: 3.1.0-beta.2 late-entry rejection + savings preheat+brake ledger pairing
    t0 = datetime(2026, 12, 8, 0, 30, tzinfo=timezone.utc)
    prices = [0.75, 0.75, 0.45] + [0.75] * 10 + [0.45] * 8 + [1.20] * 20
    ivs = [
        beta2_pkg.price_planner.PriceInterval(
            start=t0 + timedelta(minutes=15 * i),
            end=t0 + timedelta(minutes=15 * (i + 1)),
            price=p,
        )
        for i, p in enumerate(prices)
    ]
    d_14m = beta2_pkg.price_planner.plan_heps_step(
        ivs,
        t0 + timedelta(minutes=14),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=False,
    )
    d_4m59 = beta2_pkg.price_planner.plan_heps_step(
        ivs,
        t0 + timedelta(minutes=4, seconds=59),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=False,
    )
    d_cont = beta2_pkg.price_planner.plan_heps_step(
        ivs,
        t0 + timedelta(minutes=15, seconds=9),
        target_temp=18.0,
        outdoor_now=0.0,
        summer_threshold=15.0,
        house_inertia=4.0,
        aggressiveness=3,
        currently_braking=True,
    )
    est = beta2_pkg.savings.SavingsEstimator()
    est.update(beta2_pkg.savings.SavingsSample(t0, -4.0, 0.50, 3.00, 0.1, shift_efficiency=0.80, method="heps_shifted_kwh_x_counterfactual"))
    est.update(beta2_pkg.savings.SavingsSample(t0 + timedelta(minutes=5), -4.0, 0.50, 3.00, 0.1, shift_efficiency=0.80, method="heps_shifted_kwh_x_counterfactual"))
    brake_dup = est.update(beta2_pkg.savings.SavingsSample(t0 + timedelta(minutes=10), 4.0, 3.00, 0.50, 0.1, shift_efficiency=0.88, method="heps_shifted_kwh_x_counterfactual"))

    # BM 0b: Full 30d upgrade parity using real PumpSteerSensor (preheat False & True in parallel across 2 CPUs)
    slim_slots = [
        {
            "ts": s["ts"],
            "indoor": s.get("indoor"),
            "outdoor": s.get("outdoor"),
            "aux_room1_temp": s.get("aux_room1_temp"),
            "price_snap_id": s.get("price_snap_id"),
        }
        for s in slots
    ]
    parity_summary: dict[str, Any] = {}
    with concurrent.futures.ProcessPoolExecutor(
        max_workers=2, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        for pre, row in pool.map(
            _bm0_replay_pair,
            [
                (BETA2_REPO, V320_REPO, slim_slots, snaps, False),
                (BETA2_REPO, V320_REPO, slim_slots, snaps, True),
            ],
        ):
            parity_summary[f"preheat_{'on' if pre else 'off'}"] = row

    # BM 0c: Codex P1 aux classification & freshness counterexamples
    tr_aux = v320_pkg.external_heat.ExternalHeatTracker()
    AuxR = v320_pkg.external_heat.AuxApplianceReading
    c1 = tr_aux.update(t0, 20.0, aux_sources=[AuxR("aux", climate_state="heat", hvac_action=None, power_w=0.0, age_seconds=30.0)])
    c2 = tr_aux.update(t0 + timedelta(minutes=5), 20.0, aux_sources=[AuxR("aux", climate_state="heat", hvac_action="idle", power_w=900.0, age_seconds=30.0)])
    c3 = tr_aux.update(t0 + timedelta(minutes=10), 20.0, aux_sources=[AuxR("aux", climate_state="heat", hvac_action=None, power_w=900.0, power_age_seconds=18000.0, climate_age_seconds=60.0)])
    for m in range(15, 35, 5):
        tr_aux.update(t0 + timedelta(minutes=m), 20.0, aux_sources=[AuxR("aux", climate_state="heat", hvac_action="heating", power_w=1200.0, age_seconds=10.0)])
    c4_stop = tr_aux.update(t0 + timedelta(minutes=35), 20.0, aux_sources=[AuxR("aux", climate_state="off", hvac_action="off", power_w=0.0, age_seconds=10.0)])

    return {
        "beta2_late_entry_and_savings": {
            "t14m_action": d_14m.action,
            "t14m_reason": d_14m.reason,
            "t14m_profitable_minutes": d_14m.profitable_minutes,
            "t14m_scheduled_minutes": d_14m.scheduled_block_minutes,
            "t4m59s_action": d_4m59.action,
            "t4m59s_profitable_minutes": d_4m59.profitable_minutes,
            "t15m09s_cont_action": d_cont.action,
            "t15m09s_cont_profitable_minutes": d_cont.profitable_minutes,
            "savings_paired_kwh": round(est.paired_kwh, 5),
            "savings_brake_value_during_paired_discharge": round(brake_dup, 6),
        },
        "v320_upgrade_parity_full_30d": parity_summary,
        "codex_aux_counterexamples": {
            "climate_heat_no_hvac_action_active": c1.active,
            "hvac_idle_with_900w_active": c2.active,
            "stale_900w_fresh_climate_active": c3.active,
            "stale_900w_fresh_climate_health": c3.sensor_health.get("aux"),
            "llvp_stop_afterheat": c4_stop.afterheat,
            "llvp_stop_half_life_h": c4_stop.afterheat_half_life_hours,
            "llvp_profile_basis": c4_stop.primary_profile_basis,
        },
    }


# ══════════════════════════════════════════════════════════════════════════════
# BENCHMARK 1: Real 30-day Reference House Full-Telemetry Episode Audit + 22->40 GT
# ══════════════════════════════════════════════════════════════════════════════
def run_bm1_reference_audit(
    v320_pkg: Any, slots: list[dict[str, Any]]
) -> dict[str, Any]:
    eff_sol = v320_pkg.price_planner.effective_window_solar_wm2
    est_sol = v320_pkg.price_planner.estimate_solar_wm2
    RoomReading = v320_pkg.external_heat.RoomSourceReading
    AuxReading = v320_pkg.external_heat.AuxApplianceReading
    Tracker = v320_pkg.external_heat.ExternalHeatTracker

    kok_diffs = sorted(
        s["aux_room1_temp"] - s["indoor"]
        for s in slots
        if s.get("aux_room1_temp") is not None and s.get("indoor") is not None
    )
    n_kd = len(kok_diffs)
    kok_percentiles = {
        "n": n_kd,
        "p10": round(kok_diffs[int(0.10 * n_kd)], 2),
        "p25": round(kok_diffs[int(0.25 * n_kd)], 2),
        "p50": round(kok_diffs[int(0.50 * n_kd)], 2),
        "p75": round(kok_diffs[int(0.75 * n_kd)], 2),
        "p90": round(kok_diffs[int(0.90 * n_kd)], 2),
        "max": round(kok_diffs[-1], 2),
    } if n_kd > 0 else {"n": 0}

    segs_idx: list[list[int]] = []
    cur: list[int] = []
    for i, s in enumerate(slots):
        eligible = (
            s.get("prod_mode") == "braking"
            and s.get("prod_status") == "ok"
            and s.get("indoor") is not None
            and s.get("outdoor") is not None
            and (s.get("prod_brake") or 0.0) >= 0.55
            and s["outdoor"] <= (s.get("summer_threshold") or 15.0) - 2.0
            and (s["indoor"] - s["outdoor"]) >= 2.0
        )
        if eligible:
            if cur and (s["ts"] - slots[cur[-1]]["ts"]) > 300:
                segs_idx.append(cur)
                cur = []
            cur.append(i)
        elif cur:
            segs_idx.append(cur)
            cur = []
    if cur:
        segs_idx.append(cur)
    segs_idx = [
        g for g in segs_idx if (slots[g[-1]]["ts"] - slots[g[0]]["ts"]) >= 20 * 60
    ]

    gt_by_seg: list[dict[str, Any]] = []
    cooling_kok_ex_only = 0
    for seg_no, g_idxs in enumerate(segs_idx):
        g = [slots[i] for i in g_idxs]
        spreads = [
            x["indoor_nedervaning"] - x["indoor_overvaning"]
            for x in g
            if x["indoor_nedervaning"] is not None
            and x["indoor_overvaning"] is not None
        ]
        gt_spread = max(spreads) if spreads else 0.0
        comfort_rise = 0.0
        for key in ("indoor_nedervaning", "indoor_overvaning", "indoor_kontor"):
            arr = [x[key] for x in g if x.get(key) is not None]
            if len(arr) >= 2:
                comfort_rise = max(comfort_rise, max(arr) - arr[0])
        aux_room_rise = 0.0
        for key in ("aux_room1_temp", "aux_room2_trv_temp", "aux_room2_secondary_temp"):
            arr = [x[key] for x in g if x.get(key) is not None]
            if len(arr) >= 2:
                aux_room_rise = max(aux_room_rise, max(arr) - arr[0])
        kok_ex = max(
            (
                x["aux_room1_temp"] - x["indoor"]
                for x in g
                if x.get("aux_room1_temp") is not None and x.get("indoor") is not None
            ),
            default=0.0,
        )
        kok_delta = (
            (g[-1]["aux_room1_temp"] - g[0]["aux_room1_temp"])
            if (g[-1].get("aux_room1_temp") is not None and g[0].get("aux_room1_temp") is not None)
            else 0.0
        )
        hp_pwr_vals = [x["hp_power_kw"] for x in g if x.get("hp_power_kw") is not None]
        hp_active_frac = (
            sum(1 for v in hp_pwr_vals if v >= 0.25) / len(hp_pwr_vals)
            if hp_pwr_vals
            else 0.0
        )
        gt_hp_active = bool(hp_pwr_vals and hp_active_frac > 0.25)
        lvp_on = any(
            (x.get("lvp_power_w") or 0.0) >= 250.0
            and x.get("lvp_climate_state") not in ("off", "cool", "dry", "fan_only")
            for x in g
        )
        sol_peaks = [
            eff_sol(
                x["solar_wm2_obs"],
                datetime.fromtimestamp(x["ts"], tz=timezone.utc),
                LAT_REF,
                LON_REF,
            )
            for x in g
            if x.get("solar_wm2_obs") is not None
        ]
        sol_peak = max(sol_peaks) if sol_peaks else 0.0
        pv_peak = max((x.get("pv_kw_obs") or 0.0) for x in g)

        gt_solar = (sol_peak >= 150.0) or (pv_peak >= 1.0)
        gt_22 = (gt_spread >= 0.8) or (comfort_rise >= 0.4) or gt_solar
        gt_29 = gt_22 or (aux_room_rise >= 0.4) or lvp_on
        gt_40 = gt_29 or (kok_ex >= 2.0)
        gt_hp_or_dist = gt_29 or gt_hp_active
        if gt_40 and not gt_29 and kok_delta <= 0.0:
            cooling_kok_ex_only += 1
        gt_by_seg.append(
            {
                "idx": seg_no + 1,
                "start": datetime.fromtimestamp(g[0]["ts"], tz=TZ_STHLM).strftime(
                    "%Y-%m-%d %H:%M"
                ),
                "dur_min": int((g[-1]["ts"] - g[0]["ts"]) / 60),
                "gt_22": gt_22,
                "gt_29": gt_29,
                "gt_40": gt_40,
                "gt_hp_active": gt_hp_active,
                "gt_hp_or_dist": gt_hp_or_dist,
                "gt_solar": gt_solar,
                "gt_spread": round(gt_spread, 2),
                "gt_kok_ex": round(kok_ex, 2),
                "gt_sol_peak": round(sol_peak, 1),
                "gt_pv_peak": round(pv_peak, 2),
            }
        )

    reconciliation = {
        "total_sessions": len(gt_by_seg),
        "gt_22_orig_comfort_solar": sum(1 for g in gt_by_seg if g["gt_22"]),
        "gt_29_active_disturbance": sum(1 for g in gt_by_seg if g["gt_29"]),
        "gt_hp_active_sessions": sum(1 for g in gt_by_seg if g["gt_hp_active"]),
        "gt_hp_or_dist_sessions": sum(1 for g in gt_by_seg if g["gt_hp_or_dist"]),
        "gt_40_extended_with_static_kok_ex": sum(1 for g in gt_by_seg if g["gt_40"]),
        "added_active_aux_rise": sum(
            1 for g in gt_by_seg if g["gt_29"] and not g["gt_22"]
        ),
        "added_static_kok_ex_ge_2c": sum(
            1 for g in gt_by_seg if g["gt_40"] and not g["gt_29"]
        ),
        "added_static_kok_ex_cooling": cooling_kok_ex_only,
        "aux_room1_minus_indoor_percentiles": kok_percentiles,
    }

    seg_slot_to_id = {}
    seg_end_slots = {}
    for seg_no, g_idxs in enumerate(segs_idx):
        for idx in g_idxs:
            seg_slot_to_id[idx] = seg_no
        seg_end_slots[g_idxs[-1]] = seg_no

    def eval_tier(tier: str) -> dict[str, Any]:
        tm = v320_pkg.thermal_model.ThermalModel()
        tm.set_prior_tau_hours(40.0)
        tr = Tracker()
        frozen_detections = 0
        crankcase_active_fps = 0
        winter_overcast_solar_fps = 0
        active_seg: Optional[int] = None
        was_active = False
        seg_outcomes: dict[int, tuple[bool, str]] = {}

        for i, s in enumerate(slots):
            dt = datetime.fromtimestamp(s["ts"], tz=TZ_STHLM)
            indoor = s.get("indoor")
            outdoor = s.get("outdoor")
            if indoor is None or outdoor is None:
                continue

            ext_act = False
            ext_inh = False
            ext_ah = False
            if tier == "tier2":
                rooms = []
                for sid, sname, v_key, a_key, u_key in (
                    ("aux_room1", "Aux room 1", "aux_room1_temp", "aux_room1_age_s", "aux_room1_unchanged_s"),
                    ("aux_room2_frozen", "Aux room 2 frozen", "aux_room2_frozen_temp", "aux_room2_frozen_age_s", "aux_room2_frozen_unchanged_s"),
                    ("aux_room2_trv", "Aux room 2 TRV", "aux_room2_trv_temp", "aux_room2_trv_age_s", "aux_room2_trv_unchanged_s"),
                    ("aux_room2_secondary", "Aux room 2 sec", "aux_room2_secondary_temp", "aux_room2_secondary_age_s", "aux_room2_secondary_unchanged_s"),
                ):
                    if s.get(v_key) is not None:
                        rooms.append(
                            RoomReading(
                                source_id=sid,
                                source_name=sname,
                                temp_c=s[v_key],
                                age_seconds=float(s.get(a_key) or 0.0),
                                unchanged_seconds=float(s.get(u_key) or 0.0),
                                valid=True,
                                source_kind="fireplace",
                            )
                        )
                aux = [
                    AuxReading(
                        source_id="llvp_hall",
                        source_name="Hall LLVP",
                        power_w=s.get("lvp_power_w"),
                        climate_state=s.get("lvp_climate_state"),
                        hvac_action=s.get("lvp_hvac_action"),
                        age_seconds=float(s.get("lvp_power_age_s") or 0.0),
                        power_age_seconds=float(s.get("lvp_power_age_s") or 0.0),
                        valid=(
                            s.get("lvp_power_w") is not None
                            or s.get("lvp_climate_state") is not None
                        ),
                        source_kind="aux_heatpump",
                    )
                ]
                ext_st = tr.update(dt, indoor, room_sources=rooms, aux_sources=aux)
                ext_act = ext_st.active
                ext_ah = ext_st.afterheat
                ext_inh = ext_st.learning_inhibited
                if ext_st.sensor_health.get("aux_room2_frozen") == "frozen":
                    frozen_detections += 1
                if (
                    s.get("lvp_climate_state") == "off"
                    and 30.0 <= (s.get("lvp_power_w") or 0.0) < 200.0
                    and ext_st.primary_source == "llvp_hall"
                    and ext_st.active
                ):
                    crankcase_active_fps += 1
            elif tier in ("tier0", "tier1"):
                # Verify overcast 80% winter estimate never crosses 150 W/m2
                ghi_80 = est_sol(dt.astimezone(timezone.utc), LAT_REF, LON_REF, 80.0)
                sol_80 = eff_sol(
                    ghi_80,
                    dt.astimezone(timezone.utc),
                    LAT_REF,
                    LON_REF,
                    cloud_coverage=80.0,
                )
                if sol_80 >= 150.0 and (s.get("solar_wm2_obs") or 0.0) < 120.0:
                    winter_overcast_solar_fps += 1

            tm.record_temp(dt, indoor)
            in_seg = seg_slot_to_id.get(i)

            if active_seg is not None and in_seg != active_seg:
                acc = tm.end_validation_session(dt, slots[i - 1]["indoor"])
                seg_outcomes[active_seg] = (acc, tm.last_session_status)
                if tm.should_refit():
                    tm.fit()
                active_seg = None
                was_active = False

            if in_seg is not None:
                if not was_active:
                    tm.reset_temp_history(dt, indoor)
                    active_seg = in_seg
                sens = None
                if tier in ("tier1", "tier2"):
                    sens = {
                        k: v
                        for k, v in (
                            ("overvaning", s.get("indoor_overvaning")),
                            ("kontor", s.get("indoor_kontor")),
                            ("nedervaning", s.get("indoor_nedervaning")),
                        )
                        if v is not None
                    }
                sol_in = (
                    eff_sol(
                        s["solar_wm2_obs"],
                        dt.astimezone(timezone.utc),
                        LAT_REF,
                        LON_REF,
                    )
                    if (tier == "tier2" and s.get("solar_wm2_obs") is not None)
                    else None
                )
                sh_kw = s.get("hp_power_kw") if tier == "tier2" else None
                comp = s.get("hp_cold_pump") if tier == "tier2" else s.get("compressor_on")

                if not tm.validation_session_active:
                    tm.start_validation_session(
                        dt,
                        indoor,
                        outdoor,
                        sensor_temps=sens,
                        target_temp=s.get("target"),
                        fake_temp=s.get("prod_state"),
                        solar_wm2=sol_in,
                        sh_power_kw=sh_kw,
                        compressor_on=comp,
                        external_heat_observed=ext_act,
                        external_afterheat_observed=(ext_ah and ext_inh),
                    )
                else:
                    tm.update_validation_session(
                        dt,
                        indoor,
                        outdoor,
                        sensor_temps=sens,
                        target_temp=s.get("target"),
                        fake_temp=s.get("prod_state"),
                        solar_wm2=sol_in,
                        sh_power_kw=sh_kw,
                        compressor_on=comp,
                        external_heat_observed=ext_act,
                        external_afterheat_observed=(ext_ah and ext_inh),
                    )
                tm.collect_braking_sample(
                    indoor,
                    outdoor,
                    target_temp=s.get("target"),
                    fake_temp=s.get("prod_state"),
                    sh_power_kw=sh_kw,
                    compressor_on=comp,
                )
                was_active = True

            if i in seg_end_slots and active_seg is not None:
                acc = tm.end_validation_session(dt, indoor)
                seg_outcomes[active_seg] = (acc, tm.last_session_status)
                if tm.should_refit():
                    tm.fit()
                active_seg = None
                was_active = False

        statuses = Counter(st for _, st in seg_outcomes.values())

        def _score(gt_key: str) -> dict[str, Any]:
            tp = fp = tn = fn = 0
            fps, fns = [], []
            for sno, gt in enumerate(gt_by_seg):
                acc, st_label = seg_outcomes.get(sno, (True, "not_evaluated"))
                pred_rej = not acc
                if gt[gt_key] and pred_rej:
                    tp += 1
                elif (not gt[gt_key]) and pred_rej:
                    fp += 1
                    fps.append({"idx": gt["idx"], "start": gt["start"], "status": st_label})
                elif (not gt[gt_key]) and (not pred_rej):
                    tn += 1
                else:
                    fn += 1
                    fns.append({"idx": gt["idx"], "start": gt["start"], "status": st_label, "pv": gt["gt_pv_peak"], "sol": gt["gt_sol_peak"], "kok_ex": gt["gt_kok_ex"]})
            prec = round(100.0 * tp / (tp + fp), 1) if (tp + fp) else 0.0
            rec = round(100.0 * tp / (tp + fn), 1) if (tp + fn) else 0.0
            return {
                "gt_disturbed": tp + fn,
                "gt_clean": tn + fp,
                "tp": tp,
                "fp": fp,
                "tn": tn,
                "fn": fn,
                "precision_pct": prec,
                "recall_pct": rec,
                "fps_sample": fps[:8],
                "fns_sample": fns[:8],
            }

        solar_caught = [
            g["idx"]
            for sno, g in enumerate(gt_by_seg)
            if g["gt_solar"] and not seg_outcomes.get(sno, (True, ""))[0]
        ]
        solar_missed = [
            g["idx"]
            for sno, g in enumerate(gt_by_seg)
            if g["gt_solar"] and seg_outcomes.get(sno, (True, ""))[0]
        ]
        return {
            "total_sessions": len(gt_by_seg),
            "scores_by_gt": {
                "gt_22": _score("gt_22"),
                "gt_29": _score("gt_29"),
                "gt_40": _score("gt_40"),
                "gt_hp_or_dist": _score("gt_hp_or_dist"),
            },
            "status_counts": dict(statuses),
            "clean_sessions_retained": tm.clean_session_count,
            "external_heat_rejections": tm.external_heat_rejections,
            "tau_learned_h": round(tm.tau_learned_hours, 1) if tm.tau_learned_hours else None,
            "tau_iqr": [
                round(tm.tau_iqr_low_hours, 1) if tm.tau_iqr_low_hours else None,
                round(tm.tau_iqr_high_hours, 1) if tm.tau_iqr_high_hours else None,
            ],
            "tau_unc_pct": tm.tau_uncertainty_pct,
            "tau_basis": tm.tau_basis,
            "tau_at_bound": tm.tau_at_bound,
            "oos_validated_sessions": tm.clean_oos_validated_sessions,
            "oos_mae_c": tm.clean_oos_mae_c,
            "oos_prior_mae_c": tm.clean_oos_prior_mae_c,
            "tau_valid": tm.tau_valid,
            "solar_caught_indices": solar_caught,
            "solar_missed_indices": solar_missed,
            "frozen_room2_slots_flagged": frozen_detections,
            "crankcase_heater_false_alarms": crankcase_active_fps,
            "winter_overcast_solar_false_alarms": winter_overcast_solar_fps,
            "ext_profiles": tr.export_profiles(),
        }

    return {
        "reconciliation_22_to_40": reconciliation,
        "tier0_basic": eval_tier("tier0"),
        "tier1_comfort_sensors": eval_tier("tier1"),
        "tier2_full_complementary": eval_tier("tier2"),
    }


# ══════════════════════════════════════════════════════════════════════════════
# UNIFIED CLOSED-LOOP SIMULATOR (v3.2.0-beta.1 vs b49960a/beta.2 vs PI)
# ══════════════════════════════════════════════════════════════════════════════
def run_closed_loop(
    *,
    slots: list[dict[str, Any]],
    snaps_b2: Optional[dict[int, list[Any]]],
    snaps_exp: Optional[dict[int, list[Any]]],
    beta2_pkg: Any,
    v320_pkg: Any,
    u_cal: float,
    mean_p: float,
    variant: str,  # "pi" | "beta2" | "v320"
    tau_actual: float,
    inertia_override: Optional[float] = None,
    preheat: bool = False,
    quantize_c: Optional[float] = None,
    tier: str = "tier2",
    ext_scenario: Optional[str] = None,  # "none" | "ref_real_dist" | "braskamin" | "kakelugn" | "llvp" | "multi_5x"
    dropout_mid_fire: bool = False,
    inject_frozen_sensor: bool = False,
    sparse_6h_trv: bool = False,
    stuck_compressor: bool = False,
    pass_sh_power: bool = True,
    initial_thermal: Any = None,
    initial_ext_tracker: Any = None,
    frozen_thermal: bool = False,
    neg_unwind_gain: float = 2.5,
    neg_integral_clamp: Optional[float] = -1.5,
    clamp_mode: str = "learning_inhibited",  # "learning_inhibited" | "active_only"
    initial_temp: Optional[float] = None,
    live_solar: bool = True,
    enable_thermal: bool = True,
    enable_solar: bool = True,
    enable_ext_heat: bool = True,
) -> dict[str, Any]:
    c_house = u_cal * tau_actual
    t_in = initial_temp if initial_temp is not None else (slots[0].get("indoor") or 18.0)
    step_h = 5.0 / 60.0
    last_out, last_p = 2.0, 1.5
    eff_sol = v320_pkg.price_planner.effective_window_solar_wm2
    RoomReading = v320_pkg.external_heat.RoomSourceReading
    AuxReading = v320_pkg.external_heat.AuxApplianceReading

    if variant == "pi":
        pi_ctrl = v320_pkg.control.PIController()
        st = None
        pkg = v320_pkg
    elif variant == "beta2":
        st = HEPSState(
            pi=beta2_pkg.control.PIController(),
            thermal=beta2_pkg.thermal_model.ThermalModel(),
            ext_tracker=None,
        )
        pkg = beta2_pkg
        parsed = snaps_b2
    else:
        tm = initial_thermal if initial_thermal is not None else v320_pkg.thermal_model.ThermalModel()
        tm.set_prior_tau_hours(max(12.0, min(150.0, 20.0 * float(inertia_override or 2.0))))
        et = (
            initial_ext_tracker
            if initial_ext_tracker is not None
            else v320_pkg.external_heat.ExternalHeatTracker()
        )
        st = HEPSState(pi=v320_pkg.control.PIController(), thermal=tm, ext_tracker=et)
        pkg = v320_pkg
        if enable_solar or snaps_exp is None:
            parsed = snaps_exp
        else:
            parsed = {
                sid: [
                    v320_pkg.price_planner.PriceInterval(
                        start=iv.start,
                        end=iv.end,
                        price=iv.price,
                        outdoor_temp=iv.outdoor_temp,
                        solar_wm2=None,
                    )
                    for iv in arr
                ]
                for sid, arr in snaps_exp.items()
            }

    settings = pkg.settings
    planner = pkg.price_planner
    ramps = pkg.control_ramps
    kp, ki, kd = float(settings.PID_KP), float(settings.PID_KI), float(settings.PID_KD)
    i_clamp, o_clamp = float(settings.PID_INTEGRAL_CLAMP), float(settings.PID_OUTPUT_CLAMP)
    min_fake, max_fake = float(settings.MIN_FAKE_TEMP), float(settings.MAX_FAKE_TEMP)
    brake_delta = float(settings.BRAKE_DELTA_C)
    preheat_boost_max = float(settings.PREHEAT_BOOST_C)

    masonry_e = 0.0
    kak_e = 0.0
    tot_kwh = tot_sek = below_floor_h = below_1c_h = overheat_h = preheat_h = 0.0
    t_vals: list[float] = []
    i_vals: list[float] = []
    ext_was_on = False
    post_eps: list[dict[str, Any]] = []
    cur_ep: Optional[dict[str, Any]] = None
    frozen_flagged_slots = 0
    sparse_last_ts = int(slots[0]["ts"])
    sparse_last_t = t_in

    for idx, s in enumerate(slots):
        now = datetime.fromtimestamp(s["ts"], tz=timezone.utc)
        ldt = now.astimezone(TZ_STHLM)
        t_out = s["outdoor"] if s.get("outdoor") is not None else last_out
        last_out = t_out
        t_tgt = s["target"] if s.get("target") is not None else 18.0
        aggr = s["aggressiveness"] if s.get("aggressiveness") is not None else 3
        inertia = inertia_override if inertia_override is not None else (s.get("house_inertia") or 2.0)
        summer_thr = s["summer_threshold"] if s.get("summer_threshold") is not None else 15.0
        p_now = s["price_now"] if s.get("price_now") is not None else last_p
        last_p = p_now

        q_ext_thermal = 0.0
        room_sources_sim: list[tuple[str, str, float]] = []
        aux_sources_sim: list[tuple[str, str, float, str]] = []
        ext_firing_true = False
        sol_win = 0.0

        if ext_scenario == "ref_real_dist":
            kok_ex = (
                max(0.0, (s["aux_room1_temp"] - s["indoor"]))
                if (s.get("aux_room1_temp") is not None and s.get("indoor") is not None)
                else 0.0
            )
            if kok_ex >= 2.0:
                q_ext_thermal += 2.0
                room_sources_sim.append(("aux_room1", "Aux room 1", kok_ex))
                ext_firing_true = True
            if (s.get("lvp_power_w") or 0.0) >= 250.0 and s.get(
                "lvp_climate_state"
            ) not in ("off", "cool", "dry", "fan_only"):
                pw = float(s["lvp_power_w"])
                q_ext_thermal += (pw / 1000.0) * 3.0
                aux_sources_sim.append(("llvp_hall", "Hall LLVP", pw, "heat"))
                ext_firing_true = True
            elif 30.0 <= (s.get("lvp_power_w") or 0.0) < 200.0 and s.get("lvp_climate_state") == "off":
                aux_sources_sim.append(("llvp_hall", "Hall LLVP", float(s["lvp_power_w"]), "off"))
            if s.get("solar_wm2_obs") is not None:
                sol_win = eff_sol(s["solar_wm2_obs"], now, LAT_REF, LON_REF)
        elif ext_scenario == "braskamin":
            if (ldt.day % 3 == 0) and (17.5 <= ldt.hour + ldt.minute / 60.0 < 20.5):
                masonry_e += (3.0 - masonry_e * 0.8) * step_h
                ext_firing_true = True
            else:
                masonry_e = max(0.0, masonry_e * math.exp(-step_h / 1.0))
            q_ext_thermal = masonry_e * 1.1
            room_sources_sim.append(("braskamin", "Braskamin", q_ext_thermal * 1.8))
        elif ext_scenario == "kakelugn":
            firing = (ldt.day % 3 == 0) and (17.5 <= ldt.hour + ldt.minute / 60.0 < 19.5)
            if firing:
                masonry_e += 4.5 * step_h
                ext_firing_true = True
            release = masonry_e / 4.8
            masonry_e = max(0.0, masonry_e - release * step_h)
            q_ext_thermal = release + (0.6 if firing else 0.0)
            room_sources_sim.append(("kakelugn", "Kakelugn", q_ext_thermal * 2.3))
        elif ext_scenario == "llvp":
            if (ldt.day % 2 == 0) and (17 <= ldt.hour < 20):
                aux_sources_sim.append(("llvp_1", "Hall LLVP", 1300.0, "heat"))
                q_ext_thermal = 3.8
                ext_firing_true = True
            else:
                aux_sources_sim.append(("llvp_1", "Hall LLVP", 120.0, "off"))
        elif ext_scenario == "multi_5x":
            # Five simultaneous sources: Braskamin, Kakelugn, 2 LLVP, Solrum
            if (ldt.day % 4 == 1) and (18.0 <= ldt.hour + ldt.minute / 60.0 < 21.0):
                masonry_e += (2.8 - masonry_e * 0.8) * step_h
                ext_firing_true = True
            else:
                masonry_e = max(0.0, masonry_e * math.exp(-step_h / 1.0))
            q_br = masonry_e * 1.0

            fire_k = (ldt.day % 4 == 3) and (17.5 <= ldt.hour + ldt.minute / 60.0 < 19.5)
            if fire_k:
                kak_e += 4.2 * step_h
                ext_firing_true = True
            rel_k = kak_e / 4.8
            kak_e = max(0.0, kak_e - rel_k * step_h)
            q_kak = rel_k + (0.5 if fire_k else 0.0)

            llvp1_on = (ldt.day % 5 == 2) and (16 <= ldt.hour < 18)
            llvp2_on = (ldt.day % 6 == 0) and (19 <= ldt.hour < 21)
            q_l1 = 3.4 if llvp1_on else 0.0
            q_l2 = 2.6 if llvp2_on else 0.0
            if llvp1_on or llvp2_on:
                ext_firing_true = True

            sol_r_ex = max(0.0, (s.get("solar_wm2_obs") or 0.0) / 40.0)
            q_ext_thermal = q_br + q_kak + q_l1 + q_l2
            room_sources_sim.append(("src_braskamin", "Braskamin", q_br * 1.8))
            room_sources_sim.append(("src_kakelugn", "Kakelugn", q_kak * 2.3))
            room_sources_sim.append(("src_solrum", "Solrum", sol_r_ex))
            aux_sources_sim.append(("src_llvp_1", "LLVP Hall", 1250.0 if llvp1_on else 120.0, "heat" if llvp1_on else "off"))
            aux_sources_sim.append(("src_llvp_2", "LLVP Källare", 950.0 if llvp2_on else 110.0, "heat" if llvp2_on else "off"))
        elif s.get("sol_true_win") is not None:
            sol_win = float(s["sol_true_win"])
        elif s.get("solar_wm2_obs") is not None and live_solar:
            sol_win = eff_sol(s["solar_wm2_obs"], now, LAT_REF, LON_REF)

        q_solar = u_cal * (SOLAR_GAIN_C_PER_100WM2 * sol_win / 100.0) if sol_win > 0 else 0.0
        indoor_obs = round(t_in / quantize_c) * quantize_c if quantize_c else t_in
        max_room_ex = max((ex for _, _, ex in room_sources_sim), default=0.0)

        if variant == "pi":
            res = pi_ctrl.compute(
                t_tgt,
                indoor_obs,
                t_out,
                1.0,
                now,
                braking_active=False,
                kp=kp,
                ki=ki,
                integral_clamp=i_clamp,
                output_clamp=o_clamp,
            )
            fake = max(min_fake, min(max_fake, t_out - (-res.offset)))
            i_term = res.i_term
        else:
            ivs = (
                s["intervals"]
                if "intervals" in s
                else (parsed[s["price_snap_id"]] if s.get("price_snap_id") is not None else [])
            )
            if st.preheat_block_end is not None and now >= st.preheat_block_end:
                st.preheat_block_start = None
                st.preheat_block_end = None
                st.preheat_used_minutes = 0.0
                st.preheat_budget_last_t = None
            elif st.preheat_budget_last_t is not None and st.preheat_block_start is not None:
                st.preheat_used_minutes += min(
                    max(0.0, (now - st.preheat_budget_last_t).total_seconds() / 60.0),
                    15.0,
                )
            preheat_used = (
                (st.preheat_block_start, st.preheat_block_end, st.preheat_used_minutes)
                if st.preheat_block_start is not None
                else None
            )

            tau_prior = max(15.0, min(100.0, 20.0 * float(inertia)))
            tau_active = tau_prior
            heps_thermal_active = False
            ext_act = False
            ext_ah = False
            ext_inh = False
            ext_gain = 0.0
            ext_rem = 0.0

            base_ramp_in = max(
                settings.RAMP_MIN_MINUTES,
                min(settings.RAMP_MAX_MINUTES, float(inertia) * settings.RAMP_SCALE),
            )
            ramp_in, ramp_out = (
                base_ramp_in,
                max(settings.RAMP_MIN_MINUTES, base_ramp_in * settings.RAMP_OUT_FACTOR),
            )

            if variant == "v320":
                m = st.thermal
                m.set_prior_tau_hours(max(12.0, min(150.0, 20.0 * float(inertia))))
                tau_learned = m.tau_learned_hours
                if enable_thermal and m.tau_valid and tau_learned is not None:
                    heps_thermal_active = True
                    unc = m.tau_uncertainty_pct or 0.0
                    sess_frac = min(1.0, m.clean_session_count / 6.0)
                    w = min(0.85, max(0.20, sess_frac * max(0.25, 1.0 - unc / 120.0)))
                    tau_active = (1.0 - w) * tau_prior + w * tau_learned
                    ramp_in = max(
                        settings.RAMP_MIN_MINUTES,
                        min(settings.RAMP_MAX_MINUTES, (tau_active / 20.0) * settings.RAMP_SCALE),
                    )
                    ramp_out = max(
                        settings.RAMP_MIN_MINUTES, ramp_in * settings.RAMP_OUT_FACTOR
                    )

                rooms = []
                aux = []
                if tier == "tier2":
                    for sid, sname, ex in room_sources_sim:
                        drop_out = (
                            dropout_mid_fire
                            and (ldt.day in (11, 17, 23))
                            and (ldt.hour == 18)
                        )
                        rooms.append(
                            RoomReading(
                                source_id=sid,
                                source_name=sname,
                                temp_c=None if drop_out else (indoor_obs + ex),
                                age_seconds=600.0 if drop_out else 30.0,
                                unchanged_seconds=30.0,
                                valid=not drop_out,
                                source_kind="fireplace",
                            )
                        )
                    if inject_frozen_sensor:
                        rooms.append(
                            RoomReading(
                                source_id="sensor.aux_room2_frozen_temp",
                                source_name="Aux room 2 frozen",
                                temp_c=22.5,
                                age_seconds=3600.0,
                                unchanged_seconds=86400.0,
                                valid=True,
                                source_kind="fireplace",
                            )
                        )
                    if sparse_6h_trv:
                        if (s["ts"] - sparse_last_ts) >= 6 * 3600:
                            sparse_last_ts = int(s["ts"])
                            sparse_last_t = indoor_obs + max_room_ex
                        age_trv = float(s["ts"] - sparse_last_ts)
                        rooms.append(
                            RoomReading(
                                source_id="sensor.trv_sparse",
                                source_name="Sparse TRV",
                                temp_c=sparse_last_t,
                                age_seconds=age_trv,
                                unchanged_seconds=age_trv,
                                valid=True,
                                source_kind="fireplace",
                            )
                        )
                    for sid, sname, pw, cstate in aux_sources_sim:
                        aux.append(
                            AuxReading(
                                source_id=sid,
                                source_name=sname,
                                power_w=pw,
                                climate_state=cstate,
                                hvac_action=("heating" if cstate == "heat" else "off"),
                                age_seconds=30.0,
                                power_age_seconds=30.0,
                                climate_age_seconds=30.0,
                                valid=True,
                                source_kind="aux_heatpump",
                            )
                        )
                ext_st = st.ext_tracker.update(
                    now, indoor_obs, room_sources=rooms, aux_sources=aux
                )
                ext_act = ext_st.active
                ext_ah = ext_st.afterheat
                ext_inh = ext_st.learning_inhibited
                ext_gain, ext_rem = (
                    ext_st.estimated_gain_c,
                    ext_st.estimated_remaining_hours,
                )
                if ext_st.sensor_health.get("sensor.aux_room2_frozen_temp") == "frozen":
                    frozen_flagged_slots += 1

            step_kw: dict[str, Any] = dict(
                target_temp=t_tgt,
                outdoor_now=t_out,
                summer_threshold=summer_thr,
                house_inertia=inertia,
                aggressiveness=aggr,
                price_scale=1.0,
                preheat_enabled=preheat,
                weather_available=s.get("weather_available", True),
                preheat_on_missing_forecast=settings.PREHEAT_ON_MISSING_FORECAST,
                preheat_used=preheat_used,
                currently_braking=st.actively_braking,
            )
            if variant == "v320":
                step_kw.update(
                    tau_hours_override=(tau_active if heps_thermal_active else None),
                    solar_gain_c_per_100wm2=(SOLAR_GAIN_C_PER_100WM2 if enable_solar else 0.0),
                    external_heat_active=(ext_act if enable_ext_heat else False),
                    external_heat_gain_c=(ext_gain if enable_ext_heat else 0.0),
                    external_heat_remaining_hours=(ext_rem if enable_ext_heat else 0.0),
                )
            decision = planner.plan_heps_step(ivs, now, **step_kw)

            comfort_floor = t_tgt - settings.COMFORT_FLOOR_BY_AGGRESSIVENESS[aggr]
            band = max(0.1, t_tgt - comfort_floor)
            comfort_factor = max(0.0, min(1.0, (indoor_obs - comfort_floor) / band))
            headroom = settings.PREHEAT_HEADROOM_BY_AGGRESSIVENESS[aggr]
            headroom_factor = (
                0.0
                if headroom <= 0.0
                else (
                    1.0
                    if indoor_obs <= t_tgt
                    else max(0.0, min(1.0, (t_tgt + headroom - indoor_obs) / headroom))
                )
            )

            prev_app = st.heps_applied
            brake_blocked = indoor_obs <= comfort_floor
            preheat_blocked = (not preheat) or (headroom_factor <= 0.0)
            if st.heps_applied > 0.0 and brake_blocked:
                st.heps_applied = 0.0
            elif st.heps_applied < 0.0 and preheat_blocked:
                st.heps_applied = 0.0

            direct_clear = False
            tgt_s = 0.0
            if decision.desired_strength > 0.0:
                if brake_blocked:
                    direct_clear = True
                else:
                    tgt_s = decision.desired_strength * comfort_factor
            elif decision.desired_strength < 0.0:
                if preheat_blocked:
                    direct_clear = True
                else:
                    tgt_s = decision.desired_strength * headroom_factor
            elif (prev_app > 0.0 and brake_blocked) or (
                prev_app < 0.0 and preheat_blocked
            ):
                direct_clear = True

            if direct_clear:
                st.clear_heps()
            else:
                st.heps_applied, st.heps_last_t = ramps.slew_rate_step(
                    st.heps_applied,
                    tgt_s,
                    st.heps_last_t,
                    now,
                    ramp_in,
                    ramp_out,
                    max_dt_seconds=ramps.HEPS_SLEW_MAX_DT_SECONDS,
                )
                if (st.heps_applied > 0.0 and brake_blocked) or (
                    st.heps_applied < 0.0 and preheat_blocked
                ):
                    st.clear_heps()

            if st.had_preheat and st.heps_applied > 0.0 and indoor_obs < t_tgt:
                st.pi.clear_negative_integral()
                st.had_preheat = False

            brake_temp = min(max_fake, max(min_fake, t_out + brake_delta))

            def apply_ov(app: float, dem: float, fk0: float) -> float:
                if app > 0.0 and brake_temp > fk0:
                    fk = fk0 + (brake_temp - fk0) * app
                elif app < 0.0:
                    pb = max(0.0, preheat_boost_max * (-app) - 0.5 * max(0.0, dem))
                    fk = t_out - (dem + pb)
                else:
                    fk = fk0
                return max(min_fake, min(max_fake, fk))

            pi_b = dict(
                kp=kp, ki=ki, kd=kd, integral_clamp=i_clamp, output_clamp=o_clamp
            )
            prev_r = st.pi.preview(t_tgt, indoor_obs, t_out, 1.0, now, **pi_b)
            prev_fk = max(min_fake, min(max_fake, t_out - (-prev_r.offset)))
            will_off = (
                abs(apply_ov(st.heps_applied, -prev_r.offset, prev_fk) - prev_fk) > 1e-4
            )

            pi_k = dict(pi_b)
            if variant == "v320":
                pi_k["neg_unwind_gain"] = neg_unwind_gain if enable_ext_heat else 1.0
                trig = ext_act if clamp_mode == "active_only" else ext_inh
                pi_k["neg_integral_clamp"] = (
                    neg_integral_clamp if (enable_ext_heat and trig) else None
                )
            pi_res = st.pi.compute(
                t_tgt, indoor_obs, t_out, 1.0, now, braking_active=will_off, **pi_k
            )
            pi_dem = -pi_res.offset
            pi_fk = max(min_fake, min(max_fake, t_out - pi_dem))
            fake = apply_ov(st.heps_applied, pi_dem, pi_fk)
            i_term = pi_res.i_term
            off_c = fake - pi_fk

            if st.heps_applied > 0.0 and off_c > 1e-4:
                mode = "braking"
            elif st.heps_applied < 0.0 and off_c < -1e-4:
                mode = "preheating"
                preheat_h += step_h
            else:
                mode = "normal"

            st.actively_braking = (
                decision.action == "braking"
                and mode == "braking"
                and st.heps_applied > 0.0
            )

            if mode == "preheating":
                st.had_preheat = True
                if (
                    decision.preheat_block_start is not None
                    and decision.preheat_block_end is not None
                ):
                    if (
                        st.preheat_block_start is not None
                        and st.preheat_block_end is not None
                        and planner.blocks_overlap(
                            st.preheat_block_start,
                            st.preheat_block_end,
                            decision.preheat_block_start,
                            decision.preheat_block_end,
                        )
                    ):
                        st.preheat_block_start = min(
                            st.preheat_block_start, decision.preheat_block_start
                        )
                        st.preheat_block_end = max(
                            st.preheat_block_end, decision.preheat_block_end
                        )
                    else:
                        st.preheat_block_start = decision.preheat_block_start
                        st.preheat_block_end = decision.preheat_block_end
                        st.preheat_used_minutes = 0.0
                st.preheat_budget_last_t = now
            else:
                st.preheat_budget_last_t = None
                if (
                    st.had_preheat
                    and mode == "normal"
                    and indoor_obs < t_tgt
                    and i_term >= 0.0
                ):
                    st.had_preheat = False

        fake_wire = round(fake * 2.0) / 2.0
        q_nom = max(0.0, u_cal * (t_tgt - t_out))
        q_hp = max(0.0, min(10.0, u_cal * (t_tgt - fake_wire)))
        if stuck_compressor and q_hp < 0.25:
            q_hp = 0.0
        dt_sup = max(-5.0, (q_hp - q_nom) / u_cal * 0.6)
        cop = max(1.8, COP_NOMINAL * (1.0 - 0.025 * dt_sup))
        p_el = q_hp / cop
        if stuck_compressor and p_el < 0.11:
            p_el = 0.11

        if variant != "pi" and not frozen_thermal:
            st.thermal.record_temp(now, indoor_obs)
            learn_act = (
                mode == "braking"
                and st.heps_applied >= 0.55
                and t_out <= summer_thr - 2.0
                and indoor_obs - t_out >= 2.0
            )
            sens_temps = (
                {"living": indoor_obs + max_room_ex, "upper": indoor_obs}
                if (tier in ("tier1", "tier2") and max_room_ex > 0.2)
                else None
            )
            sol_in = (
                eff_sol(s["solar_wm2_obs"], now, LAT_REF, LON_REF)
                if (tier == "tier2" and s.get("solar_wm2_obs") is not None and live_solar)
                else (sol_win if (s.get("sol_true_win") is not None and live_solar) else None)
            )
            sh_kw = p_el if (variant == "v320" and pass_sh_power) else None
            comp_arg = True if stuck_compressor else (p_el >= 0.25)

            if not learn_act:
                if st.thermal.validation_session_active:
                    st.thermal.end_validation_session(now, indoor_obs)
            else:
                if not st.was_learning_active:
                    st.thermal.reset_temp_history(now, indoor_obs)
                if not st.thermal.validation_session_active:
                    if variant == "v320":
                        st.thermal.start_validation_session(
                            now,
                            indoor_obs,
                            t_out,
                            sensor_temps=sens_temps,
                            target_temp=t_tgt,
                            fake_temp=fake,
                            solar_wm2=sol_in,
                            sh_power_kw=sh_kw,
                            compressor_on=comp_arg,
                            external_heat_observed=ext_act,
                            external_afterheat_observed=(ext_ah and ext_inh),
                        )
                    else:
                        st.thermal.start_validation_session(now, indoor_obs, t_out)
                else:
                    if variant == "v320":
                        st.thermal.update_validation_session(
                            now,
                            indoor_obs,
                            t_out,
                            sensor_temps=sens_temps,
                            target_temp=t_tgt,
                            fake_temp=fake,
                            solar_wm2=sol_in,
                            sh_power_kw=sh_kw,
                            compressor_on=comp_arg,
                            external_heat_observed=ext_act,
                            external_afterheat_observed=(ext_ah and ext_inh),
                        )
                    else:
                        st.thermal.update_validation_session(now, indoor_obs, t_out)
                if variant == "v320":
                    st.thermal.collect_braking_sample(
                        indoor_obs,
                        t_out,
                        target_temp=t_tgt,
                        fake_temp=fake,
                        sh_power_kw=sh_kw,
                        compressor_on=comp_arg,
                    )
                else:
                    st.thermal.collect_braking_sample(indoor_obs, t_out)
            st.was_learning_active = learn_act
            if mode == "braking":
                st.was_braking_last_cycle = True
            elif st.was_braking_last_cycle and st.heps_applied <= 0.0:
                if st.thermal.should_refit():
                    st.thermal.fit()
                st.was_braking_last_cycle = False

        t_in += (
            (q_hp + q_ext_thermal + q_solar - u_cal * (t_in - t_out))
            * step_h
            / c_house
        )

        tot_kwh += p_el * step_h
        tot_sek += p_el * step_h * p_now
        t_vals.append(t_in)
        i_vals.append(i_term)

        floor = t_tgt - settings.COMFORT_FLOOR_BY_AGGRESSIVENESS[aggr]
        if t_in < floor:
            below_floor_h += step_h
        if t_in < t_tgt - 1.0:
            below_1c_h += step_h
        if t_in > t_tgt + 1.0:
            overheat_h += step_h

        if ext_was_on and not ext_firing_true:
            cur_ep = {
                "start_idx": idx,
                "min_t": t_in,
                "deg_below_03": 0.0,
                "rec_min": None,
                "unw_min": None,
            }
        elif cur_ep is not None:
            em = (idx - cur_ep["start_idx"] + 1) * 5
            cur_ep["min_t"] = min(cur_ep["min_t"], t_in)
            if t_in < t_tgt - 0.3:
                cur_ep["deg_below_03"] += (t_tgt - 0.3 - t_in) * step_h
            if cur_ep["unw_min"] is None and i_term >= -0.01:
                cur_ep["unw_min"] = em
            if (
                cur_ep["rec_min"] is None
                and cur_ep["min_t"] < t_tgt - 0.1
                and t_in >= t_tgt - 0.1
                and em > 30
            ):
                cur_ep["rec_min"] = em
            if em >= 600 or ext_firing_true:
                post_eps.append(cur_ep)
                cur_ep = None
        ext_was_on = ext_firing_true

    if cur_ep is not None:
        post_eps.append(cur_ep)

    t_end_tgt = slots[-1]["target"] if slots[-1].get("target") is not None else 18.0
    adj_sek = tot_sek + (c_house * (t_end_tgt - t_in) / COP_NOMINAL) * mean_p
    out: dict[str, Any] = {
        "kwh": round(tot_kwh, 2),
        "adj_sek": round(adj_sek, 2),
        "min_t": round(min(t_vals), 2),
        "mean_t": round(sum(t_vals) / len(t_vals), 2),
        "below_floor_h": round(below_floor_h, 2),
        "below_1c_h": round(below_1c_h, 2),
        "overheat_h": round(overheat_h, 2),
        "preheat_h": round(preheat_h, 2),
        "min_i_term": round(min(i_vals), 2),
        "frozen_flagged_slots": frozen_flagged_slots,
    }
    if st is not None:
        tm = st.thermal
        out.update(
            {
                "tau_learned": round(tm.tau_learned_hours, 1)
                if getattr(tm, "tau_learned_hours", None)
                else None,
                "tau_iqr": [
                    round(tm.tau_iqr_low_hours, 1)
                    if getattr(tm, "tau_iqr_low_hours", None)
                    else None,
                    round(tm.tau_iqr_high_hours, 1)
                    if getattr(tm, "tau_iqr_high_hours", None)
                    else None,
                ],
                "tau_unc_pct": getattr(tm, "tau_uncertainty_pct", None),
                "tau_basis": getattr(tm, "tau_basis", None),
                "tau_at_bound": getattr(tm, "tau_at_bound", None),
                "oos_sessions": getattr(tm, "clean_oos_validated_sessions", None),
                "oos_mae_c": round(tm.clean_oos_mae_c, 3)
                if getattr(tm, "clean_oos_mae_c", None) is not None
                else None,
                "oos_prior_mae_c": round(tm.clean_oos_prior_mae_c, 3)
                if getattr(tm, "clean_oos_prior_mae_c", None) is not None
                else None,
                "tau_valid": getattr(tm, "tau_valid", None),
                "clean_sessions": getattr(tm, "clean_session_count", None),
                "ext_rejections": getattr(tm, "external_heat_rejections", None),
                "ext_profiles": st.ext_tracker.export_profiles()
                if st.ext_tracker
                else {},
                "_thermal_obj": tm,
                "_ext_obj": st.ext_tracker,
            }
        )
    if post_eps:
        recs = [e["rec_min"] for e in post_eps if e["rec_min"] is not None]
        unws = [e["unw_min"] for e in post_eps if e["unw_min"] is not None]
        out["post_ext"] = {
            "episodes": len(post_eps),
            "mean_unwind_min": round(sum(unws) / len(unws), 1) if unws else None,
            "mean_recovery_min": round(sum(recs) / len(recs), 1) if recs else None,
            "min_t_after": round(min(e["min_t"] for e in post_eps), 2),
            "deg_h_below_03": round(sum(e["deg_below_03"] for e in post_eps), 3),
        }
    return out


# ══════════════════════════════════════════════════════════════════════════════
# BENCHMARK 7: Real PumpSteerSensor Resource & HA Recorder Audit (0 / 5 / 20)
# ══════════════════════════════════════════════════════════════════════════════
def run_bm7_resource_benchmark(slots: list[dict[str, Any]], raw_snaps: list[dict[str, Any]]) -> dict[str, Any]:
    # Load test harness HA stubs cleanly in a fresh setup for PumpSteerSensor
    tests_dir = str(V320_REPO / "tests")
    repo_dir = str(V320_REPO)
    for p in (repo_dir, tests_dir):
        if p not in sys.path:
            sys.path.insert(0, p)

    # Clear minimal stubs if loaded without ha_test_stubs extras (recorder, entity_registry, etc.)
    for k in list(sys.modules):
        if k.startswith("homeassistant") or k == "voluptuous" or k == "numpy" or k.startswith("custom_components"):
            sys.modules.pop(k, None)

    import ha_test_stubs  # noqa: F401
    import homeassistant.util.dt as ha_dt
    from custom_components.pumpsteer.const import (
        CONF_EXTERNAL_HEAT_SOURCES,
        CONTROL_STRATEGY_OPTION,
        HEPS_EXTERNAL_HEAT_CONTROL_OPTION,
        HEPS_SOLAR_PLANNING_OPTION,
        HEPS_THERMAL_COUPLING_OPTION,
        STRATEGY_BASE,
        STRATEGY_HEPS,
    )
    from custom_components.pumpsteer.sensor import PumpSteerSensor

    def _bench_profile(
        name: str,
        strategy: str,
        ext_count: int,
        step_slots: list[dict[str, Any]],
        cadence_minutes: int = 5,
        optins_enabled: bool = False,
    ) -> dict[str, Any]:
        clock = [datetime.fromtimestamp(step_slots[0]["ts"], tz=timezone.utc)]
        old_now = ha_dt.now
        ha_dt.now = lambda: clock[0]
        try:
            ext_sources = []
            room_n = min(12, ext_count) if ext_count >= 15 else (max(0, ext_count - 1) if ext_count >= 2 else ext_count)
            aux_n = max(0, ext_count - room_n)
            states: dict[str, Any] = {
                "sensor.indoor": types.SimpleNamespace(state="18.5", attributes={"unit_of_measurement": "°C"}, last_reported=clock[0], last_updated=clock[0], last_changed=clock[0]),
                "sensor.outdoor": types.SimpleNamespace(state="1.0", attributes={"unit_of_measurement": "°C"}, last_reported=clock[0], last_updated=clock[0], last_changed=clock[0]),
                "sensor.price": types.SimpleNamespace(state="1.2", attributes={"raw_today": [], "raw_tomorrow": [], "unit_of_measurement": "SEK/kWh"}, last_reported=clock[0], last_updated=clock[0], last_changed=clock[0]),
            }
            for i in range(1, room_n + 1):
                eid = f"sensor.ext_room_{i}"
                states[eid] = types.SimpleNamespace(state="19.2", attributes={"unit_of_measurement": "°C"}, last_reported=clock[0], last_updated=clock[0], last_changed=clock[0])
                ext_sources.append({"id": f"r_{i}", "name": f"Rum {i}", "kind": "fireplace", "temp_entity": eid})
            for i in range(1, aux_n + 1):
                peid = f"sensor.ext_pwr_{i}"
                ceid = f"climate.ext_cli_{i}"
                states[peid] = types.SimpleNamespace(state="120.0", attributes={"unit_of_measurement": "W"}, last_reported=clock[0], last_updated=clock[0], last_changed=clock[0])
                states[ceid] = types.SimpleNamespace(state="off", attributes={"hvac_action": "off"}, last_reported=clock[0], last_updated=clock[0], last_changed=clock[0])
                ext_sources.append({"id": f"a_{i}", "name": f"LLVP {i}", "kind": "aux_heatpump", "power_entity": peid, "climate_entity": ceid})

            entry = types.SimpleNamespace(
                entry_id="bench_entry",
                title="Reference House Bench",
                data={
                    "indoor_temp_entity": "sensor.indoor",
                    "real_outdoor_entity": "sensor.outdoor",
                    "electricity_price_entity": "sensor.price",
                },
                options={
                    CONTROL_STRATEGY_OPTION: strategy,
                    "aggressiveness": 3,
                    "target_temperature": 18.0,
                    "summer_threshold": 15.0,
                    "house_inertia": 2.0,
                    **(
                        {
                            HEPS_THERMAL_COUPLING_OPTION: True,
                            HEPS_SOLAR_PLANNING_OPTION: True,
                            HEPS_EXTERNAL_HEAT_CONTROL_OPTION: True,
                        }
                        if optins_enabled
                        else {}
                    ),
                    **({CONF_EXTERNAL_HEAT_SOURCES: ext_sources} if ext_sources else {}),
                },
            )

            class _States:
                def get(self, eid):
                    return states.get(eid)

            hass = types.SimpleNamespace(
                states=_States(),
                is_running=True,
                config=types.SimpleNamespace(latitude=LAT_REF, longitude=LON_REF),
                config_entries=types.SimpleNamespace(),
            )
            sensor = PumpSteerSensor(hass, entry)

            async def _no_push(*a, **kw):
                return None

            sensor._push_validated_temperature = _no_push
            sensor._send_savings_sample = lambda *a, **kw: None
            sensor._forecast_temps = lambda: _coro([1.0] * 24)

            async def _coro(v):
                return v

            # Build real PriceIntervals once per snap_id
            from custom_components.pumpsteer.price_planner import PriceInterval

            parsed_ivs: dict[int, list[PriceInterval]] = {}
            for sid, snap in enumerate(raw_snaps):
                arr = []
                for it in list(snap.get("raw_today") or []) + list(snap.get("raw_tomorrow") or []):
                    try:
                        s_d = datetime.fromisoformat(str(it["start"])).astimezone(timezone.utc)
                        e_d = datetime.fromisoformat(str(it["end"])).astimezone(timezone.utc)
                        arr.append(PriceInterval(start=s_d, end=e_d, price=float(it["value"]), outdoor_temp=1.0))
                    except Exception:
                        pass
                parsed_ivs[sid] = arr

            async def _snap_prices(cfg, now_dt):
                s = step_slots[cur_slot_idx[0]]
                ivs = parsed_ivs.get(s.get("price_snap_id") or 0, [])
                if ivs:
                    sensor._current_price = ivs[0].price
                    sensor._current_price_unit = "SEK/kWh"
                    sensor._price_reference = sum(x.price for x in ivs) / len(ivs)
                    if sensor._control_strategy == STRATEGY_HEPS:
                        sensor._heps_intervals = ivs
                    prices = [x.price for x in ivs]
                    return prices, ["normal"] * len(prices), 15, 0
                sensor._current_price = 1.2
                sensor._price_reference = 1.2
                return [1.2] * 24, ["normal"] * 24, 60, 0

            sensor._get_prices = _snap_prices
            cur_slot_idx = [0]

            def _drive_tick(idx: int, tick_dt: datetime) -> None:
                s = step_slots[idx]
                clock[0] = tick_dt
                states["sensor.indoor"].state = str(s.get("indoor") or 18.5)
                states["sensor.outdoor"].state = str(s.get("outdoor") if s.get("outdoor") is not None else 1.0)
                # Periodically stimulate 1 room + 1 aux source so ExtTracker runs active+afterheat+profile work
                for j in range(1, room_n + 1):
                    eid = f"sensor.ext_room_{j}"
                    delta = 2.8 if (j == 1 and idx % 96 < 12) else 0.2
                    states[eid].state = f"{18.5 + delta:.2f}"
                    states[eid].last_changed = clock[0]
                for j in range(1, aux_n + 1):
                    peid = f"sensor.ext_pwr_{j}"
                    ceid = f"climate.ext_cli_{j}"
                    on_phase = j == 1 and 20 <= (idx % 96) < 32
                    states[peid].state = "1100" if on_phase else "120"
                    states[ceid].state = "heat" if on_phase else "off"
                    states[ceid].attributes["hvac_action"] = "heating" if on_phase else "off"
                for st_obj in states.values():
                    st_obj.last_reported = clock[0]
                    st_obj.last_updated = clock[0]

            async def _run_phase_a_cpu():
                # Warmup 3 ticks before CPU timing
                for wi in range(3):
                    cur_slot_idx[0] = wi
                    clock[0] = datetime.fromtimestamp(step_slots[wi]["ts"], tz=timezone.utc)
                    for st_obj in states.values():
                        st_obj.last_reported = clock[0]
                        st_obj.last_updated = clock[0]
                        st_obj.last_changed = clock[0]
                    await sensor.async_update()

                timings: list[float] = []
                n_total = len(step_slots) if cadence_minutes == 5 else min(288, len(step_slots))
                sub_ticks = 1 if cadence_minutes == 5 else 5
                for idx in range(3, n_total):
                    cur_slot_idx[0] = idx
                    base_dt = datetime.fromtimestamp(step_slots[idx]["ts"], tz=timezone.utc)
                    for sub in range(sub_ticks):
                        _drive_tick(idx, base_dt + timedelta(minutes=sub))
                        t0_p = time.perf_counter()
                        await sensor.async_update()
                        timings.append((time.perf_counter() - t0_p) * 1000.0)
                return timings

            # Phase A: unperturbed CPU timing + Recorder / Restore payload sizes
            timings_ms = asyncio.run(_run_phase_a_cpu())

            attrs = dict(sensor.extra_state_attributes or {})
            unrec = getattr(sensor, "_unrecorded_attributes", frozenset())
            recorded_attrs = {k: v for k, v in attrs.items() if k not in unrec}
            restore_dict = sensor.extra_restore_state_data.as_dict()

            # Phase B: steady-state tracemalloc RAM leak check (288 ticks = 24h)
            async def _run_phase_b_ram():
                base_ram_dt = clock[0]
                ram_ticks = min(288, max(24, len(step_slots) - 3))
                tracemalloc.start()
                try:
                    m_start, _ = tracemalloc.get_traced_memory()
                    for k_tick in range(ram_ticks):
                        idx = 3 + (k_tick % max(1, len(step_slots) - 3))
                        cur_slot_idx[0] = idx
                        _drive_tick(idx, base_ram_dt + timedelta(minutes=cadence_minutes * (k_tick + 1)))
                        await sensor.async_update()
                    m_end, m_peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                return m_start, m_end, m_peak

            mem_start, mem_end, mem_peak = asyncio.run(_run_phase_b_ram())

            timings_ms.sort()
            nt = len(timings_ms)
            res_row = {
                "profile": name,
                "strategy": strategy,
                "optins_enabled": optins_enabled,
                "ext_sources": ext_count,
                "cadence_min": cadence_minutes,
                "ticks_measured": nt,
                "mean_ms_per_tick": round(sum(timings_ms) / nt, 3),
                "p95_ms_per_tick": round(timings_ms[int(0.95 * nt)], 3),
                "p99_ms_per_tick": round(timings_ms[int(0.99 * nt)], 3),
                "ram_delta_kib": round((mem_end - mem_start) / 1024.0, 1),
                "ram_peak_kib": round(mem_peak / 1024.0, 1),
                "total_attrs_bytes": len(json.dumps(attrs, default=str)),
                "recorded_attrs_bytes": len(json.dumps(recorded_attrs, default=str)),
                "restore_data_bytes": len(json.dumps(restore_dict, default=str)),
                "recorded_keys_count": len(recorded_attrs),
                "has_profiles_in_attrs": "external_heat_profiles_json" in attrs,
                "health_is_unrecorded": "external_heat_sensor_health" in unrec,
            }
            print(
                f"  [BM7] {name}: mean={res_row['mean_ms_per_tick']:.3f}ms "
                f"p95={res_row['p95_ms_per_tick']:.3f}ms p99={res_row['p99_ms_per_tick']:.3f}ms "
                f"ramDelta={res_row['ram_delta_kib']:+.1f}KiB recBytes={res_row['recorded_attrs_bytes']}B",
                flush=True,
            )
            return res_row
        finally:
            ha_dt.now = old_now

    results = [
        _bench_profile("base_0_sources_5min_30d", STRATEGY_BASE, 0, slots, 5, optins_enabled=False),
        _bench_profile("heps_tier0_default_optins_5min_30d", STRATEGY_HEPS, 0, slots, 5, optins_enabled=False),
        _bench_profile("heps_tier0_optins_on_5min_30d", STRATEGY_HEPS, 0, slots, 5, optins_enabled=True),
        _bench_profile("heps_tier0_optins_on_1min_24h", STRATEGY_HEPS, 0, slots, 1, optins_enabled=True),
        _bench_profile("heps_tier2_5_sources_5min_30d", STRATEGY_HEPS, 5, slots, 5, optins_enabled=True),
        _bench_profile("heps_heavy_20_sources_5min_30d", STRATEGY_HEPS, 20, slots, 5, optins_enabled=True),
        _bench_profile("heps_heavy_20_sources_1min_24h", STRATEGY_HEPS, 20, slots, 1, optins_enabled=True),
    ]
    return {"profiles": results}


def clean_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if not k.startswith("_")}


def main() -> None:
    raw = json.loads(DATA_FULL.read_text(encoding="utf-8"))
    slots = raw["slots"]
    key_map = json.loads(os.environ.get("PUMPSTEER_KEY_MAP", "{}") or "{}")
    if key_map:
        slots = [{key_map.get(k, k): v for k, v in row.items()} for row in slots]
    snaps = raw["price_snapshots"]

    if "--only-bm7" in sys.argv[1:]:
        out_path = HERE / "v320_verification_results.json"
        res = json.loads(out_path.read_text(encoding="utf-8"))
        print("Running BM 7 only (real PumpSteerSensor CPU, RAM, and HA Recorder audit)...", flush=True)
        bm7 = run_bm7_resource_benchmark(slots, snaps)
        res["bm7_resource_and_recorder_audit"] = bm7
        out_path.write_text(json.dumps(res, indent=2), encoding="utf-8")
        print("\n=== BM7: RESOURCE & RECORDER BENCHMARK ===")
        for row in bm7["profiles"]:
            print(f"  {row['profile']:32s}: mean={row['mean_ms_per_tick']:5.3f}ms p95={row['p95_ms_per_tick']:5.3f}ms p99={row['p99_ms_per_tick']:6.3f}ms peakRAM={row['ram_peak_kib']:6.1f}KiB recBytes={row['recorded_attrs_bytes']:5d}B totAttrs={row['total_attrs_bytes']:5d}B restore={row['restore_data_bytes']:5d}B")
        return

    beta2_pkg = load_pkg(BETA2_REPO, "beta2", with_external=False)
    v320_pkg = load_pkg(V320_REPO, "v320", with_external=True)

    snaps_b2 = parse_snapshots(snaps, beta2_pkg.price_planner.PriceInterval)
    snaps_v320 = parse_snapshots(
        snaps,
        v320_pkg.price_planner.PriceInterval,
        attach_solar_fn=make_solar_fn(v320_pkg.price_planner, cloud_default=80.0),
    )

    valid_sh = [s for s in slots if s.get("outdoor") is not None and s.get("indoor") is not None]
    u_cal = (sum(s["sh_kwh"] for s in valid_sh) * COP_NOMINAL) / sum(
        max(0.0, (s["indoor"] - s["outdoor"])) * (5.0 / 60.0) for s in valid_sh
    )
    prices_obs = [s["price_now"] for s in slots if s.get("price_now") is not None]
    mean_p = sum(prices_obs) / len(prices_obs)

    print("Running BM 0 (beta.2 fixes, 30d upgrade parity, Codex aux counterexamples)...", flush=True)
    bm0 = run_bm0_review_checks(beta2_pkg, v320_pkg, slots, snaps)

    print("Running BM 1 (real Reference House audit + 22->40 GT reconciliation)...", flush=True)
    bm1 = run_bm1_reference_audit(v320_pkg, slots)

    print("Running BM 2 (causal train/test splits + rolling 10d splits)...", flush=True)
    split_ts = datetime(2026, 11, 23, 0, 0, tzinfo=TZ_STHLM).timestamp()
    t1_ts = datetime(2026, 11, 18, 0, 0, tzinfo=TZ_STHLM).timestamp()
    t2_ts = datetime(2026, 11, 28, 0, 0, tzinfo=TZ_STHLM).timestamp()
    slots_h1 = [s for s in slots if s["ts"] < split_ts]
    slots_h2 = [s for s in slots if s["ts"] >= split_ts]
    slots_d1_10 = [s for s in slots if s["ts"] < t1_ts]
    slots_d11_20 = [s for s in slots if t1_ts <= s["ts"] < t2_ts]
    slots_d21_30 = [s for s in slots if s["ts"] >= t2_ts]

    bm2: dict[str, Any] = {}
    for s_name, tr_sl, te_sl in (
        ("splitA_D1_15_to_D16_30", slots_h1, slots_h2),
        ("splitB_D16_30_to_D1_15", slots_h2, slots_h1),
        ("rolling_D1_10_to_D11_20", slots_d1_10, slots_d11_20),
        ("rolling_D11_20_to_D21_30", slots_d11_20, slots_d21_30),
    ):
        bm2[s_name] = {}
        m_tr = sum(x["price_now"] for x in tr_sl if x.get("price_now") is not None) / len(tr_sl)
        m_te = sum(x["price_now"] for x in te_sl if x.get("price_now") is not None) / len(te_sl)
        for label, tau_a, in_ov, dist_mode in (
            ("45h_matched_clean", 45.0, 2.25, "none"),
            ("60h_prior20h_ref_dist", 60.0, 1.0, "ref_real_dist"),
        ):
            for pre in (False, True):
                r_pi = run_closed_loop(
                    slots=te_sl, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                    u_cal=u_cal, mean_p=m_te, variant="pi", tau_actual=tau_a, inertia_override=in_ov,
                    preheat=pre, quantize_c=0.1, ext_scenario=dist_mode,
                )
                r_b2 = run_closed_loop(
                    slots=te_sl, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                    u_cal=u_cal, mean_p=m_te, variant="beta2", tau_actual=tau_a, inertia_override=in_ov,
                    preheat=pre, quantize_c=0.1, ext_scenario=dist_mode,
                )
                tier_rows = {}
                for tier in ("tier0", "tier1", "tier2"):
                    r_tr = run_closed_loop(
                        slots=tr_sl, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                        u_cal=u_cal, mean_p=m_tr, variant="v320", tau_actual=tau_a, inertia_override=in_ov,
                        preheat=pre, quantize_c=0.1, tier=tier, ext_scenario=dist_mode,
                    )
                    tm_f = r_tr.pop("_thermal_obj")
                    et_f = r_tr.pop("_ext_obj")
                    r_te = run_closed_loop(
                        slots=te_sl, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                        u_cal=u_cal, mean_p=m_te, variant="v320", tau_actual=tau_a, inertia_override=in_ov,
                        preheat=pre, quantize_c=0.1, tier=tier, ext_scenario=dist_mode,
                        initial_thermal=tm_f, initial_ext_tracker=et_f, frozen_thermal=True,
                    )
                    r_te["vs_pi_pct"] = round(100.0 * (r_pi["adj_sek"] - r_te["adj_sek"]) / r_pi["adj_sek"], 2)
                    r_te["vs_b2_sek"] = round(r_b2["adj_sek"] - r_te["adj_sek"], 2)
                    r_te["train_tau"] = r_tr.get("tau_learned")
                    r_te["train_valid"] = r_tr.get("tau_valid")
                    r_te["train_unc"] = r_tr.get("tau_unc_pct")
                    r_te["train_clean_sessions"] = r_tr.get("clean_sessions")
                    tier_rows[tier] = clean_dict(r_te)
                bm2[s_name][f"{label}_preheat_{'on' if pre else 'off'}"] = {
                    "pi": clean_dict(r_pi),
                    "beta2": clean_dict(r_b2),
                    "tiers": tier_rows,
                }

    print("Running BM 2b (staged opt-in ablation on splitA)...", flush=True)
    bm2b: dict[str, Any] = {}
    m_h1 = sum(x["price_now"] for x in slots_h1 if x.get("price_now") is not None) / len(slots_h1)
    m_h2 = sum(x["price_now"] for x in slots_h2 if x.get("price_now") is not None) / len(slots_h2)
    for pre in (False, True):
        r_pi_a = run_closed_loop(
            slots=slots_h2, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=m_h2, variant="pi", tau_actual=60.0, inertia_override=1.0,
            preheat=pre, quantize_c=0.1, ext_scenario="ref_real_dist",
        )
        r_b2_a = run_closed_loop(
            slots=slots_h2, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=m_h2, variant="beta2", tau_actual=60.0, inertia_override=1.0,
            preheat=pre, quantize_c=0.1, ext_scenario="ref_real_dist",
        )
        stages: dict[str, Any] = {}
        for st_name, en_th, en_sol, en_ext in (
            ("stage0_defaults_all_off", False, False, False),
            ("stage1_thermal_only", True, False, False),
            ("stage2_solar_only", False, True, False),
            ("stage3_ext_heat_only", False, False, True),
            ("stage4_all_optins", True, True, True),
        ):
            r_tr_s = run_closed_loop(
                slots=slots_h1, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                u_cal=u_cal, mean_p=m_h1, variant="v320", tau_actual=60.0, inertia_override=1.0,
                preheat=pre, quantize_c=0.1, tier="tier2", ext_scenario="ref_real_dist",
                enable_thermal=en_th, enable_solar=en_sol, enable_ext_heat=en_ext,
            )
            tm_s = r_tr_s.pop("_thermal_obj")
            et_s = r_tr_s.pop("_ext_obj")
            r_te_s = run_closed_loop(
                slots=slots_h2, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                u_cal=u_cal, mean_p=m_h2, variant="v320", tau_actual=60.0, inertia_override=1.0,
                preheat=pre, quantize_c=0.1, tier="tier2", ext_scenario="ref_real_dist",
                initial_thermal=tm_s, initial_ext_tracker=et_s, frozen_thermal=True,
                enable_thermal=en_th, enable_solar=en_sol, enable_ext_heat=en_ext,
            )
            r_te_s["vs_pi_pct"] = round(100.0 * (r_pi_a["adj_sek"] - r_te_s["adj_sek"]) / r_pi_a["adj_sek"], 2)
            r_te_s["vs_b2_sek"] = round(r_b2_a["adj_sek"] - r_te_s["adj_sek"], 2)
            r_te_s["train_tau"] = r_tr_s.get("tau_learned")
            r_te_s["train_valid"] = r_tr_s.get("tau_valid")
            r_te_s["train_oos_sessions"] = r_tr_s.get("oos_sessions")
            r_te_s["train_oos_mae_c"] = r_tr_s.get("oos_mae_c")
            stages[st_name] = clean_dict(r_te_s)
        bm2b[f"preheat_{'on' if pre else 'off'}"] = {
            "pi": clean_dict(r_pi_a),
            "beta2": clean_dict(r_b2_a),
            "stages": stages,
        }

    print("Running BM 3 (15h/45h/90h + heat sources + 5x multi-source)...", flush=True)
    bm3_buildings: dict[str, Any] = {}
    for label, tau_a, in_ov, pre in [
        ("15h_matched", 15.0, 0.75, False),
        ("15h_prior_80h", 15.0, 4.00, False),
        ("15h_prior_80h", 15.0, 4.00, True),
        ("45h_prior_15h", 45.0, 0.75, True),
        ("45h_matched", 45.0, 2.25, False),
        ("45h_prior_90h", 45.0, 4.50, False),
        ("90h_prior_20h", 90.0, 1.00, True),
        ("90h_matched", 90.0, 4.50, True),
    ]:
        r_b2 = run_closed_loop(
            slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=mean_p, variant="beta2", tau_actual=tau_a, inertia_override=in_ov, preheat=pre,
        )
        r_cont = run_closed_loop(
            slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=tau_a, inertia_override=in_ov, preheat=pre, quantize_c=None,
        )
        r_q01 = run_closed_loop(
            slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=tau_a, inertia_override=in_ov, preheat=pre, quantize_c=0.1,
        )
        for rr in (r_cont, r_q01):
            rr["vs_b2_sek"] = round(r_b2["adj_sek"] - rr["adj_sek"], 2)
        bm3_buildings[f"{label}_preheat_{'on' if pre else 'off'}"] = {
            "beta2": clean_dict(r_b2),
            "v320_continuous": clean_dict(r_cont),
            "v320_quantized_0_1C": clean_dict(r_q01),
        }

    bm3_sources: dict[str, Any] = {}
    for src in ("braskamin", "kakelugn", "llvp", "multi_5x"):
        for pre in (False, True):
            r_b2 = run_closed_loop(
                slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                u_cal=u_cal, mean_p=mean_p, variant="beta2", tau_actual=45.0, inertia_override=2.25, preheat=pre, ext_scenario=src,
            )
            r_ex = run_closed_loop(
                slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=45.0, inertia_override=2.25, preheat=pre, tier="tier2", ext_scenario=src,
            )
            r_ex["vs_b2_sek"] = round(r_b2["adj_sek"] - r_ex["adj_sek"], 2)
            bm3_sources[f"{src}_preheat_{'on' if pre else 'off'}"] = {
                "beta2": clean_dict(r_b2),
                "v320": clean_dict(r_ex),
            }

    print("Running BM 4 (faults: dropout, frozen, sparse TRV, stuck compressor)...", flush=True)
    bm4 = {
        "healthy_tier2_stove": clean_dict(run_closed_loop(
            slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=45.0, inertia_override=2.25, preheat=True, tier="tier2", ext_scenario="braskamin",
        )),
        "mid_firing_dropout": clean_dict(run_closed_loop(
            slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=45.0, inertia_override=2.25, preheat=True, tier="tier2", ext_scenario="braskamin",
            dropout_mid_fire=True,
        )),
        "frozen_22_5C_room2_sensor": clean_dict(run_closed_loop(
            slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=45.0, inertia_override=2.25, preheat=True, tier="tier2", ext_scenario="none",
            inject_frozen_sensor=True,
        )),
        "sparse_6h_trv_stove": clean_dict(run_closed_loop(
            slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=45.0, inertia_override=2.25, preheat=True, tier="tier2", ext_scenario="none",
            sparse_6h_trv=True,
        )),
        "stuck_compressor_without_power": clean_dict(run_closed_loop(
            slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=45.0, inertia_override=2.25, preheat=False, stuck_compressor=True, pass_sh_power=False,
        )),
        "stuck_compressor_with_sh_power": clean_dict(run_closed_loop(
            slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=45.0, inertia_override=2.25, preheat=False, stuck_compressor=True, pass_sh_power=True,
        )),
    }

    print("Running BM 5 (spring midday solar 7d with cloud-bounded beam_proj)...", flush=True)
    spring_start = datetime(2026, 4, 15, 0, 0, tzinfo=TZ_STHLM)
    sp_ivs_b2, sp_ivs_fc = [], []
    for h_off in range(8 * 24):
        ldt_s = spring_start + timedelta(hours=h_off)
        ldt_e = ldt_s + timedelta(hours=1)
        hr = ldt_s.hour
        cloud = 5.0 if ((ldt_s.date() - spring_start.date()).days in (0, 1, 3, 4, 6)) else 90.0
        t_out_h = 11.5 + 3.5 * math.sin(2.0 * math.pi * (hr - 9) / 24.0)
        p = 0.35 if hr < 7 else (3.60 if 10 <= hr < 15 else (1.80 if 17 <= hr < 21 else 0.70))
        mid = ldt_s + timedelta(minutes=30)
        ghi = v320_pkg.price_planner.estimate_solar_wm2(mid.astimezone(timezone.utc), LAT_REF, LON_REF, cloud)
        sol_fc = v320_pkg.price_planner.effective_window_solar_wm2(ghi, mid.astimezone(timezone.utc), LAT_REF, LON_REF, cloud_coverage=cloud)
        sp_ivs_b2.append(beta2_pkg.price_planner.PriceInterval(start=ldt_s.astimezone(timezone.utc), end=ldt_e.astimezone(timezone.utc), price=p, outdoor_temp=round(t_out_h, 2)))
        sp_ivs_fc.append(v320_pkg.price_planner.PriceInterval(start=ldt_s.astimezone(timezone.utc), end=ldt_e.astimezone(timezone.utc), price=p, outdoor_temp=round(t_out_h, 2), solar_wm2=sol_fc))

    sp_slots_b2, sp_slots_fc = [], []
    for step_idx in range(7 * 24 * 12):
        ldt = spring_start + timedelta(minutes=5 * step_idx)
        hr_f = ldt.hour + ldt.minute / 60.0
        cloud = 5.0 if ((ldt.date() - spring_start.date()).days in (0, 1, 3, 4, 6)) else 90.0
        utc = ldt.astimezone(timezone.utc)
        t_out = 11.5 + 3.5 * math.sin(2.0 * math.pi * (hr_f - 9.0) / 24.0)
        p = 0.35 if ldt.hour < 7 else (3.60 if 10 <= ldt.hour < 15 else (1.80 if 17 <= ldt.hour < 21 else 0.70))
        ghi = v320_pkg.price_planner.estimate_solar_wm2(utc, LAT_REF, LON_REF, cloud)
        sol_w = v320_pkg.price_planner.effective_window_solar_wm2(ghi, utc, LAT_REF, LON_REF, cloud_coverage=cloud)
        base_row = {"ts": int(utc.timestamp()), "indoor": 18.0, "outdoor": t_out, "target": 18.0, "aggressiveness": 3, "house_inertia": 2.0, "summer_threshold": 15.0, "price_now": p, "weather_available": True, "sol_true_win": sol_w}
        sp_slots_b2.append({**base_row, "intervals": [iv for iv in sp_ivs_b2 if iv.end > utc and iv.start < utc + timedelta(hours=30)]})
        sp_slots_fc.append({**base_row, "intervals": [iv for iv in sp_ivs_fc if iv.end > utc and iv.start < utc + timedelta(hours=30)]})
    m_sp = sum(s["price_now"] for s in sp_slots_b2) / len(sp_slots_b2)

    bm5_spring = {}
    for pre in (False, True):
        r_b2 = run_closed_loop(
            slots=sp_slots_b2, snaps_b2=None, snaps_exp=None, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=m_sp, variant="beta2", tau_actual=40.0, inertia_override=2.0, preheat=pre, initial_temp=18.0,
        )
        r_ex = run_closed_loop(
            slots=sp_slots_fc, snaps_b2=None, snaps_exp=None, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
            u_cal=u_cal, mean_p=m_sp, variant="v320", tau_actual=40.0, inertia_override=2.0, preheat=pre, initial_temp=18.0,
        )
        r_ex["vs_b2_sek"] = round(r_b2["adj_sek"] - r_ex["adj_sek"], 2)
        r_ex["vs_b2_pct"] = round(100.0 * (r_b2["adj_sek"] - r_ex["adj_sek"]) / r_b2["adj_sek"], 2)
        bm5_spring[f"preheat_{'on' if pre else 'off'}"] = {"beta2": clean_dict(r_b2), "v320": clean_dict(r_ex)}

    print("Running BM 6 (post-external-heat PI recovery: learning_inhibited clamp)...", flush=True)
    bm6: dict[str, Any] = {}
    for src in ("none", "braskamin", "kakelugn", "llvp"):
        bm6[src] = {
            "beta2_u1_noclamp": clean_dict(run_closed_loop(
                slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                u_cal=u_cal, mean_p=mean_p, variant="beta2", tau_actual=45.0, inertia_override=2.25, preheat=False, ext_scenario=src,
            )),
            "b49960a_u2_5_active_only": clean_dict(run_closed_loop(
                slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=45.0, inertia_override=2.25, preheat=False, tier="tier2", ext_scenario=src,
                neg_unwind_gain=2.5, neg_integral_clamp=-1.5, clamp_mode="active_only",
            )),
            "v320_u2_5_learning_inhibited": clean_dict(run_closed_loop(
                slots=slots, snaps_b2=snaps_b2, snaps_exp=snaps_v320, beta2_pkg=beta2_pkg, v320_pkg=v320_pkg,
                u_cal=u_cal, mean_p=mean_p, variant="v320", tau_actual=45.0, inertia_override=2.25, preheat=False, tier="tier2", ext_scenario=src,
                neg_unwind_gain=2.5, neg_integral_clamp=-1.5, clamp_mode="learning_inhibited",
            )),
        }

    print("Running BM 7 (real PumpSteerSensor CPU, RAM, and HA Recorder audit)...", flush=True)
    bm7 = run_bm7_resource_benchmark(slots, snaps)

    res = {
        "u_cal_kw_per_k": round(u_cal, 4),
        "bm0_review_checks": bm0,
        "bm1_real_reference_audit": bm1,
        "bm2_causal_splits_q01": bm2,
        "bm2b_staged_optins_splitA": bm2b,
        "bm3_buildings_30d": bm3_buildings,
        "bm3_heat_source_profiles_30d": bm3_sources,
        "bm4_sensor_faults": bm4,
        "bm5_spring_midday_solar_7d": bm5_spring,
        "bm6_post_ext_pi_recovery": bm6,
        "bm7_resource_and_recorder_audit": bm7,
    }
    (HERE / "v320_verification_results.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
    print("\nSaved ->", HERE / "v320_verification_results.json")

    print("\n=== BM0: REVIEW FIX CHECKS & 30D UPGRADE PARITY ===")
    print("  beta2_late_entry_and_savings:", bm0["beta2_late_entry_and_savings"])
    print("  upgrade_parity_full_30d:", bm0["v320_upgrade_parity_full_30d"])
    print("  codex_aux_counterexamples:", bm0["codex_aux_counterexamples"])

    rec = bm1["reconciliation_22_to_40"]
    print("\n=== BM1: 22->40 GT RECONCILIATION & REAL REFERENCE HOUSE AUDIT ===")
    print("  Reconciliation:", rec)
    for k in ("tier0_basic", "tier1_comfort_sensors", "tier2_full_complementary"):
        v = bm1[k]
        g22, g29, g40 = v["scores_by_gt"]["gt_22"], v["scores_by_gt"]["gt_29"], v["scores_by_gt"]["gt_40"]
        print(f"  {k:25s}: GT22={g22['precision_pct']}%/{g22['recall_pct']}% | GT29={g29['precision_pct']}%/{g29['recall_pct']}% | GT40={g40['precision_pct']}%/{g40['recall_pct']}% | clean={v['clean_sessions_retained']} tau={v['tau_learned_h']}h valid={v['tau_valid']} solCaught={v['solar_caught_indices']} solMiss={v['solar_missed_indices']} winOvercastFP={v['winter_overcast_solar_false_alarms']}")

    print("\n=== BM2: CAUSAL SPLITS (0.1C QUANTIZED, TIERS 0/1/2) ===")
    for sp, d in bm2.items():
        print(f"  [{sp}]")
        for sc, v in d.items():
            t0, t1, t2 = v["tiers"]["tier0"], v["tiers"]["tier1"], v["tiers"]["tier2"]
            print(f"    {sc:34s}: b2={v['beta2']['adj_sek']:.2f} | T0={t0['adj_sek']:.2f}(tau={t0['train_tau']},v={t0['train_valid']},c={t0['train_clean_sessions']}) | T1={t1['adj_sek']:.2f}(tau={t1['train_tau']},v={t1['train_valid']}) | T2={t2['adj_sek']:.2f}(vs_b2={t2['vs_b2_sek']:+.2f},tau={t2['train_tau']},v={t2['train_valid']},c={t2['train_clean_sessions']})")

    print("\n=== BM2b: STAGED OPT-IN ABLATION (splitA, 60h_prior20h_ref_dist) ===")
    for pk, pv in bm2b.items():
        print(f"  [{pk}] b2={pv['beta2']['adj_sek']:.2f} pi={pv['pi']['adj_sek']:.2f}")
        for st_name, sv in pv["stages"].items():
            print(f"    {st_name:24s}: adj={sv['adj_sek']:.2f} vs_b2={sv['vs_b2_sek']:+.2f} vs_pi={sv['vs_pi_pct']:+.2f}% tau={sv['train_tau']}h valid={sv['train_valid']} oos={sv['train_oos_sessions']} mae={sv['train_oos_mae_c']}")

    print("\n=== BM3a: BUILDINGS CONTINUOUS VS 0.1C QUANTIZED ===")
    for k, v in bm3_buildings.items():
        ec, eq = v["v320_continuous"], v["v320_quantized_0_1C"]
        print(f"  {k:26s}: b2={v['beta2']['adj_sek']:7.2f} | cont={ec['adj_sek']:7.2f}({ec['vs_b2_sek']:+6.2f},tau={ec['tau_learned']},v={ec['tau_valid']},c={ec['clean_sessions']}) | q0.1={eq['adj_sek']:7.2f}({eq['vs_b2_sek']:+6.2f},tau={eq['tau_learned']},unc={eq['tau_unc_pct']}%,v={eq['tau_valid']},c={eq['clean_sessions']})")

    print("\n=== BM3b: HEAT SOURCES & 5X MULTI-SOURCE (30D) ===")
    for k, v in bm3_sources.items():
        ex = v["v320"]
        print(f"  {k:28s}: b2={v['beta2']['adj_sek']:7.2f} | v320={ex['adj_sek']:7.2f}({ex['vs_b2_sek']:+6.2f},tau={ex['tau_learned']}h,valid={ex['tau_valid']}) | n_profs={len(ex['ext_profiles'])}")

    print("\n=== BM4: FAULTS & SPARSE TRV ===")
    for k, v in bm4.items():
        print(f"  {k:32s}: SEK={v['adj_sek']:7.2f} fl={v['below_floor_h']}h minT={v['min_t']} tau={v['tau_learned']}h valid={v['tau_valid']} frozenSlots={v['frozen_flagged_slots']}")

    print("\n=== BM5: SUNNY SPRING MIDDAY PEAK (7D) ===")
    for k, v in bm5_spring.items():
        print(f"  {k:12s}: b2={v['beta2']['adj_sek']:6.2f}(ph={v['beta2']['preheat_h']}h) | v320={v['v320']['adj_sek']:6.2f}({v['v320']['vs_b2_sek']:+.2f}/{v['v320']['vs_b2_pct']:+.2f}%,ph={v['v320']['preheat_h']}h,ovh={v['v320']['overheat_h']}h)")

    print("\n=== BM6: POST-EXT PI RECOVERY ===")
    for src, v in bm6.items():
        print(f"  [{src}]")
        for mk, mv in v.items():
            print(f"    {mk:28s}: SEK={mv['adj_sek']:7.2f} minI={mv['min_i_term']:5.2f} ovh={mv['overheat_h']}h fl={mv['below_floor_h']}h post={mv.get('post_ext')}")

    print("\n=== BM7: RESOURCE & RECORDER BENCHMARK ===")
    for row in bm7["profiles"]:
        print(f"  {row['profile']:32s}: mean={row['mean_ms_per_tick']:5.3f}ms p95={row['p95_ms_per_tick']:5.3f}ms p99={row['p99_ms_per_tick']:6.3f}ms peakRAM={row['ram_peak_kib']:6.1f}KiB recBytes={row['recorded_attrs_bytes']:5d}B totAttrs={row['total_attrs_bytes']:5d}B restore={row['restore_data_bytes']:5d}B")


if __name__ == "__main__":
    main()
