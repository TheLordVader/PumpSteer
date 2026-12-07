"""Pure steps for PumpSteer's existing brake and preheat ramps.

The controller supplies the previous state and commits the returned state.  A
caller may instead retain the returned values in an isolated replay state.
"""

BRAKE_RAMP_MAX_DT_SECONDS = 60.0
PREHEAT_RAMP_MAX_DT_SECONDS = 300.0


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
    if last is None:
        dt_seconds = max_dt_seconds
    else:
        dt_seconds = min(max((now - last).total_seconds(), 1.0), max_dt_seconds)

    if requested:
        last_expensive = now
        rate = 1.0 / (ramp_in * 60.0)
        factor += dt_seconds * rate
    else:
        hold_active = (
            last_expensive is not None
            and (now - last_expensive).total_seconds() < hold_minutes * 60.0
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
    max_dt_seconds: float = BRAKE_RAMP_MAX_DT_SECONDS,
) -> tuple[float, object]:
    """Rate-limit a signed strength in [-1.0, 1.0] across irregular polling gaps.

    Moving away from zero uses ``ramp_in``; moving toward zero or crossing zero
    uses ``ramp_out``.  Elapsed time is capped at ``max_dt_seconds`` so restarts
    or long gaps never cause an abrupt step jump.
    """
    if last is None:
        dt_seconds = max_dt_seconds
    else:
        dt_seconds = min(max((now - last).total_seconds(), 1.0), max_dt_seconds)

    clamped_target = max(-1.0, min(1.0, float(target)))
    clamped_current = max(-1.0, min(1.0, float(current)))
    diff = clamped_target - clamped_current
    if abs(diff) <= 1e-9:
        return clamped_target, now

    # Moving toward zero (or crossing zero) uses ramp_out; moving away uses ramp_in.
    moving_out = (
        abs(clamped_target) < abs(clamped_current)
        or (clamped_current > 0.0 and clamped_target < 0.0)
        or (clamped_current < 0.0 and clamped_target > 0.0)
    )
    minutes = max(ramp_out if moving_out else ramp_in, 1.0)
    max_step = dt_seconds / (minutes * 60.0)
    if diff > 0:
        nxt = min(clamped_target, clamped_current + max_step)
    else:
        nxt = max(clamped_target, clamped_current - max_step)
    return max(-1.0, min(1.0, nxt)), now
