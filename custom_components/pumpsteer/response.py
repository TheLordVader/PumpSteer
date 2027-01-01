"""Forward-only temperature observations. Never dispatch or mutate control state.

Ordinary PI operation, low load and a natural restart predict the signed fall at one hour. A release
predicts the whole drop from the decision to the minimum through two hours
after the last applied brake. No separate actuator delay is added.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from math import isfinite
from statistics import median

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
    room_forecast,
    middle,
    summarize_room_tracks,
    weight_signature,
)

_WINDOW = 30 * _DAY
_SEASON = 180 * _DAY
_HORIZONS = (15, 30, 60, 90, 120)
_LIMIT = 30
_MAX_PRESTART_SECONDS = 300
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

    # Time and simultaneous room changes, ordered by physical room id.
    path: list = field(default_factory=list)

    def snapshot(self):
        return replace(
            self,
            changes=self.changes.copy(),
            path=[row.copy() for row in self.path],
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
            "path",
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
            if (
                data[name] is None
                or data[name] in ([], {})
                or (name == "path" and not self.checked)
            ):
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
            and isinstance(self.path, list)
            and len(self.path) <= 256
            and all(
                isinstance(row, list)
                and len(row) == 1 + len(self.rooms)
                and all(number(v) for v in row)
                and 0 <= row[0] <= (self.end - self.start) / 60 + 0.01
                for row in self.path
            )
            and isinstance(self.rooms, dict)
            and all(
                isinstance(k, str)
                and (
                    (isinstance(v, list) and len(v) == 2 and all(number(x) for x in v))
                    or (
                        isinstance(v, dict)
                        and set(v)
                        <= {"s", "c", "d", "b", "lb", "ld", "r", "rt", "o", "p", "m"}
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
                            for rk in (
                                "s",
                                "d",
                                "b",
                                "lb",
                                "ld",
                                "r",
                                "rt",
                                "o",
                                "p",
                                "m",
                            )
                            if rk in v
                        )
                        and ("lb" not in v or v["lb"] >= v.get("b", 0))
                        and ("ld" not in v or v["ld"] >= v.get("d", 0))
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
        self.audit = None
        self.events = []
        self.partial = []
        self.shadow = []
        self.context = None
        self.key = None
        self.outdoor = None
        self._active_floor = None
        self.room_ids = {}
        self.room_weights = {}
        self._wkey = ""
        self.sampling_paused = False
        self.pause_reason = None
        self.quality = {"verified": 0}
        self.natural = {}
        self._reset_diag()
        self._invalidate()
        self.active = {}
        self.interrupt()

    def _reset_diag(self):
        self._low_diag = {
            "has_load_telemetry": False,
            "meter_silent_steps": 0,
            "low_short_events": 0,
            "low_disturbed_events": 0,
            "braking_low_steps": 0,
        }

    def _close_low(self, bucket=None):
        ended = self.active.pop("low", None)
        if bucket and ended is not None and len(ended.changes) < 3:
            self._low_diag[bucket] += 1
        return ended

    @property
    def current(self):
        return (
            self.active.get("release")
            or self.active.get("high")
            or self.active.get("low")
        )

    def interrupt(self, reason="paused"):
        self._close_low("low_disturbed_events")
        self.last = None
        self.previous = None
        self.active = {}
        self.pending = {}
        self.watch = None
        self.room_watches = {}
        self._weather = None
        self.ledger = None
        self.low_since = None
        self.pending_start = None
        self.restart_origin = None
        self.restart_long_idle = False
        self.partial_taper = False
        self.proposal = None
        self.covered = False
        # Preserve prior verified qualification status across brief disturbances;
        # expose sampling_paused + pause_reason separately for UI and diagnostics.
        self.sampling_paused = True
        self.pause_reason = reason or "paused"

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

    def _invalidate(self):
        self._summary = self._weather = None
        self._projected = {}

    def _rows(self, kind):
        if kind not in self._projected:
            self._projected[kind] = [
                p
                for e in self._mine(kind)
                if (p := project_event(e, self.room_weights, self.room_ids, self._wkey))
                is not None
            ]
        return self._projected[kind]

    def _pred_rows(self, kind):
        return [
            e for e in self._rows(kind) if e.checked and e.gradient >= MIN_DELTA_T_C
        ]

    def _assess(self, indoor, outdoor):
        weather = (round(outdoor, 1), round(indoor - outdoor, 1))
        if self._weather == weather:
            return
        self._weather = weather

        def score(kind):
            rows = [
                e
                for e in self._mine(kind)
                if e.checked and e.wkey == self._wkey and e.gradient >= MIN_DELTA_T_C
            ]
            return _quality(rows, indoor, outdoor)

        self.quality = score("release")
        self.natural = {kind: score(kind) for kind in ("low", "high", "pi")}

    def _record(self, e):
        self._invalidate()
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
        # A late unchanged report confirms only that channel, at the time
        # of receipt. A changed value cannot reconstruct an earlier endpoint.
        for token, waiting in list(self.pending.items()):
            for k, item in list(waiting.items()):
                value, track, rt, allow_watch, stamp = item
                if reports.get(k, 0) <= stamp and rooms[k] == value:
                    continue
                del waiting[k]
                if rooms[k] != value:
                    active = self.active.get(token[0])
                    if active and active.start == token[1]:
                        active._tracks.pop(k, None)
                    for e in [*self.events, *self.active.values()]:
                        if (e.kind, e.start) == token:
                            e.path = []
                    continue
                active_e = self.active.get(token[0])
                is_active = active_e is not None and active_e.start == token[1]
                for e in [*self.events, *self.active.values()]:
                    if (e.kind, e.start) != token:
                        continue
                    rid = self.room_ids[k]
                    r_copy = dict(track, c=track["c"].copy())
                    if e.target is not None:
                        r_copy["o"] = round(rooms[k] - e.target, 4)
                    e.rooms[rid] = r_copy
                    e.checked = len(e.rooms) == len(rooms) and all(
                        len(r["c"]) == len(e.changes) for r in e.rooms.values()
                    )
                    e.confirmed_at = t
                    if (
                        allow_watch
                        and not is_active
                        and e in self.events
                        and e.kind in ("release", "high")
                        and rid not in self.room_watches
                        and not any(
                            ae.kind in ("release", "high")
                            and ae.start > e.start
                            and ae._room_targets.get(k) is not None
                            for ae in self.active.values()
                        )
                    ):
                        max_drop = r_copy.get("ld", r_copy.get("d", 0))
                        below = rt is not None and r_copy["s"] - max_drop < rt
                        if (max_drop > 0 and "r" not in r_copy) or (
                            below and "rt" not in r_copy
                        ):
                            self.room_watches[rid] = (e, rt)
                    self._invalidate()
            if not waiting:
                del self.pending[token]

    def _cancel_pending_watches(self):
        for waiting in self.pending.values():
            for k, (value, track, rt, _, stamp) in list(waiting.items()):
                waiting[k] = (value, track, rt, False, stamp)

    def _has_pending_target_watch(self, k):
        for token, waiting in self.pending.items():
            if token[0] not in ("release", "high") or k not in waiting:
                continue
            _, track, rt, allow_watch, _ = waiting[k]
            if not allow_watch or rt is None or "rt" in track:
                continue
            if not any(
                ev.kind == token[0] and ev.start == token[1] for ev in self.events
            ):
                continue
            max_drop = track.get("ld", track.get("d", 0))
            if track["s"] - max_drop < rt:
                return True
        return False

    def _start(self, kind, t, indoor, outdoor, target, rooms, reports):
        rows = self._pred_rows(kind)
        trend = None
        if kind == "pi" and rows and rows[-1].end == t:
            trend = rows[-1].outcome
        pred, ref, method, norm = _predict(rows, indoor - outdoor, trend)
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
            e.long_idle = bool(
                self.restart_long_idle
                or (self.low_since is not None and t - self.low_since >= 45 * 60)
            )
        if kind == "release" and e.gradient >= MIN_DELTA_T_C:
            # Compare a separate long-idle estimate at actual releases.
            # It is never a substitute for verified HEPS outcomes.
            prior = [
                r.drop / r.gradient
                for r in self._pred_rows("high")
                if r.wkey == self._wkey and r.long_idle and len(r.changes) == 5
            ]
            if prior:
                e.prior = round(median(prior) * e.gradient, 4)
        self.active[kind] = e
        e._rooms = dict(rooms)
        e._origins = {k: stamp for k, stamp in (reports or {}).items() if stamp < t}
        e._room_target = target
        e._room_targets = {
            k: (
                None
                if kind == "high"
                and (
                    self.room_ids[k] in self.room_watches
                    or self._has_pending_target_watch(k)
                )
                else target
            )
            for k in rooms
        }
        history = self._mine(kind)
        e._tracks = {
            k: dict(
                s=round(x, 3),
                c=[],
                **room_forecast(history, self.room_ids[k], x - outdoor),
            )
            for k, x in rooms.items()
        }
        if kind == "release" and rooms:
            e.path = [[0.0, *([0.0] * len(rooms))]]
        return e

    @staticmethod
    def _minimum_path(e, minute, rooms, ids):
        # Positive weights: a sample warmer in every room can never win.
        # Keep the first occurrence of ties. On overflow omit re-projection.
        point = [round(rooms[k] - e._rooms[k], 4) for k in sorted(rooms, key=ids.get)]
        if any(all(x <= y for x, y in zip(row[1:], point)) for row in e.path):
            return
        e.path = [row for row in e.path if any(x < y for x, y in zip(row[1:], point))]
        if len(e.path) >= 256:
            e.path = []
        else:
            e.path.append([round(minute, 2), *point])

    def _drop_pending_low(self):
        for token in [k for k in self.pending if k[0] == "low"]:
            del self.pending[token]

    @staticmethod
    def _return(room, value, minute, target):
        max_drop = room.get("ld", room.get("d", 0))
        bottom = room.get("lb", room.get("b", 0.0))
        elapsed = round(minute - bottom, 2)
        if max_drop > 0 and value >= room["s"]:
            room.setdefault("r", elapsed)
        below = target is not None and room["s"] - max_drop < target
        if below and value >= target:
            room.setdefault("rt", elapsed)
        return (max_drop > 0 and "r" not in room) or (below and "rt" not in room)

    def _advance(self, e, t, indoor, rooms, reports, indoor_report):
        minutes = (t - e.start) / 60
        if (
            e.kind == "low"
            and not self.room_weights
            and (
                indoor - e.indoor + e.drop > MAX_INTRA_WARMING_C
                or indoor - self.outdoor < MIN_DELTA_T_C
            )
        ):
            del self.active["low"]
            return
        if e.path:
            self._minimum_path(e, minutes, rooms, self.room_ids)
        house_drop = round(e.indoor - indoor, 4)
        if house_drop > e.drop:
            e.drop = house_drop
            e.bottom = round(minutes, 2)
            e.recovered = e.return_min = None
        for k, r in list(e._tracks.items()):
            val = rooms[k]
            # Do not assign a multi-hour change to a one-hour experiment.
            # Allow the same timing tolerance as for an hourly endpoint.
            # An equal first report corroborates the held start value.
            if reports and k in e._origins and reports[k] > e.start:
                span = reports[k] - e._origins.pop(k)
                if span > 3600 + MAX_SAMPLE_GAP_SECONDS and val != e._rooms[k]:
                    del e._tracks[k]
                    e.rooms.pop(self.room_ids[k], None)
                    continue
            drop = round(r["s"] - val, 4)
            if e.kind == "low" and (
                r.get("d", 0) - drop > MAX_INTRA_WARMING_C + 1e-6
                or val - self.outdoor < MIN_DELTA_T_C
            ):
                # Preserve earlier qualified horizons, including this room's
                # first hour if it warmed only later.
                del e._tracks[k]
                continue
            if e.kind != "pi" and drop > r.get("d", 0):
                r.update(d=drop, b=round(minutes, 2))
                r.pop("r", None)
                r.pop("rt", None)
            if e.kind in ("high", "release") and (
                reports is None or reports[k] > e.start
            ):
                self._return(r, val, minutes, e._room_targets.get(k, e._room_target))
        if rooms and not e._tracks:
            del self.active[e.kind]
            return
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
        terminal = len(e.changes) == (2 if e.kind == "pi" else len(_HORIZONS) - 1)
        check = terminal if e.kind == "release" else len(e.changes) == 2
        if check and indoor_report is not None and not e.start < indoor_report <= t:
            del self.active[e.kind]
            return
        waiting = {}
        # A report just after the start is not evidence for the last segment.
        # Keep a shorter checkpoint while waiting for an unchanged late report.
        previous = e.end
        for k, r in e._tracks.items():
            rid = self.room_ids[k]
            if check and reports is not None and reports[k] <= previous:
                if rid in e.rooms:
                    e.rooms[rid] = dict(r, c=r["c"].copy())
                waiting[k] = (
                    rooms[k],
                    r,
                    e._room_targets.get(k, e._room_target),
                    True,
                    previous,
                )
            r["c"].append(round(rooms[k] - e._rooms[k], 4))
            if reports is not None and (
                reports[k] <= e.start
                or k in waiting
                or k in self.pending.get((e.kind, e.start), {})
            ):
                continue
            if e.target is not None:
                r["o"] = round(rooms[k] - e.target, 4)
            e.rooms[rid] = r
        if check:
            if waiting:
                self.pending[e.kind, e.start] = waiting
            elif len(e._tracks) == len(rooms):
                e.checked = True
        if e.kind == "low":
            if len(e.changes) == 1:
                rates = [
                    x.settled[4] for x in self._rows("low") if x.checked and x.settled
                ]
                e._settling = (
                    t,
                    indoor,
                    indoor - self.outdoor,
                    median(rates) if rates else None,
                )
            elif (
                e._settling
                and not e.settled
                and e.checked
                and len(e._tracks) == len(rooms)
            ):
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
        if not terminal and e.kind == "release":
            # Room minima are outcomes only at the two-hour endpoint.
            e.rooms = {}

        e.changes.append(round(indoor - e.indoor, 4))
        if (
            terminal
            and e.kind == "release"
            and self.ledger
            and (not e.below or e.recovered is not None)
        ):
            self._finish_period(e)
        if e.kind != "pi" or terminal:
            self._record(e)
        if terminal:
            del self.active[e.kind]
            if e.kind in ("release", "high"):
                saved = next(
                    x for x in self.events if x.start == e.start and x.kind == e.kind
                )
                for k in e._tracks:
                    rid = self.room_ids[k]
                    if rid in self.room_watches:
                        continue
                    r = saved.rooms.get(rid)
                    rt = e._room_targets.get(k, e._room_target)
                    if r:
                        max_drop = r.get("ld", r.get("d", 0))
                        below = rt is not None and r["s"] - max_drop < rt
                        if (max_drop > 0 and "r" not in r) or (below and "rt" not in r):
                            self.room_watches[rid] = (saved, rt)
                if e.below and e.recovered is None and self.watch is None:
                    self.watch = saved
                    self.watch_low = e.indoor - e.drop

    def _finish_period(self, event):
        event.bill = self.ledger.finish()
        review = self.ledger.audit() if event.checked else None
        if review:
            previous = self.audit or {}
            if previous.get("unit") != review["unit"]:
                previous = {}
            review["evaluated"] = previous.get("evaluated", 0) + 1
            review["prefer_pi"] = previous.get("prefer_pi", 0) + (
                review["verdict"] == "pi"
            )
            review["uncertain"] = previous.get("uncertain", 0) + (
                review["verdict"] == "load"
            )
            self.audit = review
        self.ledger = None

    def _follow_return(self, t, indoor, rooms, reports):
        # Room clocks are tracked per physical room and never extend the cost period.
        if self.room_watches:
            by_rid = {self.room_ids[k]: (k, val) for k, val in rooms.items()}
            for rid, (e, room_target) in list(self.room_watches.items()):
                item = by_rid.get(rid)
                if item is None:
                    continue
                k, val = item
                r = e.rooms.get(rid)
                if not r or (reports and reports[k] <= e.start):
                    continue
                minutes = (t - e.start) / 60
                changed = False
                late_drop = round(r["s"] - val, 4)
                if late_drop > r.get("ld", r.get("d", 0)):
                    # Keep scored 2h drop/bottom frozen; follow deeper trough
                    # (including first post-horizon dip) for recovery timing.
                    r["ld"] = late_drop
                    r["lb"] = round(minutes, 2)
                    changed = True
                size = len(r)
                pending = self._return(r, val, minutes, room_target)
                if changed or len(r) != size:
                    e.confirmed_at = t
                    self._summary = None
                if not pending:
                    del self.room_watches[rid]
        if not self.watch:
            return
        minutes = (t - self.watch.start) / 60
        cur_drop = (
            self.watch.late_drop
            if self.watch.late_drop is not None
            else self.watch.drop
        )
        late_drop = round(self.watch.indoor - indoor, 4)
        if late_drop > cur_drop:
            # Keep the scored minimum frozen, time recovery from the
            # later trough if cooling continues beyond the horizon.
            self.watch_low = indoor
            self.watch.confirmed_at = t
            self.watch.late_min = round(minutes, 2)
            self.watch.late_drop = late_drop
            self._summary = None
        if indoor >= self.watch.target and (
            reports is None or all(reports[k] > self.watch.start for k in rooms)
        ):
            self._summary = None
            self.watch.confirmed_at = t
            self.watch.returned(minutes)
            if self.watch.kind == "release" and self.ledger:
                self._finish_period(self.watch)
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
        reports,
        indoor_report,
    ):
        if load == "unknown_meter":
            # Silent/stale meter: close load-dependent segments without fabricating
            # a stop or restart, and keep temperature tracking (pi/release/watch) alive.
            self._close_low("low_short_events")
            self._drop_pending_low()
            self.active.pop("high", None)
            self.low_since = None
            self.pending_start = None
            self.restart_origin = None
            self.restart_long_idle = False
            return
        if load == "low":
            active_high = self.active.get("high")
            if (
                active_high is not None
                and not active_high.changes
                and t - active_high.start <= _MAX_PRESTART_SECONDS
            ):
                # Discard a brief unconfirmed threshold pulse when returning to idle.
                self.active.pop("high", None)
            self.low_since = t
            self.pending_start = None
            self.restart_origin = None
            self.restart_long_idle = False
            self._start("low", t, indoor, outdoor, target, rooms, reports)
        elif load == "starting":
            # Brine-pump pre-start, brief bounce, or post-run tail.
            # Close idle without borrowing the uncertain reading; preserve verified
            # long-idle state across pre-starts and leave established "high" running.
            self._close_low("low_short_events")
            self._drop_pending_low()
            if previous_load == "low":
                self.restart_long_idle = (
                    self.low_since is not None and t - self.low_since >= 45 * 60
                )
                self.pending_start = t
                self.restart_origin = t
            else:
                active_high = self.active.get("high")
                if (
                    active_high is not None
                    and not active_high.changes
                    and t - active_high.start <= _MAX_PRESTART_SECONDS
                ):
                    self.active.pop("high", None)
                    if (
                        self.restart_origin is not None
                        and 0 < t - self.restart_origin <= _MAX_PRESTART_SECONDS
                    ):
                        self.pending_start = self.restart_origin
                    else:
                        self.pending_start = None
                        self.restart_origin = None
                        self.restart_long_idle = False
                else:
                    self.pending_start = None
                    self.restart_origin = None
                    self.restart_long_idle = False
            self.low_since = None
        else:
            ended = self.active.get("low")
            # At an exact boundary the reading closes the old interval for every
            # fresh room. Never borrow later high-load readings for held rooms.
            if (
                ended
                and t - ended.start == 60 * _HORIZONS[len(ended.changes)]
                and rooms.keys() == ended._rooms.keys()
                and not _localized_heat([x - ended._rooms[k] for k, x in rooms.items()])
                and (reports is None or any(reports[k] > ended.start for k in rooms))
            ):
                self._advance(ended, t, indoor, rooms, reports, indoor_report)
            self._close_low("low_short_events")
            self._drop_pending_low()
            if load == "high" and "high" not in self.active:
                if previous_load == "low":
                    self.restart_long_idle = (
                        self.low_since is not None and t - self.low_since >= 45 * 60
                    )
                    self.restart_origin = t
                    self._start("high", t, indoor, outdoor, target, rooms, reports)
                elif (
                    previous_load == "starting"
                    and self.pending_start is not None
                    and 0 < t - self.pending_start <= _MAX_PRESTART_SECONDS
                ):
                    self._start("high", t, indoor, outdoor, target, rooms, reports)
                else:
                    self.restart_origin = None
                    self.restart_long_idle = False
            else:
                self.restart_origin = None
                self.restart_long_idle = False
            self.pending_start = None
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
        plan=None,
    ):
        """One sample per validated cycle. Gaps do not imply load transitions."""
        rooms = rooms or {}
        self.outdoor = outdoor
        self._active_floor = floor
        self.room_ids = room_ids or {k: str(k) for k in rooms}
        self.room_weights = dict(room_weights or {})
        self._wkey = weight_signature(self.room_weights, self.room_ids) if rooms else ""
        context = (key, tuple(sorted(self.room_ids.items())), self._wkey)
        if (
            self.context != context
            or self.last is None
            or not 0 < t - self.last <= MAX_SAMPLE_GAP_SECONDS
        ):
            self.interrupt()
            if self.context != context:
                self.audit = None
                self._invalidate()
                self.quality = {"verified": 0}
                self.natural = {}
                self._reset_diag()
            self.context = context
            self.key = key
        if load in ("low", "starting", "high", "unknown_meter"):
            self._low_diag["has_load_telemetry"] = True
        if load == "unknown_meter":
            self._low_diag["meter_silent_steps"] += 1
        if any(t - e.start >= _SEASON for e in self.events):
            self.events = [e for e in self.events if t - e.start < _SEASON]
            self._invalidate()
        if self.shadow and t - self.shadow[0][1] >= _WINDOW:
            self._summary = None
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
            pause_why = (
                "dhw"
                if load == "dhw"
                else "aux"
                if load == "aux"
                else "plant_disturbed"
                if not clean
                else "sensor_unavailable"
            )
            self.interrupt(pause_why)
            return
        self.sampling_paused = False
        self.pause_reason = None
        if braking or load != "low":
            self._drop_pending_low()
        self._confirm(t, reports or {}, rooms)
        self._assess(indoor, outdoor)
        prev = self.previous
        self.previous = (braking, load)
        self.last = t
        if prev is None:
            if load == "low" and not braking:
                self.low_since = t
                # A continuous low reading can start observation after a boot.
                # This does not claim to know when the compressor stopped.
                self._start("low", t, indoor, outdoor, target, rooms, reports)
            self.partial_taper = braking and not requested
            self.left = braking
            if not braking and rooms and reports is not None:
                self._start("pi", t, indoor, outdoor, target, rooms, reports)
            return
        was_braking, previous_load = prev
        if braking and not was_braking:
            self.ledger = (
                _BrakePeriod(t, floor) if requested and floor is not None else None
            )
            if self.ledger and plan and tariff:
                # Match physical inputs AND the comfort definition in force at release.
                prior = [
                    max(0, e.return_min - e.ramp / 60)
                    for e in self._mine("release")
                    if e.checked
                    and e.wkey == self._wkey
                    and e.return_min is not None
                    and e.last_evidence < t
                    and e.target == target
                    and e.bill
                ]
                self.ledger.freeze(plan[0], plan[1], prior, load, tariff[1], plan[2])
        if self.ledger:
            self.ledger.add(
                t,
                indoor,
                braking,
                tariff,
                None if load in ("unknown_meter", "starting") else power_kw,
                load,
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
            self.room_watches = {}
            self._cancel_pending_watches()
            self.active.pop("high", None)
            self._close_low("low_short_events")
            self._drop_pending_low()
            self.low_since = None
            self.pending_start = None
            self.restart_origin = None
            self.restart_long_idle = False
            if load == "low":
                # Clean braking idle feeds ThermalModel; ResponseHistory keeps
                # braking ("release") and non-braking ("low") strictly separated.
                self._low_diag["braking_low_steps"] += 1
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
                pred, _, _, _ = (
                    _predict(self._pred_rows("release"), indoor - outdoor)
                    if self.quality["qualified"]
                    else (None,) * 4
                )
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
                e = self._start("release", t, indoor, outdoor, target, rooms, reports)
                e.ramp = -1
        elif was_braking:
            e = self.active.get("release")
            if e is None:
                e = self._start("release", t, indoor, outdoor, target, rooms, reports)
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
        elif "release" not in self.active and (
            load != previous_load or (load == "low" and self.low_since is None)
        ):
            self._transition(
                load,
                previous_load,
                t,
                indoor,
                outdoor,
                target,
                rooms,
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
            self._advance(e, t, indoor, rooms, reports, indoor_report)
        self._assess(indoor, outdoor)

        if (
            not braking
            and rooms
            and reports is not None
            and "release" not in self.active
            and "pi" not in self.active
        ):
            self._start("pi", t, indoor, outdoor, target, rooms, reports)

    def summary(self, now=None, *, room_ids=None):
        # A cold start can be followed by a pause before the first clean cycle.
        # Display saved evidence by physical identity without starting an observation.
        ids = self.room_ids if room_ids is None else room_ids
        if self._summary is None or self._display_ids != ids:
            self._summary = self._history_summary(ids)
            self._display_ids = dict(ids)
        shadow = [
            seconds
            for key, end, seconds in self.shadow
            if key == self.key and (now is None or 0 <= now - end < _WINDOW)
        ]
        partial_n = sum(
            key == self.key and (now is None or 0 <= now - end < _WINDOW)
            for key, end in self.partial
        )

        control_benefit = dict(
            partial_brakes=partial_n,
            evaluated=len(shadow),
            earlier=sum(x > 0 for x in shadow),
            proposed_min=round(sum(shadow) / 60),
            proven=False,
        )
        result = dict(self._summary, **self.quality)
        result.update(
            # Panel enrichment must never mutate the cached evidence.
            rooms={k: dict(v) for k, v in self._summary["rooms"].items()},
            sampling_paused=self.sampling_paused,
            pause_reason=self.pause_reason,
            control_benefit=control_benefit,
            partial_brakes=partial_n,
            cooling_diag=self._low_diag.copy(),
            pi=self.natural.get("pi", {}).copy(),
            cooling=self.natural.get("low", {}).copy(),
            restart=self.natural.get("high", {}).copy(),
            tracking=int(self.watch is not None)
            + sum(
                e.below and e.recovered is None and bool(e.changes)
                for e in self.active.values()
            ),
            evaluated=len(shadow),
            earlier=control_benefit["earlier"],
            proposed_min=control_benefit["proposed_min"],
        )
        return result

    def _history_summary(self, ids):
        low, high, release, pi = (self._rows(k) for k in _KINDS)
        pi_ok, low_ok, high_ok, rel_ok = (
            [e for e in group if e.checked] for group in (pi, low, high, release)
        )
        # Historical cost, recovery times and frozen error always retain
        # their actual decision-time weight basis. Never re-score a projection.
        full = [e for e in rel_ok if e.wkey == self._wkey]
        prior = [abs(e.prior - e.drop) for e in full if e.prior is not None]
        below = [
            e
            for e in high + full
            if e.wkey == self._wkey
            and e.below
            and (e.checked or e.recovered is not None)
        ]
        rec = [e.recovered for e in below if e.recovered is not None]
        latest = full[-1] if full else None
        drop = middle([e.drop for e in rel_ok])
        return dict(
            weighted_release_drop=drop,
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
            pi_hours=len(pi_ok),
            pi_change=middle([e.changes[2] for e in pi_ok]),
            rooms=summarize_room_tracks(self.events, ids),
            return_min=middle([e.return_min for e in full if e.return_min is not None]),
            last_minimum_min=middle([e.late_min or e.bottom for e in rel_ok if e.drop]),
            last_drop=middle([e.late_drop or e.drop for e in full]),
            settled_60=middle([-e.settled[4] for e in low_ok if e.settled]),
            low=len(low),
            high=len(high),
            releases=len(rel_ok),
            prior_pairs=len(prior),
            prior_mae=round(sum(prior) / len(prior), 3) if prior else None,
            unverified=sum(len(e.changes) == 5 and not e.checked for e in release),
            low_15=middle([e.changes[0] for e in low]),
            low_30=sum(len(e.changes) >= 2 for e in low),
            low_30_change=middle([e.changes[1] for e in low if len(e.changes) >= 2]),
            high_15=middle([e.changes[0] for e in high]),
            low_60=middle([e.changes[2] for e in low_ok]),
            high_60=middle([e.changes[2] for e in high_ok]),
            low_full=len(low_ok),
            high_full=len(high_ok),
            partial=sum(not e.checked for e in release),
            drop=drop,
            ramp_min=middle([e.ramp / 60 for e in full]),
            minimum_min=middle([e.bottom for e in rel_ok if e.drop]),
            recovered=len(rec),
            unresolved=len(below) - len(rec),
            recovery_min=middle(rec),
        )
