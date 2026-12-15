"""Frozen pre-HEPS training. Evaluate complete windows on paired HEPS outcomes."""

import gzip
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).resolve().parents[i]) for i in (2, 1)]
    import ha_test_stubs  # noqa: F401

from custom_components.pumpsteer.power_response import (
    HORIZONS,
    PumpState,
    PowerResponse,
)
from probes.heps_response import (
    History,
    opportunities,
    outcome,
    prefix,
    snapshot,
    split,
    step_starts,
    train,
)
from probes.inverter_response import mae, day_interval


def window(hist, t, h):
    """Return a measured profile summary or the first missing-bin reason."""
    points = []
    for minutes in range(5, h + 1, 5):
        reading = outcome(hist, t, minutes)
        end = t + minutes * 60
        if reading is None:
            if hist.restarted(t, end):
                return None, "restart"
            if not hist.times.get("power") or hist.times["power"][-1] < end:
                return None, "truncated"
            return None, "invalid" if hist.between(
                "power", end - 300, end
            ) else "no_report"
        if reading.kw < 0:
            return None, "invalid"
        points.append(reading.kw)
    return PumpState(t + h * 60, mean(points)), None


def fit(hist, cut, meter_only=False):
    past = History(prefix(hist, cut))
    model = PowerResponse()
    counts = Counter()
    for t, before, _, _ in step_starts(past, meter_only=meter_only):
        start = (
            PumpState(t, past.power(before))
            if meter_only
            else snapshot(past, t, before)
        )
        for h in HORIZONS:
            if t + h * 60 >= cut:
                continue
            observed, _ = window(past, t, h)
            if observed and model.observe_step(start, observed):
                counts[h] += 1
    return model, counts


def validate(hist, zone, since):
    cut = split(hist, zone)
    full, n = fit(hist, cut)
    meter, m = fit(hist, cut, True)
    endpoint, _ = train(hist, cut)
    print("training full/meter", n, m)
    counts = Counter()
    first = max(cut, since)
    next_start = {}
    for group, t, before in opportunities(hist, first + 300, counts):
        state = snapshot(hist, t, before)
        if state.kw is None:
            counts[group, "missing_start"] += 1
            continue
        for h in HORIZONS:
            if t - 300 < next_start.get((group, h), first):
                counts[group, h, "overlap"] += 1
                continue
            next_start[group, h] = t + 60 * h
            f = full.predict(state, h)
            b = meter.predict(PumpState(t, state.kw), h)
            e = endpoint.predict(state, h)
            if any(p is None or p.last_outcome >= cut for p in (f, b, e)):
                counts[group, h, "no_forecast"] += 1
                continue
            actual, reason = window(hist, t, h)
            if actual is None:
                counts[group, h, reason] += 1
                continue
            yield dict(
                group=group,
                h=h,
                day=datetime.fromtimestamp(t, zone).date().isoformat(),
                delta=actual.kw - state.kw,
                model=f.kw - state.kw,
                meter=b.kw - state.kw,
                endpoint=e.kw - state.kw,
            )
    print("coverage", counts)


def main():
    zone = ZoneInfo(sys.argv[2])
    since = 0
    if len(sys.argv) > 3:
        dt = datetime.fromisoformat(sys.argv[3])
        if dt.tzinfo is None:
            raise ValueError("Require explicit UTC offset")
        since = dt.timestamp()
    with gzip.open(sys.argv[1]) as f:
        hist = History(map(json.loads, f))
    results = list(validate(hist, zone, since))
    print(
        "group min n days MAE(unchanged, endpoint as mean, meter, full) bias(actual-full) wins day CI"
    )
    for group in ("release", "steps"):
        for h in HORIZONS:
            rows = [r for r in results if r["group"] == group and r["h"] == h]
            if not rows:
                print(group, h, 0)
                continue
            print(
                group,
                h,
                len(rows),
                len({r["day"] for r in rows}),
                *[mae(rows, key) for key in ("zero", "endpoint", "meter", "model")],
                round(mean(r["delta"] - r["model"] for r in rows), 4),
                sum(abs(r["delta"] - r["model"]) < abs(r["delta"]) for r in rows),
                day_interval(rows, "model", "zero"),
            )


if __name__ == "__main__":
    main()
