"""Observed one-hour room changes while Base requested only ordinary PI."""

from collections import deque
from dataclasses import dataclass
from statistics import median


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

    def begin(self, now, context):
        if self.context != context or (self.last is not None and now < self.last):
            self.hours.clear()
            self.start = None
        if self.last is not None and now - self.last > 300:
            self.start = None
        self.context = context
        self.last = now
        while self.hours and now - self.hours[0].ended > 7 * 86400:
            self.hours.popleft()

    def observe(self, now, margin, outdoor, water, plain_pi, fresh):
        """Freeze predictions at the start. Score only fresh, completed PI hours."""
        if not plain_pi:
            self.start = None
            return None
        if self.start and now - self.start[0] > 3900:
            self.start = None
        if not fresh:
            return None
        change = None
        if self.start is not None:
            when, inputs, room_prediction, water_prediction = self.start
            if now - when < 3600:
                return None
            change = margin - inputs[0]
            self.hours.append(
                Hour(
                    now,
                    inputs,
                    change,
                    abs(change - room_prediction)
                    if room_prediction is not None
                    else None,
                    abs(change - water_prediction)
                    if water_prediction is not None
                    else None,
                )
            )
        inputs = (margin, outdoor, water)
        self.start = (
            now,
            inputs,
            self._matched(inputs[:2]),
            self._matched(inputs) if water is not None else None,
        )
        return change

    def _matched(self, inputs):
        rows = [h for h in self.hours if len(inputs) == 2 or h.inputs[2] is not None]
        if len(rows) < 5:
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
        if len(scored) < 5:
            return 1.0, None, "base"
        rise, source = self.estimate(margin, outdoor, water)
        if source == "water":
            paired = [h for h in scored if h.water_error is not None]
            if len(paired) < 5 or sum(h.water_error for h in paired) >= min(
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
