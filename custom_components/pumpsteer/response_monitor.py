"""Passive observation after output. Never feed an estimate back to the controller."""

from collections import deque
from statistics import median
import logging
import math

from .power_response import (
    HORIZONS,
    PowerResponse,
    PumpState,
    export_steps,
    restore_steps,
)
from .thermal_model import _MAX_TEMP_GAP_MINUTES

_LOGGER = logging.getLogger(__name__)


def numeric(v):
    try:
        n = float(v)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


class Monitor:
    def __init__(self, data=None):
        self.model = PowerResponse()
        self.scores = {
            str(h) + suffix: [0, 0.0, 0.0] for h in HORIZONS for suffix in ("", "_kwh")
        }
        self.last = {}
        self.dropped = 0
        self.unpaired = 0
        if data is not None:
            self.model = restore_steps(data["steps"])
            for h in self.scores:
                n, a, b = data["scores"][h]
                if (
                    type(n) is not int
                    or n < 0
                    or any(
                        type(x) not in (int, float) or not math.isfinite(x) or x < 0
                        for x in (a, b)
                    )
                ):
                    raise ValueError("Invalid score")
                self.scores[h] = [n, a, b]
            self.dropped = int(data["dropped"])
            self.unpaired = int(data["unpaired"])
            self.last = dict(data["last"])
        self.dirty = False
        self.interrupt()

    def dump(self):
        return dict(
            steps=export_steps(self.model),
            scores={k: v[:] for k, v in self.scores.items()},
            last=self.last,
            dropped=self.dropped,
            unpaired=self.unpaired,
        )

    def interrupt(self):
        if getattr(self, "watch", None):
            self.dropped += 1
            self.dirty = True
        self.watch = None
        self.previous = None
        self.points = deque()
        self.pending = deque()
        self.last_time = None
        self.command = None

    def summary(self):
        result = {
            "steps": len(self.model._history[30]),
            "pending": bool(self.watch),
            "interrupted": self.dropped,
            "unpaired": self.unpaired,
            "last": self.last,
        }
        for h, (n, total, ref) in self.scores.items():
            if n:
                result[h] = [n, round(total / n, 3), round(ref / n, 3)]
        return result

    def power(self, end):
        values = [x for t, x in self.points if end - 300 < t <= end]
        return median(values) if values else None

    def tick(self, t, attrs, command, power, meter=None):
        if (
            self.last_time is not None
            and not 0 < t - self.last_time <= 60 * _MAX_TEMP_GAP_MINUTES
        ):
            self.interrupt()
        if attrs.get("status") != "ok" or power is None:
            self.interrupt()
            return
        self.last_time = t
        stamp, kw = power
        if stamp <= t and (not self.points or stamp > self.points[-1][0]):
            self.points.append((stamp, kw))
        while self.points and self.points[0][0] <= t - 600:
            self.points.popleft()
        mode = attrs["mode"]
        if self.watch and mode != "normal":
            self.dropped += 1
            self.dirty = True
            self.watch = None
        # Freeze before incorporating any newly matured examples.
        release = self.previous in ("braking", "brake_hold") and mode == "normal"
        step = (
            command is not None
            and self.command is not None
            and abs(command - self.command) >= 0.5
        )
        self.previous = mode
        self.command = command
        if step or release:
            water = (attrs.get("heatpump_advice") or {}).get("reported", {})
            gap = numeric(water.get("supply_minus_target_c"))
            start = PumpState(
                t,
                self.power(t),
                None if gap is None else -gap,
                numeric(water.get("balance")),
            )
            if release:
                if start.kw is not None:
                    frozen = self.model.freeze(t - 300)
                    self.watch = Recovery(
                        start, {h: frozen.predict(start, h) for h in HORIZONS}, attrs
                    )
                else:
                    self.dropped += 1
                    self.dirty = True
            if step and start.kw is not None:
                self.pending.append((start, set(HORIZONS)))
        for start, due in self.pending:
            for h in tuple(due):
                end = start.time + h * 60
                if end <= t:
                    due.remove(h)
                    if self.model.observe_step(start, PumpState(end, self.power(end))):
                        self.dirty = True
        while self.pending and not self.pending[0][1]:
            self.pending.popleft()
        if self.watch:
            self.watch.update(self, t, attrs, meter)


class Recovery:
    def __init__(self, start, predictions, attrs):
        self.start = start
        self.predictions = predictions
        self.low = self.high = 0.0
        self.price_range = []
        self.unit = attrs.get("current_price_unit")
        self.target = attrs.get("target_temperature")
        self.minimum = None
        self.first = self.previous = None
        self.meter_ok = True
        self.cost_ok = bool(self.unit)

    def update(self, owner, t, a, meter):
        # A late poll can carry a meter report from inside the closing window.
        # Settle that report first, then close before sampling the new poll.
        end = self.start.time + min(self.predictions) * 60
        if t > end:
            if meter and meter[0] <= end:
                self._meter(meter)
            self._finish(owner, end)
            if not self.predictions:
                return
        temp = numeric(a.get("indoor_temperature"))
        if temp is None or self.target != a.get("target_temperature"):
            owner.interrupt()
            return
        self.minimum = temp if self.minimum is None else min(self.minimum, temp)
        price = numeric(a.get("current_price"))
        if price is None or self.unit != a.get("current_price_unit"):
            self.cost_ok = False
        else:
            self.price_range.append((t, price))
        self._meter(meter)
        self._finish(owner, t)

    def _meter(self, meter):
        if meter is None:
            self.meter_ok = False
        elif meter[0] >= self.start.time:
            # Keep the price in effect at the reading and every later change.
            # Poll time and meter report time can straddle a price boundary.
            prices = [p for at, p in self.price_range if at <= meter[0]]
            if self.previous and meter[0] > self.previous[0]:
                diff = meter[1] - self.previous[1]
                if diff < 0 or meter[2] != self.previous[2]:
                    self.meter_ok = False
                if self.cost_ok and prices:
                    self.low += diff * min(prices)
                    self.high += diff * max(prices)
            elif self.previous is None:
                self.first = meter
            if self.previous is None or meter[0] > self.previous[0]:
                self.previous = meter
                if prices:
                    self.price_range = self.price_range[len(prices) - 1 :]

    def _finish(self, owner, t):
        for h, pred in list(self.predictions.items()):
            end = self.start.time + h * 60
            if t < end:
                continue
            del self.predictions[h]
            actual = owner.power(end)
            if actual is not None and pred is not None:
                score = owner.scores[str(h)]
                score[0] += 1
                score[1] += abs(pred.kw - actual)
                score[2] += abs(self.start.kw - actual)
            else:
                owner.unpaired += 1
            last = dict(minutes=h, minimum=self.minimum, target=self.target, at=end)
            if actual is not None:
                last["kw"] = round(actual, 3)
            if pred:
                last["expected"] = round(pred.kw, 3)
                last["peers"] = pred.matched
            # Compare only when meter reports cover both five-minute boundary
            # windows. A short middle fragment does not describe recovery.
            if (
                self.meter_ok
                and self.first
                and self.previous[0] > self.first[0]
                and self.first[0] <= self.start.time + 300
                and self.previous[0] > end - 300
            ):
                last.update(
                    kwh=round(self.previous[1] - self.first[1], 3),
                    duration=round((self.previous[0] - self.first[0]) / 60, 1),
                )
                if pred:
                    hours = (self.previous[0] - self.first[0]) / 3600
                    energy = self.previous[1] - self.first[1]
                    score = owner.scores[str(h) + "_kwh"]
                    score[0] += 1
                    score[1] += abs(pred.kw * hours - energy)
                    score[2] += abs(self.start.kw * hours - energy)
                    last.update(
                        proxy=round(pred.kw * hours, 3),
                        baseline=round(self.start.kw * hours, 3),
                    )
                if self.cost_ok and self.unit.lower().endswith("/kwh"):
                    last.update(
                        cost=[round(self.low, 3), round(self.high, 3)],
                        unit=self.unit.split("/")[0],
                    )
            owner.last = last
            owner.dirty = True
        if not self.predictions:
            owner.watch = None


def _reading(hass, entity, units, now):
    state = hass.states.get(entity) if entity else None
    if not state or state.attributes.get("restored"):
        return None
    value = numeric(state.state)
    stamp = state.last_reported.timestamp()
    factor = units.get(str(state.attributes.get("unit_of_measurement", "")).lower())
    if value is not None and value >= 0 and factor and stamp <= now:
        return stamp, value * factor
    return None


def paired_meter(hass, power):
    """Only a matching channel on the same registered device and platform."""
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    entry = registry.async_get(power)
    if entry and entry.device_id and power.endswith("_power"):
        candidate = power.removesuffix("_power") + "_energy"
        other = registry.async_get(candidate)
        if other and (other.device_id, other.platform) == (
            entry.device_id,
            entry.platform,
        ):
            state = hass.states.get(candidate)
            if (
                state
                and state.attributes.get("device_class") == "energy"
                and state.attributes.get("state_class") in ("total", "total_increasing")
            ):
                return candidate
    return None


class Session:
    """One HA store per source mapping. No writes on failed load."""

    def __init__(self, hass, key):
        from homeassistant.helpers.storage import Store

        self.store = Store(
            hass,
            1,
            key,
            private=True,
            atomic_writes=True,
            serialize_in_event_loop=False,
        )
        self.monitor = None
        self.failed = False
        self.task = hass.async_create_task(self.load())

    async def load(self):
        try:
            self.monitor = Monitor(await self.store.async_load())
        except Exception:
            self.failed = True
            _LOGGER.warning(
                "Power history unavailable; leaving store untouched", exc_info=True
            )

    def stop(self):
        if self.monitor:
            self.monitor.interrupt()
            self.save()

    def save(self):
        if self.monitor.dirty:
            snapshot = self.monitor.dump()
            self.store.async_delay_save(lambda: snapshot, 15)
            self.monitor.dirty = False


def update(controller, now):
    """Called after the output path. Never propagate errors to Base."""
    try:
        _update(controller, now)
    except Exception:
        detach(controller)
        _LOGGER.debug("Power response observation interrupted", exc_info=True)


def detach(controller):
    session = getattr(controller, "_response_session", None)
    controller._response_session = None
    controller._response_summary = None
    if session:
        try:
            session.stop()
        except Exception:
            _LOGGER.warning("Power history checkpoint failed", exc_info=True)


def _update(controller, now):
    import hashlib
    import json
    from .const import HEATPUMP_POWER_ENTITY

    hass = controller.hass
    cfg = controller._cfg()
    power = cfg.get(HEATPUMP_POWER_ENTITY)
    receiver = cfg.get("ohmigo_entity")
    if not power or not receiver or controller._temperature_unloaded:
        detach(controller)
        return
    a = controller._attributes
    if a.get("status") != "ok":
        detach(controller)
        return
    mapping = [
        power,
        receiver,
        cfg.get("heatpump_observations"),
        a.get("control_strategy", cfg.get("control_strategy")),
    ]
    fingerprint = hashlib.sha256(
        json.dumps(mapping, sort_keys=True).encode()
    ).hexdigest()[:20]
    key = f"pumpsteer.response.{controller._config_entry.entry_id}.{fingerprint}"
    session = getattr(controller, "_response_session", None)
    if not session or session.store.key != key:
        detach(controller)
        cache = hass.data.setdefault("pumpsteer.response.sessions", {})
        if key not in cache:
            cache[key] = Session(hass, key)
        controller._response_session = session = cache[key]
    m = session.monitor
    if not m:
        controller._response_summary = {"unavailable": True} if session.failed else None
        return
    command = hass.states.get(receiver)
    value = (
        numeric(command.state)
        if command and not command.attributes.get("restored")
        else None
    )
    try:
        meter = paired_meter(hass, power)
    except Exception:
        meter = None
    energy = _reading(hass, meter, {"wh": 0.001, "kwh": 1}, now)
    cycle = getattr(controller, "_temperature_cycle", None)
    coverage = cycle.coverage if cycle else {}
    sources = coverage.get("indoor_active")
    if coverage.get("indoor_coverage", "complete") != "complete":
        session.stop()
        controller._response_summary = m.summary()
        return
    if getattr(session, "sources", sources) != sources:
        m.interrupt()
    session.sources = sources
    water = (a.get("heatpump_advice") or {}).get("reported", {})
    valve = (cfg.get("heatpump_observations") or {}).get("valve_heat_state")
    if (
        water.get("space_heating") == "off"
        or (valve and water.get("valve") and water["valve"] != valve)
        or water.get("auxiliary") == "on"
    ):
        value = None
        m.previous = None
    m.tick(
        now,
        a,
        value,
        _reading(hass, power, {"w": 0.001, "kw": 1}, now),
        (*energy, meter) if energy else None,
    )
    session.save()
    controller._response_summary = m.summary()
