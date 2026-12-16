"""Synthetic source-time, physical channel and observation quality regressions."""

import pytest
from custom_components.pumpsteer import response_monitor as rm


def cycle(m, t, meter=None, **extra):
    attrs = dict(
        status="ok",
        mode="braking" if t < 0 else "normal",
        indoor_temperature=20,
        target_temperature=20,
        current_price_unit="SEK/kWh",
        current_price=1 if t < 900 else 4,
        price_slot=(0, 900) if t < 900 else (900, 1800),
    )
    attrs.update(extra)
    m.tick(t, attrs, int(t >= 0), (t, 1), meter)


@pytest.mark.parametrize(
    "stamp,expected", [(895, [3, 9]), (900, [9, 9]), (905, [9, 12])]
)
def test_validity_not_poll_time(stamp, expected):
    m = rm.Monitor()
    for t in [-30, *range(0, 900, 60), 910, *range(960, 1801, 60)]:
        cycle(m, t, (stamp, 1, "p") if t == 910 else (t, 3 if t > 910 else 0, "p"))
    assert m.last["cost"] == expected


@pytest.mark.parametrize(
    "event",
    [
        dict(external_heat_active=True),
        dict(external_heat_afterheat=True),
        dict(heatpump_advice=dict(reported=dict(auxiliary="on"))),
        dict(heatpump_advice=dict(reported=dict(space_heating="off"))),
    ],
)
def test_contamination_after_release(event):
    m = rm.Monitor()
    for t in range(-30, 2730, 30):
        cycle(m, t, **(event if t == 600 else {}))
    assert m.summary()["steps"] == 0 and not m.last and m.dropped == 1


def test_three_separate_clocks_and_rates():
    m = rm.Monitor()
    for t in [-30, *range(0, 900, 60), 910, *range(960, 1801, 60)]:
        readings = [
            (
                stamp if t == 910 else t - i if t > 0 else t,
                1 if t == 910 else 3 if t > 910 else 0,
                str(i),
            )
            for i, stamp in enumerate([895, 900, 905])
        ]
        cycle(m, t, readings)
    assert m.last["channels"] == 3 and m.last["kwh"] == 9
    assert m.last["cost"] == [21, 30]
    assert "duration_max" in m.last and "proxy" not in m.last


@pytest.mark.parametrize(
    "problem", ["reset", "missing", "duplicate", "swap", "backwards", "stale"]
)
def test_no_partial_or_masked_phase_failure(problem):
    m = rm.Monitor()
    for t in range(-30, 1830, 30):
        readings = [(t, 10 + t / 30, "a"), (t, 5, "b"), (t, 2, "c")]
        if t == 600:
            readings[1] = {
                "reset": (t, 4.9, "b"),
                "duplicate": (t, 5, "a"),
                "swap": (t, 5, "d"),
                "backwards": (t - 60, 5, "b"),
            }.get(problem, readings[1])
            if problem == "missing":
                readings.pop()
        if problem == "stale" and t > 1500:
            readings[1] = (1500, 5, "b")
        cycle(m, t, readings)
    assert "kw" in m.last and "kwh" not in m.last and "cost" not in m.last


@pytest.mark.parametrize("issue", ["missing", "gap", "conflict", "overlap", "currency"])
def test_incomplete_or_conflicting_tariffs(issue):
    m = rm.Monitor()
    for t in range(-30, 1830, 30):
        extra = (
            {
                "missing": dict(price_slot=None),
                "gap": dict(price_slot=(901, 1800)),
                "conflict": dict(current_price=8 if t == 960 else 4),
                "overlap": dict(price_slot=(890, 1800)),
                "currency": dict(current_price_unit="EUR/kWh"),
            }[issue]
            if t >= 900
            else {}
        )
        if t == 900:
            continue
        cycle(m, t, (t, 0 if t < 930 else 1, "p"), **extra)
    assert m.last["kwh"] == 1 and "cost" not in m.last


@pytest.mark.parametrize("mode", ["room", "unknown", "valve"])
def test_known_heating_requires_basis_throughout(mode):
    m = rm.Monitor()
    for t in range(-30, 1830, 30):
        advice = dict(
            space_heat_basis=["space_heating"],
            reported=dict(
                space_heating="on", compressor="on", auxiliary="off", valve="heat"
            ),
        )
        if t == 600 and mode == "unknown":
            advice = {}
        if t == 600 and mode == "valve":
            advice["reported"]["valve"] = "other"
        cycle(m, t, heatpump_advice=advice, valve_heat_state="heat")
    if mode in ("valve", "unknown"):
        assert m.dropped == 1 and not m.last
    else:
        assert m.last["room_only"] is (mode == "room")
