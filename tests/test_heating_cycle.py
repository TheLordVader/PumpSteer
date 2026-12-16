"""Private-data-free checks for fixed validation and meter accounting."""

from collections import Counter
import pytest
from custom_components.pumpsteer.power_response import PowerResponse, PumpState
from probes.heating_cycle import History, cycles, purchase


def test_frozen_archive_excludes_crossing_and_later_examples():
    model = PowerResponse()
    for t in (-8000, -4000, 0, 100):
        model.observe_step(PumpState(t, 1), PumpState(t + 1800, 2))
    frozen = model.freeze(1900)
    model.observe_step(PumpState(101, 1), PumpState(1901, 9))
    assert frozen.predict(PumpState(2199, 1), 30) is None
    state = PumpState(2200, 1)
    assert frozen.predict(state, 30).available == 3
    assert frozen.predict(state, 30).last_outcome == 1800
    assert model.predict(PumpState(2300, 1), 30).last_outcome == 1901
    assert model.predict(state, 30).available == 3
    with pytest.raises(ValueError):
        model.freeze(float("nan"))


METER = [("meter", 10, 50), ("meter", 70, 51), ("meter", 130, 53)]


def test_shared_boundaries_negative_and_mixed_prices():
    hist = History(METER + [("price", 0, -1), ("price", 100, 2)])
    assert purchase(hist, 0, 60)[:3] == (1, -1, -1)
    assert purchase(hist, 60, 120)[:3] == (2, -2, 4)
    assert purchase(hist, 0, 120)[:3] == (3, -3, 3)
    assert purchase(hist, 0, 131) is None


@pytest.mark.parametrize(
    "event", [("runs", [[50]]), ("price", 80, "unknown"), ("meter", 140, 0)]
)
def test_discontinuity(event):
    assert (
        purchase(
            History(METER + [("price", 0, 1), event]),
            0,
            140 if event[0] == "meter" else 120,
        )
        is None
    )


def test_distinct_cycles_and_missing_floor():
    ctrl = dict(
        status="ok",
        target_temperature=18,
        indoor_temperature=18,
        sources=[["a"], "complete", "b"],
    )
    rows = [
        ("ctrl", t, dict(ctrl, mode=m))
        for t, m in [
            (-30, "normal"),
            (0, "preheating"),
            (30, "braking"),
            (60, "normal"),
            (120, "normal"),
            (180, "braking"),
        ]
    ]
    hist = History(rows + METER + [("price", 0, 1)])
    (result,) = cycles(hist, 1, Counter())
    assert result["before"] == 1 and result["after"] == 2
    assert result["margin"] is None
    assert not list(cycles(hist, 2, Counter()))


def test_return_requires_observed_normal_operation_after_ninety_minutes():
    ctrl = dict(status="ok", target_temperature=18, sources=[["a"], "complete", "b"])
    rows = [
        (
            "ctrl",
            t,
            dict(
                ctrl,
                mode="braking" if t == 0 else "normal",
                indoor_temperature=18 if t <= 0 or t == 6000 else 17.9,
            ),
        )
        for t in range(-300, 6001, 300)
    ]
    met = [("meter", t, t / 300) for t in range(0, 6001, 300)] + [("price", 0, 1)]
    (cycle,) = cycles(History(rows + met), None, Counter())
    assert cycle["recovery_minutes"] == 95
    assert not list(cycles(History(rows[:-1] + met), None, Counter()))
    rows[-1][2]["mode"] = "preheating"
    assert not list(cycles(History(rows + met), None, Counter()))
