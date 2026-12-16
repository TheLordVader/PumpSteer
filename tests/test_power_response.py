"""Contract and frozen holdout tests for the passive electricity observer."""

from collections import Counter
from datetime import UTC
from math import inf, nan

import pytest

from custom_components.pumpsteer.power_response import (
    PowerResponse,
    PumpState,
    _MAX_STEPS,
)
from probes.heps_response import score, split, train
from probes.inverter_response import History, similar


def test_window_identity_replay_and_strict_time():
    obs = PowerResponse()
    start = PumpState(0, 1)
    assert obs.predict(start, 30) is None
    assert not obs.observe_step(start, PumpState(1799, 2))
    assert obs.observe_step(start, PumpState(1800, 2))
    assert not obs.observe_step(start, PumpState(1800, 9))
    assert not obs.observe_step(PumpState(-1, 1), PumpState(1799, 9))
    assert obs.predict(PumpState(1800, 1), 30) is None
    assert obs.predict(PumpState(1801, 1), 45) is None
    assert obs.observe_step(start, PumpState(2700, 0))
    assert obs.predict(PumpState(3000, 0.25), 45) is None
    for t in (4000, 8000):
        for h, x in ((30, 2), (45, 0)):
            obs.observe_step(PumpState(t, 1), PumpState(t + h * 60, x))
    assert obs.predict(PumpState(12000, 0.25), 45).kw == 0
    assert obs.predict(PumpState(12000, 1), 30).kw == 2


@pytest.mark.parametrize("invalid", [None, True, -1, nan, inf, "unknown"])
def test_unmeasured_power_never_learns(invalid):
    obs = PowerResponse()
    assert not obs.observe_step(PumpState(0, invalid), PumpState(1800, 1))
    assert not obs.observe_step(PumpState(0, 1), PumpState(1800, invalid))
    assert obs.observe_step(PumpState(0, 1), PumpState(1800, 0))
    assert obs.predict(PumpState(3000, invalid), 30) is None


def test_ties_optional_data_and_capacity():
    obs = PowerResponse()
    for i in range(_MAX_STEPS + 1):
        assert obs.observe_step(
            PumpState(i * 3600, 1, 1), PumpState(i * 3600 + 1800, 1 + i % 2)
        )
    result = obs.predict(PumpState(5000000, 1, 1, -100), 30)
    assert result.available == result.matched == _MAX_STEPS
    assert result.features == ("kw", "supply_error")
    assert result.kw == 1.5
    assert obs.predict(PumpState(5000000, 1, nan), 30).features == ("kw",)


def test_rank_predictions_reproduce_original_experiment():
    rows = [
        dict(before=i % 3 + 1, gap=i % 4, gm=-i % 7, delta=i * 0.01) for i in range(35)
    ]
    query = dict(before=1.5, gap=2, gm=5)
    reference = similar(rows, query, ("before", "gap", "gm"))
    for scale in [1, 10]:
        obs = PowerResponse()
        for i, r in enumerate(rows):
            obs.observe_step(
                PumpState(i * 3600, r["before"], r["gap"], scale * r["gm"]),
                PumpState(i * 3600 + 1800, r["before"] + r["delta"]),
            )
        assert obs.predict(
            PumpState(200000, 1.5, 2, scale * 5), 30
        ).kw == pytest.approx(1.5 + reference)


def history(*, later=3):
    return History(
        [
            ("aux", 0, 0),
            ("comp", 0, "on"),
            ("valve", 0, "off"),
            ("setpoint", 0, 32),
            ("flow", 0, 30),
            ("gm", 0, -200),
            ("command", 0, 1),
            ("command", 700, 0),
            ("power", 699, 1),
            ("power", 2500, 1.25),
            ("power", 3400, 1.5),
            *[
                (k, t + offset, x)
                for offset in (4000, 8000)
                for k, t, x in [
                    ("command", 0, 1),
                    ("command", 700, 0),
                    ("power", 699, 1),
                    ("power", 2500, 1.25),
                    ("power", 3400, 1.5),
                ]
            ],
            ("ctrl", 86450, dict(control_strategy="heps", mode="braking")),
            ("ctrl", 86750, dict(control_strategy="heps", mode="normal", status="ok")),
            ("power", 86749, 1),
            ("command", 86760, 1),
            ("power", 88550, later),
            ("power", 89450, later),
            ("power", 89460, later),
        ]
    )


def test_validation_never_trains_or_changes_a_frozen_forecast():
    for measured in (0, 10):
        hist = history(later=measured)
        cut = split(hist, UTC)
        assert cut == 86400
        obs, counts = train(hist, cut)
        assert counts == {30: 3, 45: 3}
        meter, _ = train(hist, cut, meter_only=True)
        rows = list(score(hist, obs, meter, cut, UTC, Counter()))
        assert len(rows) == 4
        assert [r["state"] for r in rows] == [0.25, 0.5, 0.25, 0.5]
        assert rows[0]["delta"] == measured - 1
        assert obs.predict(PumpState(99999, 1), 30).available == 3
        excluded = Counter()
        assert not list(score(hist, obs, meter, cut, UTC, excluded, since=86750))
        assert not excluded


def test_meter_only_without_internal_signals_and_cutoff_boundary():
    hist = History(
        [
            ("command", 0, 1),
            ("command", 700, 0),
            ("power", 699, 1),
            ("power", 2500, 1.5),
        ]
    )
    assert not train(hist, 3000)[1]
    assert not train(hist, 2500, meter_only=True)[1]
    obs, counts = train(hist, 2501, meter_only=True)
    assert counts == {30: 1}
    assert obs.predict(PumpState(3000, 1), 30) is None
    with pytest.raises(ValueError):
        split(hist, UTC)


def test_forecast_scored_only_at_correct_boundary_after_further_learning():
    model = PowerResponse()
    for t in (-8000, -4000, -500):
        model.observe_step(PumpState(t, 1), PumpState(t + 1800, 2))
    prediction = model.predict(PumpState(1900, 2), 30)
    model.observe_step(PumpState(500, 1), PumpState(2300, 15))
    assert prediction.error_kw(PumpState(3700, 4)) == 1
    assert prediction.error_kw(PumpState(3700, 2)) == -1
    assert prediction.error_kw(PumpState(3700, None)) is None
    assert prediction.error_kw(PumpState(3699, 4)) is None
    assert prediction.error_kw(PumpState(4600, 4)) is None


def test_window_requires_every_bin_and_keeps_equal_reports():
    from probes.recovery_window import window

    rows = [("power", i * 300, 1 if i <= 3 else 2) for i in range(1, 7)]
    assert window(History(rows), 0, 30) == (PumpState(1800, 1.5), None)
    assert window(History(rows), 0, 45) == (None, "truncated")
    assert window(History(rows[1:]), 0, 30) == (None, "no_report")
    assert window(History([("power", 1, "unknown")] + rows), 0, 30) == (None, "invalid")
    assert window(History([("runs", [[350]])] + rows), 0, 30) == (None, "restart")


def test_window_fit_ends_strictly_before_validation():
    from probes.recovery_window import fit

    rows = [("command", 0, 1), ("command", 700, 0), ("power", 699, 1)] + [
        ("power", 700 + i * 300, 1.5) for i in range(1, 7)
    ]
    assert not fit(History(rows), 2500, True)[1]
    obs, counts = fit(History(rows), 2501, True)
    assert counts == {30: 1}
    assert obs.predict(PumpState(3000, 1), 30) is None


@pytest.mark.parametrize("minutes", [30, 45])
@pytest.mark.parametrize("extreme", [0.1, 4.0])
def test_one_dense_episode_cannot_outvote_two_separate_runs(minutes, extreme):
    model = PowerResponse()
    for t in (0, 300, 600, 3600, 7200):
        assert model.observe_step(
            PumpState(t, 1), PumpState(t + minutes * 60, extreme if t < 3600 else 1)
        )
    for predictor in (model, model.freeze(12000)):
        result = predictor.predict(PumpState(15000, 1), minutes)
        assert result.kw == 1
        assert result.available == 5
        assert result.matched == 3


@pytest.mark.parametrize("minutes", [30, 45])
def test_peer_window_includes_input_and_skips_overlapping_chain(minutes):
    model = PowerResponse()
    span = minutes * 60 + 300
    # A touching input is ineligible. Skipping it must not extend the boundary.
    for t in (0, span, span + 1, 2 * span + 2):
        change = 3 if t == span else 0
        assert model.observe_step(
            PumpState(t, 1), PumpState(t + minutes * 60, 1 + change)
        )
    result = model.predict(PumpState(5 * span, 1), minutes)
    assert result.matched == 3
    assert result.kw == 1
