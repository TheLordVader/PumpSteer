"""Passive telemetry readers and weather enrichment helpers for PumpSteer."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .const import HEATPUMP_POWER_ENTITY, SOLAR_RADIATION_ENTITY
from .external_heat import (
    AuxApplianceReading,
    ExternalHeatState,
    ExternalHeatTracker,
    RoomSourceReading,
)
from .price_planner import (
    PriceInterval,
    effective_window_solar_wm2,
    estimate_solar_wm2,
)
from .thermal_model import (
    ACTIVE_HEATPUMP_POWER_KW,
    MAX_SAMPLE_GAP_SECONDS,
    SOLAR_DOWNWEIGHT_WM2,
)
from .utils import TEMPERATURE_TIME, safe_float, temperature_report_time


def read_state_timing(
    hass: Any,
    entity_id: Optional[str],
    now: datetime,
    reported_after: Optional[datetime],
) -> Tuple[Optional[Any], float, float, bool]:
    """Return (state_obj, age_seconds, unchanged_seconds, is_valid)."""
    if not entity_id or not hass or not hass.states:
        return None, 0.0, 0.0, False
    st = hass.states.get(entity_id)
    if st is None:
        return None, 0.0, 0.0, False
    raw = getattr(st, "state", None)
    attrs = getattr(st, "attributes", None) or {}
    valid = raw not in (None, "", "unknown", "unavailable") and not bool(
        attrs.get("restored")
    )
    last_rep = (
        getattr(st, "last_reported", None)
        or getattr(st, "last_updated", None)
        or getattr(st, "last_changed", None)
    )
    now_utc = now.astimezone(timezone.utc)
    if (
        not isinstance(last_rep, datetime)
        or last_rep.utcoffset() is None
        or last_rep.astimezone(timezone.utc) > now_utc
        or (
            reported_after is not None
            and last_rep.timestamp() <= reported_after.timestamp()
        )
    ):
        return st, 0.0, 0.0, False
    age_s = (now_utc - last_rep.astimezone(timezone.utc)).total_seconds()
    last_chg = getattr(st, "last_changed", None)
    unch_s = (
        max(0.0, (now_utc - last_chg.astimezone(timezone.utc)).total_seconds())
        if isinstance(last_chg, datetime) and last_chg.utcoffset() is not None
        else 0.0
    )
    return st, age_s, unch_s, valid


def recent_witness(
    hass,
    entity_id,
    now,
    *,
    power=False,
    confirmed_idle=False,
    low_load_only=False,
    prestart=False,
):
    """An event-driven sum can be unchanged while its channels report."""
    state, age, _, valid = read_state_timing(hass, entity_id, now, None)
    if not valid:
        return False
    members = state.attributes.get("entity_id") if power else None
    if not isinstance(members, (list, tuple)) or not members:
        return age <= MAX_SAMPLE_GAP_SECONDS
    total = 0.0
    live = False
    quiet_zero = False
    for member in members:
        if not isinstance(member, str) or member == entity_id:
            return False
        channel, elapsed, _, ok = read_state_timing(hass, member, now, None)
        watts = _parse_power_watts(channel)
        if not ok or watts is None:
            return False
        if elapsed <= MAX_SAMPLE_GAP_SECONDS:
            live = True
        elif watts == 0 and (confirmed_idle or low_load_only or prestart):
            quiet_zero = True
        else:
            # Neither a changing sum nor a silence policy proves that
            # a quiet phase is idle. Require independent confirmation.
            return False
        total += watts
    reported = _parse_power_watts(state)
    # A rounded aggregate and its channels must agree on BOTH activity state
    # and numerical magnitude so a stale aggregate cannot contaminate power cost.
    if reported is None:
        return False
    limit = ACTIVE_HEATPUMP_POWER_KW * 1000
    consistent = abs(reported - total) <= max(50.0, 0.15 * max(reported, total))
    if not consistent:
        return False
    if prestart and quiet_zero:
        # Allow a live single-phase pre-start pulse alongside quiet zeros only
        # for the transitional "starting" state, never for steady low/high load.
        return live and reported > 0 and total > 0
    if low_load_only and quiet_zero and not confirmed_idle:
        # A live non-zero channel can support descriptive low-load data
        # alongside quiet zeros. It cannot certify compressor standstill.
        return live and 0 < reported < limit and 0 < total < limit
    return live and (total >= limit) == (reported >= limit)


def _utc_hour(dt: datetime) -> datetime:
    utc = (
        dt.astimezone(timezone.utc)
        if dt.utcoffset() is not None
        else dt.replace(tzinfo=timezone.utc)
    )
    return utc.replace(minute=0, second=0, microsecond=0)


def _parse_power_watts(state: Any) -> Optional[float]:
    val = safe_float(getattr(state, "state", None))
    if val is None or not math.isfinite(val) or val < 0:
        return None
    unit = (
        str((getattr(state, "attributes", None) or {}).get("unit_of_measurement", ""))
        .strip()
        .lower()
    )
    if unit == "w":
        return val
    return val * 1000.0 if unit == "kw" else None


def _estimated_effective_solar(
    ts: datetime, lat: float, lon: float, cloud: Optional[float]
) -> float:
    ghi = estimate_solar_wm2(ts, lat, lon, cloud)
    return effective_window_solar_wm2(
        ghi, ts, lat, lon, cloud_coverage=(cloud if cloud is not None else 80.0)
    )


def compressor_entity(cfg: Dict[str, Any]) -> Optional[str]:
    obs = cfg.get("heatpump_observations")
    return cfg.get("heatpump_compressor_entity") or (
        obs.get("compressor") if isinstance(obs, dict) else None
    )


def read_heatpump_power_and_compressor(
    hass: Any, cfg: Dict[str, Any]
) -> Tuple[Optional[float], Optional[bool]]:
    """Read optional primary heat pump power (kW) and binary compressor status."""
    pwr_eid = cfg.get(HEATPUMP_POWER_ENTITY)
    sh_power_kw: Optional[float] = None
    if pwr_eid and hass and hass.states:
        st = hass.states.get(pwr_eid)
        if st is not None and not (getattr(st, "attributes", None) or {}).get(
            "restored"
        ):
            watts = _parse_power_watts(st)
            if watts is not None:
                sh_power_kw = watts / 1000.0

    comp_eid = compressor_entity(cfg)
    comp_state = (
        hass.states.get(comp_eid) if comp_eid and hass and hass.states else None
    )
    compressor_on = (
        (comp_state.state == "on")
        if comp_state is not None
        and not (getattr(comp_state, "attributes", None) or {}).get("restored")
        and getattr(comp_state, "state", None) in ("on", "off")
        else None
    )
    return sh_power_kw, compressor_on


_AUX_NUMERIC_UNITS = ("", "%", "w", "kw", "a", "step", "steps")


@dataclass(frozen=True)
class PlantState:
    """Unified passive plant assessment shared by ThermalModel and ResponseHistory."""

    load: Optional[
        str
    ]  # None | "low" | "starting" | "high" | "unknown_meter" | "unknown"
    disturbed: bool
    power_kw: Optional[float]
    confirmed_idle: bool
    has_telemetry: bool
    reason: str


def _auxiliary_inactive(state: Any) -> bool:
    """Accept explicit 'off' or finite exact zero on numeric auxiliary signals."""
    raw = str(getattr(state, "state", "")).strip().lower()
    if raw == "off":
        return True
    if raw == "on":
        return False
    val = safe_float(raw)
    if val is None or not math.isfinite(val) or val != 0.0:
        return False
    unit = (
        str((getattr(state, "attributes", None) or {}).get("unit_of_measurement", ""))
        .strip()
        .lower()
    )
    return unit in _AUX_NUMERIC_UNITS


def assess_plant_state(hass: Any, cfg: Dict[str, Any], now: datetime) -> PlantState:
    """Evaluate disturbances, load, and idle corroboration once for all learners."""
    obs = cfg.get("heatpump_observations") or {}
    meter = cfg.get(HEATPUMP_POWER_ENTITY)
    comp = compressor_entity(cfg)
    has_tel = bool(meter or comp)

    if obs.get("valve") and obs.get("valve_heat_state"):
        state, _, _, valid = read_state_timing(hass, obs["valve"], now, None)
        if not valid or state.state != obs["valve_heat_state"]:
            return PlantState("unknown", True, None, False, has_tel, "valve_disturbed")
    if obs.get("auxiliary"):
        state, _, _, valid = read_state_timing(hass, obs["auxiliary"], now, None)
        if not valid or not _auxiliary_inactive(state):
            return PlantState(
                "unknown", True, None, False, has_tel, "auxiliary_disturbed"
            )
    if not has_tel:
        return PlantState(None, False, None, False, False, "no_telemetry")

    power, running = read_heatpump_power_and_compressor(hass, cfg)
    if comp and (running is None or not recent_witness(hass, comp, now)):
        return PlantState(
            "unknown_meter", False, None, False, True, "compressor_stale_or_invalid"
        )

    prereq_eid = obs.get("run_prerequisite")
    prereq_on = prereq_off = prereq_invalid = False
    if prereq_eid:
        pst, _, _, pvalid = read_state_timing(hass, prereq_eid, now, None)
        praw = str(getattr(pst, "state", "")).strip().lower() if pst is not None else ""
        if not pvalid or praw not in ("on", "off"):
            prereq_invalid = True
        elif praw == "on":
            prereq_on = True
        else:
            prereq_off = True
    idle_witness = (not prereq_on) and ((running is False) or prereq_off)

    if meter:
        if power is None:
            return PlantState(
                "unknown_meter", False, None, False, True, "meter_invalid"
            )
        high = power >= ACTIVE_HEATPUMP_POWER_KW
        if comp and high != running:
            return PlantState(
                "unknown_meter", False, None, False, True, "compressor_mismatch"
            )
        if not high and prereq_eid and prereq_invalid:
            return PlantState(
                "unknown_meter",
                False,
                None,
                False,
                True,
                "run_prerequisite_invalid",
            )
        strict_ok = recent_witness(
            hass,
            meter,
            now,
            power=True,
            confirmed_idle=idle_witness,
            low_load_only=False,
        )
        if high and strict_ok:
            return PlantState("high", False, power, False, True, "active_load")
        if prereq_eid and prereq_on:
            prestart_ok = strict_ok or recent_witness(
                hass,
                meter,
                now,
                power=True,
                confirmed_idle=False,
                prestart=True,
            )
            if prestart_ok:
                return PlantState(
                    "starting",
                    False,
                    power,
                    False,
                    True,
                    "run_prerequisite_prestart",
                )
            return PlantState("unknown_meter", False, None, False, True, "meter_stale")
        desc_ok = strict_ok or (
            not high
            and recent_witness(
                hass,
                meter,
                now,
                power=True,
                confirmed_idle=idle_witness,
                low_load_only=True,
            )
        )
        if not desc_ok:
            return PlantState("unknown_meter", False, None, False, True, "meter_stale")
        if high:
            return PlantState("high", False, power, False, True, "active_load")
        return PlantState(
            "low",
            False,
            power,
            strict_ok,
            True,
            "verified_idle" if strict_ok else "descriptive_low_load",
        )
    return PlantState(
        "high" if running else "low", False, None, not running, True, "compressor"
    )


def read_external_heat_state(
    hass: Any,
    now: datetime,
    indoor: float,
    tracker: ExternalHeatTracker,
    *,
    sources: List[Dict[str, Any]],
    reported_after: Optional[datetime],
    indoor_report: Optional[float],
    room_temps: Optional[Dict[str, float]] = None,
    room_report_times: Optional[Dict[str, float]] = None,
) -> ExternalHeatState:
    """Read configured complementary heat sources passively (never fails control)."""
    if not sources:
        return tracker.update(now, indoor)

    room_readings: List[RoomSourceReading] = []
    aux_readings: List[AuxApplianceReading] = []

    for src in sources:
        src_id = src["id"]
        src_name = src["name"]
        src_kind = src["kind"]
        temp_eid = src.get("temp_entity")
        pwr_eid = src.get("power_entity")
        cli_eid = src.get("climate_entity")
        stat_eid = src.get("status_entity")
        has_aux = bool(pwr_eid or cli_eid or stat_eid)

        room_channel = tracker.room_channel(src_id, has_aux)
        if temp_eid:
            st, age_s, unch_s, valid = read_state_timing(
                hass, temp_eid, now, reported_after
            )
            temp_c = safe_float(getattr(st, "state", None)) if st is not None else None
            stamp = temperature_report_time(st)
            if TEMPERATURE_TIME in (getattr(st, "attributes", {}) or {}):
                if stamp is None or stamp.timestamp() > now.timestamp():
                    valid = False
                else:
                    age_s = now.timestamp() - stamp.timestamp()
                    if (
                        reported_after is not None
                        and stamp.timestamp() <= reported_after.timestamp()
                    ):
                        valid = False
            room_readings.append(
                RoomSourceReading(
                    entity_id=temp_eid,
                    reported_at=(
                        stamp.timestamp()
                        if isinstance(stamp, datetime) and stamp.utcoffset() is not None
                        else None
                    ),
                    physical_source_id=src_id,
                    source_id=room_channel,
                    temp_c=temp_c,
                    age_seconds=age_s,
                    unchanged_seconds=unch_s,
                    valid=valid and temp_c is not None,
                    source_kind=src_kind,
                    source_name=src_name,
                )
            )

        if has_aux:
            power_w: Optional[float] = None
            climate_state: Optional[str] = None
            hvac_action: Optional[str] = None
            active_bin: Optional[bool] = None
            p_age_val: Optional[float] = None
            c_age_val: Optional[float] = None
            s_age_val: Optional[float] = None
            ages: List[float] = []
            valid_any = False

            if pwr_eid:
                pst, p_age, _, p_valid = read_state_timing(
                    hass, pwr_eid, now, reported_after
                )
                watts = _parse_power_watts(pst) if p_valid and pst is not None else None
                if watts is not None:
                    power_w = watts
                    p_age_val = p_age
                    ages.append(p_age)
                    valid_any = True

            if cli_eid:
                cst, c_age, _, c_valid = read_state_timing(
                    hass, cli_eid, now, reported_after
                )
                if c_valid and cst is not None:
                    climate_state = str(getattr(cst, "state", ""))
                    ha_act = (getattr(cst, "attributes", None) or {}).get("hvac_action")
                    hvac_action = str(ha_act) if ha_act is not None else None
                    c_age_val = c_age
                    ages.append(c_age)
                    valid_any = True

            if stat_eid:
                sst, s_age, _, s_valid = read_state_timing(
                    hass, stat_eid, now, reported_after
                )
                if s_valid and sst is not None:
                    s_raw = str(getattr(sst, "state", "")).strip().lower()
                    if s_raw in ("on", "off", "heat", "heating", "true", "false"):
                        active_bin = s_raw in ("on", "heat", "heating", "true")
                    else:
                        sv = safe_float(s_raw)
                        active_bin = (sv > 0.0) if sv is not None else None
                    if active_bin is not None:
                        s_age_val = s_age
                        ages.append(s_age)
                        valid_any = True

            aux_readings.append(
                AuxApplianceReading(
                    source_id=src_id,
                    power_w=power_w,
                    climate_state=climate_state,
                    hvac_action=hvac_action,
                    active_binary=active_bin,
                    age_seconds=max(ages) if ages else 0.0,
                    power_age_seconds=p_age_val,
                    climate_age_seconds=c_age_val,
                    status_age_seconds=s_age_val,
                    valid=valid_any,
                    source_kind=src_kind,
                    source_name=src_name,
                )
            )

    return tracker.update(
        now,
        indoor,
        indoor_report=indoor_report,
        room_sources=room_readings,
        aux_sources=aux_readings,
        room_temps=room_temps,
        room_report_times=room_report_times,
    )


def current_solar_wm2(
    hass: Any,
    cfg: Dict[str, Any],
    now: datetime,
    forecast_points: List[Any],
    reported_after: Optional[datetime],
) -> Tuple[Optional[float], Optional[float]]:
    """Return displayed irradiance and conservative solar disturbance evidence."""
    ha_cfg = getattr(hass, "config", None) if hass else None
    lat = safe_float(getattr(ha_cfg, "latitude", None))
    lon = safe_float(getattr(ha_cfg, "longitude", None))
    measured = None
    sol_entity = cfg.get(SOLAR_RADIATION_ENTITY)
    if sol_entity:
        st, _, _, valid = read_state_timing(hass, sol_entity, now, reported_after)
        obs = safe_float(st.state) if valid else None
        stamp = getattr(st, "last_reported", None) or getattr(st, "last_updated", None)
        # Compare irradiance for the same one-hour horizon as the weather input.
        if (
            isinstance(stamp, datetime)
            and stamp.utcoffset() is not None
            and 0 <= now.timestamp() - stamp.timestamp() <= 3600
            and obs is not None
            and math.isfinite(obs)
            and obs >= 0
            and st.attributes.get("unit_of_measurement") in ("W/m²", "W/m2")
        ):
            measured = (
                effective_window_solar_wm2(obs, now, lat, lon)
                if lat is not None and lon is not None
                else obs
            )
    if lat is None or lon is None:
        return (
            measured,
            measured
            if measured is not None and measured >= SOLAR_DOWNWEIGHT_WM2
            else None,
        )
    cloud = None
    if forecast_points:
        cur_hr = _utc_hour(now)
        for fp in forecast_points:
            fp_ts = getattr(fp, "timestamp", None)
            if fp_ts is not None and _utc_hour(fp_ts) == cur_hr:
                cloud = safe_float(getattr(fp, "cloud_coverage", None), 0, 100)
                break
    eff = _estimated_effective_solar(now, lat, lon, cloud)
    if cloud is None and measured is not None and measured < SOLAR_DOWNWEIGHT_WM2:
        # A low reading alone can mean a covered sensor. Keep the existing
        # time-of-day weighting instead of certifying negligible sunlight.
        return measured, None
    evidence = [
        value
        for value in (measured, eff if cloud is not None else None)
        if value is not None
    ]
    return measured if measured is not None else eff, max(evidence, default=None)


def enrich_heps_intervals_with_weather(
    intervals: List[PriceInterval],
    outlook_points: List[Any],
    lat: Optional[float],
    lon: Optional[float],
) -> List[PriceInterval]:
    """Attach hourly weather forecast temperature and effective solar irradiance to intervals."""
    if not outlook_points or not intervals:
        return intervals
    hourly_weather: Dict[datetime, Tuple[Optional[float], Optional[float]]] = {}
    for p in outlook_points:
        ts = getattr(p, "timestamp", None)
        if not isinstance(ts, datetime):
            continue
        out_t = getattr(p, "outdoor_temp", None)
        cld = getattr(p, "cloud_coverage", None)
        if out_t is not None or cld is not None:
            hourly_weather[_utc_hour(ts)] = (out_t, cld)
    if not hourly_weather:
        return intervals

    enriched: List[PriceInterval] = []
    for iv in intervals:
        out_t, cld = hourly_weather.get(_utc_hour(iv.start), (iv.outdoor_temp, None))
        sol = iv.solar_wm2
        if lat is not None and lon is not None:
            sol = _estimated_effective_solar(
                iv.start + (iv.end - iv.start) / 2, lat, lon, cld
            )
        enriched.append(
            PriceInterval(
                start=iv.start,
                end=iv.end,
                price=iv.price,
                outdoor_temp=out_t if out_t is not None else iv.outdoor_temp,
                solar_wm2=sol,
            )
        )
    return enriched


@dataclass
class RunStats:
    """Completed, uninterrupted runs since load. Never infer a start across a gap."""

    last: float | None = None
    signal: float | None = None
    maximum_step: float = 0
    armed: bool = False
    high_since: float | None = None
    high_seconds: float = 0
    confirmed: bool = False
    starts: int = 0
    runs: int = 0
    minutes: float = 0
    short: int = 0

    def sample(self, now, command, plant, *, compressor=False):
        # A missing 30 s cycle plus scheduling jitter is tolerable, not a long outage.
        continuous = self.last is not None and 0 < now - self.last <= 90
        self.last = now
        if continuous and self.signal is not None and command is not None:
            self.maximum_step = max(self.maximum_step, abs(command - self.signal))
        self.signal = command
        load = plant.load if plant and not plant.disturbed else None
        if not continuous or load not in ("low", "starting", "high"):
            self.armed = False
            self.high_since = None
            self.high_seconds = 0
            self.confirmed = False
        if not self.armed:
            self.armed = load == "low"
            return

        # A single power spike is not a witnessed compressor start. Backdate
        # to its first sample on confirmation. Direct compressor status suffices.
        if load == "high":
            if not self.confirmed and (compressor or self.high_since is not None):
                self.starts += 1
                self.confirmed = True
            if self.high_since is None:
                self.high_since = now
            return

        # Prerequisite-only can be lead-in, run-on or a dip while modulating.
        # Count high segments only and close the cycle at observed idle.
        if self.high_since is not None and self.confirmed:
            self.high_seconds += now - self.high_since
        self.high_since = None
        if load == "low" and self.confirmed:
            self.runs += 1
            self.minutes += self.high_seconds / 60
            self.short += self.high_seconds < 1800
            self.confirmed = False
            self.high_seconds = 0

    def report(self, cfg):
        obs = cfg.get("heatpump_observations") or {}
        return dict(
            starts=self.starts,
            runs=self.runs,
            short=self.short,
            mean_min=round(self.minutes / self.runs, 1) if self.runs else None,
            max_step=round(self.maximum_step, 1),
            compressor=bool(compressor_entity(cfg)),
            valve=bool(obs.get("valve") and obs.get("valve_heat_state")),
        )
