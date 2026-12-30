"""Base and HEPS control step evaluation built around CycleContext."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Dict, List, Optional

from .const import (
    CONF_MIN_BRAKE_PRICE,
    HEPS_EXTERNAL_HEAT_CONTROL_OPTION,
    HEPS_SOLAR_PLANNING_OPTION,
    HEPS_THERMAL_COUPLING_OPTION,
    STRATEGY_HEPS,
)
from .control_memory import ControlMemory
from .control_ramps import HEPS_SLEW_MAX_DT_SECONDS, elapsed_seconds, slew_rate_step
from .electricity_price import PRICE_EXPENSIVE, minutes_until_expensive
from .external_heat import NEUTRAL_EXTERNAL_HEAT_STATE
from .ohmigo import _MODBUS_DEFAULT_INTERVAL_MINUTES
from .price_planner import (
    HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2,
    HEPS_ETA_COP,
    build_heps_price_plan,
    plan_economic_step,
    tau_from_inertia,
)
from .savings import price_scale_to_currency
from .settings import (
    BRAKE_DELTA_C,
    BRAKE_HOLD_MINUTES,
    MAX_FAKE_TEMP,
    MIN_FAKE_TEMP,
    OHMIGO_DEFAULT_INTERVAL_MINUTES,
    PRECOOL_MARGIN,
    PREHEAT_BOOST_C,
    PREHEAT_ON_MISSING_FORECAST,
    PRICE_LOOKAHEAD_HOURS,
    RAMP_MAX_MINUTES,
    RAMP_MIN_MINUTES,
    RAMP_SCALE,
    resolve_comfort_band,
)
from .thermal_model import MAX_SAMPLE_GAP_SECONDS
from .utils import safe_float

_LOGGER = logging.getLogger(__name__)

MODE_SUMMER = "summer_mode"
MODE_PRECOOL = "precool"
MODE_PREHEAT = "preheating"
MODE_PREBRAKE = "pre_braking"
MODE_BRAKING = "braking"
MODE_BRAKE_HOLD = "brake_hold"
MODE_PI = "normal"
MODE_HOLIDAY = "holiday"


@dataclass(frozen=True)
class CycleContext:
    """Immutable inputs shared across all six control branches in one cycle."""

    cfg: Dict[str, Any]
    now: datetime
    target: float
    indoor: float
    outdoor: float
    summer_threshold: float
    aggressiveness: int
    house_inertia: float
    comfort_floor: float
    ramp_in: float
    ramp_out: float
    current_cat: str
    holiday: bool
    weather_available: bool
    signal_cap: float
    forecast_temps: Optional[List[float]]
    outlook_points: List[Any]
    prices: List[float]
    categories: List[str]
    interval_minutes: int
    current_slot: int
    preheat_dt_seconds: float
    preheat_enabled: bool = False
    preheat_headroom: float | None = None
    headroom_factor: float = 0.0
    eco_floor: float = 0.0
    custom_comfort_bounds: bool = False
    min_brake_price: Optional[float] = None


@dataclass(frozen=True)
class StepResult:
    """Computed control decision ready for final output limiting and dispatch."""

    fake_temp: float
    mode: str
    extra: Dict[str, Any]
    pi_reference: Optional[float] = None
    block: Any = None


@dataclass(frozen=True)
class _HepsContext:
    """Per-cycle derived HEPS inputs shared across planning, overlays, and attrs."""

    ext_sources: List[Dict[str, Any]]
    ext_state: Any
    has_ext_sources: bool
    ext_heat_control_enabled: bool
    solar_gain_coeff: float
    eff_ext_active: bool
    eff_ext_gain: float
    eff_ext_rem: float
    curves: Any
    supplied: bool
    continuing: bool
    progress: float
    preview_demand: float
    tau_prior: float
    tau_active: float
    ramp_in: float
    ramp_out: float
    heps_thermal_active: bool
    heps_thermal_stage: str
    preheat_used: Any
    eco_floor: float
    brake_temp: float
    price_scale: float


def should_precool(summer_threshold: float, temps: Optional[List[float]]) -> bool:
    """Return True when forecasted outdoor temperatures exceed the precool trigger."""
    return bool(
        temps and any(temp >= summer_threshold + PRECOOL_MARGIN for temp in temps)
    )


def effective_factor(
    factor: float, signal: float, baseline: float, limit: float
) -> float:
    """Share of the requested overlay left after limiting both commands."""
    if max(signal, baseline) <= limit:
        return factor
    if signal == baseline:
        return 0.0
    return factor * (min(signal, limit) - min(baseline, limit)) / (signal - baseline)


def apply_heps_overlay(
    applied: float,
    pi_demand: float,
    pi_fake: float,
    outdoor: float,
    brake_temp: float,
) -> tuple[float, float]:
    """Apply signed HEPS strength on top of PI demand and clamp to fake bounds."""
    preheat_boost_c = 0.0
    if applied > 0.0 and brake_temp > pi_fake:
        fake_temp = pi_fake + (brake_temp - pi_fake) * applied
    elif applied < 0.0:
        raw_boost = PREHEAT_BOOST_C * (-applied)
        preheat_boost_c = max(0.0, raw_boost - 0.5 * max(0.0, pi_demand))
        fake_temp = outdoor - (pi_demand + preheat_boost_c)
    else:
        fake_temp = pi_fake
    return _clamp_fake(fake_temp), preheat_boost_c


def resolve_heps_thermal_tau(
    model: Any,
    house_inertia: float,
    ramp_in: float,
    ramp_out: float,
    *,
    enabled: bool = True,
) -> tuple[float, float, float, float, bool, str]:
    """Resolve prior/active thermal time constant, ramp times, and learning stage."""
    tau_prior = tau_from_inertia(house_inertia)
    tau_learned = model.tau_learned_hours
    heps_thermal_active = bool(enabled and model.tau_valid and tau_learned is not None)
    if heps_thermal_active and tau_learned is not None:
        sess_frac = min(1.0, model.clean_session_count / 6.0)
        w = min(0.70, max(0.20, sess_frac * max(0.35, model.confidence)))
        tau_active = (1.0 - w) * tau_prior + w * tau_learned
        ramp_in = max(
            RAMP_MIN_MINUTES,
            min(RAMP_MAX_MINUTES, (tau_active / 20.0) * RAMP_SCALE),
        )
        # Active tau is capped at 100 h, so half the entry ramp never exceeds 15 min.
        ramp_out = RAMP_MIN_MINUTES
    else:
        tau_active = tau_prior
    if heps_thermal_active:
        stage = "influencing"
    elif model.tau_valid:
        stage = "learning"
    elif model.clean_session_count >= 1:
        stage = "validating"
    else:
        stage = "observing"
    return tau_prior, tau_active, ramp_in, ramp_out, heps_thermal_active, stage


def compute_heps_strength(
    decision: Any,
    prev_applied: float,
    last_t: Optional[datetime],
    ctx: CycleContext,
    *,
    supplied: bool,
    comfort_factor: float,
    active_floor: Optional[float] = None,
    floor_reason: str = "comfort_floor",
    fallback_preheat_start: Optional[datetime],
) -> tuple[float, Optional[datetime], str, bool]:
    """Clamp and slew HEPS signed strength against comfort, ceiling, and deadline."""
    floor_limit = ctx.comfort_floor if active_floor is None else active_floor
    brake_blocked = ctx.indoor <= floor_limit
    # Reserve one complete output interval to deliver the neutral signal.
    deadline = decision.preheat_block_start or fallback_preheat_start
    ramp_limit = 1.0
    if deadline is not None and (prev_applied < 0 or decision.desired_strength < 0):
        lead = max(
            float(
                ctx.cfg.get("ohmigo_interval_minutes", OHMIGO_DEFAULT_INTERVAL_MINUTES)
            )
            if ctx.cfg.get("ohmigo_entity")
            else 0,
            float(
                ctx.cfg.get("modbus_interval_minutes", _MODBUS_DEFAULT_INTERVAL_MINUTES)
            )
            if ctx.cfg.get("modbus_service")
            else 0,
        )
        remaining = elapsed_seconds(deadline, ctx.now) / 60 - lead
        ramp_limit = min(1.0, max(0.0, remaining / ctx.ramp_out))
    if decision.desired_strength > 0:
        ramp_limit = 0.0
    preheat_blocked = (
        (not ctx.preheat_enabled)
        or ctx.headroom_factor <= 0
        or supplied
        or not ramp_limit
    )
    preheat_reason = (
        "preheat_disabled"
        if not ctx.preheat_enabled
        else "preheat_ceiling"
        if ctx.headroom_factor <= 0
        else "external_heat_active"
        if supplied
        else "preheat_complete"
    )
    applied = (
        0.0
        if (prev_applied > 0 and brake_blocked)
        or (prev_applied < 0 and preheat_blocked)
        else prev_applied
    )
    direct_clear, reason, target_strength = False, decision.reason, 0.0
    if decision.desired_strength > 0.0:
        if brake_blocked:
            direct_clear, reason = True, floor_reason
        else:
            target_strength = decision.desired_strength * comfort_factor
            if prev_applied < 0.0 and (
                ctx.headroom_factor <= 0 or not ctx.preheat_enabled
            ):
                reason = preheat_reason
    elif decision.desired_strength < 0.0:
        if preheat_blocked:
            direct_clear = prev_applied <= 0 and bool(ramp_limit)
            reason = preheat_reason
        else:
            target_strength = max(
                decision.desired_strength, -ctx.headroom_factor, -ramp_limit
            )
            if prev_applied > 0.0 and brake_blocked:
                reason = floor_reason
    elif prev_applied > 0.0 and brake_blocked:
        direct_clear, reason = True, floor_reason
    elif prev_applied < 0.0 and preheat_blocked:
        direct_clear, reason = True, preheat_reason
    if direct_clear:
        return 0.0, None, reason, True
    applied, new_last_t = slew_rate_step(
        applied,
        target_strength,
        last_t,
        ctx.now,
        ctx.ramp_in,
        ctx.ramp_out,
        max_dt_seconds=HEPS_SLEW_MAX_DT_SECONDS,
    )
    applied = max(applied, -ramp_limit)
    if applied > 0.0 and brake_blocked:
        return 0.0, None, floor_reason, True
    if applied < 0.0 and preheat_blocked:
        return 0.0, None, preheat_reason, True
    return applied, new_last_t, reason, False


def update_heps_savings_reference(
    memory: ControlMemory,
    mode: str,
    decision: Any,
    price_reference: Optional[float],
) -> None:
    """Track reference price and shift efficiency for observational savings estimates."""
    rec = decision.recovery_window
    if memory.heps_applied >= 0.0:
        memory.heps_last_preheat_block_price = None
        memory.heps_last_preheat_shift_efficiency = HEPS_ETA_COP
    if mode == MODE_BRAKING and rec is not None:
        memory.heps_savings_reference_price = rec.effective_price
        memory.heps_savings_shift_efficiency = HEPS_ETA_COP
    elif mode == MODE_PREHEAT:
        if decision.preheat_block_price is not None:
            shift_eff = (
                decision.preheat_shift_efficiency
                if decision.preheat_shift_efficiency is not None
                else HEPS_ETA_COP
            )
            memory.heps_last_preheat_block_price = decision.preheat_block_price
            memory.heps_last_preheat_shift_efficiency = shift_eff
            memory.heps_savings_reference_price = decision.preheat_block_price
            memory.heps_savings_shift_efficiency = shift_eff
        elif memory.heps_last_preheat_block_price is not None:
            memory.heps_savings_reference_price = memory.heps_last_preheat_block_price
            memory.heps_savings_shift_efficiency = (
                memory.heps_last_preheat_shift_efficiency
            )
        else:
            memory.heps_savings_reference_price = price_reference
            memory.heps_savings_shift_efficiency = HEPS_ETA_COP
    else:
        memory.heps_savings_reference_price = price_reference
        memory.heps_savings_shift_efficiency = HEPS_ETA_COP


def _ensure_display_plan(
    host: Any, ctx: CycleContext, *, mark_computed: bool = False
) -> None:
    if not host._price_plan:
        host._price_plan = host._build_price_plan(
            ctx.prices, ctx.categories, ctx.interval_minutes, ctx.current_slot, ctx.now
        )
        if mark_computed:
            host._heps_plan_computed_at = ctx.now
            host._heps_plan_cached = False


def _pi_demand(host: Any, ctx: CycleContext, **options) -> float:
    """Base and HEPS share the same PI inputs and computation."""
    return host._pi_output(
        ctx.target, ctx.indoor, ctx.outdoor, ctx.now, ctx.cfg, **options
    )


def _clamp_fake(value: float) -> float:
    return max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, value))


def _overlay_brake(pi_fake: float, brake_temp: float, factor: float) -> float:
    return _clamp_fake(pi_fake + (brake_temp - pi_fake) * factor)


def _apply_signal_cap(
    fake_temp: float,
    pi_fake: float,
    signal_cap: float,
    applied: float,
    outdoor: float,
) -> tuple[float, float, float, float, float, bool]:
    """Clamp both trajectories to signal_cap and return consistent diagnostics."""
    limited = max(fake_temp, pi_fake) > signal_cap
    effective = effective_factor(applied, fake_temp, pi_fake, signal_cap)
    fake_temp = min(fake_temp, signal_cap)
    pi_fake = min(pi_fake, signal_cap)
    price_offset_c = fake_temp - pi_fake
    pi_demand = outdoor - pi_fake
    return fake_temp, pi_fake, price_offset_c, pi_demand, effective, limited


def _ramp(x: float, lo: float, hi: float) -> float:
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))


def _pause_learning(host: Any, ctx: CycleContext, reason: str) -> None:
    host._update_thermal_learning(
        active=False,
        reason=reason,
        now=ctx.now,
        indoor=ctx.indoor,
        outdoor=ctx.outdoor,
        idle_driven=True,
        summer_threshold=ctx.summer_threshold,
    )


def _step_extra(
    host: Any,
    ctx: CycleContext,
    demand: float = 0.0,
    *,
    ramps: bool = False,
    preheat: bool = False,
    **extra: Any,
) -> Dict[str, Any]:
    out = host._base_attrs(
        ctx.indoor, ctx.target, ctx.outdoor, ctx.current_cat, ctx.aggressiveness, demand
    )
    if ramps:
        out["ramp_in_minutes"] = round(ctx.ramp_in, 1)
        out["ramp_out_minutes"] = round(ctx.ramp_out, 1)
    if preheat:
        out["preheat_enabled"] = ctx.preheat_enabled
        out["preheat_headroom_c"] = round(ctx.preheat_headroom, 2)
        out["preheat_ceiling_c"] = round(ctx.target + ctx.preheat_headroom, 2)
        out["preheat_headroom_factor"] = round(ctx.headroom_factor, 3)
    out.update(extra)
    return out


def _evaluate_summer_mode(host: Any, ctx: CycleContext) -> StepResult:
    _ensure_display_plan(host, ctx, mark_computed=True)
    _pause_learning(host, ctx, "summer_mode")
    host._memory.reset(ctx.now, host._pi)
    host._pi_precool_paused = False
    host._last_pi_result = None
    return StepResult(
        fake_temp=ctx.outdoor,
        mode=MODE_SUMMER,
        extra=_step_extra(host, ctx, summer_threshold=ctx.summer_threshold),
    )


def _evaluate_precool_mode(host: Any, ctx: CycleContext) -> StepResult:
    _ensure_display_plan(host, ctx)
    _pause_learning(host, ctx, "precool")
    _pi_demand(host, ctx, freeze_integral=True)
    host._pi_precool_paused = True
    brake_temp = host._brake_temp(ctx.outdoor)
    factor = host._update_brake_ramp(True, ctx.now, ramp_in=10.0, ramp_out=20.0)
    host._last_pi_result = None
    host._memory.clear_heps_runtime()
    return StepResult(
        fake_temp=_clamp_fake(ctx.outdoor + (brake_temp - ctx.outdoor) * factor),
        mode=MODE_PRECOOL,
        extra=_step_extra(host, ctx, brake_factor=round(factor, 3)),
    )


def _evaluate_plain_pi_mode(host: Any, ctx: CycleContext) -> StepResult:
    cold = host._cold_limit
    if not cold:
        _ensure_display_plan(host, ctx)
    _pause_learning(host, ctx, "cold_limit" if cold else "price_control_disabled")
    if cold and ctx.aggressiveness:
        # No colder command remains for recovery. Drop ramps, not PI or budget.
        host._memory.clear_base_ramps()
        host._memory.clear_heps_runtime(now=ctx.now)
    elif host._prev_aggressiveness != 0:
        _LOGGER.debug(
            "Aggressiveness changed to 0 (was %s): resetting PI integral once",
            host._prev_aggressiveness,
        )
        host._memory.reset(ctx.now, host._pi)
        host._pi_precool_paused = False
        host._last_pi_result = None
    else:
        host._memory.clear_heps_runtime(clear_had_preheat=True, now=ctx.now)
    host._prev_aggressiveness = ctx.aggressiveness
    demand = _pi_demand(
        host,
        ctx,
        freeze_integral=cold and ctx.indoor <= ctx.target and host._pi.integral >= 0,
    )
    # Limit simulated cold, never the measured winter baseline. Preserve
    # PI relief for an overheated room without inventing extra heating capacity.
    if cold:
        reduction = max(0.0, -demand)
        # A previous curve correction can outlive a change of weather.
        # Release it as the available comfort margin is consumed.
        if ctx.eco_floor < ctx.target and ctx.indoor < ctx.target:
            reduction *= max(
                0.0, (ctx.indoor - ctx.eco_floor) / (ctx.target - ctx.eco_floor)
            )
        output = min(MAX_FAKE_TEMP, ctx.outdoor + reduction)
    else:
        output = _clamp_fake(ctx.outdoor - demand)
    extra = _step_extra(
        host,
        ctx,
        ctx.outdoor - output if cold else demand,
    )
    if cold:
        extra.update(
            cold_limit=True,
            price_offset_c=0.0,
            note="Outdoor baseline, no extra heating reserve",
        )
        if host._control_strategy == STRATEGY_HEPS and host._get_external_heat_sources(
            ctx.cfg
        ):
            if host._temperature_cycle is not None:
                host._external_heat.observe_composition(
                    host._temperature_cycle.indoor_composition
                )
            ext = host._read_external_heat_state(ctx.cfg, ctx.now, ctx.indoor)
            host._last_external_heat_state = ext
            extra.update(
                external_heat_active=ext.active,
                external_heat_afterheat=ext.afterheat,
                external_heat_reason=ext.reason,
                external_heat_relief_c=0.0,
            )
    else:
        extra["note"] = "Price control disabled (aggressiveness=0)"
    return StepResult(fake_temp=output, mode=MODE_PI, extra=extra)


def evaluate_control_step(
    host: Any,
    ctx: CycleContext,
    *,
    strategy: str,
    resumed: Any,
) -> StepResult:
    """Dispatch all six PumpSteer control branches uniformly."""
    # Enter immediately. Allow one coarse receiver step of recovery before
    # restarting price ramps or restoring full curve compensation.
    host._cold_limit = ctx.outdoor <= MIN_FAKE_TEMP or (
        host._cold_limit and ctx.outdoor < MIN_FAKE_TEMP + 0.5
    )
    if (
        strategy != STRATEGY_HEPS
        or host._cold_limit
        or not ctx.aggressiveness
        or ctx.outdoor >= ctx.summer_threshold
    ):
        host._comfort_sample = None
    if ctx.outdoor >= ctx.summer_threshold:
        return _evaluate_summer_mode(host, ctx)
    if host._cold_limit:
        return _evaluate_plain_pi_mode(host, ctx)
    if should_precool(ctx.summer_threshold, ctx.forecast_temps):
        host._comfort_sample = None
        return _evaluate_precool_mode(host, ctx)
    if ctx.aggressiveness == 0:
        return _evaluate_plain_pi_mode(host, ctx)

    host._prev_aggressiveness = ctx.aggressiveness
    floor = safe_float(ctx.cfg.get(CONF_MIN_BRAKE_PRICE))
    # Standalone callers can supply raw options without a resolved band.
    headroom = ctx.preheat_headroom
    if headroom is None:
        headroom = resolve_comfort_band(ctx.cfg, ctx.target, ctx.aggressiveness)[3]
    ctx = replace(
        ctx,
        preheat_enabled=host._preheat_enabled(ctx.cfg),
        min_brake_price=floor,
        preheat_headroom=headroom,
        headroom_factor=host._preheat_headroom_factor(ctx.indoor, ctx.target, headroom),
    )
    # Compare in the same units as the active price series. Do not edit
    # the price list or reference prices used for preheat and recovery.
    blocked = floor is not None and ctx.prices[ctx.current_slot] < floor
    if blocked:
        # The floor overrides a restored brake, a hold and a positive ramp.
        # Leave PI, preheat charge and its block budget alone.
        host._memory.clear_brake()
        host._bridge_short_dip_active = False
        if host._memory.heps_applied > 0 or host._memory.heps_actively_braking:
            host._memory.clear_heps_runtime(now=ctx.now)
        resumed = None
    if strategy == STRATEGY_HEPS:
        result = evaluate_heps_step(host, ctx, resumed=resumed)
    else:
        result = evaluate_base_step(host, ctx, blocked=blocked)
    if floor is not None:
        # Wind down before a known price boundary. Unexpected price
        # revisions still release immediately, without carrying a brake.
        if (
            not blocked
            and result.pi_reference is not None
            and result.extra.get("price_offset_c", 0) > 0
        ):
            stop = next(
                (
                    i
                    for i in range(ctx.current_slot + 1, len(ctx.prices))
                    if ctx.prices[i] < floor
                ),
                None,
            )
            if stop is not None:
                minutes = (stop - ctx.current_slot) * ctx.interval_minutes - (
                    ctx.now.minute % ctx.interval_minutes + ctx.now.second / 60
                )
                ramp = max(1.0, result.extra.get("ramp_out_minutes", ctx.ramp_out))
                if minutes < ramp:
                    pi = result.pi_reference
                    maximum = max(
                        0.0, min(ctx.signal_cap, host._brake_temp(ctx.outdoor)) - pi
                    )
                    offset = min(result.fake_temp - pi, maximum * minutes / ramp)
                    if pi + offset < ctx.signal_cap and offset < result.fake_temp - pi:
                        result.extra["signal_limited"] = False
                    result = replace(result, fake_temp=pi + offset)
                    result.extra["price_offset_c"] = round(offset, 2)
                    if "brake_factor" in result.extra:
                        # Keep applied diagnostics proportional to the final overlay.
                        result.extra["brake_factor"] = round(
                            min(result.extra["brake_factor"], minutes / ramp), 3
                        )
                        if "heps_applied_strength" in result.extra:
                            result.extra["heps_applied_strength"] = result.extra[
                                "brake_factor"
                            ]
        result.extra["min_brake_price"] = floor
        result.extra["brake_price_blocked"] = blocked
    return result


def evaluate_base_step(
    host: Any,
    ctx: CycleContext,
    *,
    blocked: bool = False,
) -> StepResult:
    """Evaluate one Base strategy cycle (branches 4-6)."""
    intent = plan_economic_step(
        "base",
        base_category=ctx.current_cat,
        price_now=ctx.prices[ctx.current_slot]
        if 0 <= ctx.current_slot < len(ctx.prices)
        else None,
        min_brake_price=ctx.min_brake_price,
    )
    if intent.action == "braking" and not blocked:
        return _base_expensive_step(host, ctx)

    _pause_learning(host, ctx, "price_not_expensive")
    brake_hold = max(
        float(ctx.cfg.get("brake_hold_minutes", BRAKE_HOLD_MINUTES)),
        ctx.ramp_in + ctx.ramp_out,
    )
    eligible = ctx.categories
    if ctx.min_brake_price is not None:
        eligible = [
            None
            if cat == PRICE_EXPENSIVE and ctx.prices[i] < ctx.min_brake_price
            else cat
            for i, cat in enumerate(ctx.categories)
        ]
    minutes_until = minutes_until_expensive(
        eligible, ctx.current_slot, ctx.interval_minutes, ctx.now
    )
    brake_ahead = not blocked and minutes_until is not None
    comfort_reached = ctx.indoor < ctx.comfort_floor
    bridge_short_dip = (
        brake_ahead
        and host._memory.was_braking_last_cycle
        and minutes_until <= brake_hold
        and host._memory.brake_ramp > 0.0
        and not comfort_reached
    )
    if minutes_until is not None:
        if (
            brake_ahead
            and minutes_until <= ctx.ramp_in
            and not comfort_reached
            and not bridge_short_dip
        ):
            factor = host._update_brake_ramp(True, ctx.now, ctx.ramp_in, ctx.ramp_out)
            pi_demand = _pi_demand(
                host,
                ctx,
                freeze_integral=True,
            )
            pi_fake = _clamp_fake(ctx.outdoor - pi_demand)
            fake_temp = _overlay_brake(pi_fake, host._brake_temp(ctx.outdoor), factor)
            return StepResult(
                fake_temp=fake_temp,
                mode=MODE_PREBRAKE,
                extra=_step_extra(
                    host,
                    ctx,
                    price_offset_c=round(fake_temp - pi_fake, 2),
                    brake_factor=round(factor, 3),
                    ramp_in_minutes=round(ctx.ramp_in, 1),
                    minutes_until_expensive=round(minutes_until, 0),
                    upcoming_expensive=True,
                ),
                pi_reference=pi_fake,
            )
        # Do not turn a vetoed pre-brake into a last-minute charge.
        if (
            not bridge_short_dip
            and ctx.current_cat != PRICE_EXPENSIVE
            and (minutes_until > ctx.ramp_in or comfort_reached)
        ):
            preheat_result = _base_preheat_step(host, ctx, minutes_until)
            if preheat_result is not None:
                return preheat_result

    if bridge_short_dip and not host._bridge_short_dip_active:
        host._log_event(
            "BRIDGE_SHORT_DIP_START",
            brake_factor=round(host._memory.brake_ramp, 3),
            minutes_until_expensive=round(minutes_until, 1),
            bridge_limit_minutes=round(brake_hold, 1),
        )
    elif not bridge_short_dip and host._bridge_short_dip_active:
        host._log_event(
            "BRIDGE_SHORT_DIP_END", brake_factor=round(host._memory.brake_ramp, 3)
        )

    result = _base_normal_step(host, ctx, bridge_short_dip, brake_hold, minutes_until)
    host._bridge_short_dip_active = bridge_short_dip
    return result


def _base_expensive_step(host: Any, ctx: CycleContext) -> StepResult:
    brake_delta = float(
        ctx.cfg.get("brake_delta_c", ctx.cfg.get("legacy_brake_delta_c", BRAKE_DELTA_C))
    )
    brake_hold = float(ctx.cfg.get("brake_hold_minutes", BRAKE_HOLD_MINUTES))
    if ctx.indoor < ctx.comfort_floor:
        _LOGGER.info(
            "Comfort floor reached (%.1f < %.1f), releasing brake",
            ctx.indoor,
            ctx.comfort_floor,
        )
        host._log_event(
            "COMFORT_FLOOR_RELEASE",
            indoor=round(ctx.indoor, 1),
            floor=round(ctx.comfort_floor, 1),
        )
        brake_requested, brake_hold = False, 0.0
    else:
        brake_requested = True

    factor = host._update_brake_ramp(
        brake_requested, ctx.now, ctx.ramp_in, ctx.ramp_out, hold_minutes=brake_hold
    )
    if factor > 0.0:
        pi_demand = _pi_demand(host, ctx, freeze_integral=True)
        pi_fake = _clamp_fake(ctx.outdoor - pi_demand)
        brake_temp = host._brake_temp(ctx.outdoor, delta_c=brake_delta)
        fake_temp = _overlay_brake(pi_fake, brake_temp, factor)
        effective = effective_factor(factor, fake_temp, pi_fake, ctx.signal_cap)
        learning_active = (
            brake_requested
            and effective >= 0.75
            and ctx.outdoor <= ctx.summer_threshold - 2.0
            and ctx.indoor - ctx.outdoor >= 2.0
        )
        reason = (
            "active"
            if learning_active
            else "comfort_floor"
            if not brake_requested
            else "brake_ramp_not_stable"
            if effective < 0.75
            else "outdoor_too_warm"
            if ctx.outdoor > ctx.summer_threshold - 2.0
            else "small_indoor_outdoor_difference"
        )
        host._update_thermal_learning(
            active=learning_active,
            reason=reason,
            now=ctx.now,
            indoor=ctx.indoor,
            outdoor=ctx.outdoor,
            idle_driven=True,
            summer_threshold=ctx.summer_threshold,
        )
        host._memory.was_braking_last_cycle = True
        mode = MODE_BRAKING
    else:
        _pause_learning(host, ctx, "brake_inactive")
        host._finish_brake()
        pi_demand = _pi_demand(host, ctx)
        fake_temp = pi_fake = _clamp_fake(ctx.outdoor - pi_demand)
        mode = MODE_PI

    fake_temp = _clamp_fake(fake_temp)
    return StepResult(
        fake_temp=fake_temp,
        mode=mode,
        extra=_step_extra(
            host,
            ctx,
            ramps=True,
            price_offset_c=round(
                fake_temp - pi_fake if mode == MODE_BRAKING else 0.0, 2
            ),
            brake_factor=round(factor, 3),
            comfort_floor_c=round(ctx.comfort_floor, 2),
        ),
        pi_reference=pi_fake if mode == MODE_BRAKING else None,
    )


def _base_preheat_step(
    host: Any, ctx: CycleContext, minutes_until: float
) -> Optional[StepResult]:
    outlook = None
    if ctx.preheat_enabled and ctx.outlook_points:
        try:
            from .forecast import analyze_thermal_outlook

            outlook = analyze_thermal_outlook(
                ctx.outlook_points, summer_threshold=ctx.summer_threshold
            )
        except Exception as err:
            _LOGGER.debug("ThermalOutlook computation failed: %s", err)

    worthwhile = (
        outlook.preheat_worthwhile
        if outlook is not None
        else host._forecast_is_cold(
            ctx.summer_threshold, ctx.forecast_temps, hours=PRICE_LOOKAHEAD_HOURS
        )
    )
    if not (ctx.preheat_enabled and ctx.headroom_factor > 0.0 and worthwhile):
        return None

    host._finish_brake()
    host._memory.clear_brake()
    preheat_factor = host._memory.step_preheat_ramp(
        True,
        ramp_in=max(ctx.ramp_in, 10.0),
        ramp_out=max(ctx.ramp_out, 10.0),
        dt_seconds=ctx.preheat_dt_seconds,
    )
    base_demand = _pi_demand(
        host,
        ctx,
    )
    strength = outlook.preheat_strength if outlook is not None else 1.0
    boost = PREHEAT_BOOST_C * preheat_factor * strength * ctx.headroom_factor
    boosted_demand = base_demand + boost
    fake_temp = _clamp_fake(ctx.outdoor - boosted_demand)
    base_fake = _clamp_fake(ctx.outdoor - base_demand)
    return StepResult(
        fake_temp=fake_temp,
        mode=MODE_PREHEAT,
        extra=_step_extra(
            host,
            ctx,
            boosted_demand,
            preheat=True,
            price_offset_c=round(fake_temp - base_fake, 2),
            preheat_boost_c=round(boost, 2),
            preheat_factor=round(preheat_factor, 3),
            preheat_strength=round(strength, 2),
            brake_factor=0.0,
            minutes_until_expensive=round(minutes_until, 0),
            upcoming_expensive=True,
        ),
        pi_reference=base_fake,
    )


def _base_normal_step(
    host: Any,
    ctx: CycleContext,
    bridge_short_dip: bool,
    brake_hold: float,
    minutes_until: Optional[float],
) -> StepResult:
    host._memory.step_preheat_ramp(
        False,
        ramp_in=max(ctx.ramp_in, 10.0),
        ramp_out=max(ctx.ramp_out, 10.0),
        dt_seconds=ctx.preheat_dt_seconds,
    )
    if bridge_short_dip:
        host._memory.brake_last_t = ctx.now
        factor = host._memory.brake_ramp
    else:
        factor = host._update_brake_ramp(
            False, ctx.now, ctx.ramp_in, ctx.ramp_out, hold_minutes=0.0
        )

    pi_demand = _pi_demand(
        host,
        ctx,
        freeze_integral=factor > 0.0,
    )
    pi_fake = _clamp_fake(ctx.outdoor - pi_demand)
    if factor <= 0.0:
        host._finish_brake()
        fake_temp = pi_fake
    else:
        fake_temp = _overlay_brake(pi_fake, host._brake_temp(ctx.outdoor), factor)

    mode = (
        MODE_HOLIDAY
        if ctx.holiday
        else MODE_BRAKE_HOLD
        if bridge_short_dip
        else MODE_PI
    )
    return StepResult(
        fake_temp=fake_temp,
        mode=mode,
        extra=_step_extra(
            host,
            ctx,
            pi_demand,
            ramps=True,
            preheat=True,
            price_offset_c=round(fake_temp - pi_fake, 2),
            brake_factor=round(factor, 3),
            bridge_short_dip=bridge_short_dip,
            brake_should_hold=bridge_short_dip,
            minutes_until_expensive=round(minutes_until, 0)
            if minutes_until is not None
            else None,
            bridge_limit_minutes=round(brake_hold, 1),
        ),
        pi_reference=pi_fake,
    )


def _build_heps_context(host: Any, ctx: CycleContext, resumed: Any) -> _HepsContext:
    mem = host._memory
    mem.preheat_budget.advance(ctx.now)
    preheat_used = mem.preheat_budget.active_usage(ctx.now)
    ext_sources = host._get_external_heat_sources(ctx.cfg)
    has_ext = bool(ext_sources)
    ext_enabled = bool(ctx.cfg.get(HEPS_EXTERNAL_HEAT_CONTROL_OPTION, False))
    tau_prior, tau_active, ramp_in, ramp_out, thermal_active, stage = (
        resolve_heps_thermal_tau(
            host._thermal_model,
            ctx.house_inertia,
            ctx.ramp_in,
            ctx.ramp_out,
            enabled=ctx.cfg.get(HEPS_THERMAL_COUPLING_OPTION) is True,
        )
    )
    parsed_sol = safe_float(
        ctx.cfg.get(
            "heps_solar_gain_c_per_100wm2", HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2
        )
    )
    solar_coeff = (
        HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2 if parsed_sol is None else parsed_sol
    )
    if ctx.cfg.get(HEPS_SOLAR_PLANNING_OPTION) is not True:
        solar_coeff = 0.0
    if has_ext and host._temperature_cycle is not None:
        host._external_heat.observe_composition(
            host._temperature_cycle.indoor_composition
        )
    ext_state = (
        host._read_external_heat_state(
            ctx.cfg, ctx.now, ctx.indoor, sources=ext_sources
        )
        if has_ext or host._external_heat.awaiting_observations
        else NEUTRAL_EXTERNAL_HEAT_STATE
    )
    eff_active = ext_state.controllable_heat if ext_enabled else False
    eff_gain = ext_state.estimated_gain_c if ext_enabled else 0.0
    eff_rem = ext_state.estimated_remaining_hours if ext_enabled else 0.0
    curves = ext_state.heat_curves if ext_enabled else ()
    preview_demand = host._pi_preview(
        ctx.target, ctx.indoor, ctx.outdoor, ctx.now, ctx.cfg
    )
    supplied = eff_active or (
        ctx.preheat_enabled
        and eff_gain > 0
        and ctx.indoor >= ctx.target
        and (eff_gain >= ctx.preheat_headroom or preview_demand <= 0)
    )
    _, continuing = resumed or (0.0, mem.heps_actively_braking)
    eco_floor = ctx.eco_floor if ctx.eco_floor > 0.0 else ctx.comfort_floor
    eco_floor = max(ctx.comfort_floor, eco_floor)
    brake_delta = float(
        ctx.cfg.get("brake_delta_c", ctx.cfg.get("legacy_brake_delta_c", BRAKE_DELTA_C))
    )
    return _HepsContext(
        ext_sources=ext_sources,
        ext_state=ext_state,
        has_ext_sources=has_ext,
        ext_heat_control_enabled=ext_enabled,
        solar_gain_coeff=solar_coeff,
        eff_ext_active=eff_active,
        eff_ext_gain=eff_gain,
        eff_ext_rem=eff_rem,
        curves=curves,
        supplied=supplied,
        continuing=continuing,
        progress=(resumed[0] if resumed else 0.0),
        preview_demand=preview_demand,
        tau_prior=tau_prior,
        tau_active=tau_active,
        ramp_in=ramp_in,
        ramp_out=ramp_out,
        heps_thermal_active=thermal_active,
        heps_thermal_stage=stage,
        preheat_used=preheat_used,
        eco_floor=eco_floor,
        brake_temp=host._brake_temp(ctx.outdoor, delta_c=brake_delta),
        price_scale=price_scale_to_currency(host._current_price_unit),
    )


def _plan_and_cache_heps(host: Any, ctx: CycleContext, hc: _HepsContext) -> Any:
    planning = dict(
        target_temp=ctx.target,
        outdoor_now=ctx.outdoor,
        summer_threshold=ctx.summer_threshold,
        house_inertia=ctx.house_inertia,
        aggressiveness=ctx.aggressiveness,
        price_scale=hc.price_scale,
        min_brake_price=ctx.min_brake_price,
        preheat_enabled=ctx.preheat_enabled,
        weather_available=ctx.weather_available,
        preheat_on_missing_forecast=(
            PREHEAT_ON_MISSING_FORECAST or ctx.outdoor < ctx.summer_threshold - 4.0
        ),
        preheat_used=hc.preheat_used,
        currently_braking=hc.continuing,
        tau_hours_override=(hc.tau_active if hc.heps_thermal_active else None),
        solar_gain_c_per_100wm2=hc.solar_gain_coeff,
        external_heat_gain_c=hc.eff_ext_gain,
        external_heat_remaining_hours=hc.eff_ext_rem,
        heat_curves=hc.curves,
        preheat_headroom_c=ctx.preheat_headroom,
    )
    decision = plan_economic_step(
        "heps",
        intervals=host._heps_intervals,
        now=ctx.now,
        external_heat_active=hc.supplied,
        **planning,
    )
    host._price_reference = decision.reference_price
    cache_key = (
        ctx.now.replace(minute=0, second=0, microsecond=0).isoformat(),
        tuple(host._heps_intervals),
        ctx.target,
        round(ctx.outdoor),
        ctx.summer_threshold,
        ctx.house_inertia,
        ctx.aggressiveness,
        round(hc.price_scale, 4),
        ctx.min_brake_price,
        ctx.preheat_enabled,
        ctx.weather_available,
        (
            (
                hc.preheat_used[0].isoformat(),
                hc.preheat_used[1].isoformat(),
                int(hc.preheat_used[2] // 5),
            )
            if hc.preheat_used is not None
            else None
        ),
        hc.continuing,
        hc.ext_heat_control_enabled,
        round(hc.tau_active, 2) if hc.heps_thermal_active else None,
        round(hc.solar_gain_coeff, 2),
        hc.eff_ext_active,
        hc.supplied,
        round(hc.eff_ext_gain, 1),
        round(hc.eff_ext_rem, 1),
        tuple((round(g, 1), round(h, 1)) for g, h in hc.curves),
    )
    if host._heps_plan_cache is not None and host._heps_plan_cache[0] == cache_key:
        host._price_plan = [
            row for end_dt, row in host._heps_plan_cache[1] if end_dt > ctx.now
        ]
        host._heps_plan_cached = True
    else:
        built_plan = build_heps_price_plan(
            host._heps_intervals,
            ctx.now,
            external_heat_active=hc.eff_ext_active,
            supplied_now=hc.supplied,
            **planning,
        )
        host._price_plan = built_plan
        host._heps_plan_cache = (
            cache_key,
            [(datetime.fromisoformat(row["end"]), row) for row in built_plan],
        )
        host._heps_plan_computed_at = ctx.now
        host._heps_plan_cached = False
    return decision


def _record_heps_learning(
    host: Any,
    ctx: CycleContext,
    hc: _HepsContext,
    fake_temp: float,
    effective: float,
    mode: str,
) -> tuple[Optional[float], float]:
    learning_active = (
        mode == MODE_BRAKING
        and effective >= 0.55
        and ctx.outdoor <= ctx.summer_threshold - 2.0
        and ctx.indoor - ctx.outdoor >= 2.0
    )
    reason = (
        "active"
        if learning_active
        else "comfort_floor"
        if ctx.indoor <= ctx.comfort_floor
        else "heps_inactive"
    )
    temp_cycle = host._temperature_cycle
    sensor_temps = (
        {eid: float(temp) for eid, _, temp in temp_cycle.rows if temp is not None}
        if temp_cycle is not None
        else None
    )
    solar_now_wm2, solar_guard = host._current_solar_wm2(ctx.cfg, ctx.now)
    solar_gain_now_c = (
        round(min(8.0, max(0.0, hc.solar_gain_coeff) * (solar_now_wm2 / 100.0)), 2)
        if solar_now_wm2 is not None
        else 0.0
    )
    host._update_thermal_learning(
        active=learning_active,
        reason=reason,
        now=ctx.now,
        indoor=ctx.indoor,
        outdoor=ctx.outdoor,
        sensor_temps=sensor_temps,
        target_temp=ctx.target,
        fake_temp=fake_temp,
        solar_wm2=solar_guard,
        external_heat_observed=(
            hc.ext_state.learning_inhibited or host._external_heat.awaiting_observations
        ),
        external_afterheat_observed=(
            hc.ext_state.afterheat and hc.ext_state.control_guard
        ),
        idle_driven=True,
        summer_threshold=ctx.summer_threshold,
    )
    if mode == MODE_BRAKING:
        host._memory.was_braking_last_cycle = True
    elif host._memory.heps_applied <= 0.0:
        host._finish_brake()
    return solar_now_wm2, solar_gain_now_c


def _build_heps_extra(
    host: Any,
    ctx: CycleContext,
    hc: _HepsContext,
    decision: Any,
    out: Dict[str, Any],
) -> Dict[str, Any]:
    rec = decision.recovery_window
    ext = hc.ext_state
    extra = _step_extra(
        host,
        ctx,
        out["pi_demand"] + out["preheat_boost_c"],
        preheat=True,
        signal_limited=out["limited"],
        price_offset_c=round(out["price_offset_c"], 2),
        brake_factor=round(max(0.0, out["effective"]), 3),
        eco_floor_c=round(hc.eco_floor, 2),
        comfort_floor_c=round(ctx.comfort_floor, 2),
        active_comfort_floor_c=round(out["active_floor"], 2),
        custom_comfort_bounds=ctx.custom_comfort_bounds,
        ramp_in_minutes=round(hc.ramp_in, 1),
        ramp_out_minutes=round(hc.ramp_out, 1),
        preheat_boost_c=round(out["preheat_boost_c"], 2),
        preheat_factor=round(max(0.0, -out["effective"]), 3),
        heps_reason=out["heps_reason"],
        heps_desired_strength=round(decision.desired_strength, 3),
        heps_comfort_factor=round(out["comfort_factor"], 3),
        heps_applied_strength=round(out["effective"], 3),
        heps_recovery_price=round(rec.mean_price, 4) if rec is not None else None,
        heps_recovery_start=rec.start.isoformat() if rec is not None else None,
        heps_recovery_end=rec.end.isoformat() if rec is not None else None,
        heps_preheat_enabled=ctx.preheat_enabled,
        heps_preheat_active=out["mode"] == MODE_PREHEAT,
        heps_thermal_active=hc.heps_thermal_active,
        heps_thermal_coupling_enabled=ctx.cfg.get(HEPS_THERMAL_COUPLING_OPTION) is True,
        heps_solar_planning_enabled=ctx.cfg.get(HEPS_SOLAR_PLANNING_OPTION) is True,
        heps_thermal_stage=hc.heps_thermal_stage,
        heps_external_heat_control_enabled=hc.ext_heat_control_enabled,
        heps_tau_active_hours=round(hc.tau_active, 2),
        heps_tau_prior_hours=round(hc.tau_prior, 2),
        heps_solar_wm2_now=out["solar_now_wm2"],
        heps_solar_gain_c_now=out["solar_gain_now_c"],
        external_heat_active=ext.active,
        external_heat_afterheat=ext.afterheat,
        external_heat_reason=ext.reason,
        external_heat_cost_kind=ext.cost_kind,
        external_heat_relief_c=round(out.get("ext_relief_c", 0.0), 2),
        external_heat_gain_c=ext.estimated_gain_c,
        external_heat_remaining_hours=ext.estimated_remaining_hours,
        external_heat_afterheat_half_life_hours=ext.afterheat_half_life_hours,
        external_heat_source=ext.primary_source,
        external_heat_sources_count=len(hc.ext_sources),
    )
    if hc.has_ext_sources:
        extra.update(
            external_heat_source_name=ext.primary_source_name,
            external_heat_sensor_health=ext.sensor_health,
            external_heat_source_activity=ext.source_activity,
            external_heat_source_basis=ext.source_profile_basis,
            external_heat_source_duration_minutes={
                key: round(profile.typical_duration_min)
                for key, profile in host._external_heat.profiles.items()
                if key in ext.source_profile_basis and profile.episodes
            },
            external_heat_profile_basis=ext.primary_profile_basis,
        )
    return extra


def _active_heps_block(host: Any, ctx: CycleContext, decision: Any) -> Any:
    if not host._memory.heps_actively_braking:
        return None
    start = ctx.now.timestamp()
    slot = next(
        (
            iv
            for iv in host._heps_intervals
            if iv.start.timestamp() <= start < iv.end.timestamp()
        ),
        None,
    )
    if not slot:
        return None
    end = slot.start.timestamp() + decision.scheduled_block_minutes * 60
    return host._block_key(start, end)


def _min_indoor_reading(host: Any) -> Optional[float]:
    temp_cycle = getattr(host, "_temperature_cycle", None)
    if temp_cycle is None:
        return None
    vals = [
        float(temp)
        for _, _, temp in getattr(temp_cycle, "rows", ())
        if type(temp) in (int, float)
    ]
    return min(vals) if vals else None


def _run_heps_pi_and_overlay(
    host: Any, ctx: CycleContext, hc: _HepsContext
) -> tuple[float, float, float, float, float, float, bool, float]:
    mem = host._memory
    preview_demand = hc.preview_demand
    if mem.heps_had_preheat and mem.heps_applied > 0.0 and ctx.indoor < ctx.target:
        host._pi.clear_negative_integral(mem.learned_offset)
        preview_demand = host._pi_preview(
            ctx.target, ctx.indoor, ctx.outdoor, ctx.now, ctx.cfg
        )
        mem.heps_had_preheat = False
    if mem.heps_applied < 0.0 and ctx.preheat_enabled and ctx.headroom_factor > 0.0:
        # Target-based preheating: clear stale negative integral so it never fights
        # intentional economic charging, and drive smoothly toward preheat_target.
        host._pi.clear_negative_integral(mem.learned_offset)
        pi_demand = _pi_demand(
            host,
            ctx,
            freeze_integral=True,
        )
        pi_fake = _clamp_fake(ctx.outdoor - pi_demand)
        preheat_target = ctx.target + ctx.preheat_headroom * (-mem.heps_applied)
        preheat_error = max(0.0, preheat_target - ctx.indoor)
        # Non-stacking: subtract the proportional deficit already carried by pi_demand
        # using the configured Kp (fixes hardcoded 2.4 when users tune pid_kp).
        kp = float(ctx.cfg.get("pid_kp", 2.4))
        p_deficit = max(0.0, kp * (ctx.target - ctx.indoor))
        preheat_boost_c = min(
            4.5,
            max(
                0.0,
                2.0 * preheat_error
                + 1.5 * (-mem.heps_applied) * ctx.headroom_factor
                - p_deficit,
            ),
        )
        fake_temp = _clamp_fake(ctx.outdoor - (pi_demand + preheat_boost_c))
        fake_temp, pi_fake, price_offset_c, capped_demand, effective, limited = (
            _apply_signal_cap(
                fake_temp, pi_fake, ctx.signal_cap, mem.heps_applied, ctx.outdoor
            )
        )
        if limited:
            preheat_boost_c, pi_demand = max(0.0, -price_offset_c), capped_demand
        return (
            fake_temp,
            pi_fake,
            pi_demand,
            preheat_boost_c,
            price_offset_c,
            effective,
            limited,
            0.0,
        )

    preview_pi = _clamp_fake(ctx.outdoor - preview_demand)
    preview_fake, _ = apply_heps_overlay(
        mem.heps_applied, preview_demand, preview_pi, ctx.outdoor, hc.brake_temp
    )
    ext_guard = hc.ext_heat_control_enabled and hc.ext_state.control_guard
    min_room = _min_indoor_reading(host)
    room_floor_ok = min_room is None or min_room >= hc.eco_floor + 0.15
    ext_relief_cap = 0.0
    if (
        hc.ext_heat_control_enabled
        and hc.ext_state.controllable_heat
        and not hc.ext_state.uncertain_heat
        and host._temperature_cycle is not None
        and host._temperature_cycle.complete_indoor
        and mem.heps_applied == 0.0
        and hc.ext_state.estimated_gain_c >= 0.35
        and ctx.indoor >= ctx.target - 0.15
        and room_floor_ok
    ):
        temp_gate = max(0.0, min(1.0, (ctx.indoor - (ctx.target - 0.15)) / 0.30))
        ext_relief_cap = min(2.0, hc.ext_state.estimated_gain_c * 0.45) * temp_gate
    overlay_active = (
        abs(min(preview_fake, ctx.signal_cap) - min(preview_pi, ctx.signal_cap)) > 1e-4
    )

    # Curve-bias-aware unwind: only accelerate recovery when heating is genuinely
    # needed (not on mild fluctuations around a naturally negative heat-curve balance),
    # and never unwind upward while external heat is actively warming the house.
    steady_target = (
        mem.learned_offset
        if mem.steady_i_samples >= 12 and mem.resume_from is None
        else -1.5
    )
    error = ctx.target - ctx.indoor
    accelerate_unwind = (not ext_guard) and (
        error >= 0.25 or (mem.heps_had_preheat and error >= 0.15)
    )
    pi_demand = _pi_demand(
        host,
        ctx,
        freeze_integral=overlay_active,
        neg_integral_clamp=-1.5 if ext_guard else None,
        neg_unwind_gain=2.0 if accelerate_unwind else 1.0,
        unwind_target=steady_target,
    )

    pi_fake = _clamp_fake(ctx.outdoor - pi_demand)
    fake_temp, preheat_boost_c = apply_heps_overlay(
        mem.heps_applied, pi_demand, pi_fake, ctx.outdoor, hc.brake_temp
    )
    ext_relief_c = 0.0
    if ext_relief_cap > 0.0 and mem.heps_applied == 0.0:
        # Reduce purchased primary heat demand while leaving mild negative margin intact.
        max_relief = max(
            0.0,
            min(
                ctx.signal_cap - pi_fake, pi_demand - min(0.0, host._pi.integral) + 1.0
            ),
        )
        ext_relief_c = min(ext_relief_cap, max_relief)
        if ext_relief_c > 0.0:
            fake_temp = _clamp_fake(fake_temp + ext_relief_c)

    fake_temp, pi_fake, price_offset_c, capped_demand, effective, limited = (
        _apply_signal_cap(
            fake_temp, pi_fake, ctx.signal_cap, mem.heps_applied, ctx.outdoor
        )
    )
    if limited:
        preheat_boost_c, pi_demand = max(0.0, -price_offset_c), capped_demand
        ext_relief_c = max(0.0, min(ext_relief_c, max(0.0, price_offset_c)))
    # Relief and price shifting are mutually exclusive. Only the latter
    # belongs in the savings ledger, including when a signal cap applies.
    return (
        fake_temp,
        pi_fake,
        pi_demand,
        preheat_boost_c,
        0.0 if ext_relief_c else price_offset_c,
        effective,
        limited,
        ext_relief_c,
    )


def _update_heps_mode_memory(
    host: Any, ctx: CycleContext, decision: Any, mode: str
) -> None:
    mem = host._memory
    mem.heps_actively_braking = (
        decision.action == "braking" and mode == MODE_BRAKING and mem.heps_applied > 0.0
    )
    if mode == MODE_PREHEAT:
        mem.heps_had_preheat = True
        mem.preheat_budget.record_preheat(
            ctx.now, decision.preheat_block_start, decision.preheat_block_end
        )
        return
    mem.preheat_budget.pause(ctx.now)
    last_pi = host._last_pi_result
    if (
        mem.heps_had_preheat
        and mode == MODE_PI
        and ctx.indoor < ctx.target
        and last_pi is not None
        and last_pi.i_term >= 0.0
    ):
        mem.heps_had_preheat = False


def _braking_temperature(host: Any, ctx: CycleContext) -> float:
    """Reserve the recent drop over one release ramp, never credit warming."""
    inputs = host._temperature_cycle
    current = ctx.indoor
    if not inputs or not inputs.complete_indoor:
        host._comfort_sample = None
        return current
    key = (inputs.indoor_composition, ctx.target)
    previous = host._comfort_sample
    mean = current
    if previous and previous[0] == key:
        seconds = elapsed_seconds(ctx.now, previous[1])
        if 0 < seconds <= MAX_SAMPLE_GAP_SECONDS:
            mean += (previous[2] - current) * math.exp(-seconds / (60 * ctx.ramp_out))
    host._comfort_sample = (key, ctx.now, mean)
    return current - max(0.0, mean - current)


def _capacity_headroom_factor(host: Any, ctx: CycleContext, hc: _HepsContext) -> float:
    """Continuous, dimensionless braking taper near heat-pump capacity limits.

    Zero hardcoded outdoor temperature thresholds and zero discontinuous cliffs:
      1) PI curve & signal-floor saturation: ramps smoothly across sat_demand
         and the signal floor margin (never jumps at a fixed threshold).
      2) Relative heat-loss jump reserve: scales smoothly with indoor deficit
         below target when forecasted outdoor cold raises heat-loss gradient
         by >= 35% inside the next 18 h.
    """
    out_clamp = max(1.0, float(ctx.cfg.get("pid_output_clamp", 12.0)))
    pi_fake_now = _clamp_fake(ctx.outdoor - hc.preview_demand)
    sat_demand = max(0.0, hc.preview_demand / out_clamp)
    raw_floor = _ramp(MIN_FAKE_TEMP + 4.0 - pi_fake_now, 0.0, 4.0)
    demand_weight = _ramp(sat_demand, 0.25, 0.75)
    sat = max(sat_demand, raw_floor * demand_weight)
    cap_factor = 1.0 - _ramp(sat, 0.50, 0.95)

    active_floor = getattr(hc, "eco_floor", ctx.eco_floor) or ctx.comfort_floor
    deficit_w = _ramp(ctx.target - ctx.indoor, 0.0, max(0.2, ctx.target - active_floor))
    if ctx.weather_available and deficit_w > 0.0:
        intervals = getattr(host, "_heps_intervals", None) or ()
        cutoff = ctx.now.timestamp() + 18 * 3600
        fut_temps = [
            float(iv.outdoor_temp)
            for iv in intervals
            if iv.outdoor_temp is not None and iv.start.timestamp() <= cutoff
        ]
        if fut_temps:
            now_grad = max(4.0, ctx.target - ctx.outdoor)
            fut_grad = max(0.0, ctx.target - min(fut_temps))
            raw_jump = 1.0 - _ramp(fut_grad / now_grad, 1.35, 2.00)
            cap_factor = min(cap_factor, 1.0 - deficit_w * (1.0 - raw_jump))
    return cap_factor


def evaluate_heps_step(
    host: Any, ctx: CycleContext, *, resumed: Any = None
) -> StepResult:
    """Run one HEPS-v4 control step and update host plan/external-heat caches."""
    mem = host._memory
    hc = _build_heps_context(host, ctx, resumed)
    ctx = replace(ctx, ramp_in=hc.ramp_in, ramp_out=hc.ramp_out)
    host._last_external_heat_state = hc.ext_state
    decision = _plan_and_cache_heps(host, ctx, hc)
    # Reserve the gap to the lower limit for delayed physical response.
    active_floor = hc.eco_floor
    floor_reason = "comfort_floor" if ctx.indoor <= ctx.comfort_floor else "eco_floor"
    braking_temp = _braking_temperature(host, ctx)
    # Do not brake harder than the original continuous comfort taper.
    band = min(0.4, max(0.1, ctx.target - active_floor))
    comfort_factor = max(
        0.0,
        min(
            1.0,
            (braking_temp - active_floor) / band,
            (ctx.indoor - ctx.comfort_floor) / max(0.1, ctx.target - ctx.comfort_floor),
        ),
    )
    if (
        ctx.cfg.get("eco_setback_c") is not None
        and active_floor > ctx.comfort_floor
        and ctx.target > active_floor
    ):
        # Keep a reserve for lag. With half the economic margin left,
        # request at most one quarter of full braking. Never increase it.
        left = max(0.0, (braking_temp - active_floor) / (ctx.target - active_floor))
        comfort_factor = min(comfort_factor, left * left)
    # Dimensionless capacity-aware taper near curve saturation or steep load jumps.
    if decision.desired_strength > 0:
        comfort_factor = min(comfort_factor, _capacity_headroom_factor(host, ctx, hc))
    if decision.desired_strength > 0 and hc.progress:
        mem.heps_applied = min(decision.desired_strength * comfort_factor, hc.progress)
    applied, new_last_t, heps_reason, cleared = compute_heps_strength(
        decision,
        mem.heps_applied,
        mem.heps_last_t,
        ctx,
        supplied=hc.supplied,
        comfort_factor=comfort_factor,
        active_floor=active_floor,
        floor_reason=floor_reason,
        fallback_preheat_start=mem.preheat_budget.block_start,
    )
    # A slow release must not keep braking above the cooling reserve.
    if applied > 0 and braking_temp < ctx.indoor:
        applied = min(applied, comfort_factor)
    if cleared:
        mem.clear_heps_runtime(now=ctx.now)
    else:
        mem.heps_applied, mem.heps_last_t = applied, new_last_t
    (
        fake_temp,
        pi_fake,
        pi_demand,
        preheat_boost_c,
        price_offset_c,
        effective,
        limited,
        ext_relief_c,
    ) = _run_heps_pi_and_overlay(host, ctx, hc)
    mode = (
        MODE_HOLIDAY
        if ctx.holiday
        else MODE_BRAKING
        if mem.heps_applied > 0.0 and price_offset_c > 1e-4
        else MODE_PREHEAT
        if mem.heps_applied < 0.0 and price_offset_c < -1e-4
        else MODE_PI
    )
    _update_heps_mode_memory(host, ctx, decision, mode)
    solar_now_wm2, solar_gain_now_c = _record_heps_learning(
        host, ctx, hc, fake_temp, effective, mode
    )
    update_heps_savings_reference(mem, mode, decision, host._price_reference)
    extra = _build_heps_extra(
        host,
        ctx,
        hc,
        decision,
        dict(
            pi_demand=pi_demand,
            preheat_boost_c=preheat_boost_c,
            limited=limited,
            price_offset_c=price_offset_c,
            effective=effective,
            heps_reason=heps_reason,
            active_floor=active_floor,
            comfort_factor=comfort_factor,
            mode=mode,
            solar_now_wm2=solar_now_wm2,
            solar_gain_now_c=solar_gain_now_c,
            ext_relief_c=ext_relief_c,
        ),
    )
    return StepResult(
        fake_temp=fake_temp,
        mode=mode,
        extra=extra,
        pi_reference=pi_fake,
        block=_active_heps_block(host, ctx, decision),
    )
