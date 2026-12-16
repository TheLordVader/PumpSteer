"""Optional observations for passive advice and bounded adaptive control."""

from datetime import datetime
from typing import NamedTuple

from .utils import safe_float

ROLES = (
    "supply",
    "calculated_supply",
    "return",
    "balance",
    "space_heating",
    "compressor",
    "valve",
    "auxiliary",
)


# Reuse the optional telemetry windows from 591ee6f. A held status may be
# reported sparsely. Subtracting two transient water temperatures requires
# closer alignment than checking the status of an uninterrupted run.
MAX_AGE_SECONDS = 3600
WATER_PAIR_SKEW_SECONDS = 300


class PumpInputs(NamedTuple):
    water_delta: float | None = None
    auxiliary_active: bool = False
    heat_deficit: float = 0.0


def number(value, low=None, high=None):
    return None if isinstance(value, bool) else safe_float(value, low, high)


def scaled_balance(raw, cfg):
    scale = number(cfg.get("balance_scale", 1))
    value = number(raw)
    if value is None or scale is None or scale <= 0:
        return None
    return number(value * scale)


def valid_limits(start, full):
    a, b = number(start), number(full)
    return (
        a is not None and b is not None and 0 < abs(a) < abs(b) and (a > 0) == (b > 0)
    )


def report(now, state, *, allow_held=False):
    when = getattr(state, "last_reported", None)
    if (
        not isinstance(when, datetime)
        or when.utcoffset() is None
        or state.attributes.get("restored")
        or when.timestamp() > now.timestamp()
        or (not allow_held and now.timestamp() - when.timestamp() >= MAX_AGE_SECONDS)
    ):
        return None
    return when


def _measurement_time(state, when, oldest):
    measured = state.attributes.get("measurement_time")
    try:
        if isinstance(measured, str):
            measured = datetime.fromisoformat(measured)
        if isinstance(measured, datetime):
            if measured.utcoffset() is None:
                return None
            measured = measured.timestamp()
        measured = number(measured)
        if measured is not None and oldest < measured <= when.timestamp():
            return measured
        return None
    except (ValueError, OverflowError, OSError):
        return None


def _read_mode(role, state, values):
    unit = state.attributes.get("unit_of_measurement")
    if role == "valve":
        if state.state not in (None, "", "unknown", "unavailable"):
            values[role] = state.state
    elif role in ("auxiliary", "space_heating", "compressor"):
        if state.state in ("off", "on"):
            values[role] = state.state
        elif role in ("auxiliary", "compressor") and unit == "%":
            percent = number(state.state, 0, 100)
            if percent is not None:
                values[f"{role}_percent"] = percent
                values[role] = "on" if percent > 0 else "off"
        elif role == "compressor" and unit == "Hz":
            frequency = number(state.state, 0)
            if frequency is not None:
                values["compressor_hz"] = frequency
                values[role] = "on" if frequency > 0 else "off"


def read_observations(now, since, cfg, states):
    """Use device time when provided, otherwise the time HA received the report."""
    ids = [cfg[k] for k in ROLES if cfg.get(k)]
    if not all(isinstance(e, str) for e in ids) or len(set(ids)) != len(ids):
        return {"basis": "signal_alias"}, PumpInputs()
    reported_at = {}
    comparison_times = {}
    measured_at = {}
    values = {}
    held = {}
    oldest = now.timestamp() - MAX_AGE_SECONDS
    for role, state in states.items():
        when = report(now, state, allow_held=True)
        if when is None:
            continue
        if when.timestamp() <= oldest:
            # HA may only publish mode changes. A held state is a passive
            # exclusion hint, never a new report or an input to control.
            if "measurement_time" not in state.attributes and (
                role in ("valve", "auxiliary")
                or (
                    role in ("compressor", "space_heating")
                    and state.state in ("on", "off")
                )
            ):
                mode = {}
                _read_mode(role, state, mode)
                if role in mode:
                    held[role] = mode[role]
            continue
        reported_at[role] = when.isoformat()
        if "measurement_time" in state.attributes:
            measured = _measurement_time(state, when, oldest)
            if measured is not None:
                comparison_times[role] = measured
                measured_at[role] = measured
        else:
            comparison_times[role] = when.timestamp()
        unit = state.attributes.get("unit_of_measurement")
        if role in ("valve", "auxiliary", "space_heating", "compressor"):
            _read_mode(role, state, values)
        elif role == "balance":
            value = scaled_balance(state.state, cfg)
            if value is not None:
                values["balance"] = value
                values["balance_unit"] = unit
        elif unit == "°C":
            value = number(state.state, -50, 110)
            if value is not None:
                values[role] = value
    for other, field in (
        ("return", "supply_minus_return_c"),
        ("calculated_supply", "supply_minus_target_c"),
    ):
        if (
            "supply" in values
            and other in values
            and "supply" in comparison_times
            and other in comparison_times
            and abs(comparison_times["supply"] - comparison_times[other])
            <= WATER_PAIR_SKEW_SECONDS
        ):
            values[field] = round(values["supply"] - values[other], 2)
    details = {
        "basis": "reports_only",
        "reported": values,
        "reported_at": reported_at,
        "measurement_time_epoch": measured_at,
    }
    if held:
        details["held_modes"] = held
    invalid_times = reported_at.keys() - comparison_times.keys()
    if invalid_times:
        details["invalid_measurement_time"] = sorted(invalid_times)
    # The valve must have an explicitly mapped space-heating position. The
    # pair is suitable only on installations where it also excludes defrost.
    mode_roles = []
    if cfg.get("space_heating"):
        if values.get("space_heating") != "on":
            return details, PumpInputs()
        mode_roles.append("space_heating")
    if cfg.get("valve") and cfg.get("valve_heat_state"):
        if values.get("valve") != cfg["valve_heat_state"]:
            return details, PumpInputs()
        mode_roles.append("valve")
    if cfg.get("compressor") and "valve" in mode_roles:
        if values.get("compressor") != "on":
            return details, PumpInputs()
        mode_roles.append("compressor")
    if "space_heating" not in mode_roles and "compressor" not in mode_roles:
        return details, PumpInputs()

    # Each held mode is current on its own reporting cadence. Its last change
    # bounds the samples we can attribute to this run. For Hz/% this is
    # conservative: the speed may have changed without a compressor restart.
    run_start = since.timestamp()
    for role in mode_roles:
        observed = comparison_times.get(role)
        changed = getattr(states.get(role), "last_changed", None)
        if (
            observed is None
            or observed <= since.timestamp()
            or not isinstance(changed, datetime)
            or changed.utcoffset() is None
            or changed.timestamp() > observed
        ):
            return details, PumpInputs()
        run_start = max(run_start, changed.timestamp())
    in_run = {
        role
        for role, ts in comparison_times.items()
        if ts > since.timestamp() and ts >= run_start
    }
    details["space_heat_basis"] = mode_roles
    water = None
    if {"supply", "return"} <= in_run and "supply_minus_return_c" in values:
        water = values["supply"] - values["return"]
    aux = "auxiliary" in in_run and values.get("auxiliary") == "on"
    debt = 0.0
    start, full = number(cfg.get("deficit_start")), number(cfg.get("deficit_full"))
    if (
        "balance" in in_run
        and "balance" in values
        and cfg.get("balance_unit")
        and values["balance_unit"] == cfg["balance_unit"]
        and valid_limits(start, full)
    ):
        debt = max(0.0, min(1.0, (values["balance"] - start) / (full - start)))
    return details, PumpInputs(water, aux, debt)


def advice(now, since, base, cfg, states):
    """Describe a passive suggestion against the current Base decision."""
    details, inputs = read_observations(now, since, cfg, states)
    result = {"decision": "base", **details}
    if base.get("status") != "ok":
        return result
    if (
        base.get("mode") == "preheating"
        and inputs.auxiliary_active
        and (number(base.get("preheat_boost_c")) or 0) > 0
    ):
        result.update(
            decision="omit_extra_preheat",
            candidate_boost_c=0,
            basis="reported_space_heat_and_aux",
        )
    factor = number(base.get("brake_factor"))
    if (
        base.get("mode") == "braking"
        and inputs.heat_deficit > 0
        and factor is not None
        and 0 < factor <= 1
    ):
        result.update(
            decision="ease_price_brake",
            basis="calibrated_heat_deficit",
            candidate_brake_factor=round(factor * (1 - inputs.heat_deficit * 0.5), 4),
        )
    return result
