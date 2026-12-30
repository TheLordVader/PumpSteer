"""Forward-only temperature observations. Never dispatch or mutate control state.

Low load and a natural restart predict the signed fall at one hour. A release
predicts the whole drop from the decision to the minimum through two hours
after the last applied brake. No separate actuator delay is added.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from math import comb
from statistics import median

from .thermal_model import MAX_SAMPLE_GAP_SECONDS, MIN_DELTA_T_C, _localized_heat

_DAY = 86400
_WINDOW = 30 * _DAY
_SEASON = 180 * _DAY
_HORIZONS = (15, 30, 60, 90, 120)
_LIMIT = 30
_MIN_PAIRS = 5  # first attainable one-sided 5% sign test (1/32)
_KINDS = ("low", "high", "release")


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
    target: float | None = None
    ramp: float = 0
    checked: bool = False
    long_idle: bool = False
    prior: float | None = None

    @property
    def gradient(self):
        return self.indoor - self.outdoor

    @property
    def outcome(self):
        # A negative fall is warming. Positive residuals are always the
        # dangerous direction, including overoptimistic reheating.
        return self.drop if self.kind == "release" else -self.changes[2]

    @property
    def below(self):
        return (
            self.kind != "low"
            and self.target is not None
            and self.indoor - self.drop < self.target
        )

    def valid(self):
        def number(x):
            return type(x) in (float, int) and -1e12 < x < 1e12

        return (
            isinstance(self.key, str)
            and self.kind in _KINDS
            and all(
                number(x)
                for x in (
                    self.start,
                    self.indoor,
                    self.outdoor,
                    self.drop,
                    self.bottom,
                    self.end,
                    self.ramp,
                )
            )
            and self.start > 0
            and self.ramp >= 0
            and 0 <= self.drop <= 100
            and 0 <= self.bottom <= (self.end - self.start) / 60 + 0.01
            and all(
                x is None or number(x)
                for x in (
                    self.prediction,
                    self.reference,
                    self.recovered,
                    self.target,
                    self.prior,
                )
            )
            and (self.recovered is None or self.recovered >= 0)
            and type(self.checked) is bool
            and type(self.long_idle) is bool
            and isinstance(self.changes, list)
            and 1 <= len(self.changes) <= len(_HORIZONS)
            and (
                not self.checked
                or len(self.changes) >= (5 if self.kind == "release" else 3)
            )
            and all(number(x) for x in self.changes)
            and _HORIZONS[len(self.changes) - 1] * 60
            <= self.end - self.start - self.ramp
            <= _HORIZONS[len(self.changes) - 1] * 60 + MAX_SAMPLE_GAP_SECONDS
        )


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
    # A tenth is the whole fixed safety allowance. Guard every miss, even
    # between daily scores. The previous worst-case rule required zero
    # underprediction on a house where every drop was below one tenth.
    if any(
        e.prediction is not None and e.outcome - e.prediction > 0.100001 for e in events
    ):
        q["reason"] = "under"
    elif (
        (sum(pred) >= best and max(pred) > 0.01)
        or sum(flat) - sum(pred) <= 0.01 * n
        or not _wins(list(zip(pred, flat)))
    ):
        # Require a demonstrated gain over persistence, and beat the best
        # simple method unless all errors are within a displayed hundredth.
        q["reason"] = "skill"
    elif not (
        min(weather) <= outdoor <= max(weather)
        and min(spread) <= indoor - outdoor <= max(spread)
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


class ResponseHistory:
    """Three bounded populations with one common observation and scoring path."""

    def __init__(self):
        self.events = []
        self.shadow = []
        self.key = None
        self.context = None
        self.quality = {"verified": 0}
        self.natural = {}
        self.interrupt()

    @property
    def current(self):
        return (
            self.active.get("release")
            or self.active.get("high")
            or self.active.get("low")
        )

    def interrupt(self):
        self.last = None
        self.previous = None
        self.active = {}
        self.pending = {}
        self.watch = None
        self.low_since = None
        self.partial_taper = False
        self.proposal = None
        self.covered = False
        for q in (self.quality, *self.natural.values()):
            q.update(qualified=False, reason="paused")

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
                # Legacy post-ramp observations have no checked marker.
                # Retain them but don't relabel them as decision-time evidence.
                if (
                    e.valid()
                    and (now is None or e.end <= now)
                    and sum(x.kind == e.kind for x in self.events) < _LIMIT
                    and all(e.start >= x.end for x in self.events if x.kind == e.kind)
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
        # Keep a snapshot at a completed checkpoint only. A shorter cycle
        # may be followed by a new low spell during a two-hour restart.
        for idx, x in enumerate(self.events):
            if x.start == e.start and x.kind == e.kind:
                self.events[idx] = replace(e, changes=e.changes.copy())
                return
        rows = [x for x in self.events if x.kind == e.kind]
        if len(rows) >= _LIMIT:
            # Protect independent days and both extremes of the observed
            # range. No fixed climate bands or site-specific temperature cut.
            victim = next((x for x in rows if not x.checked), None)
            if victim is None:
                victim = next(
                    (x for a, x in zip(rows, rows[1:]) if x.start - a.start < _DAY),
                    None,
                )
            if victim is None:
                central = sorted(rows, key=lambda x: x.gradient)[_MIN_PAIRS:-_MIN_PAIRS]
                victim = min(central, key=lambda x: x.start)
            self.events.remove(victim)
            self.pending.pop((victim.kind, victim.start), None)
        self.events.append(replace(e, changes=e.changes.copy()))

    def _confirm(self, reports, rooms):
        # Sparse unchanged rooms may confirm a previously held endpoint.
        # Never backdate a score. A different value leaves that outcome unverified.
        for token, waiting in list(self.pending.items()):
            if any(rooms.get(k) != x for k, x in waiting.items()):
                del self.pending[token]
            elif all(reports.get(k, 0) > token[1] for k in waiting):
                for e in [*self.events, *self.active.values()]:
                    if (e.kind, e.start) == token:
                        e.checked = True
                del self.pending[token]

    def _start(self, kind, t, indoor, outdoor, target, rooms, rows):
        pred, ref = _forecast(rows[kind], indoor - outdoor)
        e = _Event(self.key, kind, t, indoor, outdoor, pred, ref, target=target)
        if kind == "high":
            if self.watch:
                # A subsequent start can be scored, but the same return to
                # target must not be credited to two heating cycles.
                e.target = None
            e.long_idle = self.low_since is not None and t - self.low_since >= 45 * 60
        if kind == "release" and e.gradient >= MIN_DELTA_T_C:
            # Compare a separate long-idle estimate at actual releases.
            # It is never a substitute for verified HEPS outcomes.
            prior = [
                r.drop / r.gradient
                for r in rows["high"]
                if r.long_idle and len(r.changes) == 5
            ]
            if prior:
                e.prior = round(median(prior) * e.gradient, 4)
        self.active[kind] = e
        e._rooms = rooms
        return e

    def _advance(self, e, t, indoor, rooms, reports, indoor_report):
        minutes = (t - e.start) / 60
        if e.indoor - indoor > e.drop + 1e-6:
            e.drop = round(e.indoor - indoor, 4)
            e.bottom = round(minutes, 2)
            e.recovered = None
        if (
            e.below
            and indoor >= e.target
            and e.recovered is None
            and (reports is None or all(reports[k] > e.start for k in rooms))
        ):
            e.recovered = round(minutes - e.bottom, 2)
        if e.ramp < 0:
            return
        late = minutes - e.ramp / 60 - _HORIZONS[len(e.changes)]
        if late < 0:
            return
        if late >= _HORIZONS[0]:
            del self.active[e.kind]
            return
        terminal = len(e.changes) == len(_HORIZONS) - 1
        check = terminal if e.kind == "release" else len(e.changes) == 2
        if check:
            if indoor_report is not None and not e.start < indoor_report <= t:
                del self.active[e.kind]
                return
            waiting = {
                k: x
                for k, x in rooms.items()
                if reports is not None and reports.get(k, 0) <= e.start
            }
            if waiting:
                self.pending[e.kind, e.start] = waiting
            else:
                e.checked = True
        e.end = t
        e.changes.append(round(indoor - e.indoor, 4))
        self._record(e)
        if terminal:
            del self.active[e.kind]
            if e.below and e.recovered is None and self.watch is None:
                self.watch_low = e.indoor - e.drop
                self.watch_bottom = e.start + 60 * e.bottom
                self.watch = next(
                    x for x in self.events if x.start == e.start and x.kind == e.kind
                )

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
        reports=None,
    ):
        """One sample per validated cycle. Gaps do not imply load transitions."""
        rooms = rooms or {}
        context = (key, target, floor)
        if (
            self.context != context
            or self.last is None
            or not 0 < t - self.last <= MAX_SAMPLE_GAP_SECONDS
        ):
            self.interrupt()
            if self.key != key:
                self.quality = {"verified": 0}
                self.natural = {}
            self.context = context
            self.key = key
        self.events = [e for e in self.events if t - e.start < _SEASON]
        self.shadow = [s for s in self.shadow if 0 <= t - s[1] < _WINDOW]
        if (
            not clean
            or any(e.end > t for e in self.events)
            or (
                reports is not None
                and any(not 0 < reports.get(k, 0) <= t for k in rooms)
            )
        ):
            self.interrupt()
            return
        self._confirm(reports or {}, rooms)
        rows = {
            k: [e for e in self._mine(k) if e.checked and e.gradient >= MIN_DELTA_T_C]
            for k in _KINDS
        }
        self.quality = _quality(rows["release"], indoor, outdoor)
        self.natural = {k: _quality(rows[k], indoor, outdoor) for k in ("low", "high")}
        prev = self.previous
        self.previous = (braking, load)
        self.last = t
        if prev is None:
            if load == "low" and not braking:
                self.low_since = t
            self.partial_taper = braking and not requested
            self.left = braking
            return
        was_braking, previous_load = prev
        if self.partial_taper:
            # Boot or data gap inside a ramp: the decision time is unknown.
            self.partial_taper = braking and not requested
            self.left = braking
            if not braking or self.partial_taper:
                return
        if braking:
            self.watch = None
            self.low_since = None
            self.active.pop("high", None)
            self.active.pop("low", None)
            if not was_braking and not requested:
                self.active.pop("release", None)
                self.partial_taper = True
                self.left = True
                return
            if requested:
                # A cancelled taper isn't an independent release.
                aborted = self.active.pop("release", None)
                if aborted and aborted.ramp < 0:
                    self.proposal = None
                    self.left = True
                pred, _ = _forecast(rows["release"], indoor - outdoor)
                ready = (
                    self.quality["qualified"]
                    and floor is not None
                    and pred is not None
                    and not self.left
                )
                self.covered = ready and (self.covered or not was_braking)
                if ready and self.proposal is None and indoor - pred <= floor:
                    self.proposal = t
                return
            if "release" not in self.active:
                e = self._start("release", t, indoor, outdoor, target, rooms, rows)
                e.ramp = -1
        elif was_braking:
            e = self.active.get("release")
            if e is None:
                e = self._start("release", t, indoor, outdoor, target, rooms, rows)
            e.ramp = t - e.start
            if self.covered or self.proposal is not None:
                self.shadow.append(
                    (
                        key,
                        t,
                        e.start - self.proposal if self.proposal is not None else 0,
                    )
                )
                del self.shadow[:-128]
            self.proposal = None
            self.left = self.covered = False
        elif "release" not in self.active and load != previous_load:
            if load == "low":
                self.low_since = t
                if previous_load:
                    self._start("low", t, indoor, outdoor, target, rooms, rows)
            else:
                self.active.pop("low", None)
                if load and previous_load and "high" not in self.active:
                    self._start("high", t, indoor, outdoor, target, rooms, rows)
                self.low_since = None

        if self.watch and indoor < self.watch_low:
            # Keep the scored minimum frozen, time recovery from the
            # later trough if cooling continues beyond the horizon.
            self.watch_low, self.watch_bottom = indoor, t
        if (
            self.watch
            and indoor >= self.watch.target
            and (reports is None or all(reports[k] > self.watch.start for k in rooms))
        ):
            self.watch.recovered = round((t - self.watch_bottom) / 60, 2)
            self.watch = None
        for e in list(self.active.values()):
            if rooms.keys() != e._rooms.keys() or (
                rooms and _localized_heat([x - e._rooms[k] for k, x in rooms.items()])
            ):
                self.interrupt()
                return
            before = e.checked
            self._advance(e, t, indoor, rooms, reports, indoor_report)
            if e.checked and not before and e.gradient >= MIN_DELTA_T_C:
                status = _quality([*rows[e.kind], e][-_LIMIT:], indoor, outdoor)
                if e.kind == "release":
                    self.quality = status
                else:
                    self.natural[e.kind] = status

    def summary(self, now=None):
        low, high, release = (self._mine(kind) for kind in _KINDS)
        full = [e for e in release if e.checked]
        prior = [abs(e.prior - e.drop) for e in full if e.prior is not None]
        below = [e for e in high + release if e.below]
        rec = [e.recovered for e in below if e.recovered is not None]
        shadow = [
            seconds
            for key, end, seconds in self.shadow
            if key == self.key and (now is None or 0 <= now - end < _WINDOW)
        ]

        def middle(values):
            return round(median(values), 3) if values else None

        return dict(
            self.quality,
            cooling=self.natural.get("low", {}).copy(),
            restart=self.natural.get("high", {}).copy(),
            low=len(low),
            high=len(high),
            releases=len(full),
            prior_pairs=len(prior),
            prior_mae=round(sum(prior) / len(prior), 3) if prior else None,
            unverified=sum(len(e.changes) == 5 and not e.checked for e in release),
            low_15=middle([e.changes[0] for e in low]),
            high_15=middle([e.changes[0] for e in high]),
            low_60=middle([e.changes[2] for e in low if e.checked]),
            high_60=middle([e.changes[2] for e in high if e.checked]),
            low_full=sum(e.checked for e in low),
            high_full=sum(e.checked for e in high),
            partial=sum(not e.checked for e in release),
            drop=middle([e.drop for e in full]),
            ramp_min=middle([e.ramp / 60 for e in full]),
            minimum_min=middle([e.bottom for e in full if e.drop]),
            recovered=len(rec),
            unresolved=len(below) - len(rec),
            tracking=int(self.watch is not None)
            + sum(
                e.below and e.recovered is None and bool(e.changes)
                for e in self.active.values()
            ),
            recovery_min=middle(rec),
            evaluated=len(shadow),
            earlier=sum(x > 0 for x in shadow),
            proposed_min=round(sum(shadow) / 60),
        )
