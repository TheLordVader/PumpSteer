"""Private Recorder replay. Measured energy and price range, no avoided-cost claims."""

import gzip
from bisect import bisect_left
import json
import sys
from collections import Counter
from itertools import groupby
from pathlib import Path
from statistics import median, mean
from zoneinfo import ZoneInfo
from datetime import datetime

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).resolve().parents[i]) for i in (2, 1)]
    import ha_test_stubs  # noqa: F401

from probes.heps_response import split, train, snapshot, opportunities
from probes.inverter_response import History, number, _MAX_TEMP_GAP_MINUTES

MODES = {"preheating", "pre_braking", "braking", "brake_hold"}


def streams(history, meter):
    with gzip.open(history) as f:
        for line in f:
            r = json.loads(line)
            if r[0] in (
                "runs",
                "ctrl",
                "power",
                "flow",
                "setpoint",
                "gm",
                "valve",
                "comp",
                "aux",
                "command",
            ):
                yield r
    with gzip.open(meter) as f:
        for line in f:
            key, t, v, unit = json.loads(line)
            expected = {"meter": "kWh", "price": "SEK/kWh"}[key]
            if unit != expected and number(v) is not None:
                v = None
            yield key, t, v


def purchase(hist, a, b):
    """Same first reading at or after a shared boundary. Never apportion a meter delta."""
    i, j = (bisect_left(hist.times.get("meter", ()), t) for t in (a, b))
    rows = hist.data["meter"][i : j + 1]
    if j >= len(hist.data["meter"]) or i >= j or hist.restarted(a, rows[-1][0]):
        return None
    energy = low = high = 0
    for (t, v), (end, w) in zip(rows, rows[1:]):
        x, y = number(v), number(w)
        if x is None or y is None or y < x:
            return None
        prices = [
            number(hist.at("price", t)),
            *[number(p) for _, p in hist.between("price", t, end)],
        ]
        if None in prices:
            return None
        energy += y - x
        low += (y - x) * min(prices)
        high += (y - x) * max(prices)
    return (
        energy,
        low,
        high,
        (rows[-1][0] - rows[0][0]) / 3600,
        max(rows[0][0] - a, rows[-1][0] - b),
    )


def cycles(hist, minutes, counts):
    rows = hist.data["ctrl"]
    for active, group in groupby(
        range(len(rows)), lambda i: rows[i][1].get("mode") in MODES
    ):
        if not active:
            continue
        ids = list(group)
        i, j = ids[0], ids[-1] + 1
        modes = [rows[k][1]["mode"] for k in ids]
        if "braking" not in modes:
            continue
        label = "heps" if rows[i][1].get("control_strategy") == "heps" else "earlier"
        if (
            not i
            or j == len(rows)
            or any(rows[k][1].get("mode") != "normal" for k in (i - 1, j))
        ):
            counts[label, "broken_boundary"] += 1
            continue
        a, release = rows[i][0], rows[j][0]
        end = release + 60 * (minutes if minutes is not None else 90)
        if minutes is None:
            # Secondary stopping rule. Do not select a convenient earlier crossing.
            target = number(rows[i][1].get("indoor_temperature"))
            k = bisect_left(hist.times["ctrl"], end)
            while k < len(rows):
                moment, current = rows[k]
                value = number(current.get("indoor_temperature"))
                if (
                    current.get("mode") != "normal"
                    or value is None
                    or target is None
                    or value >= target
                ):
                    break
                k += 1
            if k == len(rows):
                counts[label, "censored_at_end"] += 1
                continue
            end = rows[k][0]
        if rows[-1][0] < end:
            counts[label, "truncated"] += 1
            continue
        if any(
            c.get("mode") != "normal" for _, c in hist.between("ctrl", release, end)
        ):
            counts[label, "interrupted"] += 1
            continue
        episode = rows[i : hist.index("ctrl", end)]
        start = rows[i][1]
        previous = rows[i - 1][0]
        valid = not hist.restarted(previous, end)
        temps = []
        for t, c in episode:
            temp = number(c.get("indoor_temperature"))
            if (
                t - previous > _MAX_TEMP_GAP_MINUTES * 60
                or c.get("status") != "ok"
                or temp is None
                or not c.get("sources")
                or c["sources"][1] != "complete"
                or any(
                    c.get(k) != start.get(k)
                    for k in (
                        "sources",
                        "control_strategy",
                        "target_temperature",
                    )
                )
            ):
                valid = False
                break
            previous = t
            temps.append(temp)
        if not valid or end - previous > _MAX_TEMP_GAP_MINUTES * 60:
            counts[label, "context"] += 1
            continue
        before = purchase(hist, a, release)
        after = purchase(hist, release, end)
        if before is None or after is None:
            counts[label, "meter_or_price"] += 1
            continue
        counts[label, "complete"] += 1
        margins = [
            c["indoor_temperature"] - number(c.get("comfort_floor_c"))
            for _, c in episode
            if number(c.get("comfort_floor_c")) is not None
        ]
        first_brake = rows[i + modes.index("braking")][0]
        pre = purchase(hist, a, first_brake) if first_brake > a else (0, 0, 0, 0)
        if pre is None:
            pre = (None, None, None, None)
        yield dict(
            label=label,
            preheat="preheating" in modes,
            start=release,
            minutes=(release - a) / 60,
            recovery_minutes=(end - release) / 60,
            before=before[0],
            after=after[0],
            low=before[1] + after[1],
            high=before[2] + after[2],
            after_low=after[1],
            after_high=after[2],
            time=datetime.fromtimestamp(
                release, ZoneInfo("Europe/Stockholm")
            ).isoformat(timespec="minutes"),
            lag=max(before[-1], after[-1]),
            margin=min(margins, default=None),
            floor_complete=len(margins) == len(episode),
            pre=pre[0],
            minimum=min(temps),
            change=temps[-1] - temps[0],
            target=min(temps) - start["target_temperature"],
            external=any(
                c.get("external_heat_active") or c.get("external_heat_afterheat")
                for _, c in episode
            ),
        )


def energy_proxy(hist):
    cut = split(hist, ZoneInfo("Europe/Stockholm"))
    frozen, _ = train(hist, cut)
    for h in (30, 45):
        errors = []
        for group, t, before in opportunities(hist, cut + 300, Counter()):
            if group != "release":
                continue
            start = snapshot(hist, t, before)
            pred = frozen.predict(start, h)
            if pred is None:
                continue
            measured = purchase(hist, t, t + 60 * h)
            if measured:
                energy, _, _, hours, _ = measured
                errors.append(
                    (abs(start.kw * hours - energy), abs(pred.kw * hours - energy))
                )
        print(
            "constant kW proxy, min n MAE kWh unchanged, forecast",
            h,
            len(errors),
            *[round(mean(col), 4) for col in zip(*errors)],
            "wins",
            sum(b < a for a, b in errors),
            "worst",
            max((round(b, 4) for a, b in errors), default=None),
        )


def main():
    hist = History(streams(*sys.argv[1:]))
    energy_proxy(hist)
    for h in (45, 90, None):
        counts = Counter()
        rows = list(cycles(hist, h, counts))
        print(h, counts)
        for label in ("earlier", "heps"):
            group = [r for r in rows if r["label"] == label]
            if group:
                print(
                    label,
                    len(group),
                    "preheat",
                    sum(r["preheat"] for r in group),
                    {
                        k: round(sum(r[k] for r in group), 3)
                        for k in (
                            "before",
                            "after",
                            "low",
                            "high",
                            "after_low",
                            "after_high",
                        )
                    },
                    "pre phase kWh",
                    sum(r["pre"] for r in group if r["pre"] is not None),
                    "min target",
                    min(r["target"] for r in group),
                    "median end change",
                    round(median(r["change"] for r in group), 3),
                )
            if label == "earlier":
                preheat = [r for r in group if r["preheat"]]
                if preheat:
                    print(
                        "with preheat",
                        len(preheat),
                        {
                            k: round(sum(r[k] for r in preheat), 3)
                            for k in (
                                "before",
                                "after",
                                "low",
                                "high",
                                "after_low",
                                "after_high",
                            )
                        },
                        "minimum margin vs target",
                        round(min(r["target"] for r in preheat), 3),
                    )
            if label == "heps":
                for r in group:
                    print(
                        {
                            k: round(v, 3) if isinstance(v, float) else v
                            for k, v in r.items()
                            if k != "start"
                        }
                    )


if __name__ == "__main__":
    main()
