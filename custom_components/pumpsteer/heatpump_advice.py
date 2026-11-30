"""Passive advice on Base decisions. Timestamp checks and bounds from 591ee6f."""

from datetime import datetime, timedelta

from .utils import safe_float

ROLES = (
    "supply",
    "calculated_supply",
    "return",
    "balance",
    "space_heating",
    "auxiliary",
)


def number(value):
    return None if isinstance(value, bool) else safe_float(value)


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
        or not timedelta(0) <= now - when <= timedelta(minutes=5)
    ):
        return None
    return when


def measurement_time(state, when, since):
    if when is None:
        return None
    measured = state.attributes.get("measurement_time")
    try:
        if isinstance(measured, str):
            measured = datetime.fromisoformat(measured)
        if isinstance(measured, datetime):
            if measured.utcoffset() is None:
                return None
            measured = measured.timestamp()
        measured = number(measured)
        if measured is not None and since.timestamp() < measured <= when.timestamp():
            return measured
        return None
    except (ValueError, OverflowError, OSError):
        return None


def advice(now, since, base, cfg, states):
    """Read-only. Never supplies a control input or substitutes HA time for source time."""
    result = {"decision": "base", "basis": "reports_only"}
    ids = [cfg[k] for k in ROLES if cfg.get(k)]
    if len(set(ids)) != len(ids):
        return {**result, "basis": "signal_alias"}
    times = {k: report(now, states.get(k)) for k in ROLES}
    values = {}
    qualified = {}
    for role, when in times.items():
        if when is None:
            continue
        state = states[role]
        measured = measurement_time(state, when, max(since, now - timedelta(minutes=5)))
        if measured is not None:
            qualified[role] = measured
        unit = state.attributes.get("unit_of_measurement")
        if role in ("auxiliary", "space_heating"):
            if state.state in ("off", "on"):
                values[role] = state.state
            elif role == "auxiliary" and unit == "%":
                percent = safe_float(state.state, 0, 100)
                if percent is not None:
                    values["auxiliary_percent"] = percent
                    values[role] = "on" if percent > 0 else "off"
        elif role == "balance":
            v = number(state.state)
            if v is not None:
                values["balance"] = v
                values["balance_unit"] = unit
        elif unit == "°C":
            v = safe_float(state.state, -50, 110)
            if v is not None:
                values[role] = v
    for other, field in (
        ("return", "supply_minus_return_c"),
        ("calculated_supply", "supply_minus_target_c"),
    ):
        if (
            "supply" in values
            and other in values
            and abs(times["supply"] - times[other]) <= timedelta(minutes=2)
        ):
            values[field] = round(values["supply"] - values[other], 2)
    result["reported"] = values
    result["reported_at"] = {k: t.isoformat() for k, t in times.items() if t}
    result["measurement_time_epoch"] = qualified
    if (
        base.get("status") != "ok"
        or values.get("space_heating") != "on"
        or "space_heating" not in qualified
    ):
        return result

    def during_space_heat(role):
        changed = getattr(states["space_heating"], "last_changed", None)
        return (
            role in qualified
            and isinstance(changed, datetime)
            and changed.utcoffset() is not None
            and changed.timestamp() <= qualified[role]
            and abs(qualified[role] - qualified["space_heating"]) <= 120
        )

    if (
        base.get("mode") == "preheating"
        and values.get("auxiliary") == "on"
        and during_space_heat("auxiliary")
    ) and (number(base.get("preheat_boost_c")) or 0) > 0:
        result.update(
            decision="omit_extra_preheat",
            candidate_boost_c=0,
            basis="verified_space_heat_and_aux",
        )
    if (
        base.get("mode") == "braking"
        and during_space_heat("balance")
        and "balance" in values
    ):
        start, full = number(cfg.get("deficit_start")), number(cfg.get("deficit_full"))
        factor = number(base.get("brake_factor"))
        if (
            valid_limits(start, full)
            and cfg.get("balance_unit")
            and values["balance_unit"] == cfg["balance_unit"]
            and factor is not None
            and 0 < factor <= 1
        ):
            # Original balance limiter in the configured source's signed units.
            fraction = (values["balance"] - start) / (full - start)
            if fraction > 0:
                result.update(
                    decision="ease_price_brake",
                    basis="verified_heat_deficit",
                    candidate_brake_factor=round(
                        factor * (1 - min(1, fraction) * 0.5), 4
                    ),
                )
    return result
