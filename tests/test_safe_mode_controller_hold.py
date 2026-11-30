"""Base safe-mode, restart and midnight-price regressions."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from test_preheat_brake_transition import _cycle, _sensor
from test_price_slot_integrity import _prices
from test_price_slot_integrity import _sensor as _price_sensor
from test_temperature_input_safety import control, setup_sensor  # noqa: F401

from custom_components.pumpsteer.settings import PID_KI

STOCKHOLM = ZoneInfo("Europe/Stockholm")
BASE = datetime(2026, 10, 11, 7, tzinfo=timezone.utc)


@pytest.fixture
def ctl(request):
    return request.getfixturevalue("control")


def _brake(sensor, monkeypatch, minutes):
    for minute in minutes:
        assert _cycle(sensor, monkeypatch, minute)["mode"] == "braking"
    return sensor._brake_ramp


def test_short_sensor_dropout_resets_brake(monkeypatch):
    sensor, states = _sensor()
    assert _brake(sensor, monkeypatch, range(60, 70)) > 0.5
    states["sensor.indoor"].state = "unavailable"
    sample = _cycle(sensor, monkeypatch, 70)
    assert sample["mode"] == "safe_mode"
    assert sensor._brake_ramp == 0
    assert sensor._was_braking_last_cycle is False
    assert sensor._brake_last_expensive_t is None

    states["sensor.indoor"].state = "20.5"
    sample = _cycle(sensor, monkeypatch, 71)
    assert sample["mode"] == "braking"
    assert sensor._brake_ramp == pytest.approx(1 / sample["ramp_in_minutes"])


def test_outage_resets_pi_and_recovery_uses_last_safe_clock(ctl):
    sensor, states, clock = ctl
    states["sensor.indoor"].state = "20.0"
    for _ in range(5):
        asyncio.run(sensor.async_update())
        clock[0] += timedelta(minutes=1)
    assert sensor._pi._integral > 0
    states["sensor.outdoor"].state = "unavailable"
    for _ in range(10):
        asyncio.run(sensor.async_update())
        assert sensor._pi._integral == 0
        assert sensor.state is None
        clock[0] += timedelta(minutes=1)
    states["sensor.outdoor"].state = "-3.3"
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == "normal"
    assert sensor._pi._integral == pytest.approx(PID_KI)


def test_safe_mode_uses_outdoor_passthrough_after_reset(ctl):
    sensor, states, _ = ctl
    asyncio.run(sensor.async_update())
    states["sensor.indoor"].state = "unavailable"
    asyncio.run(sensor.async_update())
    attrs = sensor.extra_state_attributes
    assert attrs["mode"] == "safe_mode"
    assert attrs["controller_state"] == "reset"
    assert sensor.state == -3.3  # real outdoor passthrough
    assert sensor._last_pi_result is None


# ── Long outages ──────────────────────────────────────────────────────────────


def test_long_outage_resets_controller_state(monkeypatch):
    sensor, states = _sensor()
    _brake(sensor, monkeypatch, range(60, 70))
    states["sensor.indoor"].state = "unavailable"
    for minute in (70, 85, 99):
        assert _cycle(sensor, monkeypatch, minute)["controller_state"] == "reset"
    sample = _cycle(sensor, monkeypatch, 100)  # 31 min after the last control
    assert sample["controller_state"] == "reset"
    assert sensor._brake_ramp == 0.0
    assert sensor._brake_last_expensive_t is None
    assert sensor._was_braking_last_cycle is False
    assert sensor._pi._integral == 0.0


def test_long_gap_before_recovery_also_resets(monkeypatch):
    # The reset at the first safe-mode cycle persists across a long polling gap.
    sensor, states = _sensor()
    _brake(sensor, monkeypatch, range(60, 70))
    states["sensor.indoor"].state = "unavailable"
    assert _cycle(sensor, monkeypatch, 70)["controller_state"] == "reset"
    states["sensor.indoor"].state = "20.5"
    sample = _cycle(sensor, monkeypatch, 105)
    assert sample["mode"] == "normal"
    assert sensor._brake_ramp == 0.0
    assert sensor._was_braking_last_cycle is False


def test_large_clock_jump_resets_safe_mode(monkeypatch):
    sensor, states = _sensor()
    _brake(sensor, monkeypatch, range(60, 70))
    states["sensor.indoor"].state = "unavailable"
    assert _cycle(sensor, monkeypatch, 70 - 120)["controller_state"] == "reset"


def _restarted(monkeypatch, stored):
    sensor, states = _sensor()
    sensor.hass.is_running = False
    sensor.hass.bus = SimpleNamespace(async_listen_once=lambda *a: lambda: None)
    sensor._config_entry.add_update_listener = lambda callback: lambda: None

    async def last_extra():
        return SimpleNamespace(as_dict=lambda: dict(stored))

    sensor.async_get_last_extra_data = last_extra
    asyncio.run(sensor.async_added_to_hass())
    sensor._temperature_reported_after = None  # fresh-report gate tested elsewhere
    return sensor, states


def _stored(ramp, last_control_minutes_ago, *, with_control_t=True):
    restart = BASE + timedelta(minutes=70)
    last = restart - timedelta(minutes=last_control_minutes_ago)
    stored = {
        "brake_ramp": ramp,
        "brake_last_t": last.isoformat(),
        "brake_last_expensive_t": last.isoformat(),
        "was_braking_last_cycle": True,
    }
    if with_control_t:
        stored["last_control_t"] = last.isoformat()
    return stored


@pytest.mark.parametrize("minutes_ago", [2, 120])
@pytest.mark.parametrize("with_control_t", [True, False])
def test_restart_then_valid_control_keeps_restored_brake(
    monkeypatch, minutes_ago, with_control_t
):
    sensor, _ = _restarted(
        monkeypatch, _stored(0.8, minutes_ago, with_control_t=with_control_t)
    )
    sample = _cycle(sensor, monkeypatch, 71)
    assert sample["mode"] == "braking"
    assert sensor._brake_ramp == pytest.approx(0.8 + 1 / sample["ramp_in_minutes"])


def test_long_downtime_uses_same_base_ramp_with_adaptation(monkeypatch):
    sensor, _ = _restarted(monkeypatch, _stored(0.8, 120))
    sensor._config_entry.options["adaptive_control_enabled"] = True
    sample = _cycle(sensor, monkeypatch, 71)
    assert sensor._brake_ramp == pytest.approx(0.8 + 1 / sample["ramp_in_minutes"])


@pytest.mark.parametrize(
    "key", ["brake_last_t", "brake_last_expensive_t", "last_control_t"]
)
@pytest.mark.parametrize(
    "bad_time", [None, "invalid", "2026-10-11T07:00:00", "2100-01-01T00:00:00+00:00"]
)
def test_invalid_saved_clocks_start_a_new_brake(monkeypatch, key, bad_time):
    saved = {**_stored(0.8, 2), key: bad_time}
    sensor, _ = _restarted(monkeypatch, saved)
    sample = _cycle(sensor, monkeypatch, 71)
    assert sensor._brake_ramp == pytest.approx(1 / sample["ramp_in_minutes"])


def test_restart_then_safe_clears_restored_brake(monkeypatch):
    sensor, _ = _restarted(monkeypatch, _stored(0.8, 2))
    now = BASE + timedelta(minutes=70)
    asyncio.run(
        sensor._enter_safe_mode("Waiting for Home Assistant startup", None, now)
    )
    assert sensor._brake_ramp == 0
    sample = _cycle(sensor, monkeypatch, 71)
    assert sensor._brake_ramp == pytest.approx(1 / sample["ramp_in_minutes"])


# ── Midnight price rollover ───────────────────────────────────────────────────


def _day(day, interval=15, offset=0.0, timestamps=True):
    start = datetime(day.year, day.month, day.day, tzinfo=STOCKHOLM)
    end = (start + timedelta(days=1)).astimezone(timezone.utc)
    slot = start.astimezone(timezone.utc)
    items = []
    while slot < end:
        nxt = slot + timedelta(minutes=interval)
        value = round(offset + len(items) / 100, 2)
        items.append(
            {
                "start": slot.astimezone(STOCKHOLM).isoformat(),
                "end": nxt.astimezone(STOCKHOLM).isoformat(),
                "value": value,
            }
            if timestamps
            else value
        )
        slot = nxt
    return items


@pytest.mark.parametrize(
    ("day", "slots"),
    [(datetime(2026, 10, 20), 96), (datetime(2026, 10, 25), 100)],
)
def test_midnight_uses_tomorrow_list_when_it_is_today(day, slots):
    yesterday = day - timedelta(days=1)
    sensor = _price_sensor(_day(yesterday, offset=1.0), _day(day, offset=5.0))
    now = datetime(day.year, day.month, day.day, 0, 0, 4, tzinfo=STOCKHOLM)
    prices, _, interval, slot = _prices(sensor, now)
    assert len(prices) == slots
    assert interval == 15
    assert slot == 0
    assert sensor._current_price == 5.0  # today's first slot, not yesterday's


def test_midnight_rollover_needs_timestamps_to_prove_the_day():
    day = datetime(2026, 10, 20)
    sensor = _price_sensor(
        _day(day - timedelta(days=1), offset=1.0),
        _day(day, offset=5.0, timestamps=False),
    )
    now = datetime(2026, 10, 20, 0, 0, 4, tzinfo=STOCKHOLM)
    assert _prices(sensor, now) == ([], [], 60, 0)


def test_midnight_rollover_rejects_a_list_for_another_day():
    day = datetime(2026, 10, 20)
    sensor = _price_sensor(
        _day(day - timedelta(days=1), offset=1.0),
        _day(day + timedelta(days=1), offset=5.0),
    )
    now = datetime(2026, 10, 20, 0, 0, 4, tzinfo=STOCKHOLM)
    assert _prices(sensor, now) == ([], [], 60, 0)


def test_normal_day_still_uses_today_and_tomorrow():
    day = datetime(2026, 10, 20)
    sensor = _price_sensor(
        _day(day, offset=1.0), _day(day + timedelta(days=1), offset=5.0)
    )
    now = datetime(2026, 10, 20, 12, tzinfo=STOCKHOLM)
    prices, _, _, slot = _prices(sensor, now)
    assert len(prices) == 192
    assert slot == 48
    assert sensor._current_price == pytest.approx(1.48)
