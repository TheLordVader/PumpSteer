"""Offline only. Replay an ordered Recorder extract without touching HA storage."""

import gzip
import json
import math
import sys
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median, mean
from random import Random
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    sys.path[:0] = [
        str(Path(__file__).resolve().parents[2]),
        str(Path(__file__).resolve().parents[1]),
    ]
    import ha_test_stubs  # noqa: F401

from custom_components.pumpsteer.thermal_model import (
    ThermalModel,
    THERMAL_SHADOW_HORIZONS,
    THERMAL_SHADOW_TOLERANCE_MINUTES,
    _MAX_TEMP_GAP_MINUTES,
    _SOLAR_REJECT_WM2,
    _HP_ACTIVE_KW_THRESHOLD,
)


def number(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


class History:
    def __init__(self, rows):
        self.data = defaultdict(list)
        self.runs = []
        for row in rows:
            if row[0] == "runs":
                self.runs = [float(t) for (t,) in row[1]]
                continue
            key, t, value = row
            self.data[key].append((t, value))
        self.times = {k: [t for t, _ in v] for k, v in self.data.items()}
        for times in [self.runs, *self.times.values()]:
            if times != sorted(times):
                raise ValueError("unsorted observations")

    def index(self, k, t):
        return bisect_right(self.times.get(k, ()), t)

    def at(self, k, t):
        n = self.index(k, t)
        return self.data[k][n - 1][1] if n else None

    def between(self, k, start, end):
        return self.data[k][self.index(k, start) : self.index(k, end)]

    def restarted(self, start, end):
        return bisect_right(self.runs, end) > bisect_right(self.runs, start)

    def power(self, t):
        reports = [number(v) for _, v in self.between("power", t - 300, t)]
        return median(reports) if reports and None not in reports else None

    def phase(self, t):
        if self.at("defrost", t) == "on":
            return "defrost"
        if self.at("valve", t) == "on":
            return "dhw"
        aux = number(self.at("aux", t))
        if aux is not None and aux > 0:
            return "aux"
        if (
            ("defrost" in self.data and self.at("defrost", t) != "off")
            or aux != 0
            or self.at("valve", t) != "off"
        ):
            return "unknown"
        compressor = self.at("comp", t)
        if compressor not in ("on", "off"):
            return "unknown"
        power = self.power(t)
        if power is not None and (power >= _HP_ACTIVE_KW_THRESHOLD) != (
            compressor == "on"
        ):
            return "conflict"
        return "heating" if compressor == "on" else "idle"

    def heating_window(self, a, b):
        if self.restarted(a, b):
            return False
        for k, required in (
            ("comp", "on"),
            ("valve", "off"),
            ("aux", 0),
            ("defrost", "off"),
        ):
            if k == "defrost" and k not in self.data:
                continue
            states = [self.at(k, a), *[v for _, v in self.between(k, a, b)]]
            if any((number(v) if k == "aux" else v) != required for v in states):
                return False
        return True


def starts(history):
    """Only the first stable instant, even when later reports would look better."""
    issued = False
    for t, a in history.data["ctrl"]:
        if a.get("mode") != "braking":
            issued = False
        elif not issued and a.get("thermal_learning_reason") == "active":
            yield t, a
            issued = True


def interruption(hist, start, a, end):
    if hist.restarted(start, end):
        return "restart"
    last = start
    for t, r in [(start, a), *hist.between("ctrl", start, end)]:
        if t - last > _MAX_TEMP_GAP_MINUTES * 60:
            return "gap"
        if (
            r.get("status") != "ok"
            or number(r.get("indoor_temperature")) is None
            or number(r.get("outdoor_temperature")) is None
        ):
            return "sensor"
        if (
            not r.get("sources")
            or len(r["sources"]) < 3
            or r["sources"][1] != "complete"
            or r["sources"] != a["sources"]
        ):
            return "source"
        if r.get("target_temperature") != a.get("target_temperature"):
            return "target"
        if r.get("external_heat_active") or r.get("external_heat_afterheat"):
            return "external"
        if (number(r.get("heps_solar_wm2_now")) or 0) >= _SOLAR_REJECT_WM2:
            return "sun"
        last = t
    if end - last > _MAX_TEMP_GAP_MINUTES * 60:
        return "gap"
    return None


def thermal(hist, *, irregular=False):
    skips = Counter()
    for start, a in starts(hist):
        model = ThermalModel()
        if a.get("thermal_k_valid") and number(a.get("thermal_k")) is not None:
            model.restore_k(float(a["thermal_k"]))
        phase = hist.phase(start)
        indoor = number(a.get("indoor_temperature"))
        outdoor = number(a.get("outdoor_temperature"))
        for h in THERMAL_SHADOW_HORIZONS:
            due = start + h * 60
            if not model.is_valid or indoor is None or outdoor is None:
                skips[h, "missing_input"] += 1
                continue
            drop = model.predict_drop(indoor, outdoor, h)
            # A change in the published weighted sensor is a separate Recorder
            # observation. A controller poll with the same held value is not.
            end = due + THERMAL_SHADOW_TOLERANCE_MINUTES * 60
            if irregular:
                # A separate event-time score, not a wider acceptance window.
                end = math.nextafter(due + 3600, -math.inf)
            outcome = next(
                (
                    (t, number(v))
                    for t, v in hist.between(
                        "inside", math.nextafter(due, -math.inf), end
                    )
                    if number(v) is not None
                ),
                None,
            )
            err = interruption(hist, start, a, outcome[0] if outcome else end)
            if err:
                skips[h, err] += 1
                continue
            if outcome is None:
                skips[
                    h,
                    "held"
                    if number(hist.at("inside", end)) is not None
                    else "no_report",
                ] += 1
                continue
            t, value = outcome
            if irregular:
                drop = model.predict_drop(indoor, outdoor, (t - start) / 60)
            segment = hist.between("ctrl", start, t)
            release = next(
                ((ts, r) for ts, r in segment if r.get("mode") != "braking"), None
            )
            floor = number(a.get("comfort_floor_c"))
            yield dict(
                start=start,
                end=t,
                h=h,
                phase=phase,
                strategy=a.get("control_strategy", "legacy"),
                delta=indoor - value,
                reference=drop,
                release=release is not None,
                duration=(release[0] - start) / 60 if release else None,
                elapsed=(t - start) / 60,
                comfort_release=any(
                    r.get("thermal_learning_reason") == "comfort_floor"
                    or r.get("heps_reason") == "comfort_floor"
                    for _, r in segment
                ),
                target_miss=max(0, a["target_temperature"] - value),
                floor=value - floor if floor is not None else None,
                continuous=hist.heating_window(start, t),
                monitored=a.get("external_heat_active") is not None
                and a.get("heps_solar_wm2_now") is not None,
            )
    print("Thermal exclusions", sorted(skips.items()))


def response_delays(hist, t, old, new):
    """Report times, not compressor lag. Stop at a superseding command."""
    before = math.nextafter(t, -math.inf)
    end = t + 300
    for ts, val in hist.between("command", t, end):
        if number(val) != new:
            end = math.nextafter(ts, -math.inf)
            break

    def delay(key, start, predicate):
        for ts, val in hist.between(key, start, end):
            x = number(val)
            if x is None or hist.restarted(t, ts):
                break
            if predicate(x):
                return ts - t
        return None

    oh = delay("oh", before, lambda x: x == new)
    direction = 1 if new > old else -1
    base = number(hist.at("received", before))
    target = number(hist.at("setpoint", before))
    if (
        base is None
        or abs(base - old) > 0.3
        or direction * (base - (new + old) / 2) >= 0
    ):
        return oh, None, None
    pump = delay("received", before, lambda x: direction * (x - (new + old) / 2) >= 0)
    if pump is None or target is None:
        return oh, pump, None
    movement = delay(
        "setpoint",
        math.nextafter(t + pump, -math.inf),
        lambda x: direction * (x - target) < -0.09,
    )
    return oh, pump, movement


def transition_starts(hist, *, preheat=False):
    """One forecast per observed transition. No future step required."""
    for (prev, last), (t, ctrl) in zip(hist.data["ctrl"], hist.data["ctrl"][1:]):
        previous = last.get("mode")
        if preheat:
            if (
                previous not in ("normal", "braking", "brake_hold")
                or ctrl.get("mode") != "preheating"
            ):
                continue
        elif previous not in ("braking", "brake_hold") or ctrl.get("mode") != "normal":
            continue
        if (
            t - prev > _MAX_TEMP_GAP_MINUTES * 60
            or hist.restarted(prev, t)
            or ctrl.get("status") != "ok"
        ):
            continue
        yield t, last, ctrl


def transitions(hist, *, preheat=False):
    for t, _, ctrl in transition_starts(hist, preheat=preheat):
        if hist.phase(t) != "heating":
            continue
        for row in power_outcomes(hist, t, t):
            yield dict(row, strategy=ctrl.get("control_strategy"))


def power_outcomes(hist, t, before):
    power = hist.power(before)
    if power is None:
        return
    flow = number(hist.at("flow", before))
    target = number(hist.at("setpoint", before))
    gap = target - flow if None not in (flow, target) else None
    for h in (5, 15, 30, 45):
        end = t + h * 60
        if hist.restarted(t, end):
            continue
        result = hist.power(end)
        if result is None or hist.times["power"][-1] < end:
            continue
        yield dict(
            start=t,
            end=end,
            h=h,
            delta=result - power,
            gm=number(hist.at("gm", before)),
            before=power,
            gap=gap,
            heating=hist.heating_window(t, end),
        )


def step_starts(hist, *, meter_only=False):
    for (prev, old), (t, new) in zip(hist.data["command"], hist.data["command"][1:]):
        old, new = number(old), number(new)
        if (
            old is None
            or new is None
            or abs(new - old) < 0.5
            or hist.restarted(prev, t)
        ):
            continue
        before = math.nextafter(t, -math.inf)
        if not meter_only and (
            hist.phase(before) != "heating" or not hist.heating_window(t - 600, before)
        ):
            continue
        power = hist.power(before)
        if power is None:
            continue
        yield t, before, old, new


def steps(hist):
    """Positive demand means a lower virtual outdoor temperature."""
    delays = []
    for t, before, old, new in step_starts(hist):
        delays.append(response_delays(hist, t, old, new))
        direction = 1 if new < old else -1
        ctrl = hist.at("ctrl", before) or {}
        mode = ctrl.get("mode")
        if (
            mode == "normal"
            and not hist.restarted(t - 2700, before)
            and any(
                x.get("mode") == "braking"
                for _, x in hist.between("ctrl", t - 2700, before)
            )
        ):
            mode = "after_brake"
        for row in power_outcomes(hist, t, before):
            unchanged = all(
                number(v) == new for _, v in hist.between("command", t, row["end"])
            )
            yield dict(
                row,
                direction=direction,
                command=old - new,
                mode=mode,
                strategy=ctrl.get("control_strategy"),
                held=unchanged and row["heating"],
                quiet=not hist.between(
                    "command", t - 600, math.nextafter(t, -math.inf)
                ),
            )

    print("qualified steps", len(delays))
    for name, values in zip(("Ohmigo", "pump", "supply target"), zip(*delays)):
        known = [x for x in values if x is not None]
        print(name, len(known), round(median(known), 2) if known else None)


def learn(rows, zone, thermal_mode=False):
    """Expanding chronological day folds. No post-start availability used as a feature."""
    archive = defaultdict(list)
    for r in rows:
        day = datetime.fromtimestamp(r["start"], zone).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        key = (
            (r["h"], r["strategy"], r["phase"])
            if thermal_mode
            else (r["h"], r["direction"])
        )
        train = [p for p in archive[key] if p["end"] < day.timestamp()]
        archive[key].append(r)
        if not train:
            continue
        prediction = median(p["delta"] - p.get("reference", 0) for p in train) + r.get(
            "reference", 0
        )
        result = dict(r, day=day.date().isoformat(), pred=prediction, n=len(train))
        yield result


def mae(rows, key):
    return (
        round(mean(abs(r["delta"] - r.get(key, 0)) for r in rows), 4) if rows else None
    )


def similar(train, row, fields):
    """Match pre-command state by empirical ranks. No absolute sensor scale."""
    comparable = [p for p in train if all(p[f] is not None for f in fields)]
    if not comparable or any(row[f] is None for f in fields):
        return None
    distance = [0] * len(comparable)
    for field in fields:
        values = sorted(p[field] for p in comparable)
        rank = bisect_right(values, row[field])
        for i, p in enumerate(comparable):
            distance[i] += abs(bisect_right(values, p[field]) - rank)
    # Include ties rather than using observation order to break them.
    cutoff = sorted(distance)[math.isqrt(len(comparable)) - 1]
    return median(
        p["delta"] for d, p in zip(distance, comparable, strict=True) if d <= cutoff
    )


def power_predictions(rows, zone, *, archive=None):
    by_horizon = defaultdict(list)
    if archive is not None:
        for record in archive:
            by_horizon[record["h"]].append(record)
    for r in rows:
        day = datetime.fromtimestamp(r["start"], zone).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        past = [p for p in by_horizon[r["h"]] if p["end"] < day.timestamp()]
        if archive is None:
            by_horizon[r["h"]].append(r)
        if not past:
            continue
        state = ("before", "gap", "gm")
        yield dict(
            r,
            day=day.date().isoformat(),
            level=similar(past, r, ("before",)),
            hydraulic=similar(past, r, ("before", "gap")),
            state=similar(past, r, state),
            with_command=similar(past, r, (*state, "command"))
            if "command" in r
            else None,
        )


def day_interval(rows, first, second):
    blocks = defaultdict(list)
    for r in rows:
        blocks[r["day"]].append(
            abs(r["delta"] - r.get(first, 0)) - abs(r["delta"] - r.get(second, 0))
        )
    if len(blocks) < 2:
        return None
    data = [(sum(b), len(b)) for b in blocks.values()]
    rng = Random(7)
    values = []
    for _ in range(1000):
        sample = rng.choices(data, k=len(data))
        values.append(sum(s for s, n in sample) / sum(n for s, n in sample))
    values.sort()
    return [round(values[i], 4) for i in [24, 974]]


def main():
    zone = ZoneInfo(sys.argv[2])
    with gzip.open(sys.argv[1]) as f:
        hist = History(map(json.loads, f))
    print(
        "Stable starts",
        Counter((a.get("control_strategy"), hist.phase(t)) for t, a in starts(hist)),
    )
    for irregular in (False, True):
        print("event-time" if irregular else "strict")
        observed = list(thermal(hist, irregular=irregular))
        scores = list(
            learn((r for r in observed if r["phase"] == "heating"), zone, True)
        )
        for h in THERMAL_SHADOW_HORIZONS:
            rows = [r for r in observed if r["h"] == h]
            pairs = [r for r in scores if r["h"] == h]
            print(
                "Thermal",
                h,
                len(rows),
                mae(rows, "zero"),
                mae(rows, "reference"),
                "paired",
                len(pairs),
                mae(pairs, "zero"),
                mae(pairs, "reference"),
                mae(pairs, "pred"),
                day_interval(pairs, "pred", "zero"),
            )
            print("temperature pairs by ISO week (n, unchanged, K, corrected)")
            for week in sorted(
                {datetime.fromisoformat(r["day"]).isocalendar()[:2] for r in pairs}
            ):
                group = [
                    r
                    for r in pairs
                    if datetime.fromisoformat(r["day"]).isocalendar()[:2] == week
                ]
                print(
                    week,
                    len(group),
                    *[mae(group, k) for k in ("zero", "reference", "pred")],
                )
            durations = [r["duration"] for r in rows if r["release"]]
            print("median release in minutes", median(durations) if durations else None)
            if rows:
                print(
                    "elapsed, bias, target miss, floor missing, min margin, early release, comfort release, continuous, monitored",
                    round(median(r["elapsed"] for r in rows), 2),
                    round(mean(r["delta"] - r["reference"] for r in rows), 4),
                    round(mean(r["target_miss"] for r in rows), 3),
                    sum(r["floor"] is None for r in rows),
                    min(
                        (r["floor"] for r in rows if r["floor"] is not None),
                        default=None,
                    ),
                    *[
                        sum(r[k] for r in rows)
                        for k in (
                            "release",
                            "comfort_release",
                            "continuous",
                            "monitored",
                        )
                    ],
                )
            print(
                "pairs by strategy and phase",
                Counter((r["strategy"], r["phase"]) for r in pairs),
            )
    power = list(steps(hist))
    print(
        "Transition h, n, days, unchanged, hydraulic, state, state-zero CI, median kW change, HEPS"
    )
    for mode in ("release", "preheat_start"):
        events = list(transitions(hist, preheat=mode == "preheat_start"))
        print(mode, "coverage", Counter(r["h"] for r in events))
        for name, archive in (("own", None), ("steps", power)):
            predictions = list(power_predictions(events, zone, archive=archive))
            for h in (5, 15, 30, 45):
                group = [
                    r for r in predictions if r["h"] == h and r["state"] is not None
                ]
                print(
                    mode,
                    name,
                    h,
                    len(group),
                    len({r["day"] for r in group}),
                    *[mae(group, k) for k in ("zero", "hydraulic", "state")],
                    day_interval(group, "state", "zero"),
                    round(median(r["delta"] for r in group), 4) if group else None,
                    sum(r["strategy"] == "heps" for r in group),
                )
    basic = {(r["start"], r["h"]): r for r in learn(power, zone)}
    scores = []
    for row in power_predictions(power, zone):
        prior = basic.get((row["start"], row["h"]))
        if prior and row["with_command"] is not None:
            scores.append(dict(row, pred=prior["pred"]))
    print("power raw coverage", Counter(r["h"] for r in power))
    print(
        "h, group, n, days, unchanged, direction, level, hydraulic, state, with_command, command-state CI, state-zero CI, median kW change, share aligned, HEPS count"
    )
    for h in (5, 15, 30, 45):
        rows = [r for r in scores if r["h"] == h]
        for label, group in [
            ("all", rows),
            ("preheat", [r for r in rows if r["mode"] == "preheating"]),
            ("after_brake", [r for r in rows if r["mode"] == "after_brake"]),
            ("heps", [r for r in rows if r["strategy"] == "heps"]),
            ("continuous", [r for r in rows if r["heating"]]),
            ("held", [r for r in rows if r["held"]]),
            ("quiet_held", [r for r in rows if r["quiet"] and r["held"]]),
            ("held_up", [r for r in rows if r["held"] and r["direction"] == 1]),
            ("held_down", [r for r in rows if r["held"] and r["direction"] == -1]),
            ("up", [r for r in rows if r["direction"] == 1]),
            ("down", [r for r in rows if r["direction"] == -1]),
        ]:
            print(
                h,
                label,
                len(group),
                len({r["day"] for r in group}),
                *[
                    mae(group, k)
                    for k in (
                        "zero",
                        "pred",
                        "level",
                        "hydraulic",
                        "state",
                        "with_command",
                    )
                ],
                day_interval(group, "with_command", "state"),
                day_interval(group, "state", "zero"),
                round(median(r["delta"] for r in group), 3) if group else None,
                round(mean(r["delta"] * r["direction"] > 0 for r in group), 3)
                if group
                else None,
                sum(r["strategy"] == "heps" for r in group),
            )
        for week in sorted(
            {datetime.fromisoformat(r["day"]).isocalendar()[:2] for r in rows}
        ):
            group = [
                r
                for r in rows
                if datetime.fromisoformat(r["day"]).isocalendar()[:2] == week
            ]
            print(
                h,
                week,
                len(group),
                *[mae(group, k) for k in ("zero", "state", "with_command")],
            )


if __name__ == "__main__":
    main()
