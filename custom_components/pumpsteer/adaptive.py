"""Bounded changes to Base price offsets, learned from completed recoveries."""

import math
from collections import deque
from statistics import median

from .ohmigo import ohmigo_setpoint


def bounded_price_signal(base, pi, fraction, *, ohmigo, tenths=False):
    """Reduce the clipped Base overlay within raw and configured output limits."""
    if not math.isfinite(fraction) or fraction <= 0 or base == pi:
        return base
    limit = min(1.0, abs(pi - base) * min(fraction, 0.25))
    candidate = base + math.copysign(limit, pi - base)
    if abs(candidate - base) > limit:
        candidate = math.nextafter(candidate, base)
    if not ohmigo:
        return candidate

    # Bound the actual service command in integer steps, including decimal ties.
    scale = 10 if tenths else 2

    def tick(value):
        return round(ohmigo_setpoint(value, tenths) * scale)

    nominal = tick(base)
    steps = min(scale, abs(tick(pi) - nominal) // 4)
    if abs(tick(candidate) - nominal) <= steps:
        return candidate
    edge = (nominal + math.copysign(steps + 0.5, pi - base)) / scale
    if abs(tick(edge) - nominal) > steps:
        edge = math.nextafter(edge, base)
    return (
        edge
        if abs(edge - base) <= limit and abs(tick(edge) - nominal) <= steps
        else base
    )


def cheaper_window(prices, categories, slot, minutes, prebrake_minutes=0):
    """Count consecutive cheaper minutes that precede Base's pre-brake ramp."""
    if not 0 <= slot < len(prices) or len(prices) != len(categories) or minutes <= 0:
        return False
    try:
        expensive = categories.index("expensive", slot + 1)
    except ValueError:
        return False
    end = expensive * minutes - prebrake_minutes
    run = 0
    for i in range(slot + 1, expensive):
        available = min(minutes, end - i * minutes)
        if available <= 0:
            break
        run = run + available if prices[i] < prices[slot] else 0
        if run >= 30:
            return True
    return False


RECOVERY_SECONDS = 30 * 60
MAX_REPORT_AGE_SECONDS = 6 * 3600
BRAKE_WARMING_TOLERANCE_C = 0.1


class RecoveryExperience:
    def __init__(self):
        self.history = deque(maxlen=5)
        self.context = None
        self.last = None
        self.interrupt()

    def interrupt(self):
        self.braking_since = None
        self.released = None
        self.brake_commands = {}
        self._brake_start_margin = None
        self._brake_end_margin = None

    def begin(self, now, context):
        if self.context != context or (self.last is not None and now < self.last):
            self.history.clear()
            self.interrupt()
        if self.last is not None and now - self.last > 300:
            self.interrupt()
        self.last = now
        self.context = context
        while self.history and now - self.history[0][0] > 7 * 86400:
            self.history.popleft()

    def observe(
        self,
        now,
        mode,
        shortfall,
        reported_at,
        sent,
        *,
        oldest_reported_at=None,
        margin=None,
    ):
        """A single path must have accepted both a brake and its normal release."""
        if mode == "braking":
            if self.released is not None:
                self.interrupt()
            for path, (command, pi) in sent.items():
                if command > pi:
                    self.brake_commands[path] = command
                else:
                    self.brake_commands.pop(path, None)
            if not self.brake_commands:
                self.interrupt()
            else:
                if self.braking_since is None:
                    self.braking_since = now
                    self._brake_start_margin = margin
                if margin is not None:
                    self._brake_end_margin = margin
            return

        if mode != "normal" or not self.brake_commands:
            self.interrupt()
            return
        if (
            self.released is None
            and self._brake_start_margin is not None
            and self._brake_end_margin is not None
            and self._brake_end_margin - self._brake_start_margin
            > BRAKE_WARMING_TOLERANCE_C
        ):
            # Room warmed up while braking (external heat gain, e.g. stove/solar).
            self.interrupt()
            return
        if self.released is None:
            # A held command above PI cannot establish that this path began
            # releasing. Compare values at the precision of the actual output.
            if not any(
                path in self.brake_commands
                and (command != self.brake_commands[path] or command == pi)
                for path, (command, pi) in sent.items()
            ):
                return
            self.released = now
        # Wait for an indoor receipt from the second half-hour of release while
        # all contributing indoor sources remain within MAX_REPORT_AGE_SECONDS.
        due = self.released + RECOVERY_SECONDS
        oldest = reported_at if oldest_reported_at is None else oldest_reported_at
        if (
            reported_at is not None
            and oldest is not None
            and now - MAX_REPORT_AGE_SECONDS <= oldest <= now
            and due <= reported_at <= now <= due + RECOVERY_SECONDS
        ):
            self.history.append((now, shortfall))
            self.interrupt()
        elif now > due + RECOVERY_SECONDS:
            self.interrupt()

    def fraction(self, mode, shortfall, cheaper, aux, debt, learned_boost):
        """Fraction of the current price overlay to remove. Never touches PI."""
        learned = median(h[1] for h in self.history) if self.history else 0
        if mode == "preheating" and shortfall == 0:
            if aux:
                return 0.25, "aux"
            if learned_boost < 1:
                return min(0.25, 1 - learned_boost), "pi_rise"
            if cheaper:
                return 0.25 * (1 - learned), "cheaper"
        if (
            mode == "braking" or (mode == "normal" and self.braking_since is not None)
        ) and shortfall > 0:
            weight = max(shortfall, debt)
            return (0.125 + 0.125 * learned) * weight, (
                "deficit"
                if debt > shortfall
                else "brake"
                if mode == "braking"
                else "recovery"
            )
        return 0, "base"

    def dump(self):
        return {"version": 2, "context": self.context, "history": list(self.history)}

    def restore(self, data, now):
        # Earlier snapshots used polling time and may contain a cached outcome.
        if (
            not isinstance(data, dict)
            or data.get("version") != 2
            or not isinstance(data.get("context"), str)
        ):
            return
        items = data.get("history")
        if not isinstance(items, list) or len(items) > 5:
            return
        accepted = []
        for item in items:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                return
            t, v = item
            if (
                not all(type(x) in (int, float) for x in (t, v))
                or not 0 <= v <= 1
                or not 0 <= t <= now
                or (accepted and t <= accepted[-1][0])
            ):
                return
            if now - t <= 7 * 86400:
                accepted.append((t, v))
        self.context = data["context"]
        self.history.extend(accepted)
