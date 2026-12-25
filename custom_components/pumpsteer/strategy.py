"""Base and HEPS control step evaluation extracted from PumpSteerSensor."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from .const import (
    HEPS_EXTERNAL_HEAT_CONTROL_OPTION,
    HEPS_SOLAR_PLANNING_OPTION,
    HEPS_THERMAL_COUPLING_OPTION,
)
from .control_memory import ControlMemory
from .control_ramps import (
    HEPS_SLEW_MAX_DT_SECONDS,
    slew_rate_step,
)
from .electricity_price import PRICE_EXPENSIVE, minutes_until_expensive
from .external_heat import NEUTRAL_EXTERNAL_HEAT_STATE
from .ohmigo import _MODBUS_DEFAULT_INTERVAL_MINUTES
from .price_planner import (
    HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2,
    HEPS_ETA_COP,
    build_heps_price_plan,
    plan_heps_step,
)
from .savings import price_scale_to_currency
from .settings import (
    BRAKE_DELTA_C,
    BRAKE_HOLD_MINUTES,
    MAX_FAKE_TEMP,
    MIN_FAKE_TEMP,
    OHMIGO_DEFAULT_INTERVAL_MINUTES,
    PID_KP,
    PREHEAT_BOOST_C,
    PREHEAT_ON_MISSING_FORECAST,
    PRICE_LOOKAHEAD_HOURS,
    RAMP_MAX_MINUTES,
    RAMP_MIN_MINUTES,
    RAMP_OUT_FACTOR,
    RAMP_SCALE,
    signal_limit,
)
from .utils import safe_float

_LOGGER = logging.getLogger(__name__)

MODE_PREHEAT = "preheating"
MODE_PREBRAKE = "pre_braking"
MODE_BRAKING = "braking"
MODE_BRAKE_HOLD = "brake_hold"
MODE_PI = "normal"
MODE_HOLIDAY = "holiday"


@dataclass(frozen=True)
class StepResult:
    """Computed control decision ready for final output limiting and dispatch."""

    fake_temp: float
    mode: str
    extra: Dict[str, Any]
    pi_reference: Optional[float] = None
    block: Any = None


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
    fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, fake_temp))
    return fake_temp, preheat_boost_c


def resolve_heps_thermal_tau(
    model: Any,
    coupling_enabled: bool,
    house_inertia: float,
    ramp_in: float,
    ramp_out: float,
) -> tuple[float, float, float, float, bool, str]:
    """Resolve prior/active thermal time constant, ramp times, and learning stage."""
    tau_prior = max(15.0, min(100.0, 20.0 * float(house_inertia)))
    tau_learned = model.tau_learned_hours
    heps_thermal_active = bool(
        coupling_enabled and model.tau_valid and tau_learned is not None
    )
    if heps_thermal_active and tau_learned is not None:
        unc = model.tau_uncertainty_pct or 0.0
        sess_frac = min(1.0, model.clean_session_count / 6.0)
        w = min(0.85, max(0.20, sess_frac * max(0.25, 1.0 - unc / 120.0)))
        tau_active = (1.0 - w) * tau_prior + w * tau_learned
        ramp_in = max(
            RAMP_MIN_MINUTES,
            min(RAMP_MAX_MINUTES, (tau_active / 20.0) * RAMP_SCALE),
        )
        ramp_out = max(RAMP_MIN_MINUTES, ramp_in * RAMP_OUT_FACTOR)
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
    *,
    decision: Any,
    prev_applied: float,
    last_t: Optional[datetime],
    now: datetime,
    cfg: Dict[str, Any],
    indoor: float,
    comfort_floor: float,
    headroom_factor: float,
    preheat_enabled: bool,
    supplied: bool,
    comfort_factor: float,
    ramp_in: float,
    ramp_out: float,
    fallback_preheat_start: Optional[datetime],
) -> tuple[float, Optional[datetime], str, bool]:
    """Clamp and slew HEPS signed strength against comfort, ceiling, and deadline."""
    brake_blocked = indoor <= comfort_floor
    # Reserve one complete output interval to deliver the neutral signal.
    # Follow revised prices even when the new peak overlaps the old one.
    # Only a fading boost without a new plan needs the last known start.
    deadline = decision.preheat_block_start or fallback_preheat_start
    ramp_limit = 1.0
    if deadline is not None and (prev_applied < 0 or decision.desired_strength < 0):
        lead = max(
            float(cfg.get("ohmigo_interval_minutes", OHMIGO_DEFAULT_INTERVAL_MINUTES))
            if cfg.get("ohmigo_entity")
            else 0,
            float(cfg.get("modbus_interval_minutes", _MODBUS_DEFAULT_INTERVAL_MINUTES))
            if cfg.get("modbus_service")
            else 0,
        )
        remaining = (deadline - now).total_seconds() / 60 - lead
        ramp_limit = min(1.0, max(0.0, remaining / ramp_out))
    if decision.desired_strength > 0:
        ramp_limit = 0.0
    preheat_blocked = (
        (not preheat_enabled) or headroom_factor <= 0 or supplied or not ramp_limit
    )
    preheat_block_reason = (
        "preheat_disabled"
        if not preheat_enabled
        else "preheat_ceiling"
        if headroom_factor <= 0
        else "external_heat_active"
        if supplied
        else "preheat_complete"
    )

    applied = prev_applied
    if applied > 0.0 and brake_blocked:
        applied = 0.0
    elif applied < 0.0 and preheat_blocked:
        applied = 0.0

    direct_clear = False
    heps_reason = decision.reason
    target_strength = 0.0

    if decision.desired_strength > 0.0:
        if brake_blocked:
            direct_clear = True
            heps_reason = "comfort_floor"
        else:
            target_strength = decision.desired_strength * comfort_factor
            if prev_applied < 0.0 and (headroom_factor <= 0 or not preheat_enabled):
                heps_reason = preheat_block_reason
    elif decision.desired_strength < 0.0:
        if preheat_blocked:
            # A price deadline stops the boost without restarting the
            # ramp clock, including when no boost was ever applied.
            direct_clear = prev_applied <= 0 and bool(ramp_limit)
            heps_reason = preheat_block_reason
        else:
            # The sensed surplus may be the very heat forecast by
            # the stove profile. Use the tighter cap, not their product.
            target_strength = max(
                decision.desired_strength, -headroom_factor, -ramp_limit
            )
            if prev_applied > 0.0 and brake_blocked:
                heps_reason = "comfort_floor"
    else:
        if prev_applied > 0.0 and brake_blocked:
            direct_clear = True
            heps_reason = "comfort_floor"
        elif prev_applied < 0.0 and preheat_blocked:
            direct_clear = True
            heps_reason = preheat_block_reason

    if direct_clear:
        return 0.0, None, heps_reason, True

    applied, new_last_t = slew_rate_step(
        applied,
        target_strength,
        last_t,
        now,
        ramp_in,
        ramp_out,
        max_dt_seconds=HEPS_SLEW_MAX_DT_SECONDS,
    )
    # A delayed poll may outlast the slew limiter's capped dt.
    applied = max(applied, -ramp_limit)
    if applied > 0.0 and brake_blocked:
        return 0.0, None, "comfort_floor", True
    if applied < 0.0 and preheat_blocked:
        return 0.0, None, preheat_block_reason, True
    return applied, new_last_t, heps_reason, False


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


def evaluate_base_step(
    *,
    cfg: Dict[str, Any],
    now: datetime,
    target: float,
    indoor: float,
    outdoor: float,
    summer_threshold: float,
    aggressiveness: int,
    comfort_floor: float,
    comfort_floor_reached: bool,
    ramp_in: float,
    ramp_out: float,
    current_cat: str,
    categories: List[str],
    current_slot: int,
    interval_minutes: int,
    holiday: bool,
    preheat_enabled: bool,
    preheat_dt_seconds: float,
    preheat_headroom: float,
    headroom_factor: float,
    forecast_temps: Optional[List[float]],
    outlook_points: List[Any],
    memory: ControlMemory,
    bridge_short_dip_active: bool,
    signal_cap: float,
    update_brake_ramp: Callable[..., float],
    update_preheat_ramp: Callable[..., float],
    pi_output: Callable[..., float],
    brake_temp_fn: Callable[..., float],
    forecast_is_cold: Callable[..., bool],
    update_thermal_learning: Callable[..., None],
    finish_brake: Callable[[], None],
    base_attrs: Callable[..., Dict[str, Any]],
    log_event_fn: Callable[..., None],
) -> tuple[StepResult, bool]:
    """Evaluate one Base strategy cycle (branches 4-6). Returns (StepResult, bridge_active)."""
    if current_cat == PRICE_EXPENSIVE:
        result = _base_expensive_step(
            cfg=cfg,
            now=now,
            target=target,
            indoor=indoor,
            outdoor=outdoor,
            summer_threshold=summer_threshold,
            aggressiveness=aggressiveness,
            comfort_floor=comfort_floor,
            comfort_floor_reached=comfort_floor_reached,
            ramp_in=ramp_in,
            ramp_out=ramp_out,
            current_cat=current_cat,
            memory=memory,
            signal_cap=signal_cap,
            update_brake_ramp=update_brake_ramp,
            pi_output=pi_output,
            brake_temp_fn=brake_temp_fn,
            update_thermal_learning=update_thermal_learning,
            finish_brake=finish_brake,
            base_attrs=base_attrs,
            log_event_fn=log_event_fn,
        )
        return result, bridge_short_dip_active

    # The price brake is over; close the last stable learning session before any early return.
    update_thermal_learning(
        active=False,
        reason="price_not_expensive",
        now=now,
        indoor=indoor,
        outdoor=outdoor,
    )

    brake_hold = max(
        float(cfg.get("brake_hold_minutes", BRAKE_HOLD_MINUTES)),
        ramp_in + ramp_out,
    )
    minutes_until = minutes_until_expensive(
        categories, current_slot, interval_minutes, now
    )
    bridge_short_dip = (
        minutes_until is not None
        and memory.was_braking_last_cycle
        and minutes_until <= brake_hold
        and memory.brake_ramp > 0.0
        and not comfort_floor_reached
    )

    if minutes_until is not None:
        if (
            minutes_until <= ramp_in
            and not comfort_floor_reached
            and not bridge_short_dip
        ):
            factor = update_brake_ramp(True, now, ramp_in, ramp_out)
            pi_demand = pi_output(
                target, indoor, outdoor, now, cfg, freeze_integral=True
            )
            pi_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))
            brake_temp = brake_temp_fn(outdoor)
            fake_temp = max(
                MIN_FAKE_TEMP,
                min(MAX_FAKE_TEMP, pi_fake + (brake_temp - pi_fake) * factor),
            )
            return (
                StepResult(
                    fake_temp=fake_temp,
                    mode=MODE_PREBRAKE,
                    extra={
                        **base_attrs(
                            indoor, target, outdoor, current_cat, aggressiveness
                        ),
                        "price_offset_c": round(fake_temp - pi_fake, 2),
                        "brake_factor": round(factor, 3),
                        "ramp_in_minutes": round(ramp_in, 1),
                        "minutes_until_expensive": round(minutes_until, 0),
                        "upcoming_expensive": True,
                    },
                    pi_reference=pi_fake,
                ),
                bridge_short_dip_active,
            )

        preheat_result = _base_preheat_step(
            cfg=cfg,
            now=now,
            target=target,
            indoor=indoor,
            outdoor=outdoor,
            summer_threshold=summer_threshold,
            aggressiveness=aggressiveness,
            ramp_in=ramp_in,
            ramp_out=ramp_out,
            current_cat=current_cat,
            minutes_until=minutes_until,
            bridge_short_dip=bridge_short_dip,
            preheat_enabled=preheat_enabled,
            preheat_dt_seconds=preheat_dt_seconds,
            preheat_headroom=preheat_headroom,
            headroom_factor=headroom_factor,
            forecast_temps=forecast_temps,
            outlook_points=outlook_points,
            memory=memory,
            update_preheat_ramp=update_preheat_ramp,
            pi_output=pi_output,
            forecast_is_cold=forecast_is_cold,
            finish_brake=finish_brake,
            base_attrs=base_attrs,
        )
        if preheat_result is not None:
            return preheat_result, bridge_short_dip_active

    if bridge_short_dip and not bridge_short_dip_active:
        log_event_fn(
            "BRIDGE_SHORT_DIP_START",
            brake_factor=round(memory.brake_ramp, 3),
            minutes_until_expensive=round(minutes_until, 1),
            bridge_limit_minutes=round(brake_hold, 1),
        )
    elif not bridge_short_dip and bridge_short_dip_active:
        log_event_fn(
            "BRIDGE_SHORT_DIP_END",
            brake_factor=round(memory.brake_ramp, 3),
        )

    result = _base_normal_step(
        cfg=cfg,
        now=now,
        target=target,
        indoor=indoor,
        outdoor=outdoor,
        aggressiveness=aggressiveness,
        ramp_in=ramp_in,
        ramp_out=ramp_out,
        current_cat=current_cat,
        holiday=holiday,
        preheat_enabled=preheat_enabled,
        preheat_dt_seconds=preheat_dt_seconds,
        preheat_headroom=preheat_headroom,
        headroom_factor=headroom_factor,
        bridge_short_dip=bridge_short_dip,
        brake_hold=brake_hold,
        minutes_until=minutes_until,
        memory=memory,
        update_brake_ramp=update_brake_ramp,
        update_preheat_ramp=update_preheat_ramp,
        pi_output=pi_output,
        brake_temp_fn=brake_temp_fn,
        finish_brake=finish_brake,
        base_attrs=base_attrs,
    )
    return result, bridge_short_dip


def _base_expensive_step(
    *,
    cfg: Dict[str, Any],
    now: datetime,
    target: float,
    indoor: float,
    outdoor: float,
    summer_threshold: float,
    aggressiveness: int,
    comfort_floor: float,
    comfort_floor_reached: bool,
    ramp_in: float,
    ramp_out: float,
    current_cat: str,
    memory: ControlMemory,
    signal_cap: float,
    update_brake_ramp: Callable[..., float],
    pi_output: Callable[..., float],
    brake_temp_fn: Callable[..., float],
    update_thermal_learning: Callable[..., None],
    finish_brake: Callable[[], None],
    base_attrs: Callable[..., Dict[str, Any]],
    log_event_fn: Callable[..., None],
) -> StepResult:
    brake_delta = float(
        cfg.get("brake_delta_c", cfg.get("legacy_brake_delta_c", BRAKE_DELTA_C))
    )
    brake_hold = float(cfg.get("brake_hold_minutes", BRAKE_HOLD_MINUTES))

    if comfort_floor_reached:
        _LOGGER.info(
            "Comfort floor reached (%.1f < %.1f), releasing brake",
            indoor,
            comfort_floor,
        )
        log_event_fn(
            "COMFORT_FLOOR_RELEASE",
            indoor=round(indoor, 1),
            floor=round(comfort_floor, 1),
        )
        brake_requested = False
        brake_hold = 0.0
    else:
        brake_requested = True

    factor = update_brake_ramp(
        brake_requested,
        now,
        ramp_in,
        ramp_out,
        hold_minutes=brake_hold,
    )

    if factor > 0.0:
        pi_demand = pi_output(target, indoor, outdoor, now, cfg, freeze_integral=True)
        pi_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))
        brake_temp = brake_temp_fn(outdoor, delta_c=brake_delta)
        fake_temp = pi_fake + (brake_temp - pi_fake) * factor
        effective = effective_factor(factor, fake_temp, pi_fake, signal_cap)
        learning_active = (
            brake_requested
            and effective >= 0.75
            and outdoor <= summer_threshold - 2.0
            and indoor - outdoor >= 2.0
        )
        if learning_active:
            learning_reason = "active"
        elif not brake_requested:
            learning_reason = "comfort_floor"
        elif effective < 0.75:
            learning_reason = "brake_ramp_not_stable"
        elif outdoor > summer_threshold - 2.0:
            learning_reason = "outdoor_too_warm"
        else:
            learning_reason = "small_indoor_outdoor_difference"
        update_thermal_learning(
            active=learning_active,
            reason=learning_reason,
            now=now,
            indoor=indoor,
            outdoor=outdoor,
        )
        memory.was_braking_last_cycle = True
        mode = MODE_BRAKING
    else:
        update_thermal_learning(
            active=False,
            reason="brake_inactive",
            now=now,
            indoor=indoor,
            outdoor=outdoor,
        )
        finish_brake()
        pi_demand = pi_output(target, indoor, outdoor, now, cfg)
        fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))
        pi_fake = fake_temp
        mode = MODE_PI

    fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, fake_temp))
    price_offset_c = fake_temp - pi_fake if mode == MODE_BRAKING else 0.0
    return StepResult(
        fake_temp=fake_temp,
        mode=mode,
        extra={
            **base_attrs(indoor, target, outdoor, current_cat, aggressiveness),
            "price_offset_c": round(price_offset_c, 2),
            "brake_factor": round(factor, 3),
            "comfort_floor_c": round(comfort_floor, 2),
            "ramp_in_minutes": round(ramp_in, 1),
            "ramp_out_minutes": round(ramp_out, 1),
        },
        pi_reference=pi_fake if mode == MODE_BRAKING else None,
    )


def _base_preheat_step(
    *,
    cfg: Dict[str, Any],
    now: datetime,
    target: float,
    indoor: float,
    outdoor: float,
    summer_threshold: float,
    aggressiveness: int,
    ramp_in: float,
    ramp_out: float,
    current_cat: str,
    minutes_until: float,
    bridge_short_dip: bool,
    preheat_enabled: bool,
    preheat_dt_seconds: float,
    preheat_headroom: float,
    headroom_factor: float,
    forecast_temps: Optional[List[float]],
    outlook_points: List[Any],
    memory: ControlMemory,
    update_preheat_ramp: Callable[..., float],
    pi_output: Callable[..., float],
    forecast_is_cold: Callable[..., bool],
    finish_brake: Callable[[], None],
    base_attrs: Callable[..., Dict[str, Any]],
) -> Optional[StepResult]:
    outlook = None
    if preheat_enabled and not bridge_short_dip and outlook_points:
        try:
            from .forecast import analyze_thermal_outlook

            outlook = analyze_thermal_outlook(
                outlook_points, summer_threshold=summer_threshold
            )
        except Exception as err:
            _LOGGER.debug("ThermalOutlook computation failed: %s", err)

    preheat_ceiling = target + preheat_headroom
    if not (
        not bridge_short_dip
        and preheat_enabled
        and headroom_factor > 0.0
        and (
            outlook.preheat_worthwhile
            if outlook is not None
            else forecast_is_cold(
                summer_threshold, forecast_temps, hours=PRICE_LOOKAHEAD_HOURS
            )
        )
    ):
        return None

    # Preheat replaces the brake output, so the old phase is over.
    finish_brake()
    memory.clear_brake()

    preheat_factor = update_preheat_ramp(
        True,
        ramp_in=max(ramp_in, 10.0),
        ramp_out=max(ramp_out, 10.0),
        dt_seconds=preheat_dt_seconds,
    )
    base_demand = pi_output(target, indoor, outdoor, now, cfg)
    strength = outlook.preheat_strength if outlook is not None else 1.0
    boost = PREHEAT_BOOST_C * preheat_factor * strength * headroom_factor
    boosted_demand = base_demand + boost
    fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - boosted_demand))
    base_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - base_demand))

    return StepResult(
        fake_temp=fake_temp,
        mode=MODE_PREHEAT,
        extra={
            **base_attrs(
                indoor, target, outdoor, current_cat, aggressiveness, boosted_demand
            ),
            "price_offset_c": round(fake_temp - base_fake, 2),
            "preheat_enabled": preheat_enabled,
            "preheat_boost_c": round(boost, 2),
            "preheat_factor": round(preheat_factor, 3),
            "preheat_strength": round(strength, 2),
            "preheat_headroom_c": round(preheat_headroom, 2),
            "preheat_ceiling_c": round(preheat_ceiling, 2),
            "preheat_headroom_factor": round(headroom_factor, 3),
            "brake_factor": 0.0,
            "minutes_until_expensive": round(minutes_until, 0),
            "upcoming_expensive": True,
        },
        pi_reference=base_fake,
    )


def _base_normal_step(
    *,
    cfg: Dict[str, Any],
    now: datetime,
    target: float,
    indoor: float,
    outdoor: float,
    aggressiveness: int,
    ramp_in: float,
    ramp_out: float,
    current_cat: str,
    holiday: bool,
    preheat_enabled: bool,
    preheat_dt_seconds: float,
    preheat_headroom: float,
    headroom_factor: float,
    bridge_short_dip: bool,
    brake_hold: float,
    minutes_until: Optional[float],
    memory: ControlMemory,
    update_brake_ramp: Callable[..., float],
    update_preheat_ramp: Callable[..., float],
    pi_output: Callable[..., float],
    brake_temp_fn: Callable[..., float],
    finish_brake: Callable[[], None],
    base_attrs: Callable[..., Dict[str, Any]],
) -> StepResult:
    update_preheat_ramp(
        False,
        ramp_in=max(ramp_in, 10.0),
        ramp_out=max(ramp_out, 10.0),
        dt_seconds=preheat_dt_seconds,
    )
    preheat_ceiling = target + preheat_headroom
    brake_should_hold = bridge_short_dip

    if brake_should_hold:
        # Keep the current factor flat during the short dip.
        memory.brake_last_t = now
        factor = memory.brake_ramp
    else:
        factor = update_brake_ramp(False, now, ramp_in, ramp_out, hold_minutes=0.0)

    pi_demand = pi_output(
        target, indoor, outdoor, now, cfg, freeze_integral=factor > 0.0
    )
    pi_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))

    if factor <= 0.0:
        finish_brake()

    if factor > 0.0:
        brake_temp = brake_temp_fn(outdoor)
        fake_temp = max(
            MIN_FAKE_TEMP,
            min(MAX_FAKE_TEMP, pi_fake + (brake_temp - pi_fake) * factor),
        )
    else:
        fake_temp = pi_fake

    if holiday:
        mode = MODE_HOLIDAY
    elif brake_should_hold:
        mode = MODE_BRAKE_HOLD
    else:
        mode = MODE_PI

    return StepResult(
        fake_temp=fake_temp,
        mode=mode,
        extra={
            **base_attrs(
                indoor, target, outdoor, current_cat, aggressiveness, pi_demand
            ),
            "price_offset_c": round(fake_temp - pi_fake, 2),
            "preheat_enabled": preheat_enabled,
            "brake_factor": round(factor, 3),
            "ramp_in_minutes": round(ramp_in, 1),
            "ramp_out_minutes": round(ramp_out, 1),
            "bridge_short_dip": bridge_short_dip,
            "brake_should_hold": brake_should_hold,
            "minutes_until_expensive": (
                round(minutes_until, 0) if minutes_until is not None else None
            ),
            "bridge_limit_minutes": round(brake_hold, 1),
            "preheat_headroom_c": round(preheat_headroom, 2),
            "preheat_ceiling_c": round(preheat_ceiling, 2),
            "preheat_headroom_factor": round(headroom_factor, 3),
        },
        pi_reference=pi_fake,
    )


def evaluate_heps_step(
    *,
    cfg: Dict[str, Any],
    now: datetime,
    target: float,
    indoor: float,
    outdoor: float,
    summer_threshold: float,
    aggressiveness: int,
    house_inertia: float,
    comfort_floor: float,
    ramp_in: float,
    ramp_out: float,
    current_cat: str,
    holiday: bool,
    weather_available: bool,
    resumed: Any,
    preheat_enabled: bool,
    preheat_headroom: float,
    headroom_factor: float,
    current_price: Optional[float],
    current_price_unit: Optional[str],
    heps_intervals: List[Any],
    temperature_cycle: Any,
    memory: ControlMemory,
    thermal_model: Any,
    external_heat: Any,
    ext_sources: List[Dict[str, Any]],
    plan_cache: Any,
    pi_preview: Callable[..., float],
    pi_output: Callable[..., float],
    clear_negative_integral: Callable[[], None],
    get_last_pi_result: Callable[[], Any],
    brake_temp_fn: Callable[..., float],
    read_external_heat_state: Callable[..., Any],
    current_solar_wm2: Callable[..., Tuple[Optional[float], Optional[float]]],
    read_power_and_compressor: Callable[..., Tuple[Optional[float], Optional[bool]]],
    update_thermal_learning: Callable[..., None],
    finish_brake: Callable[[], None],
    base_attrs: Callable[..., Dict[str, Any]],
    block_key: Callable[[float, float], Any],
) -> tuple[StepResult, Any, Any, Optional[datetime], bool, Optional[float], Any]:
    """Run one HEPS-v4 control step and return (result, ext_state, plan_cache, computed_at, cached, ref_price, price_plan)."""
    price_scale = price_scale_to_currency(current_price_unit)
    memory.preheat_budget.advance(now)
    preheat_used = memory.preheat_budget.active_usage(now)

    coupling_enabled = bool(cfg.get(HEPS_THERMAL_COUPLING_OPTION, False))
    solar_planning_enabled = bool(cfg.get(HEPS_SOLAR_PLANNING_OPTION, False))
    ext_heat_control_enabled = bool(cfg.get(HEPS_EXTERNAL_HEAT_CONTROL_OPTION, False))
    (
        tau_prior,
        tau_active,
        ramp_in,
        ramp_out,
        heps_thermal_active,
        heps_thermal_stage,
    ) = resolve_heps_thermal_tau(
        thermal_model, coupling_enabled, house_inertia, ramp_in, ramp_out
    )

    if solar_planning_enabled:
        solar_gain_coeff = safe_float(
            cfg.get(
                "heps_solar_gain_c_per_100wm2",
                HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2,
            )
        )
        if solar_gain_coeff is None:
            solar_gain_coeff = HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2
    else:
        solar_gain_coeff = 0.0

    has_ext_sources = bool(ext_sources)
    if has_ext_sources and temperature_cycle is not None:
        external_heat.observe_composition(temperature_cycle.indoor_composition)
    ext_state = (
        read_external_heat_state(cfg, now, indoor, sources=ext_sources)
        if has_ext_sources or external_heat.awaiting_observations
        else NEUTRAL_EXTERNAL_HEAT_STATE
    )

    eff_ext_active = ext_state.active if ext_heat_control_enabled else False
    eff_ext_gain = ext_state.estimated_gain_c if ext_heat_control_enabled else 0.0
    eff_ext_rem = (
        ext_state.estimated_remaining_hours if ext_heat_control_enabled else 0.0
    )
    curves = ext_state.heat_curves if ext_heat_control_enabled else ()
    preview_demand = pi_preview(target, indoor, outdoor, now, cfg)
    supplied = eff_ext_active or (
        preheat_enabled
        and eff_ext_gain > 0
        and indoor >= target
        and (eff_ext_gain >= preheat_headroom or preview_demand <= 0)
    )
    progress, continuing = resumed or (0.0, memory.heps_actively_braking)
    planning = dict(
        target_temp=target,
        outdoor_now=outdoor,
        summer_threshold=summer_threshold,
        house_inertia=house_inertia,
        aggressiveness=aggressiveness,
        price_scale=price_scale,
        preheat_enabled=preheat_enabled,
        weather_available=weather_available,
        preheat_on_missing_forecast=PREHEAT_ON_MISSING_FORECAST,
        preheat_used=preheat_used,
        currently_braking=continuing,
        tau_hours_override=(tau_active if heps_thermal_active else None),
        solar_gain_c_per_100wm2=solar_gain_coeff,
        external_heat_gain_c=eff_ext_gain,
        external_heat_remaining_hours=eff_ext_rem,
        heat_curves=curves,
        preheat_headroom_c=preheat_headroom,
    )
    decision = plan_heps_step(
        heps_intervals, now, external_heat_active=supplied, **planning
    )
    price_reference = decision.reference_price

    plan_cache_key = (
        now.replace(minute=0, second=0, microsecond=0).isoformat(),
        tuple(heps_intervals),
        target,
        round(outdoor),
        summer_threshold,
        house_inertia,
        aggressiveness,
        round(price_scale, 4),
        preheat_enabled,
        weather_available,
        (
            (
                preheat_used[0].isoformat(),
                preheat_used[1].isoformat(),
                int(preheat_used[2] // 5),
            )
            if preheat_used is not None
            else None
        ),
        continuing,
        coupling_enabled,
        solar_planning_enabled,
        ext_heat_control_enabled,
        round(tau_active, 2) if heps_thermal_active else None,
        round(solar_gain_coeff, 2),
        eff_ext_active,
        supplied,
        round(eff_ext_gain, 1),
        round(eff_ext_rem, 1),
        tuple((round(g, 1), round(h, 1)) for g, h in curves),
    )
    if plan_cache is not None and plan_cache[0] == plan_cache_key:
        price_plan = [row for end_dt, row in plan_cache[1] if end_dt > now]
        plan_computed_at = None
        plan_cached = True
    else:
        built_plan = build_heps_price_plan(
            heps_intervals,
            now,
            external_heat_active=eff_ext_active,
            supplied_now=supplied,
            **planning,
        )
        price_plan = built_plan
        plan_cache = (
            plan_cache_key,
            [(datetime.fromisoformat(row["end"]), row) for row in built_plan],
        )
        plan_computed_at = now
        plan_cached = False

    band = max(0.1, target - comfort_floor)
    comfort_factor = max(0.0, min(1.0, (indoor - comfort_floor) / band))
    preheat_ceiling = target + preheat_headroom

    # Only a newly confirmed brake may inherit progress. No saved boost.
    if decision.desired_strength > 0 and progress:
        memory.heps_applied = min(
            decision.desired_strength * comfort_factor,
            progress,
        )
    applied, new_last_t, heps_reason, cleared = compute_heps_strength(
        decision=decision,
        prev_applied=memory.heps_applied,
        last_t=memory.heps_last_t,
        now=now,
        cfg=cfg,
        indoor=indoor,
        comfort_floor=comfort_floor,
        headroom_factor=headroom_factor,
        preheat_enabled=preheat_enabled,
        supplied=supplied,
        comfort_factor=comfort_factor,
        ramp_in=ramp_in,
        ramp_out=ramp_out,
        fallback_preheat_start=memory.preheat_budget.block_start,
    )
    if cleared:
        memory.clear_heps_runtime(now=now)
    else:
        memory.heps_applied = applied
        memory.heps_last_t = new_last_t

    if memory.heps_had_preheat and memory.heps_applied > 0.0 and indoor < target:
        clear_negative_integral()
        preview_demand = pi_preview(target, indoor, outdoor, now, cfg)
        memory.heps_had_preheat = False

    brake_delta = float(
        cfg.get("brake_delta_c", cfg.get("legacy_brake_delta_c", BRAKE_DELTA_C))
    )
    brake_temp = brake_temp_fn(outdoor, delta_c=brake_delta)
    preview_pi_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - preview_demand))
    preview_fake, _ = apply_heps_overlay(
        memory.heps_applied, preview_demand, preview_pi_fake, outdoor, brake_temp
    )
    will_offset = abs(preview_fake - preview_pi_fake) > 1e-4

    pi_ext_heat_guard = ext_heat_control_enabled and ext_state.control_guard
    pi_demand = pi_output(
        target,
        indoor,
        outdoor,
        now,
        cfg,
        freeze_integral=will_offset,
        neg_integral_clamp=-1.5 if pi_ext_heat_guard else None,
        neg_unwind_gain=2.5 if pi_ext_heat_guard else 1.0,
    )
    pi_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))
    fake_temp, preheat_boost_c = apply_heps_overlay(
        memory.heps_applied, pi_demand, pi_fake, outdoor, brake_temp
    )

    limit = signal_limit(cfg)
    limited = max(fake_temp, pi_fake) > limit
    effective = effective_factor(memory.heps_applied, fake_temp, pi_fake, limit)
    fake_temp, pi_fake = min(fake_temp, limit), min(pi_fake, limit)
    price_offset_c = fake_temp - pi_fake
    if limited:
        preheat_boost_c = max(0.0, -price_offset_c)
        pi_demand = outdoor - pi_fake

    replacement = 0.0
    if ext_heat_control_enabled and temperature_cycle is not None:
        rooms = [temp for _, _, temp in temperature_cycle.rows]
        eligible = (
            not holiday
            and memory.heps_applied == 0
            and not decision.desired_strength
            and current_price is not None
            and current_price > 0
            and temperature_cycle.complete_indoor
        )
        if holiday or not rooms:
            external_heat.interrupt_replacement()
        replacement = external_heat.replacement_offset(
            ext_state,
            now,
            indoor,
            target,
            float(cfg.get("pid_kp", PID_KP)),
            pi_demand,
            min(rooms) - comfort_floor if eligible else 0.0,
            min(limit, brake_temp) - fake_temp if eligible else 0.0,
        )
        fake_temp += replacement
        if (
            limit < brake_temp
            and fake_temp >= limit
            and (replacement or external_heat.replacement_reason == "limit")
        ):
            limited = True
        if replacement > 0:
            heps_reason = "fireplace_replacement"
    else:
        external_heat.interrupt_replacement()

    if holiday:
        mode = MODE_HOLIDAY
    elif memory.heps_applied > 0.0 and price_offset_c > 1e-4:
        mode = MODE_BRAKING
    elif memory.heps_applied < 0.0 and price_offset_c < -1e-4:
        mode = MODE_PREHEAT
    else:
        mode = MODE_PI

    memory.heps_actively_braking = (
        decision.action == "braking"
        and mode == MODE_BRAKING
        and memory.heps_applied > 0.0
    )

    if mode == MODE_PREHEAT:
        memory.heps_had_preheat = True
        memory.preheat_budget.record_preheat(
            now, decision.preheat_block_start, decision.preheat_block_end
        )
    else:
        memory.preheat_budget.pause(now)
        last_pi = get_last_pi_result()
        if (
            memory.heps_had_preheat
            and mode == MODE_PI
            and indoor < target
            and last_pi is not None
            and last_pi.i_term >= 0.0
        ):
            memory.heps_had_preheat = False

    learning_active = (
        mode == MODE_BRAKING
        and effective >= 0.55
        and outdoor <= summer_threshold - 2.0
        and indoor - outdoor >= 2.0
    )
    learning_reason = (
        "active"
        if learning_active
        else ("comfort_floor" if indoor <= comfort_floor else "heps_inactive")
    )
    sensor_temps = (
        {
            eid: float(temp)
            for eid, _, temp in temperature_cycle.rows
            if temp is not None
        }
        if temperature_cycle is not None
        else None
    )
    solar_now_wm2, solar_learning_guard = current_solar_wm2(cfg, now)
    solar_gain_now_c = (
        round(min(8.0, max(0.0, solar_gain_coeff) * (solar_now_wm2 / 100.0)), 2)
        if solar_now_wm2 is not None
        else 0.0
    )
    sh_power_kw, compressor_on = read_power_and_compressor(cfg)
    update_thermal_learning(
        active=learning_active,
        reason=learning_reason,
        now=now,
        indoor=indoor,
        outdoor=outdoor,
        sensor_temps=sensor_temps,
        target_temp=target,
        fake_temp=fake_temp,
        solar_wm2=solar_learning_guard,
        sh_power_kw=sh_power_kw,
        compressor_on=compressor_on,
        external_heat_observed=(
            ext_state.active
            or ext_state.uncertain_heat
            or external_heat.awaiting_observations
        ),
        external_afterheat_observed=(ext_state.afterheat and ext_state.control_guard),
    )
    if mode == MODE_BRAKING:
        memory.was_braking_last_cycle = True
    elif memory.heps_applied <= 0.0:
        finish_brake()

    update_heps_savings_reference(memory, mode, decision, price_reference)

    rec = decision.recovery_window
    extra: Dict[str, Any] = {
        **base_attrs(
            indoor,
            target,
            outdoor,
            current_cat,
            aggressiveness,
            pi_demand + preheat_boost_c,
        ),
        "signal_limited": limited,
        "heps_replacement_offset_c": round(replacement, 3),
        "heps_replacement_reason": (
            "price"
            if memory.heps_applied or decision.desired_strength
            else external_heat.replacement_reason
        )
        if ext_heat_control_enabled and not holiday
        else None,
        "price_offset_c": round(price_offset_c, 2),
        "brake_factor": round(max(0.0, effective), 3),
        "comfort_floor_c": round(comfort_floor, 2),
        "ramp_in_minutes": round(ramp_in, 1),
        "ramp_out_minutes": round(ramp_out, 1),
        "preheat_enabled": preheat_enabled,
        "preheat_boost_c": round(preheat_boost_c, 2),
        "preheat_factor": round(max(0.0, -effective), 3),
        "preheat_headroom_c": round(preheat_headroom, 2),
        "preheat_ceiling_c": round(preheat_ceiling, 2),
        "preheat_headroom_factor": round(headroom_factor, 3),
        "heps_reason": heps_reason,
        "heps_desired_strength": round(decision.desired_strength, 3),
        "heps_comfort_factor": round(comfort_factor, 3),
        "heps_applied_strength": round(effective, 3),
        "heps_recovery_price": round(rec.mean_price, 4) if rec is not None else None,
        "heps_recovery_start": rec.start.isoformat() if rec is not None else None,
        "heps_recovery_end": rec.end.isoformat() if rec is not None else None,
        "heps_preheat_enabled": preheat_enabled,
        "heps_preheat_active": mode == MODE_PREHEAT,
        "heps_thermal_active": heps_thermal_active,
        "heps_thermal_stage": heps_thermal_stage,
        "heps_thermal_coupling_enabled": coupling_enabled,
        "heps_solar_planning_enabled": solar_planning_enabled,
        "heps_external_heat_control_enabled": ext_heat_control_enabled,
        "heps_tau_active_hours": round(tau_active, 2),
        "heps_tau_prior_hours": round(tau_prior, 2),
        "heps_solar_wm2_now": solar_now_wm2,
        "heps_solar_gain_c_now": solar_gain_now_c,
        "external_heat_active": ext_state.active,
        "external_heat_afterheat": ext_state.afterheat,
        "external_heat_reason": ext_state.reason,
        "external_heat_gain_c": ext_state.estimated_gain_c,
        "external_heat_remaining_hours": ext_state.estimated_remaining_hours,
        "external_heat_afterheat_half_life_hours": ext_state.afterheat_half_life_hours,
        "external_heat_source": ext_state.primary_source,
        "external_heat_sources_count": len(ext_sources),
        **(
            {
                "external_heat_source_name": ext_state.primary_source_name,
                "external_heat_sensor_health": ext_state.sensor_health,
                "external_heat_source_activity": ext_state.source_activity,
                "external_heat_source_basis": ext_state.source_profile_basis,
                "external_heat_source_duration_minutes": {
                    key: round(profile.typical_duration_min)
                    for key, profile in external_heat.profiles.items()
                    if key in ext_state.source_activity and profile.episodes
                },
                "external_heat_profile_basis": ext_state.primary_profile_basis,
            }
            if has_ext_sources
            else {}
        ),
    }

    block = None
    if memory.heps_actively_braking:
        start = now.timestamp()
        slot = next(
            (
                iv
                for iv in heps_intervals
                if iv.start.timestamp() <= start < iv.end.timestamp()
            ),
            None,
        )
        if slot:
            end = slot.start.timestamp() + decision.scheduled_block_minutes * 60
            block = block_key(start, end)

    return (
        StepResult(
            fake_temp=fake_temp,
            mode=mode,
            extra=extra,
            pi_reference=pi_fake,
            block=block,
        ),
        ext_state,
        plan_cache,
        plan_computed_at,
        plan_cached,
        price_reference,
        price_plan,
    )
