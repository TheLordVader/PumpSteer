"""Mutation tests for the default upstream replay, independent of HA."""

import json
import runpy
from pathlib import Path
import pytest

probe = Path(__file__).with_name("probes") / "base_output_parity.py"
matches = runpy.run_path(str(probe))["matches_reference"]


@pytest.fixture
def traces():
    traces = [
        [dict(scenario="normal", minute=i, time=str(i)) for i in range(394)]
        for _ in range(2)
    ]
    for line in probe.with_name("base_output_deltas.jsonl").read_text().splitlines():
        index, scenario, minute, time, fields = json.loads(line)
        for side, rows in enumerate(traces):
            rows[index] = dict(
                scenario=scenario,
                minute=minute,
                time=time,
                **{k: v[side] for k, v in fields.items()},
            )
    return traces


def test_f6_anchor(traces):
    assert matches(*traces)
    for rows, integral, state, raw in zip(
        traces, (-0.207, -0.104), (3.5, 3.4), (3.52, 3.42), strict=True
    ):
        row = rows[393]
        stamp = "2026-02-10T08:10:00+00:00"
        assert (row["scenario"], row["minute"], row["time"]) == ("fault", 10, stamp)
        assert (row["pi_i"], row["state"]) == (integral, state)
        assert row["calls"] == [
            [stamp, "synthetic", "receive", {"value": raw}, False],
            [
                stamp,
                "number",
                "set_value",
                {"entity_id": "number.receiver", "value": 3.5},
                True,
            ],
        ]


@pytest.mark.parametrize("side", [0, 1])
@pytest.mark.parametrize("field", ["pi_i", "state", "raw", "rounded", "order"])
def test_same_count_wrong_value(traces, side, field):
    row = traces[side][393]
    if field == "order":
        row["calls"].reverse()
    elif field in ("raw", "rounded"):
        row["calls"][int(field == "rounded")][3]["value"] += 0.1
    else:
        row[field] += 0.01
    assert not matches(*traces)


def test_same_count_wrong_cycle(traces):
    for rows in traces:
        rows[392], rows[393] = rows[393], rows[392]
    assert not matches(*traces)


def test_unexpected_delta_in_previously_exempt_scenario(traces):
    traces[1][281]["indoor"] += 0.1
    assert not matches(*traces)


def test_missing_or_extra_fields(traces):
    traces[1][393]["new"] = True
    with pytest.raises(ValueError):
        matches(*traces)


def test_truncated_replay(traces):
    with pytest.raises(ValueError):
        matches(*(rows[:-1] for rows in traces))
