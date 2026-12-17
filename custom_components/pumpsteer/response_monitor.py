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
_POWER_WINDOW = 300  # Seconds in the forecast input median.


def numeric(v):
    try:
        n = float(v)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def disturbance(attrs):
    advice = attrs.get("heatpump_advice") or {}
    reported = {**advice.get("held_modes", {}), **advice.get("reported", {})}
    valve = attrs.get("valve_heat_state")
    if reason := attrs.get("run_exclusion"):
        return reason
    if reported.get("auxiliary") == "on":
        return "auxiliary"
    if reported.get("space_heating") == "off" or (
        valve and reported.get("valve") and reported["valve"] != valve
    ):
        # A non-heating valve position alone does not prove DHW production.
        return "other_mode"
    compressor = reported.get("compressor")
    if compressor == "off":
        return "stopped"
    if (
        attrs.get("compressor_configured") or "compressor" in reported
    ) and compressor != "on":
        return "unknown_mode"
    if attrs.get("space_configured") and reported.get("space_heating") != "on":
        return "unknown_mode"
    if attrs.get("auxiliary_configured") and reported.get("auxiliary") != "off":
        return "unknown_mode"
    if {"compressor", "valve", "space_heating", "auxiliary"}.intersection(
        advice.get("invalid_measurement_time", ())
    ):
        return "unknown_mode"
    if valve and not reported.get("valve"):
        return "unknown_mode"
    if attrs.get("external_heat_active") or attrs.get("external_heat_afterheat"):
        return "external_heat"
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
        self.excluded = None
        self.excluded_at = None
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
        self.unknown_at = None
        self.points = deque()
        self.pending = deque()
        self.last_time = None
        self.command = None

    def summary(self):
        result = {
            "steps": len(self.model._history[30]),
            "pending": bool(self.watch),
            "excluded": self.excluded,
            "interrupted": self.dropped,
            "unpaired": self.unpaired,
            "last": self.last,
        }
        for h, (n, total, ref) in self.scores.items():
            if n:
                result[h] = [n, round(total / n, 3), round(ref / n, 3)]
        return result

    def power(self, end):
        values = [x for t, x in self.points if end - _POWER_WINDOW < t <= end]
        return median(values) if values else None

    def tick(self, t, attrs, command, power, meter=None):
        if (
            self.last_time is not None
            and not 0 < t - self.last_time <= 60 * _MAX_TEMP_GAP_MINUTES
        ):
            self.interrupt()
        self.excluded = disturbance(attrs)
        if power and power[1] == 0:
            self.excluded = "stopped"
        if self.excluded:
            self.excluded_at = t
        if self.excluded or attrs.get("status") != "ok" or power is None:
            self.interrupt()
            return
        self.last_time = t
        advice = attrs.get("heatpump_advice") or {}
        room = bool(
            advice.get("space_heat_basis")
            and advice.get("reported", {}).get("auxiliary") == "off"
            and advice["reported"].get("compressor") == "on"
        )
        if not room:
            self.unknown_at = t
        stamp, kw = power
        if (
            (self.excluded_at is None or stamp > self.excluded_at)
            and stamp <= t
            and (not self.points or stamp > self.points[-1][0])
        ):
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
                None
                if "balance" in advice.get("invalid_measurement_time", ())
                else numeric(water.get("balance")),
            )
            if release:
                if start.kw is not None:
                    frozen = self.model.freeze(t - _POWER_WINDOW)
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
            if (
                self.unknown_at is not None
                and self.unknown_at > self.watch.start.time - _POWER_WINDOW
            ):
                self.watch.room_only = False
            self.watch.update(self, t, attrs, meter)


class Channel:
    """Track a single cumulative register on its own report clock."""

    def __init__(self):
        self.first = self.previous = None
        self.intervals = []
        self.valid = True

    def add(self, stamp, value):
        if self.previous is None:
            self.first = (stamp, value)
        else:
            before, old = self.previous
            if stamp < before or value < old or (stamp == before and value != old):
                self.valid = False
            if value > old:
                self.intervals.append((before, stamp, value - old))
        self.previous = (stamp, value)

    def covers(self, start, end):
        return (
            self.valid
            and self.first is not None
            and self.first[0] <= start + 300
            and self.previous[0] > end - 300
        )


class Recovery:
    def __init__(self, start, predictions, attrs):
        self.start = start
        self.predictions = predictions
        self.room_only = True
        self.slots = {}
        self.unit = attrs.get("current_price_unit")
        self.target = attrs.get("target_temperature")
        self.minimum = None
        self.channels = None
        self.cost_ok = bool(self.unit)

    def update(self, owner, t, a, meter):
        # A delayed poll can still carry reports inside the closing window.
        end = self.start.time + min(self.predictions) * 60
        readings = (
            ()
            if not meter
            else (meter,)
            if isinstance(meter[0], (float, int))
            else meter
        )
        slot = a.get("price_slot")
        price = numeric(a.get("current_price"))
        if slot and price is not None and self.unit == a.get("current_price_unit"):
            if self.slots.setdefault(slot, price) != price:
                self.cost_ok = False
        if t > end:
            self._sample(readings, end)
            self._finish(owner, end)
            if not self.predictions:
                return
        temp = numeric(a.get("indoor_temperature"))
        if temp is None or self.target != a.get("target_temperature"):
            owner.interrupt()
            return
        self.minimum = temp if self.minimum is None else min(self.minimum, temp)
        self._sample(readings, t)
        self._finish(owner, t)

    def _sample(self, readings, until):
        ids = {key for _, _, key in readings}
        if self.channels is None:
            self.channels = {key: Channel() for key in ids}
        if ids != self.channels.keys() or len(ids) != len(readings):
            self.channels.clear()
            return
        for stamp, value, key in readings:
            if self.start.time <= stamp <= until:
                self.channels[key].add(stamp, value)

    def _energy(self, owner, last, end, pred, h):
        channels = list(self.channels.values())
        if not channels or not all(c.covers(self.start.time, end) for c in channels):
            return
        energy = sum(c.previous[1] - c.first[1] for c in channels)
        spans = {(c.first[0], c.previous[0]) for c in channels}
        durations = [(stop - start) / 60 for start, stop in spans]
        last.update(
            kwh=round(energy, 3),
            duration=round(min(durations), 1),
            channels=len(channels),
        )
        if len(spans) > 1:
            last["duration_max"] = round(max(durations), 1)
        elif pred:
            hours = durations[0] / 60
            score = owner.scores[str(h) + "_kwh"]
            score[0] += 1
            score[1] += abs(pred.kw * hours - energy)
            score[2] += abs(self.start.kw * hours - energy)
            last.update(
                proxy=round(pred.kw * hours, 3),
                baseline=round(self.start.kw * hours, 3),
            )
        if self.cost_ok and self.unit.lower().endswith("/kwh"):
            low = high = 0.0
            slots = sorted(self.slots.items())
            for channel in channels:
                for start, stop, delta in channel.intervals:
                    prices = []
                    cursor = start
                    for (a, b), price in slots:
                        if a >= stop or b <= start:
                            continue
                        if max(a, start) != cursor:
                            return
                        cursor = min(stop, b)
                        prices.append(price)
                    if cursor != stop:
                        return
                    low += delta * min(prices)
                    high += delta * max(prices)
            last.update(
                cost=[round(low, 3), round(high, 3)], unit=self.unit.split("/")[0]
            )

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
            last["room_only"] = self.room_only
            self._energy(owner, last, end, pred, h)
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
    """Match the integration's channel ID, never a user-editable entity name."""
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    entry = registry.async_get(power)
    if (
        not entry
        or not entry.device_id
        or entry.platform
        in ("integration", "min_max", "template", "utility_meter", "group")
    ):
        return None
    source = hass.states.get(power)
    if not source or source.attributes.get("device_class") != "power":
        return None
    if len(entry.unique_id) <= 6 or not entry.unique_id.endswith(("-power", "_power")):
        return None
    candidate = registry.async_get_entity_id(
        "sensor", entry.platform, entry.unique_id[:-5] + "energy"
    )
    other = registry.async_get(candidate) if candidate else None
    if not other or (other.device_id, other.config_entry_id) != (
        entry.device_id,
        entry.config_entry_id,
    ):
        return None
    state = hass.states.get(candidate)
    if (
        state
        and state.attributes.get("device_class") == "energy"
        and state.attributes.get("state_class") in ("total", "total_increasing")
    ):
        return candidate
    return None


def power_sources(hass, power):
    from homeassistant.helpers import entity_registry as er

    entry = er.async_get(hass).async_get(power)
    sources = [power]
    if entry and entry.platform == "min_max":
        config = hass.config_entries.async_get_entry(entry.config_entry_id)
        if not config or config.domain != "min_max":
            return None
        params = {**config.data, **config.options}
        if params.get("type") != "sum":
            return None
        sources = er.async_validate_entity_ids(
            er.async_get(hass), params.get("entity_ids", [])
        )
        if not sources or power in sources or len(set(sources)) != len(sources):
            return None
    return sources


def meter_readings(hass, sources, now):
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    readings = []
    for source in sources:
        meter = paired_meter(hass, source)
        energy = _reading(hass, meter, {"wh": 0.001, "kwh": 1}, now)
        if not energy:
            return None
        readings.append((*energy, registry.async_get(meter).id))
    return readings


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


def _run_exclusion(state, now):
    """Off rules out operation. On never establishes compressor activity."""
    from datetime import datetime, timezone
    from .heatpump_advice import MAX_AGE_SECONDS, _measurement_time, report

    stamp = report(datetime.fromtimestamp(now, timezone.utc), state, allow_held=True)
    if not stamp or state.state not in ("on", "off"):
        return "unknown_mode"
    if (
        "measurement_time" in state.attributes
        and _measurement_time(state, stamp, now - MAX_AGE_SECONDS) is None
    ):
        return "unknown_mode"
    if state.state == "off":
        return "standby"
    # A prerequisite can start before the compressor. Do not select a
    # baseline from the input window spanning that transition.
    changed = state.last_changed
    if (
        not changed
        or changed.utcoffset() is None
        or changed.timestamp() > stamp.timestamp()
    ):
        return "unknown_mode"
    if changed.timestamp() > now - _POWER_WINDOW:
        return "starting"
    return None


def _update(controller, now):
    import hashlib
    import json
    from .const import HEATPUMP_POWER_ENTITY

    hass = controller.hass
    cfg = controller._entry_options()
    power = cfg.get(HEATPUMP_POWER_ENTITY)
    receiver = cfg.get("ohmigo_entity")
    if not power or not receiver or controller._temperature_unloaded:
        detach(controller)
        return
    a = controller._attributes
    if a.get("status") != "ok":
        detach(controller)
        return
    observations = cfg.get("heatpump_observations") or {}
    mapping = [
        power,
        receiver,
        cfg.get("heatpump_observations"),
        a.get("control_strategy", cfg.get("control_strategy")),
    ]
    sources = power_sources(hass, power)
    if not sources:
        detach(controller)
        return
    if sources != [power]:
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(hass)
        channels = []
        for source in sources:
            entry = registry.async_get(source)
            report = _reading(hass, source, {"w": 0.001, "kw": 1}, now)
            # A fresh sum cannot refresh a missing phase. Use last_reported,
            # including unchanged readings, within the same window as power().
            if (
                not entry
                or not report
                or report[0] <= now - _POWER_WINDOW
                or entry.platform in ("min_max", "group", "template")
            ):
                detach(controller)
                return
            channels.append(
                (entry.id, entry.platform, entry.unique_id, entry.device_id)
            )
        # Old aggregate stores have no verifiable composition. Leave them intact.
        mapping.append(sorted(channels))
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
        readings = meter_readings(hass, sources, now)
    except Exception:
        readings = None
    cycle = getattr(controller, "_temperature_cycle", None)
    coverage = cycle.coverage if cycle else {}
    sources = coverage.get("indoor_active")
    if coverage.get("indoor_coverage", "complete") != "complete":
        session.stop()
        m.excluded = "indoor_coverage"
        controller._response_summary = m.summary()
        return
    if getattr(session, "sources", sources) != sources:
        m.interrupt()
    session.sources = sources
    # A binary transition back to on can occur entirely between controller
    # ticks. Changes in a running compressor's Hz or % are not restarts.
    if observations.get("compressor"):
        comp = hass.states.get(observations["compressor"])
        if comp and comp.state == "on":
            changed = comp.last_changed.timestamp()
            if m.last_time is not None and changed > m.last_time:
                m.interrupt()
            if m.last_time is None and (
                m.excluded_at is None or changed > m.excluded_at
            ):
                # Even the first poll after a stop may carry a standby reading.
                m.excluded_at = changed
    m.tick(
        now,
        dict(
            a,
            price_slot=getattr(controller, "_response_price_slot", None),
            current_price=getattr(controller, "_current_price", None),
            run_exclusion=_run_exclusion(
                hass.states.get(observations["run_prerequisite"]), now
            )
            if observations.get("run_prerequisite")
            else None,
            auxiliary_configured=bool(observations.get("auxiliary")),
            space_configured=bool(observations.get("space_heating")),
            compressor_configured=bool(observations.get("compressor")),
            valve_heat_state=observations.get("valve_heat_state")
            if observations.get("valve")
            else None,
        ),
        value,
        _reading(hass, power, {"w": 0.001, "kw": 1}, now),
        readings,
    )
    session.save()
    controller._response_summary = m.summary()
