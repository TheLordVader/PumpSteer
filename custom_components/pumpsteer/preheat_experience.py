"""Observed one-hour room changes while Base requested only ordinary PI."""

from collections import deque
from dataclasses import dataclass
import math
from statistics import median

HOUR_SECONDS = 3600
MAX_REPORT_AGE_SECONDS = 6 * 3600


@dataclass(frozen=True)
class PIStart:
    decided: float
    inputs: tuple[float, float, float | None] | None = None
    room_prediction: float | None = None
    water_prediction: float | None = None
    awaiting_outputs: frozenset[str] = frozenset()
    latest_reported_at: float | None = None


@dataclass(frozen=True)
class Hour:
    ended: float
    inputs: tuple[float, float, float | None]
    change: float
    room_error: float | None
    water_error: float | None


class PreheatExperience:
    """Small rolling history, discarded on restart or changed control context."""

    def __init__(self):
        self.hours = deque(maxlen=48)
        self.context = None
        self.start = None
        self.last = None
        self.previous_poll = None
        self._silent_hours = 0

    def begin(self, now, context):
        if self.context != context or (self.last is not None and now < self.last):
            self.hours.clear()
            self.start = None
            self._silent_hours = 0
        if self.last is not None and now - self.last > 300:
            self.start = None
            self._silent_hours = 0
        self.context = context
        self.previous_poll, self.last = self.last, now
        while self.hours and now - self.hours[0].ended > 7 * 86400:
            self.hours.popleft()

    def observe(
        self,
        now,
        margin,
        outdoor,
        water,
        plain_pi,
        reported_at,
        *,
        paths=(),
        sent=(),
        oldest_reported_at=None,
        headroom=None,
        heating_off=False,
    ):
        """Compare distinct indoor reports over uninterrupted ordinary PI."""
        if not plain_pi:
            self.start = None
            return None
        if self.start is None:
            self.start = PIStart(now, awaiting_outputs=frozenset(paths))
        if self.start.awaiting_outputs:
            # Old brake/boost commands can remain on an output until its next
            # scheduled write. Start only once each path has received plain PI.
            pending = self.start.awaiting_outputs.difference(sent)
            self.start = PIStart(now, awaiting_outputs=pending)
            if pending:
                return None
        start = self.start
        oldest = reported_at if oldest_reported_at is None else oldest_reported_at
        if (
            reported_at is None
            or oldest is None
            or not now - MAX_REPORT_AGE_SECONDS <= oldest <= now
            or not start.decided <= reported_at <= now
        ):
            return None

        change = None
        if start.inputs is not None:
            elapsed = now - start.decided
            due = start.decided + HOUR_SECONDS
            earliest = (
                min(due, self.previous_poll) if self.previous_poll is not None else due
            )
            fresh_end = reported_at >= earliest
            flat_stable = (
                elapsed > 2 * HOUR_SECONDS
                and start.latest_reported_at is not None
                and reported_at == start.latest_reported_at
                and self._silent_hours == 0
            )
            if elapsed < HOUR_SECONDS or (not fresh_end and not flat_stable):
                return None
            if fresh_end:
                self._silent_hours = 0
            if (fresh_end and elapsed < 2 * HOUR_SECONDS) or flat_stable:
                if flat_stable:
                    self._silent_hours = 1
                candidate = (margin - start.inputs[0]) * HOUR_SECONDS / elapsed
                disturbed = (
                    start.inputs[0] > 0
                    and candidate > 0
                    and (
                        heating_off
                        or (water is not None and water <= 0)
                        or (
                            headroom is not None
                            and headroom > 0
                            and start.inputs[0] >= headroom
                        )
                    )
                )
                if not disturbed:
                    change = candidate
                    self.hours.append(
                        Hour(
                            now,
                            start.inputs,
                            change,
                            abs(change - start.room_prediction)
                            if start.room_prediction is not None
                            else None,
                            abs(change - start.water_prediction)
                            if start.water_prediction is not None
                            else None,
                        )
                    )
        inputs = (margin, outdoor, water)
        self.start = PIStart(
            now,
            inputs,
            self._matched(inputs[:2]),
            self._matched(inputs) if water is not None else None,
            latest_reported_at=reported_at,
        )
        return change

    def _matched(self, inputs):
        rows = [h for h in self.hours if len(inputs) == 2 or h.inputs[2] is not None]
        if not rows:
            return None
        spans = []
        for i, value in enumerate(inputs):
            values = [h.inputs[i] for h in rows]
            low, high = min(values), max(values)
            if not low <= value <= high:
                return None
            spans.append(high - low)

        def distance(hour):
            return sum(
                abs(hour.inputs[i] - value) / spans[i]
                for i, value in enumerate(inputs)
                if spans[i]
            )

        nearest = sorted(rows, key=lambda h: (distance(h), -h.ended))[:5]
        return median(h.change for h in nearest)

    def estimate(self, margin, outdoor, water=None):
        if water is not None:
            water_prediction = self._matched((margin, outdoor, water))
            if water_prediction is not None:
                return water_prediction, "water"
        room = self._matched((margin, outdoor))
        return room, "room" if room is not None else "base"

    def boost_factor(self, margin, outdoor, water, headroom):
        """Only credit a predictor with lower past paired errors above target."""
        if not 0 < margin < headroom:
            return 1.0, None, "base"
        scored = [h for h in self.hours if h.inputs[0] > 0 and h.room_error is not None]
        # A first comparison can be accidental. Require the predictor to have
        # been tested on separate, later, nonoverlapping intervals.
        if len(scored) < 2:
            return 1.0, None, "base"
        rise, source = self.estimate(margin, outdoor, water)
        if source == "water":
            paired = [h for h in scored if h.water_error is not None]
            if len(paired) < 2 or sum(h.water_error for h in paired) >= min(
                sum(abs(h.change) for h in paired), sum(h.room_error for h in paired)
            ):
                rise, source = self.estimate(margin, outdoor)
        if source == "room" and sum(h.room_error for h in scored) >= sum(
            abs(h.change) for h in scored
        ):
            return 1.0, None, "base"
        if rise is None or rise <= 0:
            return 1.0, rise, source
        credit = min(margin, rise)
        return max(0.5, 1 - credit / (headroom - margin)), rise, source

    def dump(self):
        return {
            "version": 1,
            "context": self.context,
            "hours": [
                [
                    round(h.ended, 3),
                    [
                        round(h.inputs[0], 4),
                        round(h.inputs[1], 4),
                        round(h.inputs[2], 4) if h.inputs[2] is not None else None,
                    ],
                    round(h.change, 4),
                    round(h.room_error, 4) if h.room_error is not None else None,
                    round(h.water_error, 4) if h.water_error is not None else None,
                ]
                for h in self.hours
            ],
        }

    def restore(self, data, now):
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or not isinstance(data.get("context"), str)
        ):
            return
        items = data.get("hours")
        if not isinstance(items, list) or len(items) > 48:
            return

        def num(value):
            return type(value) in (int, float) and math.isfinite(value)

        accepted = []
        last_ended = None
        for item in items:
            if not isinstance(item, (list, tuple)) or len(item) != 5:
                return
            ended, inputs, change, room_error, water_error = item
            if (
                not num(ended)
                or not 0 <= ended <= now
                or (last_ended is not None and ended <= last_ended)
                or not isinstance(inputs, (list, tuple))
                or len(inputs) != 3
                or not num(inputs[0])
                or not num(inputs[1])
                or (inputs[2] is not None and not num(inputs[2]))
                or not num(change)
                or (room_error is not None and (not num(room_error) or room_error < 0))
                or (
                    water_error is not None
                    and (not num(water_error) or water_error < 0)
                )
            ):
                return
            last_ended = ended
            if now - ended <= 7 * 86400:
                accepted.append(
                    Hour(
                        float(ended),
                        (
                            float(inputs[0]),
                            float(inputs[1]),
                            float(inputs[2]) if inputs[2] is not None else None,
                        ),
                        float(change),
                        float(room_error) if room_error is not None else None,
                        float(water_error) if water_error is not None else None,
                    )
                )
        self.context = data["context"]
        self.hours.extend(accepted)
