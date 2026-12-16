"""Chronological passive replay with no HA connections or actuator."""

import json
from types import SimpleNamespace
import asyncio
import pytest
from custom_components.pumpsteer import response_monitor as rm


def attrs(mode="normal"):
    return dict(
        status="ok",
        mode=mode,
        target_temperature=20,
        indoor_temperature=20.1,
        current_price=1,
        price_slot=(3600, 4500),
        current_price_unit="SEK/kWh",
    )


def learned():
    m = rm.Monitor()
    for t in (-7200, -3600):
        for h in rm.HORIZONS:
            assert m.model.observe_step(
                rm.PumpState(t, 1), rm.PumpState(t + h * 60, 1.5)
            )
    for t in range(0, 3601, 30):
        m.tick(t, attrs(), 1 if t < 300 else 2, (t, 1 if t < 600 else 1.5))
    assert m.summary()["steps"] == 3
    return m


def test_freeze_replay_and_immutable_snapshot():
    m = learned()
    old = json.loads(json.dumps(m.dump()))
    m.tick(3630, attrs("braking"), 3, (3630, 1))
    for t in range(3660, 6361, 30):
        a = attrs()
        if t >= 4500:
            a.update(current_price=2, price_slot=(4500, 7200), indoor_temperature=19.9)
        m.tick(t, a, 4, (t, 2), (t, 100 + (t - 3660) / 1800, "meter"))
    assert m.summary()["30"] == [1, 0, 0.5]
    assert m.summary()["45"] == [1, 0, 0.5]
    assert m.last["minimum"] == 19.9
    assert m.last["kwh"] == 1.5
    assert m.summary()["45_kwh"] == [1, 0.0, 0.375]
    assert m.last["baseline"] == 1.125 and m.last["proxy"] == 1.5
    assert 2.5 <= m.last["cost"][0] <= m.last["cost"][1] <= 2.6
    assert rm.Monitor(json.loads(json.dumps(m.dump()))).summary() == m.summary()
    assert rm.Monitor(old).summary()["steps"] == 3
    assert "30" not in rm.Monitor(old).summary()


@pytest.mark.parametrize(
    "event", ["unsafe", "gap", "back", "target", "braking", "power"]
)
def test_interrupted_watch_never_scores(event):
    m = learned()
    m.tick(3630, attrs("braking"), 1, (3630, 1))
    m.tick(3660, attrs(), 1, (3660, 1))
    assert m.watch
    assert rm.Monitor(m.dump()).watch is None
    t = {"back": 3600, "gap": 4060}.get(event, 3690)
    a = attrs("braking" if event == "braking" else "normal")
    if event == "unsafe":
        a["status"] = "safe_mode"
    if event == "target":
        a["target_temperature"] = 18
    m.tick(t, a, 1, None if event == "power" else (t, 1))
    assert not m.watch and not m.last and m.dropped == 1


@pytest.mark.parametrize("event", ["missing", "reset", "replacement", "no_price"])
def test_optional_meter_and_tariff(event):
    m = learned()
    m.tick(3630, attrs("braking"), 1, (3630, 1))
    for t in range(3660, 5461, 30):
        a = attrs()
        if event == "no_price":
            a["current_price"] = None
        reading = (
            t,
            0 if event == "reset" and t == 3900 else t / 3600,
            "b" if event == "replacement" and t == 3900 else "a",
        )
        m.tick(t, a, 1, (t, 1), None if event == "missing" else reading)
    assert "30" in m.summary() and "cost" not in m.last
    assert ("kwh" in m.last) == (event == "no_price")


def test_no_cached_power_or_overlapping_training():
    m = rm.Monitor()
    for t in range(0, 3001, 30):
        m.tick(t, attrs(), 0 if t == 0 else 1, (0, 1))
    assert m.summary()["steps"] == 0


def test_corrupt_storage_isolated():
    data = learned().dump()
    data["steps"]["30"][0][-1] = -1
    with pytest.raises(ValueError):
        rm.Monitor(data)


def test_failed_background_load_and_save():
    async def broken():
        raise OSError

    s = rm.Session.__new__(rm.Session)
    s.store = SimpleNamespace(async_load=broken)
    s.monitor = None
    asyncio.run(s.load())
    assert s.failed and s.monitor is None
    s.monitor = learned()
    c = SimpleNamespace(_response_session=s)
    rm.detach(c)
    assert c._response_session is None and s.monitor.dirty


def test_short_meter_fragment_is_not_a_complete_recovery():
    m = learned()
    m.tick(3630, attrs("braking"), 1, (3630, 1))
    for t in range(3660, 5461, 30):
        stamp = min(t, 4200)
        m.tick(t, attrs(), 1, (t, 1), (stamp, stamp / 3600, "meter"))
    assert "kwh" not in m.last and "30_kwh" not in m.summary()
    assert "30" in m.summary()


def test_save_snapshot_is_not_mutated_while_waiting_for_storage():
    from unittest.mock import Mock

    s = rm.Session.__new__(rm.Session)
    s.monitor = learned()
    s.store = Mock()
    s.save()
    snapshot, delay = s.store.async_delay_save.call_args.args
    s.monitor.scores["30"][0] += 1
    assert delay > 0 and snapshot()["scores"]["30"][0] == 0
