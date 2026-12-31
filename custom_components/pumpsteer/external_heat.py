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
_ROOM_TIMING_GAP_MAX_SECONDS = 900.0
_ROOM_AMPLITUDE_GAP_MAX_SECONDS = 1800.0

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
class RoomSpreadProfile:
    """Passive, weight-independent heat-spread signature for one (source, room) pair."""

    episodes: int = 0
    typical_rise_c: float = 0.0
    spread_ratio: float = 0.0
    onset_lag_min: Optional[float] = None
    onset_samples: int = 0
    afterheat_half_life_min: Optional[float] = None
    afterheat_samples: int = 0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "episodes": int(self.episodes),
            "typical_rise_c": round(self.typical_rise_c, 3),
            "spread_ratio": round(self.spread_ratio, 3),
        }
        if self.afterheat_half_life_min is not None:
            out["afterheat_half_life_min"] = round(self.afterheat_half_life_min, 1)
        if self.afterheat_samples > 0:
            out["afterheat_samples"] = int(self.afterheat_samples)
        if self.onset_lag_min is not None:
            out["onset_lag_min"] = round(self.onset_lag_min, 1)
        if self.onset_samples > 0:
            out["onset_samples"] = int(self.onset_samples)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Optional["RoomSpreadProfile"]:
        try:
            episodes = max(0, int(data.get("episodes", 0) or 0))
            if episodes <= 0:
                return None
            lag_raw = data.get("onset_lag_min")
            lag = _clamp(float(lag_raw), 0.0, 480.0) if lag_raw is not None else None
            onset_raw = data.get("onset_samples")
            if onset_raw is not None:
                onset_samples = max(0, int(onset_raw))
            else:
                onset_samples = 1 if lag is not None else 0
            if lag is None:
                onset_samples = 0
            hl_raw = data.get("afterheat_half_life_min")
            hl = _clamp(float(hl_raw), 10.0, 480.0) if hl_raw is not None else None
            samples_raw = data.get("afterheat_samples")
            if samples_raw is not None:
                samples = max(0, int(samples_raw))
            else:
                samples = 1 if hl is not None else 0
            if hl is None:
                samples = 0
            prof = cls(
                episodes=episodes,
                typical_rise_c=max(0.0, float(data.get("typical_rise_c", 0.0) or 0.0)),
                spread_ratio=_clamp(
                    float(data.get("spread_ratio", 0.0) or 0.0), 0.0, 1.5
                ),
                onset_lag_min=lag,
                onset_samples=onset_samples,
                afterheat_half_life_min=hl,
                afterheat_samples=samples,
            )
            return (
                prof
                if all(
                    math.isfinite(v)
                    for v in vars(prof).values()
                    if isinstance(v, float)
                )
                else None
            )
        except (TypeError, ValueError, OverflowError):
            return None


@dataclass
class ExternalSourceProfile:
    """Learned thermal signature for one complementary heat source."""

    source_id: str
    source_kind: str
    episodes: int = 0
    typical_peak_c: float = 0.0
    typical_duration_min: float = 60.0
    spread_ratio: float = 0.45
    afterheat_half_life_min: float = 90.0
    profile_basis: str = "heuristic_default"
    room_spread: dict[str, RoomSpreadProfile] = field(default_factory=dict)
    spread_samples: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source_id": self.source_id,
            "source_kind": self.source_kind,
            "episodes": int(self.episodes),
            "typical_peak_c": round(self.typical_peak_c, 3),
            "typical_duration_min": round(self.typical_duration_min, 1),
            "spread_ratio": round(self.spread_ratio, 3),
            "afterheat_half_life_min": round(self.afterheat_half_life_min, 1),
            "profile_basis": self.profile_basis,
        }
        if self.spread_samples is not None and self.spread_samples != self.episodes:
            out["spread_samples"] = int(self.spread_samples)
        if self.room_spread:
            out["room_spread"] = {
                rid: rs.to_dict() for rid, rs in sorted(self.room_spread.items())
            }
        return out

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
            room_spread: dict[str, RoomSpreadProfile] = {}
            raw_rs = data.get("room_spread")
            if isinstance(raw_rs, Mapping):
                for rid, rdata in raw_rs.items():
                    if isinstance(rid, str) and rid and isinstance(rdata, Mapping):
                        parsed_rs = RoomSpreadProfile.from_dict(rdata)
                        if parsed_rs is not None:
                            room_spread[rid] = parsed_rs
            raw_spread_n = data.get("spread_samples")
            spread_samples = (
                max(0, min(episodes, int(raw_spread_n)))
                if raw_spread_n is not None
                else None
            )
            # Silently ignore legacy recovery_shortfall_c / typical_peak_kw for clean upgrades.
            profile = cls(
                source_id=sid,
                source_kind=kind,
                episodes=episodes,
                typical_peak_c=max(0.0, float(data.get("typical_peak_c", 0.0) or 0.0)),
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
                room_spread=room_spread,
                spread_samples=spread_samples,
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
    """Combined external-heat status used by learning guards, planner, and panel."""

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
    control_guard: bool = False
    uncertain_heat: bool = False
    cost_kind: str = "none"

    @property
    def controllable_heat(self) -> bool:
        """Only attributed room heat can modify an economic decision."""
        return self.active and self.control_guard

    @property
    def learning_blocked(self) -> bool:
        """Single unified gate protecting physical models across active fire and afterheat."""
        return self.learning_inhibited or self.afterheat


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
    room_start: dict[str, float] = field(default_factory=dict)
    room_peak: dict[str, float] = field(default_factory=dict)
    room_peak_ts: dict[str, float] = field(default_factory=dict)
    room_onset_min: dict[str, float] = field(default_factory=dict)
    room_half_decayed_min: dict[str, float] = field(default_factory=dict)
    room_last_ts: dict[str, float] = field(default_factory=dict)
    room_dirty: set[str] = field(default_factory=set)
    has_room_tracking: bool = False
    room_peak_precise: dict[str, bool] = field(default_factory=dict)
    room_onset_seen: set[str] = field(default_factory=set)
    room_half_decayed_seen: set[str] = field(default_factory=set)


@dataclass
class _RoomTrackerState:
    entity_id: Optional[str] = None
    baseline: Optional[float] = None
    quiet_samples: int = 0
    room_baselines: dict[str, float] = field(default_factory=dict)
    room_quiet_samples: dict[str, int] = field(default_factory=dict)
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
        self._restart_ts = 0.0
        self._indoor_identity = None
        self._profiles: dict[str, ExternalSourceProfile] = {}
        self._rooms: dict[str, _RoomTrackerState] = {}
        self._stoves: dict[str, _StoveState] = {}

    @property
    def profiles(self) -> dict[str, ExternalSourceProfile]:
        return dict(self._profiles)

    def room_spread_summary(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Passive per-(source, room) heat-spread profiles for display/diagnostics."""
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for sid, prof in self._profiles.items():
            if prof.room_spread:
                out[sid] = {
                    rid: rs.to_dict() for rid, rs in sorted(prof.room_spread.items())
                }
        return out

    def _evict_if_full(self) -> None:
        while len(self._profiles) >= _MAX_PROFILES:
            victim = min(
                self._profiles.items(),
                key=lambda item: (0 if item[1].episodes == 0 else 1, item[1].episodes),
            )[0]
            self._profiles.pop(victim, None)
            self._rooms.pop(victim, None)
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

    @staticmethod
    def _clean_room_temps(
        room_temps: Optional[Mapping[str, float]],
    ) -> dict[str, float]:
        if not room_temps:
            return {}
        return {
            rid: float(t)
            for rid, t in room_temps.items()
            if t is not None and math.isfinite(t)
        }

    @staticmethod
    def _aggregate_signed(
        temp_c: float,
        valid_rooms: Mapping[str, float],
        room_baselines: dict[str, float],
        *,
        create_missing: bool = True,
    ) -> Optional[float]:
        signed_excesses = []
        for rid, t_r in valid_rooms.items():
            raw_r = temp_c - t_r
            if rid not in room_baselines:
                if not create_missing:
                    continue
                room_baselines[rid] = _clamp(
                    raw_r, -_INITIAL_BASELINE_CLAMP_C, _INITIAL_BASELINE_CLAMP_C
                )
            signed_excesses.append(raw_r - room_baselines[rid])
        if not signed_excesses:
            return None
        if len(signed_excesses) >= 3:
            s_ord = sorted(signed_excesses)
            mid = len(s_ord) // 2
            return (
                s_ord[mid]
                if len(s_ord) % 2 == 1
                else 0.5 * (s_ord[mid - 1] + s_ord[mid])
            )
        return math.fsum(signed_excesses) / len(signed_excesses)

    def observe_composition(self, identity):
        """Reset baselines only on complete physical swap, never on weights or 1-room dropout."""
        if identity is None:
            self._rooms.clear()
            self._indoor_identity = None
            return
        if identity != self._indoor_identity:
            keep_healthy_peers = (
                self._indoor_identity is not None
                and any(st.room_baselines for st in self._rooms.values())
                and isinstance(identity, tuple)
                and isinstance(self._indoor_identity, tuple)
                and bool(set(identity) & set(self._indoor_identity))
            )
            if self._indoor_identity is not None and not keep_healthy_peers:
                self._rooms.clear()
            self._indoor_identity = identity

    def export_observations(self):
        rows = {sid: dict(row) for sid, row in self._pending_rooms.items()}
        for sid, room in self._rooms.items():
            ep = room.episode
            if (ep or room.competing_peak > 0) and room.history and room.entity_id:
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
                if room.room_baselines:
                    rows[sid]["room_baselines"] = {
                        rid: round(val, 4) for rid, val in room.room_baselines.items()
                    }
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

    def _resume_room(self, r, st, now, indoor, indoor_report, room_temps=None):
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
        saved_rb = row.get("room_baselines")
        if isinstance(saved_rb, Mapping):
            for rid, val in saved_rb.items():
                if (
                    isinstance(rid, str)
                    and rid
                    and type(val) in (float, int)
                    and math.isfinite(val)
                    and -_BASELINE_CLAMP_C <= val <= _BASELINE_CLAMP_C
                ):
                    st.room_baselines[rid] = float(val)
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
        valid_rooms = self._clean_room_temps(room_temps)
        ref_indoor = (
            math.fsum(valid_rooms.values()) / len(valid_rooms)
            if valid_rooms
            else indoor
        )
        if valid_rooms:
            agg = self._aggregate_signed(
                r.temp_c, valid_rooms, st.room_baselines, create_missing=False
            )
            excess = agg if agg is not None else (r.temp_c - ref_indoor - baseline)
        else:
            excess = r.temp_c - indoor - baseline
        if peak > 0 and excess >= _AFTERHEAT_MIN_EXCESS_C:
            is_firing = row["firing"] and excess >= _ACTIVE_EXCESS_STRONG_C
            st.episode = _RoomEpisode(
                now,
                ref_indoor,
                peak,
                peak_ts,
                ref_indoor,
                firing=is_firing,
                phase_peak=excess if is_firing else None,
                interrupted=True,
                afterheat_min_local=None if is_firing else r.temp_c,
            )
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
        had_room_tracking = bool(ep.has_room_tracking or ep.room_start or ep.room_dirty)
        clean_rids = [
            rid
            for rid in ep.room_start
            if rid not in ep.room_dirty
            and end_ts - ep.room_last_ts.get(rid, 0.0)
            <= _ROOM_AMPLITUDE_GAP_MAX_SECONDS
        ]
        obs_spread: Optional[float]
        if clean_rids:
            indoor_rise = math.fsum(
                max(0.0, ep.room_peak.get(rid, ep.room_start[rid]) - ep.room_start[rid])
                for rid in clean_rids
            ) / len(clean_rids)
            obs_spread = _clamp(indoor_rise / max(0.8, ep.peak_excess), 0.15, 1.0)
        elif had_room_tracking:
            # Per-room tracking was active, yet zero rooms passed quality gates:
            # never fall back to dirty/unverified peak_indoor - start_indoor.
            obs_spread = None
        else:
            indoor_rise = max(0.0, ep.peak_indoor - ep.start_indoor)
            obs_spread = _clamp(indoor_rise / max(0.8, ep.peak_excess), 0.15, 1.0)
        hl_min = (
            _clamp(ep.half_decayed_min, 10.0, 480.0)
            if ep.half_decayed_min is not None
            else _clamp((end_ts - ep.peak_ts) / 60.0 * 0.7, 15.0, 480.0)
        )
        alpha = 0.5 if prof.episodes == 0 else 0.35
        prior_spread_n = (
            prof.episodes if prof.spread_samples is None else prof.spread_samples
        )
        if prof.episodes == 0:
            prof.typical_peak_c = ep.peak_excess
            prof.typical_duration_min = firing_dur_min
            prof.afterheat_half_life_min = hl_min
        else:
            prof.typical_peak_c = (
                1.0 - alpha
            ) * prof.typical_peak_c + alpha * ep.peak_excess
            prof.typical_duration_min = (
                1.0 - alpha
            ) * prof.typical_duration_min + alpha * firing_dur_min
            prof.afterheat_half_life_min = _clamp(
                (1.0 - alpha) * prof.afterheat_half_life_min + alpha * hl_min,
                10.0,
                480.0,
            )
        if obs_spread is not None:
            if prior_spread_n == 0:
                prof.spread_ratio = obs_spread
            else:
                sa = 0.5 if prior_spread_n == 1 else 0.35
                prof.spread_ratio = _clamp(
                    (1.0 - sa) * prof.spread_ratio + sa * obs_spread, 0.15, 1.0
                )
            if prof.spread_samples is not None:
                prof.spread_samples = prior_spread_n + 1
        elif prof.spread_samples is None:
            prof.spread_samples = prof.episodes
        prof.episodes += 1
        prof.profile_basis = "learned"
        # Passive per-room heat-spread learning (independent of comfort weights).
        # Skip dirty/dropped rooms so healthy peers continue learning while prior data stays intact.
        for rid in clean_rids:
            start_t = ep.room_start[rid]
            peak_rise = max(0.0, ep.room_peak.get(rid, start_t) - start_t)
            r_ratio = _clamp(peak_rise / max(0.8, ep.peak_excess), 0.0, 1.5)
            r_lag = ep.room_onset_min.get(rid)
            r_hl_raw = ep.room_half_decayed_min.get(rid)
            r_hl = _clamp(r_hl_raw, 10.0, 480.0) if r_hl_raw is not None else None
            existing = prof.room_spread.get(rid)
            if existing is None or existing.episodes == 0:
                prof.room_spread[rid] = RoomSpreadProfile(
                    episodes=1,
                    typical_rise_c=peak_rise,
                    spread_ratio=r_ratio,
                    onset_lag_min=r_lag,
                    onset_samples=1 if r_lag is not None else 0,
                    afterheat_half_life_min=r_hl,
                    afterheat_samples=1 if r_hl is not None else 0,
                )
            else:
                ra = 0.5 if existing.episodes == 1 else 0.35
                existing.typical_rise_c = (
                    1.0 - ra
                ) * existing.typical_rise_c + ra * peak_rise
                existing.spread_ratio = _clamp(
                    (1.0 - ra) * existing.spread_ratio + ra * r_ratio, 0.0, 1.5
                )
                if r_lag is not None:
                    if existing.onset_samples == 0 or existing.onset_lag_min is None:
                        existing.onset_lag_min = r_lag
                    else:
                        la = 0.5 if existing.onset_samples == 1 else 0.35
                        existing.onset_lag_min = (
                            1.0 - la
                        ) * existing.onset_lag_min + la * r_lag
                    existing.onset_samples += 1
                if r_hl is not None:
                    if existing.afterheat_samples == 0 or (
                        existing.afterheat_half_life_min is None
                    ):
                        existing.afterheat_half_life_min = r_hl
                    else:
                        ha = 0.5 if existing.afterheat_samples == 1 else 0.35
                        existing.afterheat_half_life_min = _clamp(
                            (1.0 - ha) * existing.afterheat_half_life_min + ha * r_hl,
                            10.0,
                            480.0,
                        )
                    existing.afterheat_samples += 1
                existing.episodes += 1

    @staticmethod
    def _record_room_spread_step(
        ep: _RoomEpisode,
        room_temps: Optional[Mapping[str, float]],
        now_ts: float,
        *,
        room_report_times: Optional[Mapping[str, float]] = None,
        is_start: bool = False,
    ) -> None:
        if room_temps is None and room_report_times is None:
            return
        ep.has_room_tracking = True
        valid = {
            rid: float(temp)
            for rid, temp in (room_temps or {}).items()
            if temp is not None and math.isfinite(temp)
        }

        def _report_ts(rid: str) -> Optional[float]:
            if room_report_times is None:
                return now_ts
            raw = room_report_times.get(rid)
            if (
                raw is None
                or type(raw) not in (int, float)
                or not math.isfinite(raw)
                or raw > now_ts
            ):
                return None
            return float(raw)

        if is_start:
            for rid, temp in valid.items():
                rep_ts = _report_ts(rid)
                if rep_ts is None or now_ts - rep_ts > _ROOM_AMPLITUDE_GAP_MAX_SECONDS:
                    ep.room_dirty.add(rid)
                    continue
                ep.room_start[rid] = temp
                ep.room_peak[rid] = temp
                ep.room_peak_ts[rid] = rep_ts
                ep.room_peak_precise[rid] = (
                    now_ts - rep_ts <= _ROOM_TIMING_GAP_MAX_SECONDS
                )
                ep.room_last_ts[rid] = rep_ts
            return
        for rid in ep.room_start:
            if rid in ep.room_dirty:
                continue
            prev_ts = ep.room_last_ts.get(rid, ep.start_ts)
            if rid not in valid:
                if now_ts - prev_ts > _ROOM_AMPLITUDE_GAP_MAX_SECONDS:
                    ep.room_dirty.add(rid)
                continue
            rep_ts = _report_ts(rid)
            if rep_ts is None:
                ep.room_dirty.add(rid)
                continue
            # Repeated reads of the same report (or backward timestamps) add zero evidence.
            if rep_ts <= prev_ts:
                if now_ts - prev_ts > _ROOM_AMPLITUDE_GAP_MAX_SECONDS:
                    ep.room_dirty.add(rid)
                continue
            gap_s = rep_ts - prev_ts
            if (
                gap_s > _ROOM_AMPLITUDE_GAP_MAX_SECONDS
                or now_ts - rep_ts > _ROOM_AMPLITUDE_GAP_MAX_SECONDS
            ):
                ep.room_dirty.add(rid)
                continue
            temp = valid[rid]
            ep.room_last_ts[rid] = rep_ts
            precise_step = gap_s <= _ROOM_TIMING_GAP_MAX_SECONDS
            start_t = ep.room_start[rid]
            rise = temp - start_t
            prev_peak = ep.room_peak.get(rid, start_t)
            if temp > prev_peak:
                ep.room_peak[rid] = temp
                ep.room_peak_ts[rid] = rep_ts
                ep.room_peak_precise[rid] = precise_step
                ep.room_half_decayed_min.pop(rid, None)
                ep.room_half_decayed_seen.discard(rid)
            elif rid not in ep.room_peak:
                ep.room_peak[rid] = temp
                ep.room_peak_ts[rid] = rep_ts
                ep.room_peak_precise[rid] = precise_step
            if rid not in ep.room_onset_seen and rise >= 0.15:
                ep.room_onset_seen.add(rid)
                if precise_step:
                    ep.room_onset_min[rid] = max(0.0, (rep_ts - ep.start_ts) / 60.0)
            peak_rise = ep.room_peak[rid] - start_t
            if (
                not ep.firing
                and peak_rise >= 0.2
                and rid not in ep.room_half_decayed_seen
                and rise <= 0.5 * peak_rise
            ):
                ep.room_half_decayed_seen.add(rid)
                if precise_step and ep.room_peak_precise.get(rid, True):
                    ep.room_half_decayed_min[rid] = max(
                        10.0, (rep_ts - ep.room_peak_ts.get(rid, ep.peak_ts)) / 60.0
                    )
        for rid in valid:
            if rid not in ep.room_start:
                ep.room_dirty.add(rid)

    def _update_room(
        self,
        r: RoomSourceReading,
        now_ts: float,
        indoor_temp: float,
        competing_peak: float,
        completed: list[tuple[ExternalSourceProfile, _RoomEpisode]],
        room_temps: Optional[Mapping[str, float]] = None,
        room_report_times: Optional[Mapping[str, float]] = None,
    ) -> tuple[str, bool, bool, float, float, float]:
        """Return (health, active, afterheat, gain_c, remaining_h, half_life_h)."""
        prof = self._get_profile(r.source_id, r.source_kind)
        st = self._rooms.setdefault(r.source_id, _RoomTrackerState())

        st.entity_id = r.entity_id
        if r.source_id in self._pending_rooms:
            return "unavailable", False, False, 0.0, 0.0, 0.0

        # Keep episode identity across a short outage without crediting gain or
        # fitting duration/spread across missing samples.
        valid_rooms = self._clean_room_temps(room_temps)
        ref_indoor = (
            math.fsum(valid_rooms.values()) / len(valid_rooms)
            if valid_rooms
            else indoor_temp
        )
        health = "ok"
        if not r.valid or r.temp_c is None or not math.isfinite(r.temp_c):
            health = "unavailable"
        elif r.age_seconds > _ROOM_STALE_SECONDS:
            health = "stale"
        elif (
            r.unchanged_seconds > _ROOM_FROZEN_SECONDS
            and r.temp_c > ref_indoor + _ROOM_FROZEN_MIN_DELTA_C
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

        # Per-physical-room baselines make detection & episode life invariant to comfort weights
        # and avoid step jumps when one room sensor drops out or returns mid-fire.
        if valid_rooms:
            if st.baseline is None:
                st.baseline = 0.0
            agg_signed = self._aggregate_signed(
                r.temp_c,
                valid_rooms,
                st.room_baselines,
                create_missing=(st.episode is None),
            )
            raw_delta = (
                st.baseline + agg_signed
                if agg_signed is not None
                else r.temp_c - ref_indoor
            )
        else:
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
        if valid_rooms:
            if not competing_uncertain and st.episode is None and abs(slope) <= 0.15:
                for rid, t_r in valid_rooms.items():
                    raw_r = r.temp_c - t_r
                    rb = st.room_baselines[rid]
                    if abs(raw_r - rb) < 1.2:
                        qs = st.room_quiet_samples.get(rid, 0)
                        alpha = 0.15 if qs < 5 else 0.02
                        st.room_baselines[rid] = _clamp(
                            rb + alpha * (raw_r - rb),
                            -_BASELINE_CLAMP_C,
                            _BASELINE_CLAMP_C,
                        )
                        st.room_quiet_samples[rid] = qs + 1
                updated_agg = self._aggregate_signed(
                    r.temp_c, valid_rooms, st.room_baselines, create_missing=False
                )
                if updated_agg is not None:
                    prov_excess = updated_agg
            excess = max(0.0, prov_excess)
        else:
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
        raw_local_surplus = r.temp_c > ref_indoor if valid_rooms else raw_delta > 0
        firing_now = (
            (
                slope >= _ACTIVE_SLOPE_MIN_C_PER_H
                and excess >= _ACTIVE_SLOPE_EXCESS_C
                and (r.source_kind != "fireplace" or raw_local_surplus)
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
                    start_indoor=ref_indoor,
                    peak_excess=excess,
                    peak_ts=now_ts,
                    peak_indoor=ref_indoor,
                    firing=True,
                    interrupted=len(st.history) < 2 or started_from_competing,
                )
                ep = st.episode
                self._record_room_spread_step(
                    ep,
                    valid_rooms if room_temps is not None else None,
                    now_ts,
                    room_report_times=room_report_times,
                    is_start=True,
                )
            else:
                return "ok", False, False, 0.0, 0.0, prof.afterheat_half_life_min / 60.0
        else:
            # Keep the whole fire's maximum for the profile. A smaller
            # second load cools relative to its own peak.
            phase_peak = ep.peak_excess if ep.phase_peak is None else ep.phase_peak
            ep.peak_excess = max(ep.peak_excess, excess)
            ep.peak_indoor = max(ep.peak_indoor, ref_indoor)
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

            self._record_room_spread_step(
                ep,
                valid_rooms if room_temps is not None else None,
                now_ts,
                room_report_times=room_report_times,
            )

            hl_h = prof.afterheat_half_life_min / 60.0
            gain_c = min(6.0, max(0.0, excess * prof.spread_ratio))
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
        gain_c = min(6.0, max(0.0, excess * prof.spread_ratio))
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
        room_temps: Optional[Mapping[str, float]] = None,
        room_report_times: Optional[Mapping[str, float]] = None,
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
        valid_rooms = self._clean_room_temps(room_temps)
        ref_indoor = (
            math.fsum(valid_rooms.values()) / len(valid_rooms)
            if valid_rooms
            else indoor_temp
        )
        # Snapshot peaks before updating rooms. Passive channels must not suppress a fire.
        peaks: dict[str, float] = {}
        for r in room_sources:
            room = self._rooms.setdefault(r.source_id, _RoomTrackerState())
            if r.source_id in self._pending_rooms:
                self._resume_room(
                    r, room, now_ts, indoor_temp, indoor_report, room_temps=room_temps
                )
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
                r,
                now_ts,
                indoor_temp,
                competing,
                completed,
                room_temps=room_temps,
                room_report_times=room_report_times,
            )
            room = self._rooms[r.source_id]
            comp_excess = None
            if r.temp_c is not None and room.baseline is not None:
                if valid_rooms:
                    comp_excess = self._aggregate_signed(
                        r.temp_c, valid_rooms, room.room_baselines, create_missing=False
                    )
                if comp_excess is None:
                    comp_excess = r.temp_c - ref_indoor - room.baseline
            uncertain = (
                st_h == "ok"
                and not act
                and not ah
                and r.temp_c is not None
                and r.temp_c > ref_indoor
                and room.competing_peak > 0.0
                and now_ts < room.competing_until_ts
                and comp_excess is not None
                and comp_excess >= _AFTERHEAT_MIN_EXCESS_C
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
            control_guard=control_guard,
            uncertain_heat=uncertain_heat,
            cost_kind=cost_kind,
        )
