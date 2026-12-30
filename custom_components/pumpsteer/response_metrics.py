"""Pure forward validation, per-room tracking, and shared tariff cost accounting."""

from __future__ import annotations

from dataclasses import dataclass
from math import comb
from statistics import median
from typing import Any

from .savings import integrate_tariff_interval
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
    """Evaluate frozen forecasts in order, at most one per 24 hours.

    Three cleanly separated concepts (fixes the 3.7.0-beta.1 catch-22 where a
    reliable simple median disqualified itself with reason="reference"):
      - observed: verified count & weather/gradient coverage
      - forecast_reliable (mirrored to `qualified`): passes sample, safety tail,
        flat-baseline skill, and weather support checks — even when the best
        method is a simple historical median or damped trend!
      - beats_reference: True only when out-of-sample predictions beat the best
        simple baseline (flat 0.0, fixed ±0.10, historical median) by >0.005 °C.
    """
    scored = []
    for e in events:
        if (
            e.prediction is not None
            and e.reference is not None
            and (not scored or e.start - scored[-1].start >= _DAY)
        ):
            scored.append(e)
    scored = scored[-_SCORES:]
    q: dict[str, Any] = dict(
        verified=len(scored),
        qualified=False,
        forecast_reliable=False,
        beats_reference=False,
        reason="evidence",
    )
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
    sum_pred = sum(pred)
    sum_flat = sum(flat)
    beats_ref = best - sum_pred > 0.005 * n
    q.update(
        mae=round(sum_pred / n, 3),
        improvement=round(100 * (1 - sum_pred / best)) if best else None,
        improvement_vs_flat=round(100 * (1 - sum_pred / sum_flat))
        if sum_flat
        else None,
        beats_reference=beats_ref,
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
        sum_flat - sum_pred <= 0.005 * n
        or not _wins(list(zip(pred, flat)))
        or sum(pred[-_MIN_PAIRS:]) >= sum(flat[-_MIN_PAIRS:])
    ):
        q["reason"] = "skill"
    elif not (
        round(min(weather), 1) <= round(outdoor, 1) <= round(max(weather), 1)
        and round(min(spread), 1) - 0.5
        <= round(indoor - outdoor, 1)
        <= round(max(spread), 1) + 0.5
    ):
        q["reason"] = "weather"
    else:
        # Reliable simple estimates (median/trend) are a valid verified outcome!
        # `beats_reference` separately distinguishes added model skill.
        q.update(
            qualified=True,
            forecast_reliable=True,
            reason="ready" if beats_ref else "ready_simple",
        )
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

    name = min(choices, key=error) if len(scored) >= _MIN_PAIRS else "gradient"
    return choices[name], ref, name, normalized


def _room_change_1h(entry: Any) -> float | None:
    """Extract 1h temperature change from compact dict or legacy [chg, off] pair."""
    if isinstance(entry, dict):
        ch = entry.get("c")
        if isinstance(ch, list) and len(ch) >= 3:
            return ch[2]
        if isinstance(ch, list) and ch:
            return ch[-1]
        return None
    if isinstance(entry, list) and len(entry) >= 1:
        return entry[0]
    return None


def _room_offset(entry: Any) -> float | None:
    if isinstance(entry, dict):
        return entry.get("o")
    if isinstance(entry, list) and len(entry) >= 2:
        return entry[1]
    return None


def _room_drop(entry: Any) -> float | None:
    return entry.get("d") if isinstance(entry, dict) else None


def _room_bottom(entry: Any) -> float | None:
    return entry.get("b") if isinstance(entry, dict) else None


def _room_recovered(entry: Any) -> float | None:
    return entry.get("r") if isinstance(entry, dict) else None


def weighted_event_changes(
    event: Any, weights: dict[str, float] | None, room_ids: dict[str, str]
) -> list[float] | None:
    """Reconstruct simultaneous weighted horizon changes from per-room traces.

    Never sums independent room worst-case drops: every horizon h is weighted
    across the SAME simultaneous time step only when all active rooms are present.
    """
    if not weights or not event.rooms:
        return None
    active = [
        (room_ids.get(eid, eid), float(w)) for eid, w in weights.items() if w > 0.0
    ]
    if not active:
        return None
    w_sum = sum(w for _, w in active)
    if w_sum <= 0.0:
        return None
    per_room = []
    for rid, w in active:
        entry = event.rooms.get(rid)
        if not isinstance(entry, dict):
            return None
        ch = entry.get("c")
        if not isinstance(ch, list) or not ch:
            return None
        per_room.append((w / w_sum, ch))
    min_len = min(len(ch) for _, ch in per_room)
    return [round(sum(w * ch[i] for w, ch in per_room), 4) for i in range(min_len)]


def weighted_event_drop(
    event: Any, weights: dict[str, float] | None, room_ids: dict[str, str]
) -> float | None:
    """Simultaneous weighted drop across aligned room trajectories."""
    ch = weighted_event_changes(event, weights, room_ids)
    if not ch:
        return None
    return round(max(0.0, -min(ch)), 4)


def _eval_room_forecast(samples: list[tuple[float, float]]) -> dict[str, Any]:
    """Chronological OOS check of simple room predictors (median vs ΔT-scaled vs flat)."""
    if len(samples) < 2:
        return {"n": len(samples)}
    errs_flat, errs_med, errs_dt = [], [], []
    hist_y: list[float] = []
    hist_k: list[float] = []
    for y, dt in samples:
        if len(hist_y) >= 1 and dt >= MIN_DELTA_T_C:
            p_med = median(hist_y)
            p_dt = median(hist_k) * dt
            errs_flat.append(abs(y))
            errs_med.append(abs(y - p_med))
            errs_dt.append(abs(y - p_dt))
        hist_y.append(y)
        if dt >= MIN_DELTA_T_C:
            hist_k.append(y / dt)
    if not errs_med:
        return {"n": len(samples)}
    n = len(errs_med)
    mae_flat = round(sum(errs_flat) / n, 3)
    mae_med = round(sum(errs_med) / n, 3)
    mae_dt = round(sum(errs_dt) / n, 3)
    best_name, best_mae = min(
        (("median", mae_med), ("gradient", mae_dt)), key=lambda x: x[1]
    )
    return {
        "n": len(samples),
        "checked": n,
        "best_method": best_name,
        "mae": best_mae,
        "flat_mae": mae_flat,
        "beats_flat": best_mae < mae_flat - 0.005,
    }


def summarize_room_tracks(
    events: list[Any], room_ids: dict[str, str]
) -> dict[str, dict[str, Any]]:
    """Summarize learned per-room dynamics across ALL 4 event types."""

    def _med(vals: list[float]) -> float | None:
        return round(median(vals), 3) if vals else None

    out: dict[str, dict[str, Any]] = {}
    for name, identity in room_ids.items():
        pi_chg, pi_off, pi_pairs = [], [], []
        low_chg, low_pairs = [], []
        high_chg, high_rec = [], []
        rel_drop, rel_bot, rel_rec, rel_pairs = [], [], [], []
        joint_checked = []

        for e in events:
            entry = e.rooms.get(identity)
            if entry is None:
                continue
            grad = e.indoor - e.outdoor
            if e.kind == "pi":
                c1 = _room_change_1h(entry)
                off = _room_offset(entry)
                if c1 is not None:
                    pi_chg.append(c1)
                    pi_pairs.append((-c1, grad))
                if off is not None:
                    pi_off.append(off)
                if (
                    e.checked
                    and e.floor is not None
                    and e.target is not None
                    and len(e.changes) >= 3
                    and e.indoor + e.changes[2] >= e.floor
                    and off is not None
                ):
                    joint_checked.append(e.target + off < e.floor)
            elif e.kind == "low":
                c1 = _room_change_1h(entry)
                if c1 is not None:
                    low_chg.append(c1)
                    low_pairs.append((-c1, grad))
            elif e.kind == "high":
                c1 = _room_change_1h(entry)
                rec = _room_recovered(entry)
                if c1 is not None:
                    high_chg.append(c1)
                if rec is not None:
                    high_rec.append(rec)
            elif e.kind == "release":
                dr = _room_drop(entry)
                bt = _room_bottom(entry)
                rc = _room_recovered(entry)
                if dr is not None:
                    rel_drop.append(dr)
                    rel_pairs.append((dr, grad))
                if bt is not None:
                    rel_bot.append(bt)
                if rc is not None:
                    rel_rec.append(rc)

        total_count = len(pi_chg) + len(low_chg) + len(high_chg) + len(rel_drop)
        if not total_count and not pi_off:
            continue
        info: dict[str, Any] = {
            "count": len(pi_chg),
            "total_events": total_count,
            "change": _med(pi_chg),
            "offset": _med(pi_off),
            "below": sum(joint_checked) if joint_checked else None,
            "comparable": len(joint_checked),
        }
        if low_chg:
            info["cooling_1h"] = _med(low_chg)
            info["low_count"] = len(low_chg)
            info["cooling_eval"] = _eval_room_forecast(low_pairs)
        if high_chg:
            info["restart_1h"] = _med(high_chg)
            info["high_count"] = len(high_chg)
            if high_rec:
                info["restart_recovery_min"] = _med(high_rec)
        if rel_drop:
            info["release_drop"] = _med(rel_drop)
            info["release_count"] = len(rel_drop)
            if rel_bot:
                info["release_bottom_min"] = _med(rel_bot)
            if rel_rec:
                info["release_recovery_min"] = _med(rel_rec)
            info["release_eval"] = _eval_room_forecast(rel_pairs)
        if len(pi_pairs) >= 2:
            info["pi_eval"] = _eval_room_forecast(pi_pairs)
        out[name] = info
    return out


@dataclass
class _BrakePeriod:
    """Observed cost only. Uses shared tariff integrator from savings.py.

    Window: first applied brake through taper and 120 min of follow-up,
    extended to target if it is still outstanding. Unknown inputs stay unknown.
    """

    start: float
    floor: float | None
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
        ok, parts = integrate_tariff_interval(then, t, old, tariff)
        if not ok:
            self.priced = False
        if power is None or power < 0:
            self.metered = False
        if not self.priced:
            return
        for seconds, price in parts:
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
