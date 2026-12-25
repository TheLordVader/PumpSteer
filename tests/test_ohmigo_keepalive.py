"""Regression tests for Ohmigo pushes that also keep its watchdog alive."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.pumpsteer import ohmigo


class _FakeServices:
    def __init__(self):
        self.calls = []

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, data, blocking))


class _FakeHass:
    def __init__(self, current_state):
        self.current_state = current_state
        self.services = _FakeServices()
        self.states = SimpleNamespace(get=self._get_state)

    def _get_state(self, entity_id):
        assert entity_id == "number.ohmigo_test"
        if self.current_state is None:
            return None
        return SimpleNamespace(state=self.current_state)


@pytest.fixture
def setup_push(monkeypatch):
    clock = [datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)]
    logbook_calls = []
    monkeypatch.setattr(ohmigo.dt_util, "now", lambda: clock[0])
    monkeypatch.setattr(ohmigo, "_ohmigo_push_enabled", lambda hass, entry_id: True)
    components = __import__("homeassistant.components", fromlist=["logbook"])

    def log_entry(*args, **kwargs):
        logbook_calls.append(kwargs)

    monkeypatch.setattr(
        components,
        "logbook",
        SimpleNamespace(async_log_entry=log_entry),
        raising=False,
    )
    entry = SimpleNamespace(
        entry_id="test-entry",
        data={},
        options={"ohmigo_entity": "number.ohmigo_test", "ohmigo_interval_minutes": 5},
    )
    return clock, logbook_calls, entry


def _push(hass, entry, last_push_time):
    return asyncio.run(ohmigo.async_push_ohmigo(hass, entry, 21.49, last_push_time))


def _expected_call():
    return (
        "number",
        "set_value",
        {"entity_id": "number.ohmigo_test", "value": 21.5},
        True,
    )


def test_changed_setpoint_and_due_keepalive_without_logbook_spam(setup_push, caplog):
    clock, logbook_calls, entry = setup_push
    hass = _FakeHass("20.0")

    with caplog.at_level(logging.DEBUG, logger=ohmigo.__name__):
        last_push = _push(hass, entry, None)
        assert last_push == clock[0]
        assert hass.services.calls == [_expected_call()]
        assert len(logbook_calls) == 1

        hass.current_state = "21.5"
        clock[0] += timedelta(minutes=4)
        assert _push(hass, entry, last_push) == last_push
        assert hass.services.calls == [_expected_call()]

        clock[0] += timedelta(minutes=1)
        assert _push(hass, entry, last_push) == clock[0]

    assert hass.services.calls == [_expected_call(), _expected_call()]
    assert len(logbook_calls) == 1
    assert "Ohmigo keepalive resend" in caplog.text


def test_push_off_sends_nothing(setup_push, monkeypatch):
    _, logbook_calls, entry = setup_push
    monkeypatch.setattr(ohmigo, "_ohmigo_push_enabled", lambda hass, entry_id: False)
    hass = _FakeHass("20.0")

    assert _push(hass, entry, None) is None
    assert hass.services.calls == []
    assert logbook_calls == []


@pytest.mark.parametrize("current_state", [None, "unknown", "unavailable", "invalid"])
def test_missing_or_invalid_state_blocks(setup_push, current_state):
    clock, logbook_calls, entry = setup_push
    hass = _FakeHass(current_state)

    assert _push(hass, entry, None) is None
    assert hass.services.calls == []
    assert logbook_calls == []


@pytest.mark.parametrize(
    "month, day, hour, fold, after_hour, after_fold",
    [
        (3, 29, 1, 0, 3, 0),
        (10, 25, 2, 0, 2, 1),
    ],
)
def test_both_transports_use_elapsed_minutes_at_dst(
    setup_push, monkeypatch, month, day, hour, fold, after_hour, after_fold
):
    from zoneinfo import ZoneInfo

    from homeassistant.helpers import template

    clock, _, entry = setup_push
    hass = _FakeHass("21.5")
    entry.options.update(
        modbus_service="test.write", modbus_payload_template="value: 21.49"
    )
    monkeypatch.setattr(
        template,
        "Template",
        lambda *args: SimpleNamespace(
            async_render=lambda values: {"value": values["fake_temp"]}
        ),
        raising=False,
    )
    zone = ZoneInfo("Europe/Stockholm")
    last = datetime(2026, month, day, hour, 58, tzinfo=zone, fold=fold)
    monkeypatch.setitem(ohmigo._modbus_last_push_by_entry, entry.entry_id, last)
    for minute in (2, 3):
        clock[0] = datetime(
            2026, month, day, after_hour, minute, tzinfo=zone, fold=after_fold
        )
        _push(hass, entry, last)
        assert hass.services.calls == (
            []
            if minute == 2
            else [("test", "write", {"value": 21.49}, False), _expected_call()]
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"step": 0.2},
        {"min": -10.05},
        {"max": 1},
        {"unit_of_measurement": "°F"},
        {"restored": True},
        {"step": None},
    ],
)
def test_tenths_keepalive_and_capability_loss(setup_push, bad):
    clock, _, entry = setup_push
    entry.options["ohmigo_tenths"] = True
    hass = _FakeHass(None)
    attrs = {"min": -30, "max": 40, "step": 0.1, "unit_of_measurement": "°C"}
    hass.states.get = lambda _: SimpleNamespace(state="2.1", attributes=attrs)

    def send(old):
        return asyncio.run(ohmigo.async_push_ohmigo(hass, entry, 2.13, old))

    first = send(None)
    clock[0] += timedelta(minutes=4)
    assert send(first) == first
    clock[0] += timedelta(minutes=1)
    second = send(first)
    assert second == clock[0]
    clock[0] += timedelta(minutes=5)
    attrs.update(bad)
    assert send(second) is None
    assert [call[2]["value"] for call in hass.services.calls] == [2.1, 2.1]


def test_tenths_lost_during_unguarded_dispatch_requires_fresh_write(setup_push):
    clock, _, entry = setup_push
    entry.options["ohmigo_tenths"] = True
    hass = _FakeHass(None)
    hass.data = {"pumpsteer": {entry.entry_id: {}}}
    attrs = {"min": -30, "max": 40, "step": 0.1, "unit_of_measurement": "°C"}
    hass.states.get = lambda _: SimpleNamespace(state="2.1", attributes=attrs)

    def send(old):
        return asyncio.run(ohmigo.async_push_ohmigo(hass, entry, 2.13, old))

    def ready():
        return ohmigo.output_receipts_valid(hass, entry, entry.options, stamp, clock[0])

    original = hass.services.async_call

    async def shrink(*args, **kwargs):
        await original(*args, **kwargs)
        attrs["max"] = 1

    hass.services.async_call = shrink
    stamp = send(None)
    assert stamp == clock[0] and not ready()
    attrs["max"] = 40
    assert send(stamp) == stamp and not ready()
    clock[0] += timedelta(minutes=5)
    hass.services.async_call = original
    stamp = send(stamp)
    assert ready()
    attrs["max"] = 1
    assert not ready()
    attrs["max"] = 40
    assert not ready()


def test_tenths_warning_once_per_outage_and_receiver(setup_push, caplog):
    clock, _, entry = setup_push
    entry.options["ohmigo_tenths"] = True
    hass = _FakeHass(None)
    runtime = {"receiver_receipt": (clock[0], "number.ohmigo_test", 21.5)}
    hass.data = {"pumpsteer": {entry.entry_id: runtime}}
    hass.states.get = lambda _: None
    with caplog.at_level(logging.WARNING, logger=ohmigo.__name__):
        for _ in range(4):
            assert _push(hass, entry, None) is None
            assert "receiver_receipt" not in runtime
            clock[0] += timedelta(minutes=1)
        assert not hass.services.calls
        assert len(caplog.records) == 1
        entry.options["ohmigo_entity"] = "number.second"
        assert _push(hass, entry, None) is None
        assert len(caplog.records) == 2
        hass.states.get = lambda _: SimpleNamespace(
            state="21.5",
            attributes={
                "min": -30,
                "max": 40,
                "step": 0.1,
                "unit_of_measurement": "°C",
            },
        )
        stamp = _push(hass, entry, None)
        assert stamp == clock[0] and len(hass.services.calls) == 1
        assert runtime["receiver_receipt"][:2] == (stamp, "number.second")
        clock[0] += timedelta(minutes=5)
        hass.states.get = lambda _: None
        assert _push(hass, entry, stamp) is None
        assert len(caplog.records) == 3
        assert "receiver_receipt" not in runtime


@pytest.mark.parametrize("old", [None, False, True])
def test_auto_resolution_round_trip_and_metadata_loss(setup_push, old):
    clock, _, entry = setup_push
    if old is not None:
        entry.options["ohmigo_tenths"] = old
    hass = _FakeHass(None)
    runtime = {}
    hass.data = {"pumpsteer": {entry.entry_id: runtime}}
    attrs = {"min": -30, "max": 40, "step": 0.5, "unit_of_measurement": "°C"}
    entity = entry.options["ohmigo_entity"]
    hass.states.get = lambda _: SimpleNamespace(state="0", attributes=attrs)
    stamp = None

    def ready():
        return ohmigo.output_receipts_valid(hass, entry, entry.options, stamp, clock[0])

    def push():
        return asyncio.run(ohmigo.async_push_ohmigo(hass, entry, -3.27, stamp))

    for step in (0.5, 0.1, 0.5):
        attrs["step"] = step
        assert not ready()
        if stamp:
            assert push() == stamp and not ready()
        clock[0] += timedelta(minutes=5)
        stamp = push()
        assert ready()
        assert ohmigo.receiver_diagnostics(hass, entry, entity) == {
            "declared_step": step,
            "selected_step_c": step,
            "status": "compatible",
            "physical_verified": False,
        }
    assert [c[2]["value"] for c in hass.services.calls] == [-3.5, -3.3, -3.5]
    del attrs["step"]
    assert not ready()
    saved = ohmigo.declared_receiver(hass, entry)
    runtime.clear()
    ohmigo.restore_receiver(hass, entry, saved)
    clock[0] += timedelta(minutes=5)
    assert push() is None
    assert ohmigo.receiver_diagnostics(hass, entry, entity)["status"] == "metadata_lost"
    assert len(hass.services.calls) == 3


def test_rc1_explicit_tenths_without_declaration_stays_blocked(setup_push):
    _, _, entry = setup_push
    entry.options["ohmigo_tenths"] = True
    hass = _FakeHass("21")
    assert _push(hass, entry, None) is None
    assert not hass.services.calls
