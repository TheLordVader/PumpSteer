"""Passive advice on Base decisions. Timestamp checks and bounds from 591ee6f."""

from datetime import datetime
from typing import NamedTuple

from .utils import safe_float

ROLES = (
    "supply",
    "calculated_supply",
    "return",
    "balance",
    "space_heating",
    "auxiliary",
)


MAX_AGE_SECONDS = 300
MAX_SKEW_SECONDS = 120


class PumpInputs(NamedTuple):
    water_delta: float | None = None
    auxiliary_active: bool = False
    heat_deficit: float = 0.0


def number(value, low=None, high=None):
    return None if isinstance(value, bool) else safe_float(value, low, high)


def valid_limits(start, full):
    a, b = number(start), number(full)
    return (
        a is not None and b is not None and 0 < abs(a) < abs(b) and (a > 0) == (b > 0)
    )


def report(now, state):
    when = getattr(state, "last_reported", None)
    if (
        not isinstance(when, datetime)
        or when.utcoffset() is None
        or state.attributes.get("restored")
        or not 0 <= now.timestamp() - when.timestamp() <= MAX_AGE_SECONDS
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


def read_observations(now, since, cfg, states):
    """Read native HA reports and qualify source-timed inputs for this heat run."""
    ids = [cfg[k] for k in ROLES if cfg.get(k)]
    if not all(isinstance(e, str) for e in ids) or len(set(ids)) != len(ids):
        return {"basis": "signal_alias"}, PumpInputs()
    reported_at = {}
    comparison_times = {}
    qualified = {}
    values = {}
    oldest = now.timestamp() - MAX_AGE_SECONDS
    for role, state in states.items():
        when = report(now, state)
        if when is None:
            continue
        reported_at[role] = when.isoformat()
        if "measurement_time" in state.attributes:
            measured = _measurement_time(state, when, oldest)
            if measured is not None:
                comparison_times[role] = measured
                if measured > since.timestamp():
                    qualified[role] = measured
        else:
            # A native HA report can support a displayed difference only.
            comparison_times[role] = when.timestamp()
        unit = state.attributes.get("unit_of_measurement")
        if role in ("auxiliary", "space_heating"):
            if state.state in ("off", "on"):
                values[role] = state.state
            elif role == "auxiliary" and unit == "%":
                percent = number(state.state, 0, 100)
                if percent is not None:
                    values["auxiliary_percent"] = percent
                    values[role] = "on" if percent > 0 else "off"
        elif role == "balance":
            value = number(state.state)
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
            <= MAX_SKEW_SECONDS
        ):
            values[field] = round(values["supply"] - values[other], 2)
    details = {
        "basis": "reports_only",
        "reported": values,
        "reported_at": reported_at,
        "measurement_time_epoch": qualified,
    }
    heat_clock = qualified.get("space_heating")
    changed = getattr(states.get("space_heating"), "last_changed", None)
    if (
        values.get("space_heating") != "on"
        or heat_clock is None
        or not isinstance(changed, datetime)
        or changed.utcoffset() is None
        or changed.timestamp() > heat_clock
    ):
        return details, PumpInputs()

    # An exclusive mode report can confirm earlier samples from this run. For
    # samples taken after that confirmation, retain the two-minute skew limit.
    in_run = {
        role
        for role, ts in qualified.items()
        if changed.timestamp() <= ts <= heat_clock + MAX_SKEW_SECONDS
    }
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
            basis="verified_space_heat_and_aux",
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
            basis="verified_heat_deficit",
            candidate_brake_factor=round(factor * (1 - inputs.heat_deficit * 0.5), 4),
        )
    return result
