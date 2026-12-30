"""Tests for the optional Ohmigo Active/Bypass Relay Guard."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components import pumpsteer
from custom_components.pumpsteer import ohmigo, relay_guard

ENTRY_ID = "relay-guard-test"
RELAY_ENTITY = "switch.ohmigo_relay"
PUSH_ENTITY = "switch.pumpsteer_ohmigo_push"
GUARD_ENTITY = "switch.pumpsteer_ohmigo_relay_guard"


class _FakeStates:
    def __init__(self):
        self.values = {}

    def get(self, entity_id):
        value = self.values.get(entity_id)
        if value is None:
            return None
        if hasattr(value, "state"):
            return value
        return SimpleNamespace(state=value, attributes={})

    def set(self, entity_id, state):
        self.values[entity_id] = state


class _FakeServices:
    def __init__(self, states):
        self.states = states
        self.calls = []
        self.on_call = None

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, data, blocking))
        if self.on_call is not None:
            self.on_call(len(self.calls))


class _FakeBus:
    def __init__(self):
        self.listeners = []

    def async_listen_once(self, event_type, callback):
        item = [event_type, callback, False]
        self.listeners.append(item)

        def unsubscribe():
            item[2] = True

        return unsubscribe


class _FakeHass:
    def __init__(self):
        self.states = _FakeStates()
        self.services = _FakeServices(self.states)
        self.bus = _FakeBus()
        self.is_running = False

    def async_create_task(self, coro):
        return asyncio.create_task(coro)


class _FakeRegistry:
    def async_get_entity_id(self, domain, platform, unique_id):
        assert domain == "switch"
        assert platform == "pumpsteer"
        mapping = {
            f"{ENTRY_ID}_ohmigo_enabled": PUSH_ENTITY,
            f"{ENTRY_ID}_ohmigo_relay_guard": GUARD_ENTITY,
        }
        return mapping.get(unique_id)


@pytest.fixture
def guard_setup(monkeypatch):
    hass = _FakeHass()
    entry = SimpleNamespace(
        entry_id=ENTRY_ID,
        data={},
        options={"ohmigo_relay_entity": RELAY_ENTITY},
    )
    registry = _FakeRegistry()
    monkeypatch.setattr(relay_guard.er, "async_get", lambda hass_obj: registry)

    original_sleep = asyncio.sleep

    async def fast_sleep(_seconds):
        await original_sleep(0)

    monkeypatch.setattr(relay_guard.asyncio, "sleep", fast_sleep)

    hass.states.set(GUARD_ENTITY, "on")
    hass.states.set(PUSH_ENTITY, "on")
    hass.states.set(RELAY_ENTITY, "off")

    manager = relay_guard.OhmigoRelayGuard(hass, entry, RELAY_ENTITY)
    # Unit boundary: represent one already validated successful number write.
    # The integrated watchdog tests exercise the real producer of this grant.
    manager._temperature_check = lambda: True
    return hass, entry, manager


def _run(coro):
    return asyncio.run(coro)


def _turn_on_calls(hass):
    return [
        call
        for call in hass.services.calls
        if call[0] == "switch" and call[1] == "turn_on"
    ]


def test_no_relay_configured_creates_no_guard():
    hass = _FakeHass()
    entry = SimpleNamespace(entry_id=ENTRY_ID, data={}, options={})

    assert relay_guard.create_relay_guard(hass, entry) is None


@pytest.mark.parametrize(
    ("guard_state", "push_state", "relay_state", "expected_status"),
    [
        ("off", "on", "off", "disarmed"),
        ("on", "off", "off", "inhibited_by_push"),
        ("on", "on", "unknown", "relay_unavailable"),
        ("on", "on", "unavailable", "relay_unavailable"),
    ],
)
def test_fail_closed_gates_send_no_command(
    guard_setup,
    guard_state,
    push_state,
    relay_state,
    expected_status,
):
    hass, _, manager = guard_setup
    hass.states.set(GUARD_ENTITY, guard_state)
    hass.states.set(PUSH_ENTITY, push_state)
    hass.states.set(RELAY_ENTITY, relay_state)

    assert _run(manager.async_check("test")) == expected_status
    assert _turn_on_calls(hass) == []


def test_first_attempt_must_be_confirmed_by_relay_state(guard_setup):
    hass, _, manager = guard_setup

    def succeed_on_first(attempt):
        if attempt == 1:
            hass.states.set(RELAY_ENTITY, "on")

    hass.services.on_call = succeed_on_first

    assert _run(manager.async_check("relay_off")) == "healthy"
    assert len(_turn_on_calls(hass)) == 1
    assert manager.diagnostics["last_recovery"] is not None
    assert manager.diagnostics["recovery_attempts"] == 1


def test_retries_are_bounded_and_later_success_is_verified(guard_setup):
    hass, _, manager = guard_setup

    def succeed_on_third(attempt):
        if attempt == 3:
            hass.states.set(RELAY_ENTITY, "on")

    hass.services.on_call = succeed_on_third

    assert _run(manager.async_check("relay_off")) == "healthy"
    assert len(_turn_on_calls(hass)) == 3
    assert manager.diagnostics["recovery_attempts"] == 3


def test_three_failed_attempts_end_in_failed_state(guard_setup):
    hass, _, manager = guard_setup

    assert _run(manager.async_check("relay_off")) == "failed"
    assert len(_turn_on_calls(hass)) == 3
    assert manager.diagnostics["last_failure"] is not None


@pytest.mark.parametrize(
    ("changed_entity", "new_state", "expected_status"),
    [
        (PUSH_ENTITY, "off", "inhibited_by_push"),
        (GUARD_ENTITY, "off", "disarmed"),
        (RELAY_ENTITY, "unavailable", "relay_unavailable"),
    ],
)
def test_gates_are_rechecked_between_retries(
    guard_setup,
    changed_entity,
    new_state,
    expected_status,
):
    hass, _, manager = guard_setup

    def change_gate_after_first(attempt):
        if attempt == 1:
            hass.states.set(changed_entity, new_state)

    hass.services.on_call = change_gate_after_first

    assert _run(manager.async_check("relay_off")) == expected_status
    assert len(_turn_on_calls(hass)) == 1


def test_safe_mode_does_not_inhibit_validated_output_recovery(guard_setup):
    hass, _, manager = guard_setup
    hass.states.set(
        "sensor.pumpsteer",
        SimpleNamespace(state="8.0", attributes={"mode": "safe_mode"}),
    )

    def succeed(attempt):
        if attempt == 1:
            hass.states.set(RELAY_ENTITY, "on")

    hass.services.on_call = succeed

    assert _run(manager.async_check("safe_mode")) == "healthy"
    assert len(_turn_on_calls(hass)) == 1


def test_repeated_scheduled_checks_do_not_overlap(guard_setup):
    hass, _, manager = guard_setup
    manager._started = True

    def succeed(attempt):
        if attempt == 1:
            hass.states.set(RELAY_ENTITY, "on")

    hass.services.on_call = succeed

    async def scenario():
        manager._schedule_check("first")
        task = manager._recovery_task
        assert task is not None

        manager._schedule_check("second")
        assert manager._recovery_task is task

        await task

    _run(scenario())
    assert len(_turn_on_calls(hass)) == 1


def test_start_and_stop_register_and_remove_all_listeners(guard_setup, monkeypatch):
    hass, _, manager = guard_setup
    removed = []
    state_callbacks = []

    def track_state(hass_obj, entity_ids, callback):
        state_callbacks.append((tuple(entity_ids), callback))

        def unsubscribe():
            removed.append("state")

        return unsubscribe

    def track_interval(hass_obj, callback, interval):
        def unsubscribe():
            removed.append("interval")

        return unsubscribe

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", track_state)
    monkeypatch.setattr(relay_guard, "async_track_time_interval", track_interval)

    original_listen_once = hass.bus.async_listen_once

    def listen_once(event_type, callback):
        unsubscribe = original_listen_once(event_type, callback)

        def wrapped_unsubscribe():
            removed.append("startup")
            unsubscribe()

        return wrapped_unsubscribe

    hass.bus.async_listen_once = listen_once

    manager.async_start()
    assert len(state_callbacks) == 1
    assert RELAY_ENTITY in state_callbacks[0][0]
    assert PUSH_ENTITY in state_callbacks[0][0]

    _run(manager.async_stop())

    assert sorted(removed) == ["interval", "startup", "state"]


def test_unavailable_to_off_state_change_schedules_recovery(guard_setup, monkeypatch):
    hass, _, manager = guard_setup
    callbacks = []

    def track_state(hass_obj, entity_ids, callback):
        callbacks.append(callback)
        return lambda: None

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", track_state)
    monkeypatch.setattr(
        relay_guard,
        "async_track_time_interval",
        lambda hass_obj, callback, interval: lambda: None,
    )

    def succeed(attempt):
        if attempt == 1:
            hass.states.set(RELAY_ENTITY, "on")

    hass.services.on_call = succeed

    async def scenario():
        manager.async_start()
        hass.states.set(RELAY_ENTITY, "off")
        event = SimpleNamespace(
            data={
                "old_state": SimpleNamespace(state="unavailable"),
                "new_state": SimpleNamespace(state="off"),
            }
        )
        callbacks[0](event)
        task = manager._recovery_task
        assert task is not None
        await task
        await manager.async_stop()

    _run(scenario())

    assert len(_turn_on_calls(hass)) == 1


def test_implicit_temperature_sources_cover_backup_and_additional_rooms(
    guard_setup, monkeypatch
):
    _, entry, guard = guard_setup
    entry.options.update(
        indoor_temp_entity="sensor.a",
        indoor_temp_entity_2="sensor.b",
        indoor_temp_entity_3="sensor.c",
        real_outdoor_entity="sensor.d",
        outdoor_temp_entity_2="sensor.e",
    )
    subscriptions = {}

    def track(_hass, entities, callback):
        subscriptions.update(dict.fromkeys(entities, callback))
        return subscriptions.clear

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", track)
    with guard.temperature_write(lambda: True) as valid:
        assert set(subscriptions) == {
            "sensor.a",
            "sensor.b",
            "sensor.c",
            "sensor.d",
            "sensor.e",
        }
        subscriptions["sensor.e"](None)
        assert not valid()
    assert subscriptions == {}


@pytest.fixture
def guarded_output(guard_setup, monkeypatch):
    hass, entry, manager = guard_setup
    manager._temperature_check = None
    manager._started = True
    hass.states.set("number.output", SimpleNamespace(state="0", attributes={}))
    entry.options.update(ohmigo_entity="number.output", ohmigo_interval_minutes=5)
    hass.data = {"pumpsteer": {ENTRY_ID: {"relay_guard": manager}}}
    clock = [datetime(2026, 11, 1, tzinfo=UTC)]
    monkeypatch.setattr(ohmigo.dt_util, "now", lambda: clock[0])

    def dispatch(_):
        if hass.services.calls[-1][0] == "switch":
            hass.states.set(RELAY_ENTITY, "on")

    hass.services.on_call = dispatch

    async def push(stamp):
        return await ohmigo.async_push_ohmigo(
            hass, entry, -3, stamp, temperature_check=lambda: True
        )

    def ready(stamp, grace=0):
        return ohmigo.output_receipts_valid(
            hass, entry, entry.options, stamp, clock[0], grace
        )

    return hass, entry, manager, clock, push, ready


def test_idle_guard_keeps_last_verified_write_and_failed_due_write_requires_base_retry(
    guarded_output,
):
    hass, _, manager, clock, push, ready = guarded_output

    async def scenario():
        hass.states.set(RELAY_ENTITY, "on")
        assert not ready(clock[0])
        stamp = await push(None)
        assert ready(stamp)
        clock[0] += timedelta(minutes=3)
        assert await manager.async_check("periodic") == "healthy"
        assert await push(stamp) == stamp and ready(stamp)
        assert [c[0] for c in hass.services.calls] == ["number", "switch"]
        clock[0] += timedelta(minutes=2)
        assert not ready(stamp) and ready(stamp, 300)
        original = hass.services.on_call

        def fail_number(_):
            raise RuntimeError("simulated number write failure")

        hass.services.on_call = fail_number
        assert await push(stamp) == stamp
        assert not ready(stamp, 300)
        await manager.async_check("periodic")
        assert not ready(stamp, 300)
        assert [c[0] for c in hass.services.calls] == ["number", "switch", "number"]
        hass.services.on_call = original
        after_retry = await push(stamp)
        assert after_retry > stamp and ready(after_retry)
        assert not ready(stamp, 300)
        assert [c[0] for c in hass.services.calls[-2:]] == ["number", "switch"]

    _run(scenario())


@pytest.mark.parametrize(
    ("entity", "lost"),
    [
        (GUARD_ENTITY, "off"),
        (PUSH_ENTITY, "off"),
        (RELAY_ENTITY, "off"),
        (RELAY_ENTITY, None),
    ],
)
def test_transient_guard_gate_loss_revokes_observation_until_next_write(
    guarded_output, entity, lost
):
    hass, _, manager, clock, push, ready = guarded_output

    async def scenario():
        stamp = await push(None)
        assert ready(stamp)
        calls = len(hass.services.calls)
        for value in (lost, "on"):
            hass.states.set(entity, value)
            if entity == GUARD_ENTITY:
                manager.async_guard_state_changed()
            else:
                manager._on_watched_state_change(
                    SimpleNamespace(data={"new_state": hass.states.get(entity)})
                )
        if manager._recovery_task is not None:
            await manager._recovery_task
        assert not ready(stamp)
        assert len(hass.services.calls) == calls
        clock[0] += timedelta(minutes=5)
        assert ready(await push(stamp))

    _run(scenario())


def test_guarded_receipt_bound_to_transport_and_watchdog(guarded_output, monkeypatch):
    hass, entry, _, clock, push, ready = guarded_output
    monkeypatch.setattr(pumpsteer, "_async_sync_panel", AsyncMock())
    hass.data["pumpsteer"][ENTRY_ID]["relay_entity"] = RELAY_ENTITY

    async def scenario():
        entry.options["ohmigo_interval_minutes"] = 14
        stamp = await push(None)
        assert ready(stamp)
        clock[0] += timedelta(minutes=15)
        assert not ready(stamp, 300)
        clock[0] = stamp + timedelta(minutes=1)
        entry.options["ohmigo_entity"] = "number.other"
        assert not ready(stamp)
        await pumpsteer._async_options_updated(hass, entry)
        entry.options["ohmigo_entity"] = "number.output"
        await pumpsteer._async_options_updated(hass, entry)
        assert not ready(stamp)

    _run(scenario())


def test_guard_gate_flap_while_number_is_in_flight_revokes_pending_receipt(
    guarded_output,
):
    hass, _, manager, clock, push, ready = guarded_output
    original = hass.services.on_call

    def interrupt(attempt):
        original(attempt)
        if hass.services.calls[-1][0] == "number":
            for value in ("off", "on"):
                hass.states.set(PUSH_ENTITY, value)
                manager._on_watched_state_change(
                    SimpleNamespace(data={"new_state": hass.states.get(PUSH_ENTITY)})
                )

    async def scenario():
        stamp = await push(None)
        assert ready(stamp)
        clock[0] += timedelta(minutes=5)
        hass.services.on_call = interrupt
        stamp = await push(stamp)
        assert not ready(stamp)
        hass.services.on_call = original
        clock[0] += timedelta(minutes=5)
        assert ready(await push(stamp))

    _run(scenario())


@pytest.mark.parametrize("replacement", ["switch.replacement", ""])
def test_old_guard_cannot_activate_previous_target_during_reload(
    guard_setup, replacement
):
    hass, entry, manager = guard_setup
    entry.options["ohmigo_relay_entity"] = replacement
    assert _run(manager.async_check("reload_pending")) == "disarmed"
    assert not _turn_on_calls(hass)


@pytest.mark.parametrize("failure", ["error", "invalid", "removed"])
def test_later_clock_report_cannot_restore_revoked_grant(
    guard_setup, monkeypatch, failure
):
    _, _, guard = guard_setup
    listeners = []

    def track(hass, sources, callback):
        listeners.append(callback)
        return listeners.clear

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", track)
    old = SimpleNamespace(state="0", attributes={"source_report_clock": "10:00"})
    new = SimpleNamespace(state="0", attributes={"source_report_clock": "10:01"})
    event = SimpleNamespace(data={"old_state": old, "new_state": new})

    def check():
        if failure == "error":
            raise ValueError("unreadable input")
        return failure != "invalid"

    with guard.temperature_write(check, source_entities=("sensor.outdoor",)) as valid:
        if failure == "error":
            with pytest.raises(ValueError):
                listeners[0](event)
        elif failure == "removed":
            listeners[0](SimpleNamespace(data={"old_state": old, "new_state": None}))
        else:
            listeners[0](event)
        failure = None
        listeners[0](event)
        assert not valid()
    assert not listeners


def test_tenths_guard_requires_compatible_receiver_during_write(guarded_output):
    hass, entry, manager, clock, _, ready = guarded_output
    receiver = SimpleNamespace(
        state="0",
        attributes={"unit_of_measurement": "°C", "step": 0.1, "min": -40, "max": 50},
    )
    hass.states.set("number.output", receiver)
    hass.states.set(RELAY_ENTITY, "on")

    async def send(old):
        return await ohmigo.async_push_ohmigo(
            hass, entry, -3.14, old, temperature_check=lambda: True
        )

    async def scenario():
        stamp = await send(None)
        assert ready(stamp)
        assert hass.services.calls[0][2]["value"] == -3.1
        receiver.attributes["step"] = 0.5
        assert not ready(stamp)
        receiver.attributes["step"] = 0.1
        assert not ready(stamp)
        clock[0] += timedelta(minutes=5)
        hass.services.on_call = lambda _: receiver.attributes.update(step=0.5)
        changed = await send(stamp)
        assert not ready(changed)
        assert [c[0] for c in hass.services.calls] == ["number", "switch", "number"]

    _run(scenario())


@pytest.mark.parametrize("step", [0.1, 0.5])
@pytest.mark.parametrize(
    "outcome",
    [
        "reported",
        "unknown",
        "changed",
        "unavailable",
        "restored",
        "no_step",
        "wrong_value",
    ],
)
def test_unknown_start_requires_live_grid_and_numeric_return(
    guarded_output, monkeypatch, step, outcome
):
    hass, entry, manager, clock, push, ready = guarded_output
    attrs = {"min": -40, "max": 60, "unit_of_measurement": "°C", "step": step}
    if outcome == "restored":
        attrs["restored"] = True
    if outcome == "no_step":
        del attrs["step"]
    entity = entry.options["ohmigo_entity"]
    hass.states.set(
        entity,
        SimpleNamespace(
            state="unavailable" if outcome == "unavailable" else "unknown",
            attributes=attrs,
        ),
    )
    listeners = []

    def track(hass, ids, callback):
        listeners.append(callback)
        return listeners.clear

    monkeypatch.setattr(ohmigo, "async_track_state_change_event", track)
    ohmigo.watch_receiver(hass, entry)
    original = hass.services.on_call

    def report(value, metadata):
        new = SimpleNamespace(state=value, attributes=metadata)
        hass.states.set(entity, new)
        listeners[0](SimpleNamespace(data={"new_state": new}))

    def dispatch(n):
        original(n)
        if hass.services.calls[-1][0] == "number" and outcome != "unknown":
            if outcome == "changed":
                report("0", {**attrs, "step": 0.5 if step == 0.1 else 0.1})
            report("1" if outcome == "wrong_value" else "-3", attrs)

    hass.services.on_call = dispatch
    stamp = _run(push(None))
    services = [c[0] for c in hass.services.calls]
    if outcome in ("unavailable", "restored", "no_step"):
        assert not services and stamp is None
    elif outcome == "reported":
        assert services == ["number", "switch"] and ready(stamp)
        report("unknown", attrs)
        assert not ready(stamp)
        assert _run(push(stamp)) == stamp and len(hass.services.calls) == 2
        clock[0] += timedelta(minutes=5)
        assert ready(_run(push(stamp)))
        assert [c[0] for c in hass.services.calls] == ["number", "switch"] * 2
    else:
        assert services == ["number"] and not ready(stamp)
        report("-3", attrs)
        assert not ready(stamp)


def test_watchdog_renewal_not_recovery(guarded_output, monkeypatch):
    hass, _, manager, clock, push, ready = guarded_output
    sleeps = []

    async def sleep(dt):
        sleeps.append(dt)

    monkeypatch.setattr(relay_guard.asyncio, "sleep", sleep)
    changes = []
    manager.async_add_listener(lambda: changes.append(manager.status))

    async def scenario():
        stamp = await push(None)
        assert ready(stamp) and relay_guard._VERIFY_SECONDS in sleeps
        sleeps.clear()
        changes.clear()
        clock[0] += timedelta(minutes=5)
        assert await manager.async_check("periodic") == "healthy"
        stamp = await push(stamp)
        assert ready(stamp) and not sleeps and not changes
        assert [x[0] for x in hass.services.calls] == ["number", "switch"] * 2
        clock[0] += timedelta(seconds=900)
        assert await manager.async_check("periodic") == "awaiting_temperature_output"
        assert not ready(stamp)

    asyncio.run(scenario())


def test_expired_confirmation_requires_full_verification(guarded_output, monkeypatch):
    _, _, manager, clock, push, ready = guarded_output
    sleeps = []

    async def sleep(dt):
        sleeps.append(dt)

    monkeypatch.setattr(relay_guard.asyncio, "sleep", sleep)
    stamp = asyncio.run(push(None))
    assert manager.status == "healthy"
    sleeps.clear()
    clock[0] += timedelta(minutes=16)
    assert ready(asyncio.run(push(stamp))) and relay_guard._VERIFY_SECONDS in sleeps
