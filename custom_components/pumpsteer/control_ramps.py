"""Pure steps for PumpSteer's existing brake and preheat ramps.

The controller supplies the previous state and commits the returned state.  A
caller may instead retain the returned values in an isolated replay state.
"""

from datetime import UTC, datetime

BRAKE_RAMP_MAX_DT_SECONDS = 60.0
PREHEAT_RAMP_MAX_DT_SECONDS = 300.0
HEPS_SLEW_MAX_DT_SECONDS = 300.0
HEPS_SLEW_INITIAL_DT_SECONDS = 60.0


def elapsed_seconds(now: datetime, previous: datetime) -> float:
    """Subtract instants without wall-clock jumps or float epoch rounding."""
    return (now.astimezone(UTC) - previous.astimezone(UTC)).total_seconds()


def brake_ramp_step(
    factor,
    last,
    last_expensive,
    requested,
    now,
    ramp_in,
    ramp_out,
    hold_minutes,
    *,
    max_dt_seconds=BRAKE_RAMP_MAX_DT_SECONDS,
):
    # Equal ZoneInfo objects make datetime subtraction use wall time,
    # even across a fold. Ramp limits apply to elapsed seconds.
    if last is None:
        dt_seconds = max_dt_seconds
    else:
        dt_seconds = min(max(elapsed_seconds(now, last), 1.0), max_dt_seconds)

    if requested:
        last_expensive = now
        rate = 1.0 / (ramp_in * 60.0)
        factor += dt_seconds * rate
    else:
        hold_active = (
            last_expensive is not None
            and elapsed_seconds(now, last_expensive) < hold_minutes * 60.0
        )
        if not hold_active:
            rate = 1.0 / (ramp_out * 60.0)
            factor -= dt_seconds * rate
    return max(0.0, min(1.0, factor)), now, last_expensive


def preheat_ramp_step(
    factor,
    requested,
    ramp_in,
    ramp_out,
    dt_seconds,
    *,
    max_dt_seconds=PREHEAT_RAMP_MAX_DT_SECONDS,
):
    elapsed_minutes = max(0.0, min(dt_seconds, max_dt_seconds)) / 60.0
    step_up = elapsed_minutes / max(ramp_in, 1.0)
    step_down = elapsed_minutes / max(ramp_out, 1.0)
    if requested:
        factor += step_up
    else:
        factor -= step_down
    return max(0.0, min(1.0, factor))


def slew_rate_step(
    current: float,
    target: float,
    last,
    now,
    ramp_in: float,
    ramp_out: float,
    *,
    max_dt_seconds: float = HEPS_SLEW_MAX_DT_SECONDS,
    initial_dt_seconds: float = HEPS_SLEW_INITIAL_DT_SECONDS,
) -> tuple[float, object]:
    """Rate-limit a signed strength in [-1.0, 1.0] across irregular polling gaps.

    Moving away from zero uses ``ramp_in``; moving toward zero uses
    ``ramp_out``.  Crossing zero splits the available ``dt_seconds`` so the
    leg toward zero uses ``ramp_out`` and any remaining time beyond zero uses
    ``ramp_in``.  Elapsed time is capped at ``max_dt_seconds`` so restarts or
    long gaps never cause an abrupt step jump.
    """
    if last is None:
        dt_seconds = min(max(0.0, float(initial_dt_seconds)), float(max_dt_seconds))
        next_last = now
    else:
        elapsed = elapsed_seconds(now, last)
        if elapsed <= 0.0:
            return max(-1.0, min(1.0, float(current))), last
        dt_seconds = min(elapsed, float(max_dt_seconds))
        next_last = now

    clamped_target = max(-1.0, min(1.0, float(target)))
    clamped_current = max(-1.0, min(1.0, float(current)))
    diff = clamped_target - clamped_current
    if abs(diff) <= 1e-9:
        return clamped_target, next_last

    # Crossing zero: first ramp toward zero with ramp_out, then away with ramp_in.
    if clamped_current * clamped_target < 0.0:
        rate_out = 1.0 / (max(ramp_out, 1.0) * 60.0)
        time_to_zero = abs(clamped_current) / rate_out
        if dt_seconds <= time_to_zero:
            step_out = dt_seconds * rate_out
            nxt = (
                max(0.0, clamped_current - step_out)
                if clamped_current > 0.0
                else min(0.0, clamped_current + step_out)
            )
            return max(-1.0, min(1.0, nxt)), next_last
        rem_dt = dt_seconds - time_to_zero
        rate_in = 1.0 / (max(ramp_in, 1.0) * 60.0)
        step_in = rem_dt * rate_in
        nxt = (
            min(clamped_target, step_in)
            if clamped_target > 0.0
            else max(clamped_target, -step_in)
        )
        return max(-1.0, min(1.0, nxt)), next_last

    # Same sign (or starting/ending at zero): moving toward zero uses ramp_out.
    moving_out = abs(clamped_target) < abs(clamped_current)
    minutes = max(ramp_out if moving_out else ramp_in, 1.0)
    max_step = dt_seconds / (minutes * 60.0)
    if diff > 0:
        nxt = min(clamped_target, clamped_current + max_step)
    else:
        nxt = max(clamped_target, clamped_current - max_step)
    return max(-1.0, min(1.0, nxt)), next_last
