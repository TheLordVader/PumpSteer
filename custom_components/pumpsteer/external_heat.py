"""Observation-only external heat detection, sensor health, and afterheat modeling.

Strictly passive: PumpSteer NEVER controls complementary heat sources. Instead,
it observes optional room sensors (near stoves, fireplaces, kitchens, salons)
and optional auxiliary heat-pump / heater entities when configured, tolerates
missing, stale, or frozen sensors seamlessly, and learns each source's peak,
spread, duration, and afterheat decay time constant.
"""

from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Deque, Mapping, Optional, Sequence

from .const import (
    AUX_HEAT_CLIMATE_ENTITY,
    AUX_HEAT_POWER_ENTITY,
    AUX_HEAT_STATUS_ENTITY,
    AUX_TEMP_ENTITY_1,
    AUX_TEMP_ENTITY_2,
    CONF_EXTERNAL_HEAT_SOURCES,
    EXTERNAL_HEAT_KIND_AUX_HEATPUMP,
    EXTERNAL_HEAT_KIND_FIREPLACE,
    EXTERNAL_HEAT_KIND_OTHER,
    EXTERNAL_HEAT_KINDS,
)

# Freshness and fault-detection thresholds
_SLOPE_MIN_SECONDS = 900.0
_SLOPE_TARGET_SECONDS = 2400.0
_SLOPE_WINDOW_SECONDS = 3900.0
_ROOM_STALE_SECONDS = 86400.0  # 24 hours without updates (tolerates sparse TRVs)
_ROOM_FROZEN_SECONDS = 43200.0  # 12 hours unchanged well above house mean
_ROOM_FROZEN_MIN_DELTA_C = 1.2
_APPLIANCE_POWER_STALE_SECONDS = 10800.0  # 3 hours for active power telemetry
_APPLIANCE_STATE_STALE_SECONDS = (
    43200.0  # 12 hours for active held climate/binary states
)
_MAX_PROFILES = 32

# Firing detection and afterheat thresholds
_BASELINE_CLAMP_C = 2.0
_INITIAL_BASELINE_CLAMP_C = 1.5
_ACTIVE_SLOPE_MIN_C_PER_H = 0.75
_ACTIVE_SLOPE_EXCESS_C = 0.50
_ACTIVE_EXCESS_STRONG_C = 1.70
_ACTIVE_MODERATE_EXCESS_C = 1.00
_ACTIVE_MODERATE_SLOPE_C_PER_H = 0.20
_RELIGHT_MIN_LOCAL_RISE_C = 0.35
_TAIL_NEW_FIRE_RISE_C = 0.80
_COMPETING_TAIL_SECONDS = 7200.0
_AFTERHEAT_MIN_EXCESS_C = 0.55
_MAX_AFTERHEAT_HOURS = 6.0
_MIN_LEARNING_INHIBIT_GAIN_C = 0.35

# LLVP / auxiliary heater thresholds (filters 60-150W crankcase heaters when off)
_LLVP_ACTIVE_POWER_W_HEAT = 150.0
_LLVP_ACTIVE_POWER_W_GENERAL = 250.0
_LLVP_DEFAULT_TAIL_MINUTES = 0.0
_ROOM_DEFAULT_HALF_LIFE_MINUTES = 90.0

_HVAC_ACTIVE_HEATING = frozenset({"heating", "preheating"})
_HVAC_EXPLICIT_NON_HEATING = frozenset(
    {"idle", "standby", "off", "cool", "cooling", "dry", "drying", "fan", "fan_only"}
)
_CLIMATE_EXPLICIT_OFF = frozenset({"off", "cool", "dry", "fan_only"})


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _clean_entity_str(value: Any) -> Optional[str]:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


def normalize_external_heat_sources(cfg: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Normalize configured complementary heat sources (list or legacy flat keys)."""
    raw_list = cfg.get(CONF_EXTERNAL_HEAT_SOURCES)
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _unique_id(candidate: str) -> str:
        if candidate not in seen_ids:
            seen_ids.add(candidate)
            return candidate
        idx = 2
        while f"{candidate}_{idx}" in seen_ids:
            idx += 1
        uid = f"{candidate}_{idx}"
        seen_ids.add(uid)
        return uid

    if isinstance(raw_list, list):
        for idx, raw in enumerate(raw_list, 1):
            if not isinstance(raw, Mapping):
                continue
            entry: dict[str, Any] = {}
            first_eid: Optional[str] = None
            for field_name in (
                "temp_entity",
                "power_entity",
                "climate_entity",
                "status_entity",
            ):
                eid = _clean_entity_str(raw.get(field_name))
                if eid:
                    entry[field_name] = eid
                    if first_eid is None:
                        first_eid = eid
            if first_eid is None:
                continue
            raw_id = _clean_entity_str(raw.get("id")) or f"source_{idx}"
            raw_kind = _clean_entity_str(raw.get("kind"))
            if raw_kind in EXTERNAL_HEAT_KINDS:
                kind = raw_kind
            elif "climate_entity" in entry or "power_entity" in entry:
                kind = EXTERNAL_HEAT_KIND_AUX_HEATPUMP
            elif "temp_entity" in entry:
                kind = EXTERNAL_HEAT_KIND_FIREPLACE
            else:
                kind = EXTERNAL_HEAT_KIND_OTHER
            name = _clean_entity_str(raw.get("name")) or first_eid
            normalized.append(
                {
                    "id": _unique_id(raw_id),
                    "name": name,
                    "kind": kind,
                    **entry,
                }
            )
        return normalized

    # Backwards compatibility for flat v3.1/b49960a keys
    for key in (AUX_TEMP_ENTITY_1, AUX_TEMP_ENTITY_2):
        eid = _clean_entity_str(cfg.get(key))
        if eid and eid not in seen_ids:
            normalized.append(
                {
                    "id": _unique_id(eid),
                    "name": eid,
                    "kind": EXTERNAL_HEAT_KIND_FIREPLACE,
                    "temp_entity": eid,
                }
            )

    aux_entry: dict[str, Any] = {}
    for flat_key, target_key in (
        (AUX_HEAT_POWER_ENTITY, "power_entity"),
        (AUX_HEAT_CLIMATE_ENTITY, "climate_entity"),
        (AUX_HEAT_STATUS_ENTITY, "status_entity"),
    ):
        eid = _clean_entity_str(cfg.get(flat_key))
        if eid:
            aux_entry[target_key] = eid
    if aux_entry:
        aux_eid = (
            aux_entry.get("power_entity")
            or aux_entry.get("climate_entity")
            or aux_entry.get("status_entity")
        )
        assert aux_eid is not None
        normalized.append(
            {
                "id": _unique_id(aux_eid),
                "name": aux_eid,
                "kind": (
                    EXTERNAL_HEAT_KIND_AUX_HEATPUMP
                    if "climate_entity" in aux_entry or "power_entity" in aux_entry
                    else EXTERNAL_HEAT_KIND_OTHER
                ),
                **aux_entry,
            }
        )
    return normalized


@dataclass(frozen=True)
class RoomSourceReading:
    """One optional complementary room temperature observation."""

    source_id: str
    temp_c: Optional[float]
    age_seconds: float
    unchanged_seconds: float
    valid: bool = True
    source_kind: str = "room_heat_source"
    source_name: Optional[str] = None
    physical_source_id: Optional[str] = None
    entity_id: Optional[str] = None
    reported_at: Optional[float] = None


@dataclass(frozen=True)
class AuxApplianceReading:
    """One optional complementary heat-pump or heater observation."""

    source_id: str
    power_w: Optional[float] = None
    climate_state: Optional[str] = None
    hvac_action: Optional[str] = None
    active_binary: Optional[bool] = None
    age_seconds: float = 0.0
    power_age_seconds: Optional[float] = None
    climate_age_seconds: Optional[float] = None
    status_age_seconds: Optional[float] = None
    valid: bool = True
    source_kind: str = "aux_heatpump"
    source_name: Optional[str] = None


@dataclass
class ExternalSourceProfile:
    """Learned thermal signature for one complementary heat source."""

    source_id: str
    source_kind: str
    episodes: int = 0
    recovery_shortfall_c: float = 0.0
    typical_peak_c: float = 0.0
    typical_peak_kw: float = 0.0
    typical_duration_min: float = 60.0
    spread_ratio: float = 0.45
    afterheat_half_life_min: float = 90.0
    profile_basis: str = "heuristic_default"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "source_kind": self.source_kind,
            "episodes": int(self.episodes),
            "recovery_shortfall_c": round(self.recovery_shortfall_c, 3),
            "typical_peak_c": round(self.typical_peak_c, 3),
            "typical_peak_kw": round(self.typical_peak_kw, 3),
            "typical_duration_min": round(self.typical_duration_min, 1),
            "spread_ratio": round(self.spread_ratio, 3),
            "afterheat_half_life_min": round(self.afterheat_half_life_min, 1),
            "profile_basis": self.profile_basis,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Optional["ExternalSourceProfile"]:
        sid = data.get("source_id")
        kind = data.get("source_kind")
        if not isinstance(sid, str) or not sid or not isinstance(kind, str) or not kind:
            return None
        try:
            episodes = max(0, int(data.get("episodes", 0) or 0))
            is_aux = kind == EXTERNAL_HEAT_KIND_AUX_HEATPUMP
            default_hl = (
                _LLVP_DEFAULT_TAIL_MINUTES
                if is_aux
                else _ROOM_DEFAULT_HALF_LIFE_MINUTES
            )
            raw_hl = data.get("afterheat_half_life_min")
            hl_val = float(raw_hl) if raw_hl is not None else default_hl
            basis_raw = data.get("profile_basis")
            if episodes == 0:
                basis = "heuristic_default"
            elif isinstance(basis_raw, str) and basis_raw in (
                "heuristic_default",
                "partial_learned",
                "learned",
            ):
                basis = basis_raw
            else:
                basis = "partial_learned" if is_aux else "learned"
            profile = cls(
                source_id=sid,
                source_kind=kind,
                episodes=episodes,
                recovery_shortfall_c=max(
                    0.0, float(data.get("recovery_shortfall_c", 0))
                ),
                typical_peak_c=max(0.0, float(data.get("typical_peak_c", 0.0) or 0.0)),
                typical_peak_kw=max(
                    0.0, float(data.get("typical_peak_kw", 0.0) or 0.0)
                ),
                typical_duration_min=_clamp(
                    float(data.get("typical_duration_min", 60.0) or 60.0), 10.0, 720.0
                ),
                spread_ratio=_clamp(
                    float(data.get("spread_ratio", 0.45) or 0.45), 0.15, 1.0
                ),
                afterheat_half_life_min=(
                    0.0 if is_aux else _clamp(hl_val, 10.0, 480.0)
                ),
                profile_basis=basis,
            )
            return (
                profile
                if all(
                    math.isfinite(v)
                    for v in vars(profile).values()
                    if isinstance(v, float)
                )
                else None
            )
        except (TypeError, ValueError, OverflowError):
            return None


@dataclass(frozen=True)
class ExternalHeatState:
    """Combined external-heat status used by ThermalModel, planner, and PI."""

    active: bool
    afterheat: bool
    learning_inhibited: bool
    reason: str
    estimated_gain_c: float
    estimated_remaining_hours: float
    afterheat_half_life_hours: float
    primary_source: Optional[str]
    source_kind: str
    sensor_health: dict[str, str]
    primary_source_name: Optional[str] = None
    primary_profile_basis: str = "heuristic_default"
    source_activity: dict[str, str] = field(default_factory=dict)
    source_profile_basis: dict[str, str] = field(default_factory=dict)
    # One (gain, remaining hours) pair per physical source.
    heat_curves: tuple[tuple[float, float], ...] = ()
    control_guard: bool = False
    uncertain_heat: bool = False
    cost_kind: str = "none"

    @property
    def controllable_heat(self) -> bool:
        """Only attributed room heat can modify an economic decision."""
        return self.active and self.control_guard


NEUTRAL_EXTERNAL_HEAT_STATE = ExternalHeatState(
    active=False,
    afterheat=False,
    learning_inhibited=False,
    reason="none",
    estimated_gain_c=0.0,
    estimated_remaining_hours=0.0,
    afterheat_half_life_hours=0.0,
    primary_source=None,
    source_kind="none",
    sensor_health={},
    primary_source_name=None,
    primary_profile_basis="heuristic_default",
    source_profile_basis={},
)


@dataclass
class _RoomEpisode:
    start_ts: float
    start_indoor: float
    peak_excess: float
    peak_ts: float
    peak_indoor: float
    firing: bool = True
    half_decayed_min: Optional[float] = None
    interrupted: bool = False
    afterheat_min_local: Optional[float] = None
    phase_peak: Optional[float] = None


@dataclass
class _RoomTrackerState:
    entity_id: Optional[str] = None
    baseline: Optional[float] = None
    quiet_samples: int = 0
    competing_peak: float = 0.0
    competing_until_ts: float = 0.0
    tail_min_local: Optional[float] = None
    history: Deque[tuple[float, float, float]] = field(default_factory=deque)
    episode: Optional[_RoomEpisode] = None


@dataclass
class _StoveState:
    active: bool = False
    start_ts: Optional[float] = None
    observed_idle: bool = False
    peak_kw: float = 0.0


class ExternalHeatTracker:
    """Tracks complementary external heat sources and learns their thermal profiles."""

    def __init__(self) -> None:
        self._pending_rooms = {}
        self._replacement_recovery: dict[str, tuple[float, float, float]] = {}
        self._restart_ts = 0.0
        self._indoor_identity = None
        self._profiles: dict[str, ExternalSourceProfile] = {}
        self._rooms: dict[str, _RoomTrackerState] = {}
        self._stoves: dict[str, _StoveState] = {}

    @property
    def profiles(self) -> dict[str, ExternalSourceProfile]:
        return dict(self._profiles)

    def _evict_if_full(self) -> None:
        while len(self._profiles) >= _MAX_PROFILES:
            victim = min(
                self._profiles.items(),
                key=lambda item: (0 if item[1].episodes == 0 else 1, item[1].episodes),
            )[0]
            self._profiles.pop(victim, None)
            self._rooms.pop(victim, None)
            self._replacement_recovery.pop(victim, None)
            self._stoves.pop(victim, None)

    def _get_profile(self, source_id: str, source_kind: str) -> ExternalSourceProfile:
        prof = self._profiles.get(source_id)
        if prof is None or prof.source_kind != source_kind:
            if prof is None:
                self._evict_if_full()
            else:
                self._rooms.pop(source_id, None)
                self._stoves.pop(source_id, None)
            default_hl = (
                _LLVP_DEFAULT_TAIL_MINUTES
                if source_kind == "aux_heatpump"
                else _ROOM_DEFAULT_HALF_LIFE_MINUTES
            )
            prof = ExternalSourceProfile(
                source_id=source_id,
                source_kind=source_kind,
                afterheat_half_life_min=default_hl,
            )
            self._profiles[source_id] = prof
        return prof

    def room_channel(self, source_id: str, has_appliance: bool) -> str:
        """Keep learned temperature history when other signals are added or removed."""
        channel = f"{source_id}:temp"
        if channel in self._profiles:
            return channel
        existing = self._profiles.get(source_id)
        if (
            has_appliance
            and existing
            and (existing.profile_basis == "learned" or source_id in self._rooms)
        ):
            existing.source_id = channel
            self._profiles[channel] = self._profiles.pop(source_id)
            if source_id in self._rooms:
                self._rooms[channel] = self._rooms.pop(source_id)
        return (
            channel
            if has_appliance
            or (existing and existing.profile_basis == "partial_learned")
            else source_id
        )

    def observe_composition(self, identity):
        if identity != self._indoor_identity:
            # Differences, slopes and episode peaks require the same indoor basis.
            if self._indoor_identity is not None:
                self._rooms.clear()
                self._replacement_recovery.clear()
            self._indoor_identity = identity

    def observe_recovery(self, state, now, indoor, target, relief):
        """Track the observed comfort outcome, without assigning causal credit."""
        ts = now.timestamp()
        for sid, room in self._rooms.items():
            prof = self._profiles[sid]
            if prof.source_kind != EXTERNAL_HEAT_KIND_FIREPLACE:
                continue
            if state.sensor_health.get(sid) != "ok":
                self._replacement_recovery.pop(sid, None)
                continue
            end, old_target, drop = self._replacement_recovery.get(sid, (0, target, 0))
            if old_target != target or ts > end:
                self._replacement_recovery.pop(sid, None)
                drop = 0
            active = state.source_activity.get(sid) == "active"
            if relief and active and room.episode is not None:
                end = ts + prof.afterheat_half_life_min * 60
            elif sid not in self._replacement_recovery:
                continue
            drop = max(drop, target - indoor)
            if drop > 0 or not active:
                prof.recovery_shortfall_c = drop
            self._replacement_recovery[sid] = (end, target, drop)

    def export_observations(self):
        rows = {sid: dict(row) for sid, row in self._pending_rooms.items()}
        for sid, room in self._rooms.items():
            ep = room.episode
            recovery = self._replacement_recovery.get(sid)
            if (
                (ep or recovery or room.competing_peak > 0)
                and room.history
                and room.entity_id
            ):
                rows[sid] = {
                    "entity": room.entity_id,
                    "kind": self._profiles[sid].source_kind,
                    "composition": json.dumps(self._indoor_identity),
                    "last": room.history[-1][0],
                    "baseline": room.baseline,
                    "peak": ep.peak_excess if ep else 0.0,
                    "peak_ts": ep.peak_ts if ep else room.history[-1][0],
                    "firing": bool(ep and ep.firing),
                }
                if recovery:
                    rows[sid]["recovery"] = list(recovery)
                if room.competing_peak > 0:
                    rows[sid]["competing_peak"] = room.competing_peak
                    if room.competing_until_ts > 0:
                        rows[sid]["competing_until"] = room.competing_until_ts
        return rows

    def restore_observations(self, rows, now):
        if isinstance(rows, dict) and len(rows) <= _MAX_PROFILES:
            self._pending_rooms = {
                sid: row
                for sid, row in rows.items()
                if sid in self._profiles and isinstance(row, dict)
            }
            self._restart_ts = now.timestamp()

    @property
    def awaiting_observations(self):
        return bool(self._pending_rooms)

    def _resume_room(self, r, st, now, indoor, indoor_report):
        """Reclassify from live evidence. Never fit a duration or spread across downtime."""
        row = self._pending_rooms[r.source_id]
        last, baseline, peak, peak_ts = (
            row.get(k) for k in ("last", "baseline", "peak", "peak_ts")
        )
        if (
            row.get("entity") != r.entity_id
            or row.get("kind") != r.source_kind
            or (
                indoor_report is not None
                and row.get("composition") != json.dumps(self._indoor_identity)
            )
            or not all(
                type(v) in (float, int) and -math.inf < v < math.inf
                for v in (last, baseline, peak, peak_ts)
            )
            or not (
                peak_ts <= last <= self._restart_ts <= now
                and now - last <= _SLOPE_WINDOW_SECONDS
            )
            or not (
                -_BASELINE_CLAMP_C <= baseline <= _BASELINE_CLAMP_C and 0 <= peak <= 110
            )
            or type(row.get("firing")) is not bool
        ):
            del self._pending_rooms[r.source_id]
            return True
        if not (
            r.valid
            and r.temp_c is not None
            and indoor_report is not None
            and r.reported_at is not None
            and self._restart_ts < min(indoor_report, r.reported_at)
            and max(indoor_report, r.reported_at) <= now
        ):
            return False
        del self._pending_rooms[r.source_id]
        st.baseline = baseline
        competing = row.get("competing_peak", 0.0)
        competing_until = row.get("competing_until")
        if (
            type(competing) in (float, int)
            and math.isfinite(competing)
            and 0 < competing <= 110
        ):
            if (
                type(competing_until) in (float, int)
                and math.isfinite(competing_until)
                and 0 < competing_until <= last + _COMPETING_TAIL_SECONDS
            ):
                st.competing_peak = float(competing)
                st.competing_until_ts = float(competing_until)
                st.tail_min_local = r.temp_c
            elif competing_until is None:
                st.competing_peak = float(competing)
                st.competing_until_ts = float(last + _COMPETING_TAIL_SECONDS)
                st.tail_min_local = r.temp_c
        excess = r.temp_c - indoor - baseline
        if peak > 0 and excess >= _AFTERHEAT_MIN_EXCESS_C:
            is_firing = row["firing"] and excess >= _ACTIVE_EXCESS_STRONG_C
            st.episode = _RoomEpisode(
                now,
                indoor,
                peak,
                peak_ts,
                indoor,
                firing=is_firing,
                phase_peak=excess if is_firing else None,
                interrupted=True,
                afterheat_min_local=None if is_firing else r.temp_c,
            )

        # Requalify a 3.5 watch only on the same live, complete temperature basis.
        recovery = row.get("recovery")
        if (
            isinstance(recovery, list)
            and len(recovery) == 3
            and all(type(v) in (float, int) and math.isfinite(v) for v in recovery)
        ):
            end, target, deficit = recovery
            if (
                now <= end <= last + 480 * 60
                and -50 <= target <= 60
                and 0 <= deficit <= 110
                and indoor >= target - deficit
            ):
                self._replacement_recovery[r.source_id] = (end, target, deficit)
        return True

    def export_profiles(self) -> dict[str, Any]:
        return {sid: p.to_dict() for sid, p in self._profiles.items()}

    def restore_profiles(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        for sid, pdata in raw.items():
            if isinstance(pdata, dict):
                prof = ExternalSourceProfile.from_dict(pdata)
                if prof is not None and sid == prof.source_id:
                    if (
                        sid not in self._profiles
                        and len(self._profiles) >= _MAX_PROFILES
                    ):
                        self._evict_if_full()
                    self._profiles[sid] = prof

    @staticmethod
    def _compute_slope(
        history: Deque[tuple[float, float, float]],
        now_ts: float,
        cur_delta: float,
        index: int = 1,
    ) -> float:
        fallback: Optional[float] = None
        for point in history:
            old_ts, old_delta = point[0], point[index]
            dt_s = now_ts - old_ts
            if _SLOPE_MIN_SECONDS <= dt_s <= _SLOPE_TARGET_SECONDS:
                return (cur_delta - old_delta) / (dt_s / 3600.0)
            if (
                fallback is None
                and _SLOPE_TARGET_SECONDS < dt_s <= _SLOPE_WINDOW_SECONDS
            ):
                fallback = (cur_delta - old_delta) / (dt_s / 3600.0)
        return fallback if fallback is not None else 0.0

    @staticmethod
    def _isolated_jump(history):
        """Keep a single jump from a flat room provisional within the slope interval."""
        now, _, current = history[-1]
        first = now
        for ts, _, local in reversed(history):
            if local != current:
                return (
                    local < current
                    and now - first < _SLOPE_MIN_SECONDS
                    and first - ts < _SLOPE_MIN_SECONDS
                    and ts > history[0][0]
                    and all(previous >= local for _, _, previous in history)
                )
            first = ts
        return False

    def _finalize_room_episode(
        self, prof: ExternalSourceProfile, ep: _RoomEpisode, end_ts: float
    ) -> None:
        dur_min = (end_ts - ep.start_ts) / 60.0
        if prof.source_kind in (
            EXTERNAL_HEAT_KIND_OTHER,
            EXTERNAL_HEAT_KIND_AUX_HEATPUMP,
        ):
            return
        if ep.interrupted or dur_min < 20.0 or ep.peak_excess < 0.8:
            return
        firing_dur_min = max(15.0, (ep.peak_ts - ep.start_ts) / 60.0 + 10.0)
        indoor_rise = max(0.0, ep.peak_indoor - ep.start_indoor)
        obs_spread = _clamp(indoor_rise / max(0.8, ep.peak_excess), 0.15, 1.0)
        hl_min = (
            _clamp(ep.half_decayed_min, 10.0, 480.0)
            if ep.half_decayed_min is not None
            else _clamp((end_ts - ep.peak_ts) / 60.0 * 0.7, 15.0, 480.0)
        )
        alpha = 0.5 if prof.episodes == 0 else 0.35
        if prof.episodes == 0:
            prof.typical_peak_c = ep.peak_excess
            prof.typical_duration_min = firing_dur_min
            prof.spread_ratio = obs_spread
            prof.afterheat_half_life_min = hl_min
        else:
            prof.typical_peak_c = (
                1.0 - alpha
            ) * prof.typical_peak_c + alpha * ep.peak_excess
            prof.typical_duration_min = (
                1.0 - alpha
            ) * prof.typical_duration_min + alpha * firing_dur_min
            prof.spread_ratio = _clamp(
                (1.0 - alpha) * prof.spread_ratio + alpha * obs_spread, 0.15, 1.0
            )
            prof.afterheat_half_life_min = _clamp(
                (1.0 - alpha) * prof.afterheat_half_life_min + alpha * hl_min,
                10.0,
                480.0,
            )
        prof.episodes += 1
        prof.profile_basis = "learned"

    def _update_room(
        self,
        r: RoomSourceReading,
        now_ts: float,
        indoor_temp: float,
        competing_peak: float,
        completed: list[tuple[ExternalSourceProfile, _RoomEpisode]],
    ) -> tuple[str, bool, bool, float, float, float]:
        """Return (health, active, afterheat, gain_c, remaining_h, half_life_h)."""
        prof = self._get_profile(r.source_id, r.source_kind)
        st = self._rooms.setdefault(r.source_id, _RoomTrackerState())

        st.entity_id = r.entity_id
        if r.source_id in self._pending_rooms:
            return "unavailable", False, False, 0.0, 0.0, 0.0

        # Keep episode identity across a short outage without crediting gain or
        # fitting duration/spread across missing samples.
        health = "ok"
        if not r.valid or r.temp_c is None or not math.isfinite(r.temp_c):
            health = "unavailable"
        elif r.age_seconds > _ROOM_STALE_SECONDS:
            health = "stale"
        elif (
            r.unchanged_seconds > _ROOM_FROZEN_SECONDS
            and r.temp_c > indoor_temp + _ROOM_FROZEN_MIN_DELTA_C
        ):
            health = "frozen"
        if health != "ok":
            if st.episode is not None:
                st.episode.interrupted = True
            if (
                health == "frozen"
                or not st.history
                or now_ts - st.history[-1][0] > _SLOPE_WINDOW_SECONDS
            ):
                st.episode = None
                st.history.clear()
            return health, False, False, 0.0, 0.0, prof.afterheat_half_life_min / 60.0

        if st.history and st.history[-1][0] > now_ts:
            st.history.clear()
            st.episode = None
        elif (
            st.history
            and now_ts - st.history[-1][0] > _SLOPE_WINDOW_SECONDS
            and st.episode is not None
            and st.episode.interrupted
        ):
            st.episode = None
            st.history.clear()

        # Capture valid sparse jumps before trimming; long outages already cleared history.
        local_rise = (
            r.temp_c - st.history[-1][2]
            if st.history and now_ts > st.history[-1][0]
            else 0.0
        )
        raw_delta = r.temp_c - indoor_temp
        if st.baseline is None:
            st.baseline = _clamp(
                raw_delta, -_INITIAL_BASELINE_CLAMP_C, _INITIAL_BASELINE_CLAMP_C
            )

        # Keep a time-bounded window independent of poll frequency.
        while st.history and now_ts - st.history[0][0] > _SLOPE_WINDOW_SECONDS:
            st.history.popleft()
        if st.history and st.history[-1][0] == now_ts:
            st.history.pop()
        st.history.append((now_ts, raw_delta, r.temp_c))
        min_recent_local = min(local for _, _, local in st.history)
        recent_local_rise = r.temp_c - min_recent_local

        competing_uncertain = competing_peak > 0.0 or (
            st.competing_peak > 0.0 and now_ts < st.competing_until_ts
        )
        slope = self._compute_slope(st.history, now_ts, raw_delta)
        prov_excess = raw_delta - st.baseline
        if (
            not competing_uncertain
            and st.episode is None
            and abs(slope) <= 0.15
            and abs(prov_excess) < 1.2
        ):
            alpha = 0.15 if st.quiet_samples < 5 else 0.02
            st.baseline = _clamp(
                st.baseline + alpha * (raw_delta - st.baseline),
                -_BASELINE_CLAMP_C,
                _BASELINE_CLAMP_C,
            )
            st.quiet_samples += 1

        excess = max(0.0, raw_delta - st.baseline)
        # A cold room catching up with the house can show a steep relative rise.
        # For weak fireplace evidence require a local surplus. Larger rises
        # retain their own paths even in rooms that normally run colder.
        firing_now = (
            (
                slope >= _ACTIVE_SLOPE_MIN_C_PER_H
                and excess >= _ACTIVE_SLOPE_EXCESS_C
                and (r.source_kind != "fireplace" or raw_delta > 0)
            )
            or excess >= _ACTIVE_EXCESS_STRONG_C
            or (
                excess >= _ACTIVE_MODERATE_EXCESS_C
                and slope >= _ACTIVE_MODERATE_SLOPE_C_PER_H
            )
        )

        ep = st.episode
        if ep is None:
            if competing_peak > 0.0:
                st.competing_peak = max(st.competing_peak, competing_peak)
                st.competing_until_ts = now_ts + _COMPETING_TAIL_SECONDS
                st.tail_min_local = r.temp_c
            elif st.competing_peak > 0.0:
                # Clear the residual-warmth attribution barrier only once the room cools.
                # The bounded source_uncertain window is governed separately by competing_until_ts.
                if excess < _AFTERHEAT_MIN_EXCESS_C:
                    st.competing_peak = 0.0
                    st.competing_until_ts = 0.0
                    st.tail_min_local = None
                else:
                    st.tail_min_local = (
                        r.temp_c
                        if st.tail_min_local is None
                        else min(st.tail_min_local, r.temp_c)
                    )

            meaningful_local_rise = (
                recent_local_rise >= _RELIGHT_MIN_LOCAL_RISE_C
                or math.isclose(
                    recent_local_rise,
                    _RELIGHT_MIN_LOCAL_RISE_C,
                    rel_tol=0.0,
                    abs_tol=1e-9,
                )
            )
            started_from_competing = False
            if st.competing_peak == 0.0:
                if len(st.history) < 2:
                    has_local_warming = True
                elif slope >= _ACTIVE_MODERATE_SLOPE_C_PER_H:
                    has_local_warming = (
                        local_rise > 0.0 or recent_local_rise >= _ACTIVE_SLOPE_EXCESS_C
                    )
                else:
                    has_local_warming = local_rise > 0.0 and meaningful_local_rise
                can_start = firing_now and has_local_warming
            elif competing_peak > 0.0:
                can_start = (
                    firing_now
                    and local_rise > 0.0
                    and meaningful_local_rise
                    and excess > st.competing_peak
                )
                started_from_competing = can_start
            else:
                tail_rise = (
                    r.temp_c - st.tail_min_local
                    if st.tail_min_local is not None
                    else 0.0
                )
                tail_breakout = tail_rise >= _TAIL_NEW_FIRE_RISE_C or math.isclose(
                    tail_rise, _TAIL_NEW_FIRE_RISE_C, rel_tol=0.0, abs_tol=1e-9
                )
                can_start = firing_now and local_rise > 0.0 and tail_breakout
                if can_start:
                    st.competing_peak = 0.0
                    st.competing_until_ts = 0.0
                    st.tail_min_local = None
                    started_from_competing = True

            if (
                can_start
                and r.source_kind == EXTERNAL_HEAT_KIND_FIREPLACE
                and self._isolated_jump(st.history)
            ):
                return "uncertain", False, False, 0.0, 0.0, 0.0
            if can_start:
                st.episode = _RoomEpisode(
                    start_ts=now_ts,
                    start_indoor=indoor_temp,
                    peak_excess=excess,
                    peak_ts=now_ts,
                    peak_indoor=indoor_temp,
                    firing=True,
                    interrupted=len(st.history) < 2 or started_from_competing,
                )
                ep = st.episode
            else:
                return "ok", False, False, 0.0, 0.0, prof.afterheat_half_life_min / 60.0
        else:
            # Keep the whole fire's maximum for the profile. A smaller
            # second load cools relative to its own peak.
            phase_peak = ep.peak_excess if ep.phase_peak is None else ep.phase_peak
            ep.peak_excess = max(ep.peak_excess, excess)
            ep.peak_indoor = max(ep.peak_indoor, indoor_temp)
            if ep.firing:
                if excess > phase_peak:
                    phase_peak = ep.phase_peak = excess
                    ep.peak_ts = now_ts
                elif excess >= 0.95 * phase_peak and slope >= 0.05:
                    ep.peak_ts = now_ts
                peaked_and_cooling = (
                    (excess <= phase_peak - 0.35 and slope <= -0.10)
                    or (
                        (now_ts - ep.peak_ts) >= 1800.0
                        and slope <= 0.05
                        and excess < phase_peak - 0.15
                    )
                    or not firing_now
                )
                if peaked_and_cooling and not (
                    slope >= _ACTIVE_SLOPE_MIN_C_PER_H and excess >= 0.9 * phase_peak
                ):
                    ep.firing = False
                    ep.afterheat_min_local = r.temp_c
            else:
                ep.afterheat_min_local = (
                    r.temp_c
                    if ep.afterheat_min_local is None
                    else min(ep.afterheat_min_local, r.temp_c)
                )
                local_slope = self._compute_slope(st.history, now_ts, r.temp_c, 2)
                relight_rise = max(local_rise, r.temp_c - ep.afterheat_min_local)
                large_step = local_rise >= _ACTIVE_SLOPE_EXCESS_C or math.isclose(
                    local_rise, _ACTIVE_SLOPE_EXCESS_C, rel_tol=0.0, abs_tol=1e-9
                )
                enough_local_rise = (
                    relight_rise >= _RELIGHT_MIN_LOCAL_RISE_C
                    or math.isclose(
                        relight_rise,
                        _RELIGHT_MIN_LOCAL_RISE_C,
                        rel_tol=0.0,
                        abs_tol=1e-9,
                    )
                )
                # Weak evidence must also sustain firing with meaningful local rise.
                # A strong renewed rise can arrive outside the slope window.
                strong_rise = excess >= _ACTIVE_EXCESS_STRONG_C and (
                    slope >= _ACTIVE_MODERATE_SLOPE_C_PER_H or large_step
                )
                if (
                    local_rise > 0.0
                    and enough_local_rise
                    and firing_now
                    and excess >= 0.8
                    # A falling house temperature can exaggerate the relative slope.
                    and (
                        large_step
                        or local_slope
                        >= (_ACTIVE_MODERATE_SLOPE_C_PER_H if strong_rise else 0.6)
                    )
                    and (slope >= 0.6 or strong_rise)
                    and (not large_step or not self._isolated_jump(st.history))
                ):
                    ep.firing = True
                    ep.phase_peak = excess
                    ep.peak_ts = now_ts
                    ep.half_decayed_min = None
                    ep.afterheat_min_local = None

            if (
                (not ep.firing)
                and ep.half_decayed_min is None
                and excess <= 0.5 * ep.peak_excess
            ):
                ep.half_decayed_min = max(10.0, (now_ts - ep.peak_ts) / 60.0)

            hl_h = prof.afterheat_half_life_min / 60.0
            gain_c = min(6.0, max(0.0, excess * prof.spread_ratio * 1.4))
            afterheat_elapsed_h = (now_ts - ep.peak_ts) / 3600.0
            max_ah_h = (
                min(_MAX_AFTERHEAT_HOURS, max(2.0, 2.5 * hl_h))
                if prof.episodes > 0
                else _MAX_AFTERHEAT_HOURS
            )
            weak_tail = excess < 0.25 * ep.peak_excess and gain_c < 0.25
            if (not ep.firing) and (
                excess < _AFTERHEAT_MIN_EXCESS_C
                or afterheat_elapsed_h >= max_ah_h
                or weak_tail
            ):
                completed.append((prof, ep))
                st.episode = None
                return "ok", False, False, 0.0, 0.0, hl_h

        hl_h = prof.afterheat_half_life_min / 60.0
        gain_c = min(6.0, max(0.0, excess * prof.spread_ratio * 1.4))
        if ep.firing:
            elapsed_m = (now_ts - ep.start_ts) / 60.0
            rem_fire_m = (
                max(15.0, prof.typical_duration_min - elapsed_m)
                if prof.episodes > 0
                else 45.0
            )
            rem_h = min(8.0, rem_fire_m / 60.0 + hl_h)
            return "ok", True, False, round(gain_c, 2), round(rem_h, 2), round(hl_h, 2)

        frac = _clamp(excess / max(0.5, ep.peak_excess), 0.15, 1.0)
        rem_h = min(8.0, max(0.25, hl_h * frac))
        return "ok", False, True, round(gain_c, 2), round(rem_h, 2), round(hl_h, 2)

    @staticmethod
    def _classify_aux_reading(r: AuxApplianceReading) -> tuple[bool, str]:
        """Classify activity for observation. Electrical input is not delivered heat."""
        if not r.valid:
            return False, "unavailable"
        c_state = (r.climate_state or "").strip().lower()
        h_act = (r.hvac_action or "").strip().lower()

        p_age = (
            r.power_age_seconds if r.power_age_seconds is not None else r.age_seconds
        )
        c_age = (
            r.climate_age_seconds
            if r.climate_age_seconds is not None
            else r.age_seconds
        )
        s_age = (
            r.status_age_seconds if r.status_age_seconds is not None else r.age_seconds
        )

        climate_fresh = c_age <= _APPLIANCE_STATE_STALE_SECONDS
        climate_stale = h_act in _HVAC_ACTIVE_HEATING and not climate_fresh
        stale_mode = not climate_fresh and bool(c_state or h_act)
        if not climate_fresh:
            c_state = h_act = ""

        thr = (
            _LLVP_ACTIVE_POWER_W_HEAT
            if h_act in _HVAC_ACTIVE_HEATING
            else _LLVP_ACTIVE_POWER_W_GENERAL
        )
        power_finite = r.power_w is not None and math.isfinite(r.power_w)
        power_over_thr = power_finite and float(r.power_w) >= thr
        power_stale = power_over_thr and (p_age > _APPLIANCE_POWER_STALE_SECONDS)
        status_stale = (r.active_binary is True) and (
            s_age > _APPLIANCE_STATE_STALE_SECONDS
        )
        powered = power_over_thr and not power_stale
        low = (
            power_finite
            and not power_over_thr
            and p_age <= _APPLIANCE_POWER_STALE_SECONDS
        )
        requested = h_act in _HVAC_ACTIVE_HEATING or (
            r.active_binary is True and not status_stale
        )
        # Some integrations derive idle from the rounded room temperature.
        idle_in_heat = c_state == "heat" and h_act == "idle"
        if h_act in ("cooling", "drying"):
            return False, "non_heating"
        if r.source_kind == EXTERNAL_HEAT_KIND_AUX_HEATPUMP:
            # Power alone cannot distinguish heating from cooling.
            if (
                stale_mode
                and powered
                and not requested
                and not (
                    r.active_binary is False and s_age <= _APPLIANCE_STATE_STALE_SECONDS
                )
            ):
                return True, "direction_unknown"
            if (
                c_state in ("cool", "dry")
                and not h_act
                and (not low or r.power_w >= _LLVP_ACTIVE_POWER_W_HEAT)
            ):
                return False, "uncertain"
            if c_state == "heat" and h_act in ("", "idle") and not requested:
                if power_stale and idle_in_heat:
                    return False, "uncertain"
                if low and r.power_w >= _LLVP_ACTIVE_POWER_W_HEAT:
                    return False, "uncertain"
        if c_state in _CLIMATE_EXPLICIT_OFF or (
            h_act in _HVAC_EXPLICIT_NON_HEATING and not idle_in_heat
        ):
            return False, "conflict" if powered or requested else "ok"
        if (
            powered
            and r.active_binary is False
            and s_age <= _APPLIANCE_STATE_STALE_SECONDS
        ):
            return False, "conflict"
        if powered and idle_in_heat:
            return True, "conflict"
        if low:
            return False, "ok"
        active = powered or (requested and not idle_in_heat)
        return active, "stale" if power_stale or climate_stale or status_stale else "ok"

    def _direct_stove(self, reading, active, status, now_ts):
        """Keep the legacy direct fireplace profile separate from room channels."""
        sid = reading.source_id
        profile = self._get_profile(sid, EXTERNAL_HEAT_KIND_FIREPLACE)
        st = self._stoves.setdefault(sid, _StoveState())
        if not active:
            duration = (now_ts - st.start_ts) / 60 if st.start_ts is not None else 0
            if status == "ok" and st.active and duration >= 10:
                alpha = 0.35 if profile.episodes else 1.0
                profile.typical_peak_kw += alpha * (
                    st.peak_kw - profile.typical_peak_kw
                )
                profile.typical_duration_min += alpha * (
                    duration - profile.typical_duration_min
                )
                profile.episodes += 1
                profile.profile_basis = "partial_learned"
            if st.active and status == "ok":
                profile.afterheat_half_life_min = 0.0
            self._stoves[sid] = _StoveState(observed_idle=status == "ok")
            return None
        watts = reading.power_w
        kw = max(0, watts / 1000) if watts is not None and math.isfinite(watts) else 1.2
        if not st.active:
            st.start_ts = now_ts if st.observed_idle else None
            st.active = True
        st.peak_kw = max(st.peak_kw, kw)
        half = min(0.5, profile.afterheat_half_life_min / 60)
        remaining = max(0.5, profile.typical_duration_min / 120 + half)
        return (
            True,
            False,
            round(_clamp(kw * 3, 0.5, 6), 2),
            round(remaining, 2),
            round(half, 2),
            sid,
            reading.source_kind,
            reading.source_name or sid,
            profile.profile_basis,
        )

    def update(
        self,
        now: datetime,
        indoor_temp: float,
        room_sources: Sequence[RoomSourceReading] = (),
        aux_sources: Sequence[AuxApplianceReading] = (),
        indoor_report: Optional[float] = None,
    ) -> ExternalHeatState:
        """Observe all configured complementary sources and return aggregate external heat state."""
        if self._pending_rooms:
            configured = {r.source_id for r in room_sources}
            self._pending_rooms = {
                key: value
                for key, value in self._pending_rooms.items()
                if key in configured
            }
        if not room_sources and not aux_sources:
            return NEUTRAL_EXTERNAL_HEAT_STATE

        now_ts = now.timestamp()
        uncertain_heat = False
        health: dict[str, str] = {}
        basis_map: dict[str, str] = {}
        physical_ids = {
            r.source_id: r.physical_source_id or r.source_id for r in room_sources
        }

        def phase(active: bool, afterheat: bool, health: str) -> str:
            if active:
                return "active"
            if afterheat:
                return "afterheat"
            return "idle" if health == "ok" else "unknown"

        activity = {}
        candidates: list[
            tuple[bool, bool, float, float, float, str, str, str, str]
        ] = []

        direct = set()
        observed = None
        inhibit = False
        passive_tail = None
        for a in aux_sources:
            active, status = self._classify_aux_reading(a)
            health[a.source_id] = status
            activity[a.source_id] = phase(active, False, status)
            inhibit |= status in ("conflict", "non_heating", "uncertain")
            if a.source_kind == EXTERNAL_HEAT_KIND_FIREPLACE:
                stove = self._direct_stove(a, active, status, now_ts)
                basis_map[a.source_id] = self._profiles[a.source_id].profile_basis
                if stove:
                    direct.add(a.source_id)
                    candidates.append(stove)
            elif active:
                inhibit = True
                observed = observed or a
        # Snapshot peaks before updating rooms. Passive channels must not suppress a fire.
        peaks: dict[str, float] = {}
        for r in room_sources:
            room = self._rooms.setdefault(r.source_id, _RoomTrackerState())
            if r.source_id in self._pending_rooms:
                self._resume_room(r, room, now_ts, indoor_temp, indoor_report)
            if room.episode is not None:
                peak = room.episode.peak_excess
            else:
                pending_peak = self._pending_rooms.get(r.source_id, {}).get("peak", 0.0)
                peak = (
                    float(pending_peak)
                    if type(pending_peak) in (float, int)
                    and math.isfinite(pending_peak)
                    and pending_peak > 0
                    else 0.0
                )
            key = physical_ids[r.source_id]
            peaks[key] = max(peaks.get(key, 0.0), peak)

        completed = []
        passive_ids = {
            physical_ids[r.source_id]
            for r in room_sources
            if r.source_kind
            in (EXTERNAL_HEAT_KIND_OTHER, EXTERNAL_HEAT_KIND_AUX_HEATPUMP)
        }
        for r in room_sources:
            key = physical_ids[r.source_id]
            passive = key in passive_ids
            competing = max(
                (
                    v
                    for k, v in peaks.items()
                    if k != key and (k in passive_ids) == passive
                ),
                default=0.0,
            )
            if key in direct:
                competing = 0.0
                if room := self._rooms.get(r.source_id):
                    room.competing_peak = 0.0
                    room.competing_until_ts = 0.0
                    room.tail_min_local = None
            st_h, act, ah, gain, rem, hl = self._update_room(
                r, now_ts, indoor_temp, competing, completed
            )
            room = self._rooms[r.source_id]
            uncertain = (
                st_h == "ok"
                and not act
                and not ah
                and r.temp_c is not None
                and r.temp_c > indoor_temp
                and room.competing_peak > 0.0
                and now_ts < room.competing_until_ts
                and room.baseline is not None
                and r.temp_c - indoor_temp - room.baseline >= _AFTERHEAT_MIN_EXCESS_C
            )
            if st_h == "uncertain":
                inhibit = True
            if passive:
                inhibit |= act or ah or uncertain
                if ah:
                    passive_tail = r
                if act and not observed:
                    observed = r
            else:
                uncertain_heat |= uncertain
            activity[r.source_id] = "unknown" if uncertain else phase(act, ah, st_h)
            health[r.source_id] = st_h
            if passive:
                continue
            b = self._get_profile(r.source_id, r.source_kind).profile_basis
            basis_map[r.source_id] = b
            if act or ah:
                candidates.append(
                    (
                        act,
                        ah,
                        gain,
                        rem,
                        hl,
                        r.source_id,
                        r.source_kind,
                        r.source_name or r.source_id,
                        b,
                    )
                )

        # Fit spread/duration only when the room signal can be attributed.
        # Direct and room channels of the same stove count once.
        fires = {physical_ids.get(c[5], c[5]) for c in candidates}
        if inhibit or len(fires) > 1:
            for r in room_sources:
                if ep := self._rooms[r.source_id].episode:
                    ep.interrupted = True

        else:
            # Even the final room sample can be affected by another appliance.
            for profile, episode in completed:
                self._finalize_room_episode(profile, episode, now_ts)
                if profile.source_id in basis_map:
                    basis_map[profile.source_id] = profile.profile_basis

        if not candidates:
            idle_basis = next(iter(basis_map.values()), "heuristic_default")
            primary = observed or passive_tail
            primary_id = (
                physical_ids.get(primary.source_id, primary.source_id)
                if primary
                else None
            )
            return ExternalHeatState(
                active=observed is not None,
                afterheat=observed is None and passive_tail is not None,
                learning_inhibited=uncertain_heat or inhibit,
                reason="external_heat_active"
                if observed
                else "external_afterheat"
                if passive_tail
                else "source_uncertain"
                if uncertain_heat or inhibit
                else "none",
                estimated_gain_c=0.0,
                estimated_remaining_hours=0.0,
                afterheat_half_life_hours=0.0,
                primary_source=primary_id,
                source_kind=primary.source_kind if primary else "none",
                cost_kind="purchased"
                if observed and observed.source_kind == EXTERNAL_HEAT_KIND_AUX_HEATPUMP
                else "unknown"
                if observed
                else "none",
                sensor_health=health,
                primary_source_name=(primary.source_name or primary_id)
                if primary
                else None,
                primary_profile_basis="observation" if primary else idle_basis,
                source_profile_basis=basis_map,
                source_activity=activity,
                control_guard=False,
                uncertain_heat=uncertain_heat,
            )

        # Prioritize active firing over afterheat, then highest thermal gain
        candidates.sort(key=lambda c: (1 if c[0] else 0, c[2]), reverse=True)
        (
            act_best,
            ah_best,
            _,
            _,
            hl_best,
            sid_best,
            kind_best,
            sname_best,
            basis_best,
        ) = candidates[0]
        any_active = any(c[0] for c in candidates)
        any_afterheat = (not any_active) and any(c[1] for c in candidates)
        gains = {}
        for candidate in candidates:
            source = physical_ids.get(candidate[5], candidate[5])
            gains[source] = max(
                gains.get(source, (0.0, 0.0)), (candidate[2], candidate[3])
            )
        total_gain = min(6.0, sum(g for g, _ in gains.values()))
        max_rem = max(hours for _, hours in gains.values())
        control_guard = any_active or (
            any_afterheat and total_gain >= _MIN_LEARNING_INHIBIT_GAIN_C
        )
        learning_inhibited = uncertain_heat or control_guard or inhibit
        reason = "external_heat_active" if any_active else "external_afterheat"

        cost_kind = "mixed" if observed else "free"

        return ExternalHeatState(
            active=any_active,
            afterheat=any_afterheat,
            learning_inhibited=learning_inhibited,
            reason=reason,
            estimated_gain_c=round(total_gain, 2),
            estimated_remaining_hours=round(max_rem, 2),
            afterheat_half_life_hours=round(hl_best, 2),
            primary_source=sid_best,
            source_kind=kind_best,
            sensor_health=health,
            primary_source_name=sname_best,
            primary_profile_basis=basis_best,
            source_profile_basis=basis_map,
            source_activity=activity,
            heat_curves=tuple(sorted(gains.values())),
            control_guard=control_guard,
            uncertain_heat=uncertain_heat,
            cost_kind=cost_kind,
        )
