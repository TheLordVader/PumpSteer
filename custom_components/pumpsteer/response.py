"""Forward-only observations. No controller, entity, services or k-model access.

One clock starts at the *first cycle without a brake*. It already includes
dispatch, inertia and reheating. Natural load transitions are a separate
descriptive population, never substituted for post-brake verification.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from math import comb
from statistics import median

from .thermal_model import MAX_SAMPLE_GAP_SECONDS, MIN_DELTA_T_C, _localized_heat

_DAY = 86400
_WINDOW = 30 * _DAY
_HORIZONS = (15, 30, 60, 90, 120)
_LIMIT = 30  # per population, like the existing clean session history


@dataclass
class _Event:
    key: str
    kind: str
    start: float
    indoor: float
    outdoor: float
    prediction: float | None = None
    reference: float | None = None
    changes: list = field(default_factory=list)
    drop: float = 0
    bottom: float = 0
    recovered: float | None = None
    end: float = 0

    @property
    def gradient(self):
        return self.indoor - self.outdoor

    def valid(self):
        def number(x):
            return type(x) in (float, int) and -1e12 < x < 1e12

        return (
            isinstance(self.key, str)
            and self.kind in ("low", "high", "release")
            and all(
                number(x)
                for x in (self.start, self.indoor, self.outdoor, self.drop, self.bottom)
            )
            and self.start > 0
            and number(self.end)
            and self.end > self.start
            and 0 <= self.drop <= 100
            and 0 <= self.bottom <= 135
            and all(
                x is None or number(x)
                for x in (self.prediction, self.reference, self.recovered)
            )
            and isinstance(self.changes, list)
            and 1 <= len(self.changes) <= len(_HORIZONS)
            and all(number(x) for x in self.changes)
            and _HORIZONS[len(self.changes) - 1] * 60
            <= self.end - self.start
            <= _HORIZONS[len(self.changes) - 1] * 60 + MAX_SAMPLE_GAP_SECONDS
        )


def _wins(pairs):
    """One-sided paired sign screen. Ties give no evidence of improvement."""
    wins = sum(x < y for x, y in pairs)
    n = sum(x != y for x, y in pairs)
    return sum(comb(n, k) for k in range(wins, n + 1)) * 20 <= 2**n


def _quality(events, indoor, outdoor):
    # One non-overlapping forecast per day, in order, never choose by outcome.
    scored = []
    for e in events:
        if (
            e.prediction is not None
            and e.reference is not None
            and (not scored or e.start - scored[-1].start >= _DAY)
        ):
            scored.append(e)
    q = dict(verified=len(scored), qualified=False, reason="evidence")
    if not scored:
        return q

    def errors(fn):
        return [round(abs(e.drop - fn(e)), 6) for e in scored]

    predicted = errors(lambda e: e.prediction)
    refs = [errors(lambda e: 0), errors(lambda e: 0.1), errors(lambda e: e.reference)]
    best = min(map(sum, refs))
    q.update(
        mae=round(sum(predicted) / len(scored), 3),
        improvement=round(100 * (1 - sum(predicted) / best)) if best else None,
        underestimated=sum(e.drop > e.prediction + 1e-6 for e in scored),
    )
    if len(scored) < 5:  # even five unanimous wins give p=1/32
        return q
    # A new extreme beyond all earlier observed drops is outside support.
    # This guard also applies to events skipped by the daily sign screen.
    latest = events[-1]
    if (
        latest.prediction is not None
        and latest.drop
        > max(latest.prediction, max(e.drop for e in events[:-1])) + 1e-6
    ):
        q["reason"] = "under"
    elif sum(predicted) >= best or not all(
        _wins(list(zip(predicted, ref))) for ref in refs
    ):
        q["reason"] = "skill"
    elif (
        max(e.drop - e.prediction for e in scored)
        > max(0, max(e.drop - 0.1 for e in scored)) + 1e-6
    ):
        q["reason"] = "under"
    elif not (
        min(e.outdoor for e in scored) <= outdoor <= max(e.outdoor for e in scored)
        and min(e.gradient for e in scored)
        <= indoor - outdoor
        <= max(e.gradient for e in scored)
    ):
        q["reason"] = "weather"
    else:
        q.update(qualified=True, reason="ready")
    return q


class ResponseHistory:
    """Bounded extension to low-load observations. Only finished horizons persist."""

    def __init__(self):
        self.events = []
        self.shadow = []
        self.key = None
        self.quality = {"verified": 0}
        self.interrupt()

    def interrupt(self):
        # Keep the scored evidence visible during a pause, never show a
        # standby model as currently qualified.
        self.last = None
        self.previous = None
        self.current = None
        self.proposal = None
        self.taper = None
        self.covered = False
        self.quality = dict(self.quality, qualified=False, reason="paused")
        self.initial_rooms = None

    def export(self):
        return {
            "events": [dict(vars(e), changes=e.changes.copy()) for e in self.events],
            "shadow": [list(x) for x in self.shadow],
        }

    def restore(self, data, now=None):
        self.__init__()
        if not isinstance(data, dict):
            return
        rows = data.get("events")
        for raw in rows[-3 * _LIMIT :] if isinstance(rows, list) else ():
            try:
                e = _Event(**raw)
                if (
                    e.valid()
                    and (now is None or e.end <= now)
                    and (not self.events or e.start > self.events[-1].end)
                ):
                    self.events.append(e)
            except (TypeError, ValueError):
                continue
        rows = data.get("shadow")
        for row in rows[-128:] if isinstance(rows, list) else ():
            if (
                isinstance(row, list)
                and len(row) == 3
                and isinstance(row[0], str)
                and all(type(x) in (int, float) and 0 <= x < 1e12 for x in row[1:])
            ):
                self.shadow.append(tuple(row))

    def _mine(self, kind):
        return [e for e in self.events if e.key == self.key and e.kind == kind]

    def _record(self, e):
        if len(e.changes) == 1:
            prior = [r for r in self.events if r.kind == e.kind]
            if len(prior) >= _LIMIT:
                self.events.remove(prior[0])
        else:
            self.events.pop()
        # Persist only evidence up to the last completed horizon.
        self.events.append(replace(e, changes=e.changes.copy()))

    def observe(
        self,
        t,
        *,
        key,
        indoor,
        outdoor,
        target,
        load,
        braking,
        floor,
        clean,
        rooms=None,
        requested=True,
        indoor_report=None,
    ):
        """One sample per validated cycle. A gap never becomes a transition."""
        if (
            key != self.key
            or self.last is None
            or not 0 < t - self.last <= MAX_SAMPLE_GAP_SECONDS
        ):
            self.interrupt()
            self.key = key
        if self.shadow and not 0 <= t - self.shadow[0][1] < _WINDOW:
            self.shadow = [s for s in self.shadow if 0 <= t - s[1] < _WINDOW]
        released = [
            e
            for e in self._mine("release")
            if len(e.changes) == len(_HORIZONS)
            and e.gradient >= MIN_DELTA_T_C
            and 0 < t - e.start < _WINDOW
        ]
        if not clean or (self.events and t <= self.events[-1].end):
            self.interrupt()
            self.quality = dict(
                _quality(released, indoor, outdoor), qualified=False, reason="paused"
            )
            return
        self.quality = _quality(released, indoor, outdoor)
        gradient = indoor - outdoor
        prediction = reference = None
        if released and gradient >= MIN_DELTA_T_C:
            prediction = round(
                median(e.drop / e.gradient for e in released) * gradient, 4
            )
            reference = round(median(e.drop for e in released), 4)
        else:
            self.quality.update(qualified=False, reason="evidence")

        prev = self.previous
        self.last = t
        self.previous = (braking, load)
        if prev is None:
            if braking:
                self.taper = t  # left-censored, no comparable opening decision
            return
        was_braking, previous_load = prev
        if braking:
            self.current = None
            # A release already requested by HEPS cannot be proposed earlier.
            if not requested or self.taper is not None:
                if self.taper is None:
                    self.taper = t
                return
            ready = (
                self.quality["qualified"]
                and floor is not None
                and prediction is not None
            )
            self.covered = ready and (self.covered or not was_braking)
            if ready and self.proposal is None and indoor - prediction <= floor:
                self.proposal = t
            return
        if was_braking:
            if self.covered or self.proposal is not None:
                self.shadow.append(
                    (
                        key,
                        t,
                        (self.taper or t) - self.proposal
                        if self.proposal is not None
                        else 0,
                    )
                )
                del self.shadow[:-128]
            self.proposal = self.taper = None
            self.covered = False
            self.current = _Event(
                key, "release", t, indoor, outdoor, prediction, reference
            )
        elif (
            not (self.current and self.current.kind == "release")
            and load != previous_load
        ):
            self.current = (
                _Event(key, load, t, indoor, outdoor)
                if load and previous_load
                else None
            )

        e = self.current
        if e is None:
            return
        if e.start == t:
            self.initial_rooms = rooms
        elif (
            rooms
            and self.initial_rooms
            and _localized_heat([x - self.initial_rooms[k] for k, x in rooms.items()])
        ):
            self.interrupt()
            return
        minutes = (t - e.start) / 60
        if e.indoor - indoor > e.drop + 1e-6:
            e.drop = round(e.indoor - indoor, 4)
            e.bottom = round(minutes, 2)
            e.recovered = None
        if e.indoor - e.drop < target and indoor >= target and e.recovered is None:
            e.recovered = round(minutes - e.bottom, 2)
        if minutes >= _HORIZONS[len(e.changes)]:
            # No interpolation across an observation gap or a controller stall.
            if minutes - _HORIZONS[len(e.changes)] >= _HORIZONS[0]:
                self.interrupt()
                return
            # A held value can describe the displayed temperature but cannot
            # independently validate its own two-hour forecast. Unchanged
            # temperatures reported again by HA are valid evidence.
            if (
                e.kind == "release"
                and len(e.changes) == len(_HORIZONS) - 1
                and indoor_report is not None
                and not e.start < indoor_report <= t
            ):
                self.interrupt()
                return
            e.end = t
            e.changes.append(round(indoor - e.indoor, 4))
            self._record(e)
            if len(e.changes) == len(_HORIZONS):
                self.current = None
                if e.kind == "release" and e.gradient >= MIN_DELTA_T_C:
                    self.quality = _quality([*released, e][-_LIMIT:], indoor, outdoor)

    def summary(self, now=None):
        low, high, release = (self._mine(kind) for kind in ("low", "high", "release"))
        full = [e for e in release if len(e.changes) == len(_HORIZONS)]
        rec = [e.recovered for e in high + release if e.recovered is not None]
        shadow = [
            seconds
            for key, end, seconds in self.shadow
            if key == self.key and (now is None or 0 <= now - end < _WINDOW)
        ]

        def middle(values):
            return round(median(values), 3) if values else None

        return dict(
            self.quality,
            low=len(low),
            high=len(high),
            releases=len(full),
            low_15=middle([e.changes[0] for e in low]),
            high_15=middle([e.changes[0] for e in high]),
            drop=middle([e.drop for e in full]),
            minimum_min=middle([e.bottom for e in full if e.drop]),
            recovered=len(rec),
            recovery_min=middle(rec),
            evaluated=len(shadow),
            earlier=sum(x > 0 for x in shadow),
            proposed_min=round(sum(shadow) / 60),
        )
