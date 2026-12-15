"""Reproduce delayed processing at a tariff change and at the forecast boundary."""

import pytest
from custom_components.pumpsteer.response_monitor import Monitor


def tick(m, t, stamp, energy, price=1, temp=20):
    m.tick(
        t,
        dict(
            mode="braking" if t < 0 else "normal",
            status="ok",
            target_temperature=20,
            indoor_temperature=temp,
            current_price=price,
            # Synthetic minute tariffs. The final price starts at the boundary.
            price_slot=(t // 60 * 60, t // 60 * 60 + 60),
            current_price_unit="SEK/kWh",
        ),
        0,
        (t, 1),
        (stamp, energy, "meter"),
    )


def begin():
    m = Monitor()
    tick(m, -30, -30, 0)
    tick(m, 0, 0, 0)
    return m


@pytest.mark.parametrize("old,new", [(1, 4), (4, 1), (-1, 2)])
def test_price_change_between_report_and_processing(old, new):
    m = Monitor()
    tick(m, -30, -30, 0, old)
    tick(m, 0, 0, 0, old)
    tick(m, 60, 45, 1, new)
    for t in range(120, 1801, 60):
        tick(m, t, t, 3, new)
    assert m.last["cost"] == [old + 2 * min(old, new), old + 2 * max(old, new)]


@pytest.mark.parametrize("end", [1800, 2700])
def test_late_poll_does_not_extend_window(end):
    m = begin()
    for t in range(60, end, 60):
        tick(m, t, t, 1)
    tick(m, end + 30, end + 10, 5, 4, 15)
    assert m.last["kwh"] == 1
    assert m.last["minimum"] == 20
    assert m.last["cost"] == [1, 1]
    if end == 1800:
        for t in range(1860, 2701, 60):
            tick(m, t, t, 5, 4, 19)
        assert m.last["minimum"] == 15 and m.last["kwh"] == 5


def test_late_poll_preserves_on_time_meter_but_excludes_late_temperature():
    m = begin()
    for t in range(60, 1800, 60):
        tick(m, t, t, 1)
    tick(m, 1810, 1800, 2, 4, 15)
    assert m.last["kwh"] == 2
    assert m.last["minimum"] == 20
    assert m.last["cost"] == [2, 2]


def test_multiple_price_changes_and_lagging_first_reading():
    m = Monitor()
    tick(m, -30, -30, 0)
    tick(m, 0, -1, 0)
    tick(m, 60, 30, 1, 6)
    tick(m, 120, 45, 2, -2)
    tick(m, 180, 165, 3, 7)
    for t in range(240, 1801, 60):
        tick(m, t, t, 3, 7)
    assert m.last["cost"] == [-1, 7]


def test_temperature_at_end_included_next_tariff_excluded():
    m = begin()
    for t in range(60, 1800, 60):
        tick(m, t, t, 1)
    tick(m, 1800, 1800, 2, 4, 19)
    assert m.last["minimum"] == 19
    assert m.last["cost"] == [2, 2]
