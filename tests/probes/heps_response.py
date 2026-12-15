"""Frozen temporal transfer test. Run with the same arguments as inverter_response."""

import gzip
import json
import sys
from collections import Counter
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).resolve().parents[i]) for i in (2, 1)]
    import ha_test_stubs  # noqa: F401

from custom_components.pumpsteer.power_response import (
    HORIZONS,
    PowerResponse,
    PumpState,
)
from probes.inverter_response import (
    History,
    day_interval,
    mae,
    number,
    step_starts,
    transition_starts,
)


def split(hist, zone):
    first = next(
        (t for t, a in hist.data["ctrl"] if a.get("control_strategy") == "heps"), None
    )
    if first is None:
        raise ValueError("No explicitly labelled HEPS history")
    return (
        datetime.fromtimestamp(first, zone)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )


def snapshot(hist, t, before):
    flow = number(hist.at("flow", before))
    target = number(hist.at("setpoint", before))
    gap = None if None in (target, flow) else target - flow
    return PumpState(t, hist.power(before), gap, number(hist.at("gm", before)))


def outcome(hist, t, h):
    end = t + h * 60
    if (
        hist.restarted(t, end)
        or not hist.times.get("power")
        or hist.times["power"][-1] < end
    ):
        return None
    value = hist.power(end)
    return PumpState(end, value) if value is not None else None


def prefix(hist, cut):
    yield ["runs", [[t] for t in hist.runs if t < cut]]
    for key in (
        "ctrl",
        "power",
        "comp",
        "aux",
        "valve",
        "defrost",
        "flow",
        "setpoint",
        "gm",
        "command",
    ):
        for t, v in hist.data.get(key, ()):
            if t >= cut:
                break
            yield key, t, v


def train(hist, cut, *, meter_only=False):
    hist = History(prefix(hist, cut))
    observer = PowerResponse()
    counts = Counter()
    for t, before, _, _ in step_starts(hist, meter_only=meter_only):
        if t >= cut:
            break
        state = (
            PumpState(t, hist.power(before))
            if meter_only
            else snapshot(hist, t, before)
        )
        for h in HORIZONS:
            if t + h * 60 >= cut:
                continue
            result = outcome(hist, t, h)
            if result and observer.observe_step(state, result):
                counts[h] += 1
    return observer.freeze(cut), counts


def opportunities(hist, cut, counts):
    for t, last, ctrl in transition_starts(hist):
        if t < cut or any(c.get("control_strategy") != "heps" for c in (last, ctrl)):
            continue
        phase = hist.phase(t)
        counts["release", phase] += 1
        if phase == "heating":
            yield "release", t, t
    for t, before, _, _ in step_starts(hist):
        if (
            t >= cut
            and (hist.at("ctrl", before) or {}).get("control_strategy") == "heps"
        ):
            counts["steps", "heating"] += 1
            yield "steps", t, before


def score(hist, observer, meter, cut, zone, counts, *, since=None):
    next_window = {}
    first = max(cut, since if since is not None else cut)
    for group, t, before in opportunities(hist, first + 300, counts):
        state = snapshot(hist, t, before)
        if state.kw is None:
            counts[group, "missing_start_power"] += 1
            continue
        for h in HORIZONS:
            # No future sample, mode or command enters these forecasts.
            full = observer.predict(state, h)
            hyd = observer.predict(replace(state, deficit=None), h)
            level = observer.predict(PumpState(t, state.kw), h)
            blind = meter.predict(PumpState(t, state.kw), h)
            if full is None or full.last_outcome >= cut or len(full.features) != 3:
                counts[group, h, "no_full_match"] += 1
                continue
            # Select non-overlapping intervals *before* checking endpoint availability.
            isolated = t - 300 >= next_window.get((group, h), first)
            if isolated:
                next_window[group, h] = t + h * 60
            if blind is None or blind.last_outcome >= cut:
                counts[group, h, "missing_meter_reference"] += 1
                continue
            result = outcome(hist, t, h)
            if result is None:
                counts[group, h, "missing_end"] += 1
                continue
            yield dict(
                group=group,
                isolated=isolated,
                day=datetime.fromtimestamp(t, zone).date().isoformat(),
                h=h,
                delta=result.kw - state.kw,
                meter=blind.kw - state.kw,
                level=level.kw - state.kw,
                hydraulic=hyd.kw - state.kw,
                state=full.kw - state.kw,
                matched=full.matched,
                continuous=hist.heating_window(t, result.time),
            )


def report(rows):
    if not rows:
        return
    days = {r["day"] for r in rows}

    def diff(r):
        return abs(r["delta"] - r["state"]) - abs(r["delta"])

    loo = (
        [mean(diff(r) for r in rows if r["day"] != day) for day in days]
        if len(days) > 1
        else []
    )
    print(
        len(rows),
        len(days),
        *[mae(rows, k) for k in ("zero", "meter", "level", "hydraulic", "state")],
        round(mean(r["delta"] - r["state"] for r in rows), 4),
        sum(diff(r) < 0 for r in rows),
        day_interval(rows, "state", "zero"),
        [round(x, 4) for x in (min(loo), max(loo))] if loo else None,
        median(r["matched"] for r in rows),
    )


def main():
    zone = ZoneInfo(sys.argv[2])
    with gzip.open(sys.argv[1]) as f:
        hist = History(map(json.loads, f))
    cut = split(hist, zone)
    observer, sizes = train(hist, cut)
    meter, meter_sizes = train(hist, cut, meter_only=True)
    print("Meter only training", meter_sizes)
    counts = Counter()
    since = None
    if len(sys.argv) > 3:
        since = datetime.fromisoformat(sys.argv[3])
        if since.tzinfo is None:
            raise ValueError("Use an explicit UTC offset for the validation start")
        print("Validation windows from", since)
        since = since.timestamp()
    results = list(score(hist, observer, meter, cut, zone, counts, since=since))
    print("Training ends before", datetime.fromtimestamp(cut, zone), sizes)
    print("Coverage", counts)
    if not results:
        print("No paired validation outcomes")
        return
    print(
        "N days MAE(unchanged,meter,level,hydraulic,state) signed(actual-forecast) wins CI(state-unchanged) leave-day-out range median peers"
    )
    for group in ("release", "steps"):
        for h in HORIZONS:
            rows = [r for r in results if r["group"] == group and r["h"] == h]
            print(group, h)
            report(rows)
            print("non-overlapping")
            report([r for r in rows if r["isolated"]])
            print("continued heating")
            report([r for r in rows if r["continuous"]])
            for day in sorted({r["day"] for r in rows}):
                print(day, end=" ")
                report([r for r in rows if r["day"] == day])


if __name__ == "__main__":
    main()
