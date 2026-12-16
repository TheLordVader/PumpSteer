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
from types import MappingProxyType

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

    def freeze(self, cutoff: float):
        """Keep validation independent while the live learner continues to update."""
        if not _valid(cutoff):
            raise ValueError("Invalid training boundary")
        return FrozenResponse(
            cutoff,
            MappingProxyType(
                {
                    h: tuple(r for r in rows if r[0] < cutoff)
                    for h, rows in self._history.items()
                }
            ),
        )

    def predict(self, current: PumpState, minutes: int) -> Prediction | None:
        return _predict(self._history, current, minutes)


@dataclass(frozen=True, slots=True)
class FrozenResponse:
    cutoff: float
    _history: MappingProxyType

    def predict(self, current: PumpState, minutes: int) -> Prediction | None:
        # Even the preceding five-minute input window must be outside training.
        if not _measured(current) or current.time - 300 < self.cutoff:
            return None
        return _predict(self._history, current, minutes)


def _predict(history, current, minutes):
    """Forecast the last five minutes of a horizon, never an energy saving."""
    if not _measured(current) or minutes not in HORIZONS:
        return None
    past = [r for r in history[minutes] if r[0] < current.time - 300]
    # Three is the smallest median that can reject one extreme response.
    if len(past) < 3:
        return None
    fields = ["kw"]
    for field in ("supply_error", "deficit"):
        if not _valid(getattr(current, field)):
            continue
        peers = [r for r in past if _valid(getattr(r[1], field))]
        if len(peers) >= 3:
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
    limit = sorted(distances)[max(3, isqrt(len(past))) - 1]
    # Rank first. In chronological order, take the earliest finishing match
    # then skip windows sharing any input or outcome time with it. Equal
    # durations make this a maximum-size set of disjoint comparisons.
    changes = []
    boundary = None
    for distance, (end, start, change) in zip(distances, past, strict=True):
        if distance > limit or (boundary is not None and start.time - 300 <= boundary):
            continue
        changes.append(change)
        boundary = end
    if len(changes) < 3:
        return None
    return Prediction(
        minutes,
        max(0.0, current.kw + median(changes)),
        tuple(fields),
        len(past),
        len(changes),
        past[-1][0],
        current.time,
    )


def export_steps(model):
    """Only completed observations. Keep the HA store JSON compact."""
    return {
        str(h): [
            [s.time, s.kw, s.supply_error, s.deficit, s.kw + change]
            for _, s, change in rows
        ]
        for h, rows in model._history.items()
    }


def restore_steps(data):
    model = PowerResponse()
    for h in HORIZONS:
        rows = data[str(h)]
        if len(rows) > _MAX_STEPS:
            raise ValueError("Oversized history")
        for t, kw, gap, gm, end in rows:
            if any(
                v is not None and not _valid(v) for v in (gap, gm)
            ) or not model.observe_step(
                PumpState(t, kw, gap, gm), PumpState(t + 60 * h, end)
            ):
                raise ValueError("Invalid history")
    return model
