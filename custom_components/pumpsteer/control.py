"""
PumpSteer control module.

Contains:
  - PIResult / PIController  — discrete-time PI controller used by sensor.py

Note: PumpSteerConfigFlow lives in config_flow.py (the standard HA location).
The duplicate class that was previously in this file has been removed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

_LOGGER = logging.getLogger(__name__)


# ── PI Controller ─────────────────────────────────────────────────────────────


@dataclass
class PIResult:
    """Result from one PI controller compute step."""

    offset: float
    p_term: float
    i_term: float
    error: float


class PIController:
    """
    Discrete-time PI controller for PumpSteer.
    offset < 0 → heat more (sensor.py negates to get positive demand).
    Anti-windup via integral clamp.
    brake_behavior='freeze' keeps integral constant while braking.
    brake_behavior='decay' slowly reduces it.
    """

    def __init__(self) -> None:
        self._integral: float = 0.0
        self._last_time: Optional[datetime] = None
        self._last_error: Optional[float] = 0.0

    def reset(self, now: datetime) -> None:
        """Reset controller state (on mode switch or safe mode entry)."""
        self._integral = 0.0
        self._last_time = now
        self._last_error = 0.0
        _LOGGER.debug("PIController reset")

    @property
    def integral(self) -> float:
        return self._integral

    def restore_integral(self, integral: float) -> None:
        """Resume on a normal first step without a derivative across downtime."""
        self._integral = integral
        self._last_time = None
        self._last_error = None

    def restart_clock(self, now: datetime) -> None:
        """Keep the integral but restart the time base.

        Used while inputs are briefly unavailable: the paused interval must not
        be integrated in one large step when control resumes.
        """
        self._last_time = now

    def clear_negative_integral(self, baseline: float = 0.0) -> None:
        """Release excess negative correction without erasing a learned curve bias."""
        self._integral = max(self._integral, min(0.0, baseline))

    def _dt_minutes(self, update_time: datetime) -> float:
        if self._last_time is None:
            return 1.0
        dt_seconds = update_time.timestamp() - self._last_time.timestamp()
        return max(dt_seconds / 60.0, 0.01)

    def _compute_terms(
        self,
        target_temp: float,
        indoor_temp: float,
        dt_minutes: float,
        integral: float,
        *,
        kp: float,
        kd: float,
        feedforward_bias: float,
        output_clamp: float,
    ) -> PIResult:
        error = target_temp - indoor_temp
        p_term = kp * error
        d_term = 0.0
        if kd > 0 and dt_minutes > 0 and self._last_error is not None:
            d_term = kd * (error - self._last_error) / dt_minutes
        raw_output = -(p_term + integral + d_term + feedforward_bias)
        clamped = max(-output_clamp, min(output_clamp, raw_output))
        return PIResult(offset=clamped, p_term=p_term, i_term=integral, error=error)

    def preview(
        self,
        target_temp: float,
        indoor_temp: float,
        outdoor_temp: float,
        aggressiveness: float,
        update_time: datetime,
        kp: float = 8.0,
        ki: float = 0.05,
        kd: float = 0.0,
        feedforward_bias: float = 0.0,
        integral_clamp: float = 10.0,
        output_clamp: float = 20.0,
        min_fake_temp: float = -25.0,
        max_fake_temp: float = 25.0,
    ) -> PIResult:
        """Side-effect-free preview of the frozen-integral PI output."""
        del (
            outdoor_temp,
            aggressiveness,
            ki,
            integral_clamp,
            min_fake_temp,
            max_fake_temp,
        )
        dt_minutes = self._dt_minutes(update_time)
        return self._compute_terms(
            target_temp,
            indoor_temp,
            dt_minutes,
            self._integral,
            kp=kp,
            kd=kd,
            feedforward_bias=feedforward_bias,
            output_clamp=output_clamp,
        )

    def compute(
        self,
        target_temp: float,
        indoor_temp: float,
        outdoor_temp: float,
        aggressiveness: float,
        update_time: datetime,
        braking_active: bool = False,
        kp: float = 8.0,
        ki: float = 0.05,
        kd: float = 0.0,
        feedforward_bias: float = 0.0,
        integral_clamp: float = 10.0,
        output_clamp: float = 20.0,
        min_fake_temp: float = -25.0,
        max_fake_temp: float = 25.0,
        brake_behavior: str = "freeze",
        decay_per_minute_on_brake: float = 0.98,
        neg_unwind_gain: float = 1.0,
        neg_integral_clamp: Optional[float] = None,
        unwind_target: float = 0.0,
    ) -> PIResult:
        dt_minutes = self._dt_minutes(update_time)
        self._last_time = update_time

        error = target_temp - indoor_temp
        if braking_active:
            if brake_behavior == "decay":
                self._integral *= decay_per_minute_on_brake**dt_minutes
        else:
            prev_integral = self._integral
            if error > 0.0 and self._integral < unwind_target and neg_unwind_gain > 1.0:
                delta_i = ki * neg_unwind_gain * error * dt_minutes
                self._integral = min(unwind_target, self._integral + delta_i)
            else:
                self._integral += ki * error * dt_minutes
            lower_bound = -integral_clamp
            if (
                neg_integral_clamp is not None
                and neg_integral_clamp < 0.0
                and error < 0.0
            ):
                target_floor = max(neg_integral_clamp, -integral_clamp)
                lower_bound = max(-integral_clamp, min(prev_integral, target_floor))
            # Integrate only the part that can still raise simulated outdoor
            # temperature. Never erase an existing curve bias when the cap moves.
            # The PI offset limit alone retains its existing curve adaptation.
            ceiling = max_fake_temp - outdoor_temp
            if self._integral < prev_integral and ceiling <= output_clamp:
                d = (
                    kd * (error - self._last_error) / dt_minutes
                    if kd > 0 and self._last_error is not None
                    else 0.0
                )
                lower_bound = max(
                    lower_bound,
                    min(prev_integral, -ceiling - kp * error - d - feedforward_bias),
                )
            self._integral = max(lower_bound, min(integral_clamp, self._integral))

        result = self._compute_terms(
            target_temp,
            indoor_temp,
            dt_minutes,
            self._integral,
            kp=kp,
            kd=kd,
            feedforward_bias=feedforward_bias,
            output_clamp=output_clamp,
        )
        self._last_error = error

        _LOGGER.debug(
            "PI: error=%.2f P=%.2f I=%.2f → offset=%.2f (dt=%.1f min, braking=%s)",
            result.error,
            result.p_term,
            result.i_term,
            result.offset,
            dt_minutes,
            braking_active,
        )
        return result
