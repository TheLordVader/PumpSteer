"""Forward-only temperature observations. Never dispatch or mutate control state.

Ordinary PI operation, low load and a natural restart predict the signed fall at one hour. A release
predicts the whole drop from the decision to the minimum through two hours
after the last applied brake. No separate actuator delay is added.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from math import isfinite
from statistics import median
from types import SimpleNamespace

from .thermal_model import (
    MAX_INTRA_WARMING_C,
    MAX_SAMPLE_GAP_SECONDS,
    MIN_DELTA_T_C,
    _localized_heat,
)

from .response_metrics import (
    _DAY,
    _MIN_PAIRS,
    _BrakePeriod,
    _predict,
    _quality,
    project_event,
    summarize_room_tracks,
    weight_signature,
)

_WINDOW = 30 * _DAY
_SEASON = 180 * _DAY
_HORIZONS = (15, 30, 60, 90, 120)
_LIMIT = 30
_KINDS = ("low", "high", "release", "pi")
_PI_LIMIT = 72  # retain recent consecutive hours and independent days separately


def _limit(kind):
    return _PI_LIMIT if kind == "pi" else _LIMIT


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
    # Extra evidence is sparse in pre-3.7 archives. A frozen score is
    # immutable even if a later minimum delays the return to setpoint.
    return_min: float | None = None
    late_min: float | None = None
    late_drop: float | None = None
    confirmed_at: float | None = None
    floor: float | None = None
    rooms: dict = field(default_factory=dict)
    method: str = "gradient"
    normalized: float | None = None
    trend: float | None = None
    wkey: str = ""
    bill: dict = field(default_factory=dict)
    # Legacy 30–90 minute measure, derived from the same observation.
    settled: list = field(default_factory=list)

    def snapshot(self):
        return replace(
            self,
            changes=self.changes.copy(),
            rooms={
                k: (
                    {
                        rk: (rv.copy() if isinstance(rv, list) else rv)
                        for rk, rv in v.items()
                    }
                    if isinstance(v, dict)
                    else v.copy()
                )
                for k, v in self.rooms.items()
            },
            bill=self.bill.copy(),
            settled=self.settled.copy(),
        )

    def pack(self):
        data = vars(self.snapshot())
        for name in (
            "rooms",
            "settled",
            "bill",
            "normalized",
            "confirmed_at",
            "floor",
            "late_min",
            "late_drop",
            "return_min",
            "trend",
        ):
            if data[name] is None or data[name] in ([], {}):
                del data[name]
        if self.method == "gradient":
            del data["method"]
        if not self.wkey:
            del data["wkey"]
        return data

    @property
    def last_evidence(self):
        return max(self.end, self.confirmed_at or 0)

    def returned(self, minutes):
        self.return_min = round(minutes, 2)
        self.recovered = round(
            minutes - (self.late_min if self.late_min is not None else self.bottom), 2
        )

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
            self.kind in ("high", "release")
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
                    self.return_min,
                    self.late_min,
                    self.late_drop,
                    self.confirmed_at,
                    self.floor,
                    self.normalized,
                    self.trend,
                )
            )
            and (self.recovered is None or self.recovered >= 0)
            and (
                self.return_min is None
                or (
                    self.return_min >= (self.late_min or self.bottom)
                    and self.recovered is not None
                )
            )
            and (self.late_min is None or self.late_min >= self.bottom)
            and (self.late_drop is None or self.late_drop >= self.drop)
            and (self.confirmed_at is None or self.confirmed_at >= self.start)
            and isinstance(self.settled, list)
            and (
                not self.settled
                or (
                    len(self.settled) == 6
                    and self.kind == "low"
                    and all(number(x) for x in self.settled[:5])
                    and (self.settled[5] is None or number(self.settled[5]))
                    and 3600 <= self.settled[1] <= 3600 + MAX_SAMPLE_GAP_SECONDS
                    and self.start
                    <= self.settled[0]
                    <= self.end - self.settled[1] + 0.001
                )
            )
            and isinstance(self.rooms, dict)
            and all(
                isinstance(k, str)
                and (
                    (isinstance(v, list) and len(v) == 2 and all(number(x) for x in v))
                    or (
                        isinstance(v, dict)
                        and set(v) <= {"s", "c", "d", "b", "r", "rt", "o"}
                        and (
                            "c" not in v
                            or (
                                isinstance(v["c"], list)
                                and 1 <= len(v["c"]) <= len(_HORIZONS)
                                and all(number(x) for x in v["c"])
                            )
                        )
                        and all(
                            number(v[rk])
                            for rk in ("s", "d", "b", "r", "rt", "o")
                            if rk in v
                        )
                    )
                )
                for k, v in self.rooms.items()
            )
            and isinstance(self.wkey, str)
            and self.method in ("gradient", "median", "trend", "flat")
            and isinstance(self.bill, dict)
            and (
                not self.bill
                or (
                    self.kind == "release"
                    and set(self.bill)
                    <= {"unit", "minutes", "below_min", "cheap_min", "cost", "energy"}
                )
            )
            and all(
                number(x) if k != "unit" else isinstance(x, str)
                for k, x in self.bill.items()
            )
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


class ResponseHistory:
    """One bounded journal. Physical k and economic control never consume it."""

    def __init__(self):
        self.events = []
        self.shadow = []
        self.partial = []
        self.room_ids = {}
        self.room_weights = {}
        self._wkey = ""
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
        self.ledger = None
        self.low_since = None
        self.partial_taper = False
        self.proposal = None
        self.covered = False
        for q in (self.quality, *self.natural.values()):
            q.update(qualified=False, forecast_reliable=False, reason="paused")

    def export(self):
        return {
            "events": [e.pack() for e in self.events],
            "full_coverage": True,
            "partial": [list(x) for x in self.partial],
            "shadow": [list(x) for x in self.shadow],
        }

    def restore(self, data, now=None):
        self.__init__()
        if not isinstance(data, dict):
            return
        rows = data.get("events")
        for raw in rows[-(3 * _LIMIT + _PI_LIMIT) :] if isinstance(rows, list) else ():
            try:
                e = _Event(**raw)
                # Legacy post-ramp observations have no checked marker.
                # Retain them but don't relabel them as decision-time evidence.
                if (
                    e.valid()
                    and (
                        now is None
                        or (e.last_evidence <= now and now - e.start < _SEASON)
                    )
                    and sum(x.kind == e.kind for x in self.events) < _limit(e.kind)
                    and all(e.start >= x.end for x in self.events if x.kind == e.kind)
                ):
                    self.events.append(e.snapshot())
            except (TypeError, ValueError):
                continue
        for key, dest, size in (
            ("shadow", self.shadow, 3),
            ("partial", self.partial, 2),
        ):
            rows = data.get(key)
            for row in rows[-128:] if isinstance(rows, list) else ():
                if (
                    isinstance(row, list)
                    and len(row) == size
                    and isinstance(row[0], str)
                    and all(type(x) in (float, int) and 0 <= x < 1e12 for x in row[1:])
                    and (now is None or 0 <= now - row[1] < _WINDOW)
                ):
                    if size == 3 and data.get("full_coverage") is not True:
                        self.partial.append(tuple(row[:2]))
                    else:
                        dest.append(tuple(row))
        del self.partial[:-128]

    def _mine(self, kind):
        return [e for e in self.events if e.key == self.key and e.kind == kind]

    def _pred_rows(self, kind):
        """Events projected onto active weights for next prediction (never qualification)."""
        out = []
        for e in self._mine(kind):
            if not e.checked:
                continue
            proj = project_event(e, self.room_weights, self.room_ids, self._wkey)
            if proj is None:
                continue
            outcome, grad, ch, drop, same_w = proj
            if grad < MIN_DELTA_T_C:
                continue
            out.append(
                e
                if same_w
                else SimpleNamespace(
                    outcome=outcome,
                    gradient=grad,
                    drop=drop,
                    changes=ch,
                    end=e.end,
                    long_idle=e.long_idle,
                    normalized=None,
                    reference=None,
                    trend=None,
                )
            )
        return out

    def _record(self, e):
        # Keep a snapshot at a completed checkpoint only. A shorter cycle
        # may be followed by a new low spell during a two-hour restart.
        for idx, x in enumerate(self.events):
            if x.start == e.start and x.kind == e.kind:
                self.events[idx] = e.snapshot()
                return
        rows = [x for x in self.events if x.kind == e.kind]
        if len(rows) >= _limit(e.kind):
            # Protect independent days and both extremes of the observed
            # range. No fixed climate bands or site-specific temperature cut.
            victim = next(
                (
                    x
                    for x in rows
                    if not x.checked and (x.kind, x.start) not in self.pending
                ),
                None,
            )
            if victim is None and e.kind == "pi":
                # Keep the last day intact. Decimate older hours within a day.
                older = rows[:-24]
                victim = next(
                    (b for a, b in zip(older, older[1:]) if b.start - a.start < _DAY),
                    None,
                )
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
        self.events.append(e.snapshot())

    def _confirm(self, t, reports, rooms):
        # Sparse unchanged rooms may confirm a held endpoint across all 4 event types.
        # Never backdate a score or invent a curve when a value actually changed.
        for token, waiting in list(self.pending.items()):
            if any(rooms.get(k) != x for k, x in waiting.items()):
                del self.pending[token]
            elif all(reports.get(k, 0) > token[1] for k in waiting):
                for e in [*self.events, *self.active.values()]:
                    if (e.kind, e.start) == token:
                        e.checked = True
                        e.confirmed_at = t
                        n_pts = len(e.changes) or (3 if e.kind == "pi" else 5)
                        for k, x in waiting.items():
                            rid = self.room_ids.get(k)
                            if not rid:
                                continue
                            entry: dict = {
                                "s": round(x, 3),
                                "c": [0.0] * n_pts,
                            }
                            if e.target is not None:
                                entry["o"] = round(x - e.target, 4)
                            if e.kind in ("high", "release"):
                                entry["d"] = 0.0
                            e.rooms[rid] = entry
                del self.pending[token]

    def _start(self, kind, t, indoor, outdoor, target, rooms, rows):
        trend = None
        if kind == "pi" and rows[kind] and rows[kind][-1].end == t:
            trend = rows[kind][-1].outcome
        pred, ref, method, norm = _predict(rows[kind], indoor - outdoor, trend)
        e = _Event(
            self.key,
            kind,
            t,
            indoor,
            outdoor,
            pred,
            ref,
            target=target,
            floor=self._active_floor if kind == "pi" else None,
            method=method,
            normalized=norm,
            trend=trend,
            wkey=self._wkey,
        )
        if kind == "low":
            e._settling = None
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
        e._rooms = dict(rooms)
        e._room_state = {
            k: {
                "drop": 0.0,
                "bottom": 0.0,
                "rec_start": None,
                "rec_target": None,
                "changes": [],
            }
            for k in rooms
        }
        return e

    def _pack_room_entry(self, e, k, val, waiting):
        """Compact per-room trajectory record across all 4 event types."""
        if k in waiting:
            return None
        rs = getattr(e, "_room_state", {}).get(k)
        start_v = e._rooms.get(k)
        if rs is None or start_v is None:
            return None
        entry: dict = {
            "s": round(start_v, 3),
            "c": [round(x, 4) for x in rs["changes"]],
        }
        if e.target is not None:
            entry["o"] = round(val - e.target, 4)
        if e.kind != "pi":
            if e.kind in ("high", "release") or rs["drop"] > 0:
                entry["d"] = round(rs["drop"], 4)
            if rs["drop"] > 0:
                entry["b"] = round(rs["bottom"], 2)
            if rs["rec_start"] is not None:
                entry["r"] = round(rs["rec_start"], 2)
            if rs["rec_target"] is not None:
                entry["rt"] = round(rs["rec_target"], 2)
        return entry

    def _advance(self, e, t, indoor, rooms, reports, indoor_report):
        minutes = (t - e.start) / 60
        if e.kind == "low" and (
            indoor - (e.indoor - e.drop) > MAX_INTRA_WARMING_C
            or indoor - self.outdoor < MIN_DELTA_T_C
        ):
            del self.active["low"]
            return
        if e.indoor - indoor > e.drop + 1e-6:
            e.drop = round(e.indoor - indoor, 4)
            e.bottom = round(minutes, 2)
            e.recovered = e.return_min = None
        # Track every physical room's own drop, bottom minute, and recovery minute!
        rstate = getattr(e, "_room_state", None)
        if rstate:
            for k, val in rooms.items():
                rs = rstate.get(k)
                start_v = e._rooms.get(k)
                if rs is None or start_v is None:
                    continue
                rdrop = start_v - val
                if rdrop > rs["drop"] + 1e-6:
                    rs["drop"] = round(rdrop, 4)
                    rs["bottom"] = round(minutes, 2)
                    rs["rec_start"] = None
                    rs["rec_target"] = None
                fresh = reports is None or reports.get(k, 0) > e.start
                if e.kind in ("high", "release") and fresh and rs["drop"] > 0:
                    if val >= start_v and rs["rec_start"] is None:
                        rs["rec_start"] = round(minutes - rs["bottom"], 2)
                    if (
                        e.target is not None
                        and start_v - rs["drop"] < e.target
                        and val >= e.target
                        and rs["rec_target"] is None
                    ):
                        rs["rec_target"] = round(minutes - rs["bottom"], 2)
        if (
            e.below
            and indoor >= e.target
            and e.recovered is None
            and (reports is None or all(reports[k] > e.start for k in rooms))
        ):
            e.returned(minutes)
        if e.ramp < 0:
            return
        late = minutes - e.ramp / 60 - _HORIZONS[len(e.changes)]
        if (
            e.kind == "low"
            and len(e.changes) == 3
            and e._settling
            and t < e._settling[0] + 3600
        ):
            return
        if late < 0:
            return
        if late >= _HORIZONS[0]:
            del self.active[e.kind]
            return
        if rstate:
            for k, val in rooms.items():
                rs = rstate.get(k)
                start_v = e._rooms.get(k)
                if rs is not None and start_v is not None:
                    rs["changes"].append(round(val - start_v, 4))
        terminal = len(e.changes) == (2 if e.kind == "pi" else len(_HORIZONS) - 1)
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
            for k, v in rooms.items():
                packed = self._pack_room_entry(e, k, v, waiting)
                if packed is not None:
                    e.rooms[self.room_ids[k]] = packed
            if waiting:
                self.pending[e.kind, e.start] = waiting
            else:
                e.checked = True
        elif terminal and e.kind in ("low", "high") and rstate:
            # Refresh room records at terminal 120-min horizon so cooling/restart
            # trajectories and recovery minutes cover the full window!
            for k, v in rooms.items():
                rid = self.room_ids.get(k)
                if rid and rid in e.rooms:
                    packed = self._pack_room_entry(e, k, v, {})
                    if packed is not None:
                        e.rooms[rid] = packed
        if e.kind == "low":
            if len(e.changes) == 1:
                rates = [x.settled[4] for x in self._mine("low") if x.settled]
                e._settling = (
                    t,
                    indoor,
                    indoor - self.outdoor,
                    median(rates) if rates else None,
                )
            elif e._settling and not e.settled:
                origin, initial, delta, pred = e._settling
                elapsed = t - origin
                if 3600 <= elapsed <= 3600 + MAX_SAMPLE_GAP_SECONDS and (
                    reports is None or all(reports[k] > origin for k in rooms)
                ):
                    e.settled = [
                        origin,
                        elapsed,
                        e.indoor - initial,
                        delta,
                        (initial - indoor) * 3600 / elapsed,
                        pred,
                    ]
        e.end = t
        e.changes.append(round(indoor - e.indoor, 4))
        if (
            terminal
            and e.kind == "release"
            and self.ledger
            and (not e.below or e.recovered is not None)
        ):
            e.bill = self.ledger.finish()
            self.ledger = None
        if e.kind != "pi" or terminal:
            self._record(e)
        if terminal:
            del self.active[e.kind]
            if e.below and e.recovered is None and self.watch is None:
                self.watch_low = e.indoor - e.drop
                self.watch = next(
                    x for x in self.events if x.start == e.start and x.kind == e.kind
                )

    def _follow_return(self, t, indoor, rooms, reports):
        if not self.watch:
            return
        minutes = (t - self.watch.start) / 60
        if indoor < self.watch_low:
            # Keep the scored minimum frozen, time recovery from the
            # later trough if cooling continues beyond the horizon.
            self.watch_low = indoor
            self.watch.confirmed_at = t
            self.watch.late_min = round(minutes, 2)
            self.watch.late_drop = round(self.watch.indoor - indoor, 4)
        # Update late per-room recovery to room start ("r") and setpoint ("rt").
        for k, val in rooms.items():
            rid = self.room_ids.get(k)
            entry = self.watch.rooms.get(rid) if rid else None
            if not isinstance(entry, dict) or (
                reports is not None and reports.get(k, 0) <= self.watch.start
            ):
                continue
            start_v = entry.get("s")
            dr = entry.get("d", 0.0)
            bt = entry.get("b")
            if start_v is None or dr <= 0 or bt is None:
                continue
            if "r" not in entry and val >= start_v:
                entry["r"] = round(minutes - bt, 2)
            if (
                "rt" not in entry
                and self.watch.target is not None
                and start_v - dr < self.watch.target
                and val >= self.watch.target
            ):
                entry["rt"] = round(minutes - bt, 2)
        if indoor >= self.watch.target and (
            reports is None or all(reports[k] > self.watch.start for k in rooms)
        ):
            self.watch.confirmed_at = t
            self.watch.returned(minutes)
            if self.watch.kind == "release" and self.ledger:
                self.watch.bill = self.ledger.finish()
                self.ledger = None
            self.watch = None

    def _transition(
        self,
        load,
        previous_load,
        t,
        indoor,
        outdoor,
        target,
        rooms,
        rows,
        reports,
        indoor_report,
    ):
        if load == "unknown_meter":
            # Silent/stale meter: close load-dependent segments without fabricating
            # a stop or restart, and keep temperature tracking (pi/release/watch) alive.
            self.active.pop("low", None)
            self.active.pop("high", None)
            self.low_since = None
            return
        if previous_load == "unknown_meter":
            # Returning from meter silence never invents a fake transition.
            if load == "low":
                self.low_since = t
            return
        if load == "low":
            self.low_since = t
            if previous_load:
                self._start("low", t, indoor, outdoor, target, rooms, rows)
        else:
            ended = self.active.get("low")
            # At an exact boundary the reading closes the old interval.
            # Never borrow a later reading from the new load.
            if (
                ended
                and t - ended.start == 60 * _HORIZONS[len(ended.changes)]
                and rooms.keys() == ended._rooms.keys()
                and not _localized_heat([x - ended._rooms[k] for k, x in rooms.items()])
                and (reports is None or all(reports[k] > ended.start for k in rooms))
            ):
                self._advance(ended, t, indoor, rooms, reports, indoor_report)
            self.active.pop("low", None)
            if load and previous_load and "high" not in self.active:
                self._start("high", t, indoor, outdoor, target, rooms, rows)
            self.low_since = None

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
        room_ids=None,
        room_weights=None,
        tariff=None,
        power_kw=None,
    ):
        """One sample per validated cycle. Gaps do not imply load transitions."""
        rooms = rooms or {}
        self.outdoor = outdoor
        self._active_floor = floor
        self.room_ids = room_ids or {k: str(k) for k in rooms}
        if room_weights is not None:
            self.room_weights = dict(room_weights)
        elif not rooms:
            self.room_weights = {}
        self._wkey = weight_signature(self.room_weights, self.room_ids) if rooms else ""
        # Weight- and threshold-independent context: minor target/eco_floor tweaks
        # or comfort-weight changes never destroy ongoing watch recovery or history!
        context = (key, tuple(sorted(self.room_ids.values())))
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
        self.partial = [s for s in self.partial if 0 <= t - s[1] < _WINDOW]
        if (
            not clean
            or not all(isfinite(x) for x in (t, indoor, outdoor, *rooms.values()))
            or any(e.last_evidence > t for e in self.events)
            or (
                reports is not None
                and any(not 0 < reports.get(k, 0) <= t for k in rooms)
            )
        ):
            self.interrupt()
            return
        self._confirm(t, reports or {}, rooms)
        rows = {
            k: [
                e
                for e in self._mine(k)
                if e.checked
                and e.gradient >= MIN_DELTA_T_C
                and (not self._wkey or not e.wkey or e.wkey == self._wkey)
            ]
            for k in _KINDS
        }
        pred_rows = {k: self._pred_rows(k) for k in _KINDS}
        self.quality = _quality(rows["release"], indoor, outdoor)
        self.natural = {
            k: _quality(rows[k], indoor, outdoor) for k in ("low", "high", "pi")
        }
        prev = self.previous
        self.previous = (braking, load)
        self.last = t
        if prev is None:
            if load == "low" and not braking:
                self.low_since = t
                # A continuous low reading can start observation after a boot.
                # This does not claim to know when the compressor stopped.
                self._start("low", t, indoor, outdoor, target, rooms, pred_rows)
            self.partial_taper = braking and not requested
            self.left = braking
            if not braking and rooms and reports is not None:
                self._start("pi", t, indoor, outdoor, target, rooms, pred_rows)
            return
        was_braking, previous_load = prev
        if braking and not was_braking:
            self.ledger = (
                _BrakePeriod(t, floor) if requested and floor is not None else None
            )
        if self.ledger:
            self.ledger.add(
                t,
                indoor,
                braking,
                tariff,
                None if load == "unknown_meter" else power_kw,
            )
        if self.partial_taper:
            # Boot or data gap inside a ramp: the decision time is unknown.
            self.partial_taper = braking and not requested
            self.left = braking
            if not braking:
                self.partial.append((key, t))
                del self.partial[:-128]
                return
            if self.partial_taper:
                return
        if braking:
            self.active.pop("pi", None)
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
                pred, _, _, _ = _predict(pred_rows["release"], indoor - outdoor)
                ready = (
                    self.quality["qualified"]
                    and floor is not None
                    and pred is not None
                    and not self.left
                )
                self.covered = ready and (self.covered or not was_braking)
                if self.covered and self.proposal is None and indoor - pred <= floor:
                    self.proposal = t
                return
            self.covered = self.covered and self.quality["qualified"]
            if "release" not in self.active:
                e = self._start("release", t, indoor, outdoor, target, rooms, pred_rows)
                e.ramp = -1
        elif was_braking:
            e = self.active.get("release")
            if e is None:
                e = self._start("release", t, indoor, outdoor, target, rooms, pred_rows)
            e.ramp = t - e.start
            if self.covered and self.quality["qualified"] and floor is not None:
                self.shadow.append(
                    (
                        key,
                        t,
                        e.start - self.proposal if self.proposal is not None else 0,
                    )
                )
                del self.shadow[:-128]
            else:
                self.partial.append((key, t))
                del self.partial[:-128]
            self.proposal = None
            self.left = self.covered = False
        elif "release" not in self.active and load != previous_load:
            self._transition(
                load,
                previous_load,
                t,
                indoor,
                outdoor,
                target,
                rooms,
                pred_rows,
                reports,
                indoor_report,
            )
        self._follow_return(t, indoor, rooms, reports)
        for e in list(self.active.values()):
            if rooms.keys() != e._rooms.keys() or (
                rooms and _localized_heat([x - e._rooms[k] for k, x in rooms.items()])
            ):
                self.interrupt()
                return
            before = e.checked
            self._advance(e, t, indoor, rooms, reports, indoor_report)
            if (
                e.checked
                and not before
                and e.gradient >= MIN_DELTA_T_C
                and (not self._wkey or not e.wkey or e.wkey == self._wkey)
            ):
                rows[e.kind] = [*rows[e.kind], e][-_limit(e.kind) :]
                status = _quality(rows[e.kind], indoor, outdoor)
                if e.kind == "release":
                    self.quality = status
                else:
                    self.natural[e.kind] = status

        if (
            not braking
            and rooms
            and reports is not None
            and "release" not in self.active
            and "pi" not in self.active
            and self.watch is None
        ):
            self._start("pi", t, indoor, outdoor, target, rooms, rows)

    def summary(self, now=None):
        low, high, release, pi = (self._mine(kind) for kind in _KINDS)

        def _proj(events_list):
            out = []
            for e in events_list:
                p = project_event(e, self.room_weights, self.room_ids, self._wkey)
                if p is not None:
                    out.append((e, *p))
            return out

        pi_ok = [row for row in _proj([e for e in pi if e.checked])]
        low_ok = [row for row in _proj([e for e in low if e.checked])]
        high_ok = [row for row in _proj([e for e in high if e.checked])]
        rel_ok = [row for row in _proj([e for e in release if e.checked])]
        full = [e for e in release if e.checked]
        prior = [abs(e.prior - e.drop) for e in full if e.prior is not None]
        below = [e for e in high + release if e.below]
        rec = [e.recovered for e in below if e.recovered is not None]
        shadow = [
            seconds
            for key, end, seconds in self.shadow
            if key == self.key and (now is None or 0 <= now - end < _WINDOW)
        ]
        partial_n = sum(
            key == self.key and (now is None or 0 <= now - end < _WINDOW)
            for key, end in self.partial
        )

        def middle(values):
            return round(median(values), 3) if values else None

        room_results = summarize_room_tracks(self.events, self.room_ids)
        latest = full[-1] if full else None
        control_benefit = dict(
            evaluated=len(shadow),
            earlier=sum(x > 0 for x in shadow),
            proposed_min=round(sum(shadow) / 60),
            partial_brakes=partial_n,
            proven=False,
        )
        return dict(
            self.quality,
            control_benefit=control_benefit,
            weighted_release_drop=middle([d for _, _, _, _, d, _ in rel_ok]),
            period=dict(
                latest.bill,
                time=latest.start,
                observed=latest.drop,
                expected=latest.prediction,
                ramp=round(latest.ramp / 60),
                bottom=latest.bottom,
                final_min=latest.late_min or latest.bottom,
                final_drop=latest.late_drop or latest.drop,
                returned=latest.return_min,
                earlier_min=next(
                    (
                        round(seconds / 60)
                        for key, t, seconds in self.shadow
                        if key == latest.key
                        and abs(t - latest.start - latest.ramp) < 0.001
                    ),
                    None,
                ),
            )
            if latest
            else {},
            pi=self.natural.get("pi", {}).copy(),
            pi_hours=len(pi_ok),
            pi_change=middle([ch[2] for _, _, _, ch, _, _ in pi_ok if len(ch) >= 3]),
            rooms=room_results,
            partial_brakes=partial_n,
            return_min=middle([e.return_min for e in full if e.return_min is not None]),
            last_minimum_min=middle([e.late_min or e.bottom for e in full if e.drop]),
            last_drop=middle([e.late_drop or e.drop for e in full]),
            cooling=self.natural.get("low", {}).copy(),
            restart=self.natural.get("high", {}).copy(),
            settled_60=middle([-e.settled[4] for e in low if e.settled]),
            low=len(low),
            high=len(high),
            releases=len(rel_ok),
            prior_pairs=len(prior),
            prior_mae=round(sum(prior) / len(prior), 3) if prior else None,
            unverified=sum(len(e.changes) == 5 and not e.checked for e in release),
            low_15=middle([e.changes[0] for e in low]),
            high_15=middle([e.changes[0] for e in high]),
            low_60=middle([ch[2] for _, _, _, ch, _, _ in low_ok if len(ch) >= 3]),
            high_60=middle([ch[2] for _, _, _, ch, _, _ in high_ok if len(ch) >= 3]),
            low_full=len(low_ok),
            high_full=len(high_ok),
            partial=sum(not e.checked for e in release),
            drop=middle([d for _, _, _, _, d, _ in rel_ok]),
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
