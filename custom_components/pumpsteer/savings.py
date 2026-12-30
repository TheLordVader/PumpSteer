"""Estimated load-shifting value for PumpSteer.

Purely observational: nothing in this module is read by the control loop.

Model (deliberately simple and locally explainable):

    offset_c   = fake_temp - fake_temp_without_price_logic
                 (positive while braking, negative while preheating)
    delta_kwh  = kwh_per_c_hour * offset_c * dt_hours
                 (electric energy the heat pump is assumed NOT to use)
    value      = delta_kwh * (price_now - reference_price)

Base uses the daily mean. HEPS debits preheat purchases immediately.
Only the efficiency-adjusted energy matched to braking in the intended
price block earns a corresponding credit. Remaining braking assumes a
repurchase at the loss-adjusted recovery price. Neither the shifted load
nor the recovery consumption is metered here.

It is an estimate, not a measurement: nobody can observe the same day without
PumpSteer. kwh_per_c_hour is a user-tunable assumption about the house and the
heat pump (electric kWh per °C of outdoor-signal offset per hour).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime

# Long gaps (restarts, outages) must not be credited as one long sample.
MAX_SAMPLE_SECONDS: float = 300.0

# Rough default: a house losing ~200 W/K with a heat pump COP of ~3 needs
# about 0.07 kWh of electricity per °C and hour. Users should tune it.
DEFAULT_KWH_PER_C_HOUR: float = 0.07
MIN_KWH_PER_C_HOUR: float = 0.0
MAX_KWH_PER_C_HOUR: float = 1.0
METHOD_HEPS_COUNTERFACTUAL: str = "heps_shifted_kwh_x_counterfactual"
_PREHEAT_LEDGER_DECAY_HOURS: float = 12.0


def savings_signal(entry_id: str) -> str:
    """Dispatcher signal carrying SavingsSample objects for one entry."""
    return f"pumpsteer_{entry_id}_savings_sample"


@dataclass(frozen=True)
class SavingsSample:
    """One control-cycle observation sent from the controller."""

    now: datetime
    offset_c: float
    price: float | None
    reference_price: float | None
    kwh_per_c_hour: float
    action_confirmed: bool = True
    accounting_basis: str = "confirmed_output_estimate"
    shift_efficiency: float = 1.0
    method: str = "shifted_kwh_x_price_minus_daily_mean"
    preheat_window: tuple[float, float] | None = None


@dataclass
class SavingsEstimator:
    """Accumulates estimated value of shifted heating energy."""

    total: float = 0.0
    reduced_kwh: float = 0.0
    added_kwh: float = 0.0
    last_t: datetime | None = field(default=None)
    last_action_confirmed: bool | None = None
    last_accounting_basis: str = "none"
    unconfirmed_seconds: float = 0.0
    last_method: str | None = None
    preheat_credit_kwh: float = 0.0
    paired_kwh: float = 0.0
    pending_window: tuple[float, float] | None = None

    def update(self, sample: SavingsSample) -> float:
        """Integrate one sample and return the value added by it."""
        self.last_action_confirmed = sample.action_confirmed
        self.last_accounting_basis = sample.accounting_basis
        self.last_method = sample.method
        previous = self.last_t
        self.last_t = sample.now
        if previous is None:
            return 0.0

        raw_dt_s = (
            sample.now.astimezone(UTC) - previous.astimezone(UTC)
        ).total_seconds()
        if raw_dt_s <= 0:
            return 0.0
        wall_dt_hours = raw_dt_s / 3600.0
        if self.pending_window and sample.now.timestamp() >= self.pending_window[1]:
            self.preheat_credit_kwh = 0.0
            self.pending_window = None
        # RC.4 balances were credited on purchase. Consume these without
        # paying again, retaining their original decay on upgrade.
        if self.preheat_credit_kwh > 0.0 and self.pending_window is None:
            self.preheat_credit_kwh *= math.exp(
                -min(wall_dt_hours, 48.0) / _PREHEAT_LEDGER_DECAY_HOURS
            )
            if self.preheat_credit_kwh < 1e-6:
                self.preheat_credit_kwh = 0.0
        dt_s = min(raw_dt_s, MAX_SAMPLE_SECONDS)

        if not sample.action_confirmed:
            self.unconfirmed_seconds += dt_s
            return 0.0

        values = (
            sample.offset_c,
            sample.price,
            sample.reference_price,
            sample.kwh_per_c_hour,
            sample.shift_efficiency,
        )
        if any(v is None or not math.isfinite(v) for v in values):
            return 0.0
        k = min(max(sample.kwh_per_c_hour, MIN_KWH_PER_C_HOUR), MAX_KWH_PER_C_HOUR)
        if k == 0.0 or sample.offset_c == 0.0:
            return 0.0

        eff = max(0.05, min(1.0, float(sample.shift_efficiency)))
        delta_kwh = k * sample.offset_c * dt_s / 3600.0
        if delta_kwh > 0:
            self.reduced_kwh += delta_kwh
            # Shifted energy must be bought back at reference_price / eff (for positive ref)
            shifted_ref = sample.reference_price + ((1.0 / eff) - 1.0) * max(
                0.0, sample.reference_price
            )
            value = delta_kwh * (sample.price - shifted_ref)
            if sample.method == METHOD_HEPS_COUNTERFACTUAL and (
                self.pending_window is None
                or sample.now.timestamp() >= self.pending_window[0]
            ):
                paired = min(delta_kwh, self.preheat_credit_kwh)
                self.preheat_credit_kwh -= paired
                self.paired_kwh += paired
                # Prepaid heat requires no second recovery purchase.
                if self.pending_window:
                    value += paired * shifted_ref
                else:
                    value -= paired * (sample.price - shifted_ref)
        else:
            added = -delta_kwh
            self.added_kwh += added
            if sample.method == METHOD_HEPS_COUNTERFACTUAL:
                value = -added * sample.price
                window = sample.preheat_window
                if window and sample.now.timestamp() < window[0] < window[1]:
                    old = self.pending_window
                    if old and old[0] < window[1] and window[0] < old[1]:
                        window = (min(old[0], window[0]), max(old[1], window[1]))
                    else:
                        self.preheat_credit_kwh = 0.0
                    self.pending_window = window
                    self.preheat_credit_kwh += added * eff
            else:
                shifted_now = sample.price + ((1.0 / eff) - 1.0) * max(
                    0.0, sample.price
                )
                value = added * (sample.reference_price - shifted_now)

        self.total += value
        return value


def price_scale_to_currency(unit: str | None) -> float:
    """Return the factor that converts the price unit to main currency/kWh.

    Prices in öre or cents (sub-units) are divided by 100.
    """
    if not unit:
        return 1.0
    head = unit.split("/")[0].strip().lower()
    if head in {"öre", "ore", "cent", "cents", "c", "ct", "øre"}:
        return 0.01
    return 1.0


def integrate_tariff_interval(
    then_ts: float,
    now_ts: float,
    old_tariff: tuple[float, str, float, float] | None,
    new_tariff: tuple[float, str, float, float] | None,
) -> tuple[bool, list[tuple[float, float]]]:
    """Split [then_ts, now_ts) cleanly across at most one tariff slot boundary.

    Shared by observed brake-period billing and cost tracking so tariff
    alignment, currency checks, and gap handling live in one place.
    Returns (coverage_ok, [(seconds, price), ...]).
    """
    if (
        not old_tariff
        or not new_tariff
        or old_tariff[1] != new_tariff[1]
        or not old_tariff[2] <= then_ts < old_tariff[3]
        or not new_tariff[2] <= now_ts < new_tariff[3]
        or (old_tariff[3] < now_ts and old_tariff[3] != new_tariff[2])
    ):
        return False, []
    dt = now_ts - then_ts
    if dt <= 0:
        return True, []
    first = min(dt, old_tariff[3] - then_ts)
    parts: list[tuple[float, float]] = [(first, old_tariff[0])]
    rest = dt - first
    if rest > 0:
        parts.append((rest, new_tariff[0]))
    return True, parts
