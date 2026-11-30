"""Bounded changes to Base price offsets, learned from completed recoveries."""

from collections import deque
from statistics import median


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


class RecoveryExperience:
    def __init__(self):
        self.history = deque(maxlen=5)
        self.context = None
        self.last = None
        self.interrupt()

    def interrupt(self):
        self.braking_since = None
        self.released = None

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

    def observe(self, now, mode, shortfall):
        if mode == "braking":
            if self.braking_since is None or self.released is not None:
                self.braking_since = now
            self.released = None
        elif mode == "normal" and self.braking_since is not None:
            if self.released is None:
                if now - self.braking_since < 900:
                    self.interrupt()
                    return
                self.released = now
            if now - self.released >= 1800:
                self.history.append((now, shortfall))
                self.interrupt()
        else:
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
        return {"context": self.context, "history": list(self.history)}

    def restore(self, data, now):
        if not isinstance(data, dict) or not isinstance(data.get("context"), str):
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
