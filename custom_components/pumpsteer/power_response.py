"""Passive forecasts of metered input power under the observed control policy.

One observer per meter and consistent signal mapping. The caller supplies
validated, timestamped window summaries, never a request to change heat.
No HA dependencies, schedules, persisted state or control callbacks.
"""

from bisect import bisect_right
from collections import deque
from dataclasses import dataclass
from math import isfinite, isqrt
from statistics import median

HORIZONS = (30, 45)
# Bound memory and ranking cost. Fits the original month of qualifying steps.
_MAX_STEPS = 1024


@dataclass(frozen=True, slots=True)
class PumpState:
    """Information known at issue time. Power is the preceding 5 min median."""

    time: float
    kw: float | None
    supply_error: float | None = None  # calculated minus actual supply
    deficit: float | None = None  # consistent scale, only ranks matter


@dataclass(frozen=True, slots=True)
class Prediction:
    minutes: int
    kw: float
    features: tuple[str, ...]
    available: int
    matched: int
    last_outcome: float
    issued_at: float

    def error_kw(self, measured: PumpState) -> float | None:
        """Signed error at the exact forecast boundary. Positive means underprediction."""
        if (
            not _measured(measured)
            or measured.time != self.issued_at + self.minutes * 60
        ):
            return None
        return measured.kw - self.kw


def _valid(value):
    return type(value) in (float, int) and isfinite(value)


def _measured(state):
    return _valid(state.time) and _valid(state.kw) and state.kw >= 0


class PowerResponse:
    """Learn changes following completed steps. Rebuild by chronological replay."""

    def __init__(self):
        self._history = {h: deque(maxlen=_MAX_STEPS) for h in HORIZONS}

    def observe_step(self, start: PumpState, outcome: PumpState) -> bool:
        """Accept each measured endpoint once, in order per horizon.

        The timestamp is the window boundary, not the last sample time.
        The source must reject incomplete runs and windows without reports.
        """
        if not (_measured(start) and _measured(outcome)):
            return False
        for minutes, history in self._history.items():
            if outcome.time != start.time + minutes * 60:
                continue
            if history and history[-1][0] >= outcome.time:
                return False
            history.append((outcome.time, start, outcome.kw - start.kw))
            return True
        return False

    def predict(self, current: PumpState, minutes: int) -> Prediction | None:
        """Forecast the last five minutes of a horizon, never an energy saving."""
        if not _measured(current) or minutes not in HORIZONS:
            return None
        past = [r for r in self._history[minutes] if r[0] < current.time]
        if not past:
            return None
        fields = ["kw"]
        for field in ("supply_error", "deficit"):
            if not _valid(getattr(current, field)):
                continue
            peers = [r for r in past if _valid(getattr(r[1], field))]
            if peers:
                fields.append(field)
                past = peers

        # Same empirical ranks and tie rule as the RC.7 offline experiment.
        distances = [0] * len(past)
        for field in fields:
            column = [getattr(row[1], field) for row in past]
            values = sorted(column)
            rank = bisect_right(values, getattr(current, field))
            for i, value in enumerate(column):
                distances[i] += abs(rank - bisect_right(values, value))
        limit = sorted(distances)[isqrt(len(past)) - 1]
        changes = [row[2] for d, row in zip(distances, past, strict=True) if d <= limit]
        return Prediction(
            minutes,
            max(0.0, current.kw + median(changes)),
            tuple(fields),
            len(past),
            len(changes),
            past[-1][0],
            current.time,
        )
