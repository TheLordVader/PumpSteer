"""Offline audit of a complete heating window. No HA access or savings claims.

Each JSON line describes one UTC quarter. See docs/review/3.6.0-beta.3.
Meter changes belong to their actual time span, not their arrival quarter.
"""

import argparse
import json
import math
from collections import defaultdict


def audit(rows, extra_per_kwh=0.0, economic_drop=0.5):
    """Bound gross cost at the supplied rates. Do not invent missing energy."""
    if (
        not math.isfinite(extra_per_kwh)
        or not math.isfinite(economic_drop)
        or economic_drop < 0
    ):
        raise ValueError("Invalid price adjustment or comfort margin")
    rates = {}
    totals = defaultdict(
        lambda: dict(kwh=0.0, unpriced_kwh=0.0, cost_low=0.0, cost_high=0.0)
    )
    last = {}
    summary = dict(quarters=0, below_eco=0, braking=0, external=0, missing_comfort=0)
    previous = None
    for row in rows:
        slot = row["slot"]
        if type(slot) is not int or (previous is not None and slot <= previous):
            raise ValueError("Unordered or duplicate quarter")
        if previous is not None and slot > previous + 1:
            summary["missing_quarters"] = (
                summary.get("missing_quarters", 0) + slot - previous - 1
            )
        previous = slot
        rate = row["rate"]
        if rate is not None:
            if not math.isfinite(rate):
                raise ValueError("Non-finite price")
            rates[slot] = rate + extra_per_kwh
        summary["quarters"] += 1
        summary["braking"] += bool(row.get("brake"))
        summary["external"] += bool(row.get("external"))
        if row.get("low") is None or row.get("target") is None:
            summary["missing_comfort"] += 1
        else:
            summary["below_eco"] += row["low"] < row["target"] - economic_drop
        for channel, interval in row["meters"].items():
            begin, end, energy, smallest = interval
            if (
                not all(math.isfinite(v) for v in interval)
                or not begin < end
                or not 0 <= end <= 900
                or not 0 <= smallest <= energy + 1e-9
            ):
                raise ValueError("Invalid interval or meter reset")
            start = slot * 900 + begin
            if channel in last and not math.isclose(
                last[channel], start, rel_tol=0, abs_tol=1e-6
            ):
                raise ValueError("Meter overlap or gap")
            last[channel] = slot * 900 + end
            t = totals[channel]
            t.setdefault("first_s", start)
            t["last_s"] = last[channel]
            t["kwh"] += energy
            # One or more meter increments may cross a tariff boundary.
            # Report an envelope, not an interpolation or a point estimate.
            first = math.floor(start / 900)
            stop = math.ceil(last[channel] / 900)
            if stop - first > len(rates) or any(
                i not in rates for i in range(first, stop)
            ):
                t["unpriced_kwh"] += energy
                continue
            prices = [rates[i] for i in range(first, stop)]
            t["cost_low"] += min(prices) * energy
            t["cost_high"] += max(prices) * energy
    return {
        "observed_quarters": summary,
        "channels": {
            key: {k: round(v, 6) for k, v in values.items()}
            for key, values in totals.items()
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=argparse.FileType("r"))
    parser.add_argument("--extra-per-kwh", type=float, default=0.0)
    parser.add_argument("--economic-drop", type=float, default=0.5)
    args = parser.parse_args()
    print(
        json.dumps(
            audit(map(json.loads, args.input), args.extra_per_kwh, args.economic_drop),
            indent=2,
        )
    )
