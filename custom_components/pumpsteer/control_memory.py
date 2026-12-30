"""Controller memory, ramp state, and independent HEPS preheat budget tracking."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional

from .control_ramps import (
    BRAKE_RAMP_MAX_DT_SECONDS,
    PREHEAT_RAMP_MAX_DT_SECONDS,
    brake_ramp_step,
    elapsed_seconds,
    preheat_ramp_step,
)
from .price_planner import HEPS_ETA_COP, blocks_overlap
from .settings import BRAKE_HOLD_MINUTES
from .utils import safe_float

SAFE_MODE_STATE_HOLD_SECONDS = 1800.0
RESTORE_BRAKE_RAMP = "brake_ramp"
RESTORE_BRAKE_LAST_T = "brake_last_t"
RESTORE_BRAKE_LAST_EXPENSIVE_T = "brake_last_expensive_t"
RESTORE_WAS_BRAKING = "was_braking_last_cycle"
RESTORE_LAST_CONTROL_T = "last_control_t"
_CONTROL_MEMORY_KEYS = (
    "control_basis",
    "preheat_off_basis",
    "pi_integral",
    "preheat_ramp",
    "heps_brake",
    "heps_block",
    "heps_had_preheat",
)


def parse_saved_time(data: dict[str, Any], key: str) -> Optional[datetime]:
    """Parse a timezone-aware ISO timestamp from restored state data."""
    try:
        value = datetime.fromisoformat(data[key])
        return value if value.utcoffset() is not None else None
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


@dataclass
class PreheatBudget:
    """Time spent preheating for one future peak block, independent of PI holds."""

    block_start: Optional[datetime] = None
    block_end: Optional[datetime] = None
    used_minutes: float = 0.0
    last_tick: Optional[datetime] = None

    def clear(self) -> None:
        self.block_start = None
        self.block_end = None
        self.used_minutes = 0.0
        self.last_tick = None

    def pause(self, now: Optional[datetime] = None) -> None:
        """Stop accruing time without forgetting a valid future peak budget."""
        self.last_tick = None
        self.prune(now)

    def prune(self, now: Optional[datetime] = None) -> None:
        """Discard orphaned or expired budget records."""
        if (
            self.block_start is None
            or self.block_end is None
            or self.block_start.timestamp() >= self.block_end.timestamp()
        ):
            if self.used_minutes or self.block_start or self.block_end:
                self.clear()
            return
        if now is not None and now.timestamp() >= self.block_end.timestamp():
            self.clear()

    def advance(self, now: datetime) -> None:
        """Accumulate elapsed preheat minutes up to 15 min per cycle."""
        self.prune(now)
        if self.last_tick is not None and self.block_start is not None:
            dt_min = min(
                max(0.0, elapsed_seconds(now, self.last_tick) / 60.0),
                15.0,
            )
            self.used_minutes += dt_min

    def active_usage(self, now: datetime) -> Optional[tuple[datetime, datetime, float]]:
        self.prune(now)
        if self.block_start is not None and self.block_end is not None:
            return (self.block_start, self.block_end, self.used_minutes)
        return None

    def record_preheat(
        self,
        now: datetime,
        block_start: Optional[datetime],
        block_end: Optional[datetime],
    ) -> None:
        if block_start is not None and block_end is not None:
            if (
                self.block_start is None
                or self.block_end is None
                or not blocks_overlap(
                    self.block_start, self.block_end, block_start, block_end
                )
            ):
                self.used_minutes = 0.0
            # Preserve elapsed minutes, not obsolete price boundaries.
            self.block_start = block_start
            self.block_end = block_end
        self.last_tick = now

    def window(self) -> Optional[tuple[float, float]]:
        if self.block_start is not None and self.block_end is not None:
            return (self.block_start.timestamp(), self.block_end.timestamp())
        return None

    def export_restore(self, now: Optional[datetime] = None) -> dict[str, Any]:
        self.prune(now)
        if self.used_minutes > 0 and self.block_start and self.block_end:
            return {
                "heps_peak_start": self.block_start.isoformat(),
                "heps_peak_end": self.block_end.isoformat(),
                "heps_used_minutes": self.used_minutes,
            }
        return {}

    def restore(self, data: dict[str, Any], now: datetime) -> None:
        """Restore only spent time for a still-future peak window."""
        start = parse_saved_time(data, "heps_peak_start")
        end = parse_saved_time(data, "heps_peak_end")
        used = safe_float(data.get("heps_used_minutes"), 0)
        if (
            start
            and end
            and used
            and start.timestamp() < end.timestamp()
            and now.timestamp() < end.timestamp()
        ):
            self.block_start = start
            self.block_end = end
            self.used_minutes = used
            self.last_tick = None


@dataclass
class ControlMemory:
    """Single owner of cross-cycle controller memory, ramps, and HEPS runtime state."""

    snapshot: dict[str, Any] = field(default_factory=dict)
    resume_from: Optional[datetime] = None
    last_control_t: Optional[datetime] = None
    controller_held: bool = False
    restored_ramp_pending: bool = False

    brake_ramp: float = 0.0
    brake_last_t: Optional[datetime] = None
    brake_last_expensive_t: Optional[datetime] = None
    preheat_ramp: float = 0.0
    preheat_last_t: Optional[datetime] = None
    was_braking_last_cycle: bool = False

    heps_applied: float = 0.0
    heps_actively_braking: bool = False
    heps_last_t: Optional[datetime] = None
    heps_had_preheat: bool = False
    heps_savings_reference_price: Optional[float] = None
    heps_savings_shift_efficiency: float = HEPS_ETA_COP
    heps_last_preheat_block_price: Optional[float] = None
    heps_last_preheat_shift_efficiency: float = HEPS_ETA_COP
    steady_i: float = 0.0
    steady_i_samples: int = 0
    steady_since: Optional[float] = None

    preheat_budget: PreheatBudget = field(default_factory=PreheatBudget)

    @property
    def learned_offset(self) -> float:
        if self.resume_from is not None or self.steady_i_samples < 12:
            return 0.0
        return max(-4.5, min(0.0, self.steady_i))

    def update_steady_baseline(
        self, integral: float, error: float, now: datetime
    ) -> None:
        """One hour of stable PI for qualification, counted in five-minute units."""
        if abs(error) > 0.20 or not -6 <= integral <= 6:
            self.steady_since = None
            return
        t = now.timestamp()
        if (
            self.steady_since is None
            or not 0 <= t - self.steady_since <= SAFE_MODE_STATE_HOLD_SECONDS
        ):
            self.steady_since = t
            return
        while t - self.steady_since >= 300:
            self.steady_since += 300
            alpha = (
                1
                if not self.steady_i_samples
                else (0.02 if self.steady_i_samples >= 12 else 0.1)
            )
            self.steady_i += alpha * (integral - self.steady_i)
            self.steady_i_samples += 1

    def is_expired(self, now: datetime) -> bool:
        """Return True when safe mode has lasted too long to keep controller memory."""
        if self.last_control_t is None:
            return True
        try:
            elapsed = now.timestamp() - self.last_control_t.timestamp()
        except (AttributeError, OverflowError, OSError, ValueError):
            return True
        # A large clock jump in either direction cannot prove a short outage.
        return abs(elapsed) > SAFE_MODE_STATE_HOLD_SECONDS

    def discard_pending(self, on_discard: Optional[Callable[[], None]] = None) -> None:
        self.snapshot = {}
        self.steady_i = 0.0
        self.steady_i_samples = 0
        self.steady_since = None
        self.resume_from = None
        if on_discard is not None:
            on_discard()

    def clear_brake(self) -> None:
        self.brake_ramp = 0.0
        self.brake_last_t = None
        self.brake_last_expensive_t = None
        self.was_braking_last_cycle = False

    def clear_base_ramps(self) -> None:
        self.clear_brake()
        self.preheat_ramp = 0.0
        self.preheat_last_t = None

    def clear_heps_runtime(
        self,
        *,
        clear_had_preheat: bool = False,
        now: Optional[datetime] = None,
    ) -> None:
        """Reset transient HEPS slew/savings state without discarding a future budget."""
        self.heps_applied = 0.0
        self.heps_actively_braking = False
        self.heps_last_t = None
        self.heps_savings_reference_price = None
        self.heps_savings_shift_efficiency = HEPS_ETA_COP
        self.heps_last_preheat_block_price = None
        self.heps_last_preheat_shift_efficiency = HEPS_ETA_COP
        self.preheat_budget.pause(now)
        if clear_had_preheat:
            self.heps_had_preheat = False

    def reset(
        self,
        now: datetime,
        pi: Any,
        on_discard: Optional[Callable[[], None]] = None,
    ) -> None:
        """Clear PI memory and ramps while retaining any valid future preheat budget."""
        self.discard_pending(on_discard)
        self.restored_ramp_pending = False
        pi.reset(now)
        self.clear_base_ramps()
        self.controller_held = False
        self.clear_heps_runtime(clear_had_preheat=True, now=now)

    def hold_or_reset(
        self,
        now: datetime,
        pi: Any,
        on_discard: Optional[Callable[[], None]] = None,
    ) -> str:
        """Return 'reset' or 'held' when entering safe mode."""
        if self.is_expired(now):
            self.reset(now, pi, on_discard=on_discard)
            return "reset"
        # Short outage: freeze controller memory without integrating paused time.
        pi.restart_clock(now)
        self.controller_held = True
        self.preheat_budget.prune(now)
        return "held"

    def validate_restored_base_ramp(self, now: datetime, pi: Any) -> None:
        if not self.restored_ramp_pending:
            return
        self.restored_ramp_pending = False
        current_time = now.timestamp()
        clocks = (
            self.last_control_t,
            self.brake_last_t,
            self.brake_last_expensive_t,
        )
        invalid_clock = any(
            stamp is None or stamp.timestamp() > current_time for stamp in clocks
        )
        if invalid_clock or self.brake_ramp <= 0:
            self.clear_brake()
            pi.reset(now)

    def step_brake_ramp(
        self,
        brake_requested: bool,
        now: datetime,
        ramp_in: float,
        ramp_out: float,
        hold_minutes: float = BRAKE_HOLD_MINUTES,
    ) -> float:
        """Update brake ramp factor with bounded per-cycle dt."""
        self.brake_ramp, self.brake_last_t, self.brake_last_expensive_t = (
            brake_ramp_step(
                self.brake_ramp,
                self.brake_last_t,
                self.brake_last_expensive_t,
                brake_requested,
                now,
                ramp_in,
                ramp_out,
                hold_minutes,
                max_dt_seconds=BRAKE_RAMP_MAX_DT_SECONDS,
            )
        )
        return self.brake_ramp

    def step_preheat_ramp(
        self,
        preheat_requested: bool,
        ramp_in: float,
        ramp_out: float,
        dt_seconds: float = 60.0,
    ) -> float:
        """Update preheat ramp factor for smooth preheat entry and exit."""
        self.preheat_ramp = preheat_ramp_step(
            self.preheat_ramp,
            preheat_requested,
            ramp_in,
            ramp_out,
            dt_seconds,
            max_dt_seconds=PREHEAT_RAMP_MAX_DT_SECONDS,
        )
        return self.preheat_ramp

    def advance_preheat_clock(self, now: datetime) -> float:
        """Advance Base preheat ramp clock monotonically."""
        preheat_dt_seconds = 60.0
        if self.preheat_last_t is not None:
            preheat_dt_seconds = max(
                0.0, now.timestamp() - self.preheat_last_t.timestamp()
            )
        if self.preheat_last_t is None or preheat_dt_seconds > 0.0:
            self.preheat_last_t = now
        return preheat_dt_seconds

    def on_strategy_change(
        self,
        now: datetime,
        pi: Any,
        on_discard: Optional[Callable[[], None]] = None,
    ) -> None:
        """Clear transient overlay state when switching between Base and HEPS."""
        self.discard_pending(on_discard)
        self.clear_heps_runtime(clear_had_preheat=True, now=now)
        self.clear_base_ramps()
        self.restored_ramp_pending = False
        pi.restart_clock(now)

    def try_resume(
        self,
        now: datetime,
        *,
        complete_indoor: bool,
        is_backup_outdoor: bool,
        basis: Optional[str],
        integral_clamp: float,
        strategy: str,
        pi: Any,
        match_heps_block: Callable[[float, float], bool],
        on_discard: Optional[Callable[[], None]] = None,
    ) -> Optional[tuple[float, bool]]:
        """Consume pending restore snapshot once inputs are complete and verified."""
        if self.resume_from is None:
            return None
        elapsed = now.timestamp() - self.resume_from.timestamp()
        if not 0 <= elapsed <= SAFE_MODE_STATE_HOLD_SECONDS:
            self.discard_pending(on_discard)
            return None
        if not complete_indoor:
            return None
        saved = self.snapshot
        # A temporary fallback (including the primary's two-cycle return)
        # cannot validate a primary snapshot. Run live, never import across
        # sources, and let the original deadline expire without renewal.
        if (
            basis != saved.get("control_basis")
            and is_backup_outdoor
            and saved.get("control_basis")
        ):
            return None
        self.resume_from = None
        raw = saved.get("pi_integral")
        integral = (
            safe_float(raw, -integral_clamp, integral_clamp)
            if type(raw) in (float, int)
            else None
        )
        if not basis or basis != saved.get("control_basis") or integral is None:
            self.discard_pending(on_discard)
            self.clear_brake()
            return None
        pi.restore_integral(integral)
        if strategy == "heps":
            self.heps_had_preheat = saved.get("heps_had_preheat") is True
            brake = saved.get("heps_brake")
            if type(brake) in (float, int) and 0 < brake <= 1:
                # Earlier versions only recorded ramp progress. It may follow
                # a new qualifying plan but can never waive the start test.
                block = saved.get("heps_block")
                if isinstance(block, list) and len(block) == 2:
                    end, proof = block
                    if (
                        type(end) in (float, int)
                        and now.timestamp() < end
                        and isinstance(proof, dict)
                        and match_heps_block(end, proof)
                    ):
                        return brake, True
                return brake, False
        elif strategy == "base":
            preheat = saved.get("preheat_ramp")
            if type(preheat) in (float, int):
                self.preheat_ramp = safe_float(preheat, 0, 1) or 0.0
        return None

    def record_cycle(
        self,
        now: datetime,
        *,
        complete_indoor: bool,
        basis: Optional[str],
        pi_integral: float,
        block: Any,
    ) -> None:
        """Persist the latest complete control basis without clobbering a pending resume."""
        self.preheat_budget.prune(now)
        if self.resume_from is None and complete_indoor:
            self.snapshot = {
                RESTORE_LAST_CONTROL_T: now.isoformat(),
                "control_basis": basis,
                "pi_integral": pi_integral,
                "preheat_ramp": self.preheat_ramp,
                "heps_brake": max(0.0, self.heps_applied),
                **({"heps_block": block} if block else {}),
                **({"heps_had_preheat": True} if self.heps_had_preheat else {}),
            }
        elif self.resume_from is None and not block:
            self.snapshot.pop("heps_block", None)
        self.last_control_t = now
        self.controller_held = False

    def export_restore(self, now: Optional[datetime] = None) -> dict[str, Any]:
        """Serialize controller memory and independent preheat budget for HA restore."""
        last_control = self.resume_from or self.last_control_t
        return {
            **self.snapshot,
            RESTORE_LAST_CONTROL_T: self.snapshot.get(RESTORE_LAST_CONTROL_T)
            or (last_control.isoformat() if last_control else None),
            RESTORE_WAS_BRAKING: self.was_braking_last_cycle,
            RESTORE_BRAKE_RAMP: self.brake_ramp,
            RESTORE_BRAKE_LAST_T: (
                self.brake_last_t.isoformat() if self.brake_last_t else None
            ),
            RESTORE_BRAKE_LAST_EXPENSIVE_T: (
                self.brake_last_expensive_t.isoformat()
                if self.brake_last_expensive_t
                else None
            ),
            "steady_i_baseline": round(self.steady_i, 4),
            "steady_i_samples": self.steady_i_samples,
            **self.preheat_budget.export_restore(now),
        }

    def restore_from_extra(
        self,
        data: dict[str, Any],
        now: datetime,
        strategy: str,
    ) -> None:
        """Hydrate ramp, control memory, and HEPS budget from HA ExtraStoredData."""
        self.was_braking_last_cycle = data.get(RESTORE_WAS_BRAKING) is True
        self.brake_ramp = safe_float(data.get(RESTORE_BRAKE_RAMP), 0, 1) or 0.0
        self.brake_last_t = parse_saved_time(data, RESTORE_BRAKE_LAST_T)
        self.brake_last_expensive_t = parse_saved_time(
            data, RESTORE_BRAKE_LAST_EXPENSIVE_T
        )
        self.last_control_t = (
            parse_saved_time(data, RESTORE_LAST_CONTROL_T)
            if RESTORE_LAST_CONTROL_T in data
            else self.brake_last_t
        )
        if (
            "control_basis" in data
            and RESTORE_LAST_CONTROL_T in data
            and self.last_control_t
            and self.last_control_t.timestamp() <= now.timestamp()
        ):
            self.snapshot = {key: data.get(key) for key in _CONTROL_MEMORY_KEYS}
            self.resume_from = self.last_control_t
        # Restore any valid future peak budget regardless of active strategy so
        # HEPS -> Base -> restart -> HEPS cannot buy a second preheat window.
        self.preheat_budget.restore(data, now)
        saved_si = safe_float(data.get("steady_i_baseline"), -6.0, 6.0)
        saved_cnt = data.get("steady_i_samples")
        if (
            self.resume_from
            and self.snapshot.get("control_basis")
            and saved_si is not None
            and type(saved_cnt) is int
            and saved_cnt > 0
        ):
            self.steady_i = saved_si
            self.steady_i_samples = saved_cnt
        self.controller_held = True
        self.restored_ramp_pending = strategy == "base" and (
            self.brake_ramp > 0 or self.was_braking_last_cycle
        )
