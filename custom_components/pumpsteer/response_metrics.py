"""Pure forward validation and descriptive costs for the passive journal."""

from __future__ import annotations

from dataclasses import dataclass
from math import comb
from statistics import median

from .thermal_model import MIN_DELTA_T_C

_DAY = 86400
_MIN_PAIRS = 5  # first attainable one-sided 5% sign test (1/32)
_SCORES = 14  # assess the last two weeks of independent daily evidence


def _wins(pairs):
    """One-sided paired sign screen. Ties give no evidence of improvement."""
    wins = sum(x < y for x, y in pairs)
    n = sum(x != y for x, y in pairs)
    return sum(comb(n, k) for k in range(wins, n + 1)) * 20 <= 2**n


def _quality(events, indoor, outdoor):
    """Evaluate frozen forecasts in order, at most one per 24 hours."""
    scored = []
    for e in events:
        if (
            e.prediction is not None
            and e.reference is not None
            and (not scored or e.start - scored[-1].start >= _DAY)
        ):
            scored.append(e)
    scored = scored[-_SCORES:]
    q = dict(verified=len(scored), qualified=False, reason="evidence")
    if not scored:
        return q

    def errors(fn):
        return [round(abs(e.outcome - fn(e)), 6) for e in scored]

    pred = errors(lambda e: e.prediction)
    flat = errors(lambda e: 0)
    fixed = errors(lambda e: -0.1 if e.kind == "high" else 0.1)
    best = min(map(sum, (flat, fixed, errors(lambda e: e.reference))))
    n = len(scored)
    weather = [e.outdoor for e in scored]
    spread = [e.gradient for e in scored]
    q.update(
        mae=round(sum(pred) / n, 3),
        improvement=round(100 * (1 - sum(pred) / best)) if best else None,
        underestimated=sum(e.outcome - e.prediction > 1e-6 for e in scored),
        outside_min=round(min(weather), 2),
        outside_max=round(max(weather), 2),
        gradient_min=round(min(spread), 2),
        gradient_max=round(max(spread), 2),
    )
    if n < _MIN_PAIRS:
        return q
    # Use every recent miss for the safety screen, including intraday
    # observations. A superseded winter outlier must not veto a whole season.
    tail = [
        e.outcome - e.prediction > 0.100001
        for e in events
        if e.start >= scored[0].start and e.prediction is not None
    ]
    q["method"] = scored[-1].method
    if any(tail[-_MIN_PAIRS:]) or sum(tail) * 10 > len(tail):
        q["reason"] = "under"
    elif (
        sum(flat) - sum(pred) <= 0.005 * n
        or not _wins(list(zip(pred, flat)))
        or sum(pred[-_MIN_PAIRS:]) >= sum(flat[-_MIN_PAIRS:])
    ):
        q["reason"] = "skill"
    elif best - sum(pred) <= 0.005 * n:
        # A tie at the precision of the displayed MAE is no added value.
        q["reason"] = "reference"
    elif not all(
        round(min(values), 1) <= round(current, 1) <= round(max(values), 1)
        for values, current in [(weather, outdoor), (spread, indoor - outdoor)]
    ):
        q["reason"] = "weather"
    else:
        q.update(qualified=True, reason="ready")
    return q


def _forecast(events, gradient):
    if not events or gradient < MIN_DELTA_T_C:
        return None, None
    return (
        round(median(e.outcome / e.gradient for e in events) * gradient, 4),
        round(median(e.outcome for e in events), 4),
    )


def _predict(events, gradient, last_change=None):
    """Choose using *previously closed* matched forecasts, never their future target."""
    normalized, ref = _forecast(events, gradient)
    if normalized is None:
        return None, None, "gradient", None
    choices = {"median": ref, "gradient": normalized}
    if last_change is not None:
        choices.update(flat=0.0, trend=last_change)
    scored = [
        x
        for x in events
        if x.normalized is not None
        and x.reference is not None
        and (last_change is None or x.trend is not None)
    ][-_SCORES:]

    def error(method):
        return sum(
            abs(
                x.outcome
                - {
                    "gradient": x.normalized,
                    "median": x.reference,
                    "flat": 0.0,
                    "trend": x.trend,
                }[method]
            )
            for x in scored
        )

    # Keep the original estimate during warm-up. Never count a guessed
    # fixed drop as a learned estimate or as evidence for another population.
    name = min(choices, key=error) if len(scored) >= _MIN_PAIRS else "gradient"
    return choices[name], ref, name, normalized


@dataclass
class _BrakePeriod:
    """Observed cost only. Integrate the last known draw up to each tariff boundary.

    Window: first applied brake through taper and 120 min of follow-up,
    extended to target if it is still outstanding. Unknown inputs stay unknown.
    """

    start: float
    floor: float
    previous: tuple | None = None
    price_time: float = 0
    brake_time: float = 0
    cheap: float = 0
    below: float = 0
    cost: float = 0
    energy: float = 0
    priced: bool = True
    metered: bool = True

    def add(self, t, indoor, braking, tariff, kw):
        previous = self.previous
        self.previous = (t, indoor, braking, tariff, kw)
        if not previous:
            return
        then, x, was, old, power = previous
        dt = t - then
        if self.floor is not None and x < self.floor:
            self.below += dt
        if (
            not old
            or not tariff
            or old[1] != tariff[1]
            or not old[2] <= then < old[3]
            or not tariff[2] <= t < tariff[3]
            or (old[3] < t and old[3] != tariff[2])
        ):
            self.priced = False
        if power is None or power < 0:
            self.metered = False
        if not self.priced:
            return
        first = min(dt, old[3] - then)
        for seconds, price in ((first, old[0]), (dt - first, tariff[0])):
            if was:
                self.price_time += price * seconds
                self.brake_time += seconds
            elif self.brake_time and price < self.price_time / self.brake_time:
                self.cheap += seconds
            if self.metered:
                self.energy += power * seconds / 3600
                self.cost += price * power * seconds / 3600

    def finish(self):
        end, _, _, tariff, _ = self.previous
        result = dict(
            minutes=round((end - self.start) / 60), below_min=round(self.below / 60)
        )
        if self.priced and self.brake_time and tariff:
            result.update(cheap_min=round(self.cheap / 60))
            if self.metered:
                result.update(
                    energy=round(self.energy, 3),
                    cost=round(self.cost, 3),
                    unit=tariff[1],
                )
        return result
