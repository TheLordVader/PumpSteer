"""Pure forward validation, per-room tracking, and shared tariff cost accounting."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from math import comb, isfinite
from statistics import median
from typing import Any

from .price_planner import HEPS_ETA_COP, HEPS_RECOVERY_WINDOW_MINUTES, shifted_cost
from .savings import integrate_tariff_interval
from .thermal_model import MIN_DELTA_T_C

_DAY = 86400
_MIN_PAIRS = 5  # first attainable one-sided 5% sign test (1/32)
_SCORES = 14  # assess the last two weeks of independent daily evidence


def weight_signature(weights: dict[str, float] | None, room_ids: dict[str, str]) -> str:
    """Compact normalized fingerprint of active comfort weights keyed by room id."""
    if not weights:
        return ""
    active = [
        (room_ids.get(eid, str(eid)), float(w)) for eid, w in weights.items() if w > 0.0
    ]
    total = sum(w for _, w in active)
    if total <= 0.0:
        return ""
    norm = sorted((rid, round(w / total, 4)) for rid, w in active)
    return hashlib.sha256(json.dumps(norm).encode()).hexdigest()[:12]


def _wins(pairs):
    """One-sided paired sign screen. Ties give no evidence of improvement."""
    wins = sum(x < y for x, y in pairs)
    n = sum(x != y for x, y in pairs)
    return sum(comb(n, k) for k in range(wins, n + 1)) * 20 <= 2**n


def _errors(kind, outcome, prediction, reference):
    """Same signed-fall convention and benchmarks for rooms and weighted outcomes."""
    fixed = -0.1 if kind == "high" else 0.1
    return tuple(round(abs(outcome - f), 6) for f in (prediction, 0, fixed, reference))


def _quality(events, indoor, outdoor):
    """Compare only forecasts made with the weights in use, one per day."""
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

    pred, flat, fixed, historical = zip(
        *(_errors(e.kind, e.outcome, e.prediction, e.reference) for e in scored)
    )
    best = min(map(sum, (flat, fixed, historical)))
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
        reference_mae=round(best / n, 3),
        beats_reference=n >= _MIN_PAIRS and beats_ref,
        underestimated=sum(e.outcome - e.prediction > 1e-6 for e in scored),
        outside_min=round(min(weather), 2),
        outside_max=round(max(weather), 2),
        gradient_min=round(min(spread), 2),
        gradient_max=round(max(spread), 2),
        method=scored[-1].method,
    )
    if n < _MIN_PAIRS:
        return q
    tail = [
        e.outcome - e.prediction > 0.100001
        for e in events
        if e.start >= scored[0].start and e.prediction is not None
    ]
    if any(tail[-_MIN_PAIRS:]) or sum(tail) * 10 > len(tail):
        q["reason"] = "under"
    elif (
        sum_flat - sum_pred <= 0.005 * n
        or not _wins(list(zip(pred, flat)))
        or sum(pred[-_MIN_PAIRS:]) >= sum(flat[-_MIN_PAIRS:])
    ):
        q["reason"] = "skill"
    elif sum_pred - best > 0.005 * n:
        q["reason"] = "reference"
    elif not (
        round(min(weather), 1) <= round(outdoor, 1) <= round(max(weather), 1)
        and round(min(spread), 1) - 0.5
        <= round(indoor - outdoor, 1)
        <= round(max(spread), 1) + 0.5
    ):
        q["reason"] = "weather"
    else:
        q.update(
            qualified=True,
            forecast_reliable=True,
            reason="ready" if beats_ref else "ready_simple",
        )
    return q


def _forecast(samples, gradient):
    """Freeze a median and, where supported, a temperature-scaled forecast."""
    reference = round(median(y for y, _ in samples), 4)
    rates = [y / d for y, d in samples if d >= MIN_DELTA_T_C]
    if not rates or gradient < MIN_DELTA_T_C:
        return reference, reference
    return round(median(rates) * gradient, 4), reference


def _predict(events, gradient, last_change=None):
    """Choose using *previously closed* matched forecasts, never their future target."""
    if not events or gradient < MIN_DELTA_T_C:
        return None, None, "gradient", None
    normalized, ref = _forecast([(e.outcome, e.gradient) for e in events], gradient)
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


def _shares(weights, room_ids):
    active = {room_ids[k]: w for k, w in (weights or {}).items() if w > 0}
    total = sum(active.values())
    return {rid: w / total for rid, w in active.items()}


def weighted_event_changes(event, weights, room_ids):
    shares = _shares(weights, room_ids)
    series = [event.rooms.get(k) for k in shares]
    if not shares or not all(isinstance(s, dict) and s.get("c") for s in series):
        return None
    return [
        round(sum(w * x for w, x in zip(shares.values(), values)), 4)
        for values in zip(*(s["c"] for s in series))
    ]


def project_event(event, weights, room_ids, current_wkey):
    """Only project observations. A score, bill or return time has its original basis."""
    if event.wkey == current_wkey:
        return event
    ch = weighted_event_changes(event, weights, room_ids)
    shares = _shares(weights, room_ids)
    if (
        not ch
        or (event.checked and len(ch) < 3)
        or any("s" not in event.rooms[k] for k in shares)
    ):
        return None
    initial = sum(w * event.rooms[k]["s"] for k, w in shares.items())
    drop, bottom = 0.0, 0.0
    if event.kind == "release":
        # Five checkpoints alone cannot establish the true decision-to-minimum drop.
        if not event.path or set(shares) != event.rooms.keys():
            return None
        ordered = [shares[k] for k in sorted(shares)]
        for t, *values in event.path:
            fall = round(-sum(w * x for w, x in zip(ordered, values)), 4)
            if fall > drop:
                drop, bottom = fall, t
    settled = []
    if event.settled and len(ch) >= 4:
        start, duration = event.settled[:2]
        rate = (ch[1] - ch[3]) * 3600 / duration
        settled = [
            start,
            duration,
            -ch[1],
            event.settled[3] + initial - event.indoor + ch[1] - event.changes[1],
            rate,
            None,
        ]
    return replace(
        event,
        indoor=initial,
        changes=ch,
        drop=drop,
        bottom=bottom,
        prediction=None,
        reference=None,
        normalized=None,
        trend=None,
        bill={},
        prior=None,
        recovered=None,
        return_min=None,
        late_min=None,
        late_drop=None,
        settled=settled,
    )


def _records(events, identity):
    for e in events:
        room = e.rooms.get(identity)
        if isinstance(room, list) and e.kind == "pi":
            # beta.1 kept just the measured one-hour change and offset.
            yield e, {"o": room[1]}, -room[0]
        elif isinstance(room, dict) and len(room.get("c", ())) >= (
            5 if e.kind == "release" else 3
        ):
            yield e, room, room.get("d", 0.0) if e.kind == "release" else -room["c"][2]


def room_forecast(events, identity, gradient):
    """Freeze a forecast and its historical median before the next room outcome."""
    samples = [
        (y, r["s"] - e.outdoor) for e, r, y in _records(events, identity) if "s" in r
    ]
    if not samples:
        return {}
    pred, ref = _forecast(samples, gradient)
    return {"p": pred, "m": ref}


def _room_scores(rows):
    # Never fit a method retrospectively on the retained sample.
    errors = [
        _errors(e.kind, y, r["p"], r["m"]) for e, r, y in rows if "p" in r and "m" in r
    ]
    if not errors:
        return {}
    mae, flat, fixed, ref = [round(sum(xs) / len(xs), 3) for xs in zip(*errors)]
    return dict(
        checked=len(errors), mae=mae, flat_mae=flat, reference_mae=min(flat, fixed, ref)
    )


def middle(values):
    return round(median(values), 3) if values else None


def summarize_room_tracks(events, room_ids):
    """Room evidence uses physical sensor identity, even after reweighting."""
    out = {}
    for name, rid in room_ids.items():
        by_kind = {}
        for e, r, y in _records(events, rid):
            by_kind.setdefault(e.kind, []).append((e, r, y))
        # Preliminary 30-min low-load observations (never mixed into 60-min stats).
        low_30_vals = [
            r["c"][1]
            for e in events
            if e.kind == "low"
            and isinstance(r := e.rooms.get(rid), dict)
            and len(r.get("c", ())) >= 2
        ]
        if not by_kind and not low_30_vals:
            continue
        pi = by_kind.get("pi", [])
        joint = [
            e.target + r["o"] < e.floor
            for e, r, _ in pi
            if e.checked
            and e.floor is not None
            and e.target is not None
            and len(e.changes) >= 3
            and e.indoor + e.changes[2] >= e.floor
            and "o" in r
        ]
        info = dict(
            count=len(pi),
            total_events=sum(map(len, by_kind.values())),
            change=middle([-y for _, _, y in pi]),
            offset=middle([r["o"] for _, r, _ in pi if "o" in r]),
            below=sum(joint) if joint else None,
            comparable=len(joint),
        )
        if low_30_vals:
            info["low_30_count"] = len(low_30_vals)
            info["cooling_30m"] = middle(low_30_vals)
        for kind, rows in by_kind.items():
            label = {"low": "cooling", "high": "restart"}.get(kind, kind)
            scores = _room_scores(rows)
            if scores:
                info[label + "_eval"] = scores
            if kind == "pi":
                continue
            info[kind + "_count"] = len(rows)
            if kind == "release":
                # Include delayed minima without changing the frozen scoring horizon.
                falls = [r for _, r, y in rows if r.get("ld", y) > 0]
                info["returns"] = sum("r" in r for r in falls)
                info["falls"] = len(falls)
                if info["offset"] is not None:
                    # Historical, relative to this room's usual PI offset. No new setpoint.
                    info["bottom_vs_usual"] = middle(
                        [
                            r["s"] - r.get("ld", y) - e.target - info["offset"]
                            for e, r, y in rows
                            if e.target is not None and "s" in r
                        ]
                    )
                info["release_drop"] = middle([y for _, _, y in rows])
                info["release_bottom_min"] = middle(
                    [r["b"] for _, r, y in rows if y and "b" in r]
                )
            else:
                info[label + "_1h"] = middle([-y for _, _, y in rows])
            for key, clock in (("r", "start"), ("rt", "target")):
                if times := [r[key] for _, r, _ in rows if key in r]:
                    info[f"{label}_recovery_{clock}_min"] = middle(times)
        out[name] = info
    return out


@dataclass
class _BrakePeriod:
    """Observed cost only. Uses shared tariff integrator from savings.py."""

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

    forecast: dict | None = None
    recovery_seconds: float = 0
    high_seconds: float = 0
    recovery_kwh: float = 0
    recovery_cost: float = 0
    peak_kw: float = 0
    active_seconds: float = 0
    brake_known: bool = True
    recovery_known: bool = True
    recovery_metered: bool = True
    recovery_priced: bool = True
    window_start: float = 0
    window_end: float = 0
    window_seconds: float = 0
    window_cost_time: float = 0

    def freeze(self, end, intervals, prior, load, unit, planned=None):
        """At the first applied brake only. Ignore prices after the published horizon."""
        if end <= self.start:
            return
        # A conservative sensitivity case, not an estimate of thermal capacity.
        duration = max(HEPS_RECOVERY_WINDOW_MINUTES, median(prior) if prior else 0)
        until = end + duration * 60
        cursor = self.start
        before = after = 0.0
        for iv in intervals:
            left, right = iv.start.timestamp(), iv.end.timestamp()
            if right <= self.start:
                continue
            if (
                (cursor != self.start and left != cursor)
                or not isfinite(iv.price)
                or left > cursor
                or right <= cursor
            ):
                return
            right = min(right, until)
            before += max(0, min(right, end) - cursor) * iv.price
            after += max(0, right - max(cursor, end)) * iv.price
            cursor = right
            if cursor == until:
                price = before / (end - self.start)
                expected = after / (until - end)
                margin = price - shifted_cost(expected, HEPS_ETA_COP)
                self.window_start, self.window_end = end, until
                self.forecast = dict(
                    planned=planned,
                    price=round(price, 4),
                    expected=round(expected, 4),
                    minutes=round(duration),
                    prior=len(prior),
                    unit=unit,
                    margin=round(margin, 4),
                    load=load,
                    verdict="pi"
                    if margin <= 0
                    else "load"
                    if load != "high"
                    else "possible",
                )
                return

    def audit(self):
        if not self.forecast or not self.recovery_seconds:
            return None
        result = self.forecast.copy()
        result["follow_min"] = round(self.recovery_seconds / 60, 1)
        result["release_shift_min"] = round(
            (self.start + self.brake_time - self.window_start) / 60, 1
        )
        if self.brake_known and self.brake_time:
            result["active_min"] = round(self.active_seconds / 60, 1)
        if self.recovery_known:
            result["high_share"] = round(
                100 * self.high_seconds / self.recovery_seconds
            )
        # Compare calendar prices over exactly the frozen interval, irrespective
        # of when heating resumed. A truncated horizon cannot score the forecast.
        if abs(self.window_end - self.window_start - self.window_seconds) < 1e-6:
            observed = self.window_cost_time / self.window_seconds
            result["window_price"] = round(observed, 4)
            result["window_error"] = round(abs(observed - result["expected"]), 4)
        if self.recovery_metered:
            if self.recovery_priced and self.recovery_kwh > 0:
                result["observed"] = round(self.recovery_cost / self.recovery_kwh, 4)
            result.update(
                peak_kw=round(self.peak_kw, 2),
                recovery_kwh=round(self.recovery_kwh, 3),
            )
        return result

    def add(self, t, indoor, braking, tariff, kw, load=None):
        previous = self.previous
        self.previous = (t, indoor, braking, tariff, kw, load)
        if not previous:
            return
        then, x, was, old, power, was_high = previous
        dt = t - then
        known = was_high in ("low", "high", "starting")
        measured = power is not None and isfinite(power) and power >= 0
        ok, parts = integrate_tariff_interval(then, t, old, tariff)
        self.priced &= ok
        self.metered &= measured
        if was:
            self.brake_time += dt
            self.brake_known &= known
            self.active_seconds += dt if was_high == "high" else 0
        else:
            if measured:
                self.peak_kw = max(self.peak_kw, power)
                self.recovery_kwh += power * dt / 3600
            self.recovery_seconds += dt
            self.recovery_known &= known
            self.recovery_metered &= measured
            self.recovery_priced &= ok and bool(
                tariff and self.forecast and tariff[1] == self.forecast["unit"]
            )
            self.high_seconds += dt if was_high == "high" else 0
        if self.floor is not None and x < self.floor:
            self.below += dt
        if not ok:
            return
        for seconds, price in parts:
            if self.forecast and tariff[1] == self.forecast["unit"]:
                overlap = min(then + seconds, self.window_end) - max(
                    then, self.window_start
                )
                if overlap > 0:
                    self.window_seconds += overlap
                    self.window_cost_time += price * overlap
            then += seconds
            if was:
                self.price_time += price * seconds
            elif self.brake_time and price < self.price_time / self.brake_time - 1e-9:
                self.cheap += seconds
            if measured:
                energy = power * seconds / 3600
                self.energy += energy
                self.cost += price * energy
                if not was:
                    self.recovery_cost += price * energy

    def finish(self):
        end, _, _, tariff, _, _ = self.previous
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
