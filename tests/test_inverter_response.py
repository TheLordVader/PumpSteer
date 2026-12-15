"""Contract tests for the isolated historical replay."""

from datetime import UTC
import pytest
from probes.inverter_response import (
    History,
    learn,
    power_predictions,
    response_delays,
    starts,
    steps,
    thermal,
    transitions,
)


def episode():
    ctrl = dict(
        mode="braking",
        status="ok",
        indoor_temperature=18,
        outdoor_temperature=0,
        target_temperature=18,
        comfort_floor_c=16.5,
        thermal_k_valid=True,
        thermal_k=0.007,
        thermal_learning_reason="active",
        sources=[["a"], "complete", "b"],
    )
    return [
        ("ctrl", t, dict(ctrl, mode="normal" if t >= 1800 else "braking"))
        for t in range(0, 14401, 300)
    ]


def test_single_start_freeze_and_release():
    rows = episode()
    rows[1][2].update(thermal_k=0.02, outdoor_temperature=13)
    hist = History(
        rows
        + [
            ("inside", 0, 18),
            ("inside", 3720, 18),
            ("inside", 3721, 17),
            ("inside", 7500, 17.9),
        ]
    )
    assert len(list(starts(hist))) == 1
    (result,) = thermal(hist)
    assert result["h"] == 60 and result["duration"] == 30 and result["delta"] == 0
    assert (
        result["reference"]
        == list(thermal(History(episode() + [("inside", 3600, 17)])))[0]["reference"]
    )
    assert [r["elapsed"] for r in thermal(hist, irregular=True)] == [62, 125]


@pytest.mark.parametrize(
    "change",
    [
        dict(sources=[["b"], "complete", "b"]),
        dict(external_heat_afterheat=True),
        dict(external_heat_active=True),
        dict(heps_solar_wm2_now=200),
        dict(status="safe"),
        dict(target_temperature=19),
        dict(indoor_temperature=None),
    ],
)
def test_interruptions(change):
    rows = episode()
    rows[3][2].update(change)
    assert not list(thermal(History(rows + [("inside", 3600, 17)])))


def test_missing_held_restart_and_gap():
    rows = episode()
    assert not list(thermal(History(rows + [("inside", 0, 18)])))
    rows.append(("inside", 3600, 18))
    assert not list(thermal(History(rows + [("runs", [[10]])])))
    assert not list(thermal(History(rows[:3] + rows[4:])))


HEATING = [("comp", 0, "on"), ("valve", 0, "off"), ("aux", 0, 0)]


@pytest.mark.parametrize(
    "event,phase",
    [
        (("power", 600, 0.2), "conflict"),
        (("power", 600, 0.25), "heating"),
        (("valve", 600, "on"), "dhw"),
        (("aux", 600, 1), "aux"),
        (("defrost", 600, "on"), "defrost"),
        (("comp", 600, "unavailable"), "unknown"),
        (("comp", 600, "off"), "idle"),
    ],
)
def test_phase(event, phase):
    hist = History(HEATING + [("power", 300, 0.2), event])
    assert hist.phase(600) == phase
    assert hist.power(601) is None or event[0] == "power"


def test_superseded_command_and_post_start_dhw():
    rows = HEATING + [
        ("command", 0, 1),
        ("command", 600, 0),
        ("command", 610, 1),
        ("power", 590, 1),
        ("power", 900, 1.3),
        ("valve", 620, "on"),
        ("received", 500, 1),
        ("received", 611, 0),
        ("oh", 602, 0),
    ]
    hist = History(rows)
    assert response_delays(hist, 600, 1, 0) == (2, None, None)
    (result,) = steps(hist)
    assert not result["held"] and not result["heating"]
    assert result["delta"] == pytest.approx(0.3)
    assert not list(steps(History(rows + [("runs", [[621]])])))


def test_only_completed_prior_days_enter_learning():
    def row(t, delta):
        return dict(
            start=t,
            end=t + 3600,
            h=60,
            strategy="heps",
            phase="heating",
            reference=0.2,
            delta=delta,
            before=1,
            command=1,
            gm=0,
            gap=2,
        )

    rows = [row(0, 0.1), row(85000, 9), row(87000, 6), row(99000, 7)]
    assert [r["pred"] for r in learn(rows, UTC, True)] == [0.1, 0.1]
    assert [r["with_command"] for r in power_predictions(rows, UTC)] == [0.1, 0.1]
    rows[2].update(gm=None, strategy="other")
    assert len(list(learn(rows, UTC, True))) == 1
    first = next(power_predictions(rows, UTC))
    assert first["state"] is None and first["hydraulic"] == 0.1


def test_unsorted_reports_fail():
    with pytest.raises(ValueError):
        History([("inside", 23, 18), ("inside", 1, 17)])


def test_release_after_hold_and_preheat_without_future_command():
    hist = History(
        HEATING
        + [
            ("power", 599, 1),
            ("power", 850, 1),
            ("power", 901, 2),
            ("power", 1200, 1.4),
            ("ctrl", 300, dict(mode="brake_hold")),
            ("ctrl", 600, dict(mode="normal", status="ok")),
            ("ctrl", 900, dict(mode="preheating", status="ok")),
        ]
    )
    (recovery,) = transitions(hist)
    assert recovery["start"] == 600 and recovery["h"] == 5
    (preheat,) = transitions(hist, preheat=True)
    assert preheat["start"] == 900
    assert (
        list(power_predictions([recovery], UTC, archive=[dict(recovery, end=7200)]))
        == []
    )


def test_transfer_only_from_past_steps():
    row = dict(start=90000, end=90300, h=5, before=1, gap=0, gm=-3, delta=0)
    past = dict(row, start=1, end=301, delta=0.125)
    (forecast,) = power_predictions([row], UTC, archive=[past, dict(row, delta=10)])
    assert forecast["state"] == 0.125 and forecast["with_command"] is None


def test_right_censored_power_window_is_not_a_complete_outcome():
    hist = History(
        HEATING
        + [
            ("power", 599, 1),
            ("power", 899, 2),
            ("ctrl", 300, dict(mode="braking")),
            ("ctrl", 600, dict(mode="normal", status="ok")),
        ]
    )
    assert not list(transitions(hist))
