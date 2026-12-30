"""Actual controller/Guard code with stubbed HA and a simulated receiver."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_temperature_input_safety import control, setup_sensor  # noqa: F401

from custom_components.pumpsteer import ohmigo, relay_guard


class Receiver:
    """Two explicit hypotheses; number resets are NOT hardware facts."""

    def __init__(self, clock, number_renews=False):
        self.clock = clock
        self.number_renews = number_renews
        self.active_at = None
        self.value = None
        self.connected = True
        self.calls = []

    @property
    def connected(self):
        return self._connected

    @connected.setter
    def connected(self, value):
        self._connected = value
        if not value:
            self.active_at = None  # loss latches BYPASS until another ACTIVE

    @property
    def active(self):
        return (
            self.connected
            and self.active_at is not None
            and (self.clock[0] - self.active_at).total_seconds() < 900
        )

    async def dispatch(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, data, blocking))
        if not self.connected:
            raise RuntimeError("simulated communication failure")
        if domain == "number":
            self.value = data["value"]
            if self.number_renews and self.active:
                self.active_at = self.clock[0]
        elif domain == "switch":
            self.active_at = self.clock[0]


@pytest.fixture
def rig(request, monkeypatch):
    sensor, states, clock = request.getfixturevalue("control")
    entry = sensor._config_entry
    entry.options.pop("modbus_service")
    entry.options["ohmigo_relay_entity"] = "switch.relay"
    states["switch.guard"] = SimpleNamespace(state="on", attributes={})
    states["switch.relay"] = SimpleNamespace(state="off", attributes={})
    registry = SimpleNamespace(
        async_get_entity_id=lambda domain, platform, uid: (
            "switch.guard"
            if uid.endswith("_ohmigo_relay_guard")
            else "switch.push"
            if uid.endswith("_ohmigo_enabled")
            else None
        )
    )
    monkeypatch.setattr(ohmigo.er, "async_get", lambda hass: registry)
    manager = relay_guard.OhmigoRelayGuard(sensor.hass, entry, "switch.relay")
    manager._started = True
    sensor.hass.data = {"pumpsteer": {entry.entry_id: {"relay_guard": manager}}}
    sensor.hass.async_create_task = asyncio.create_task
    receiver = Receiver(clock)

    async def dispatch(domain, service, data, blocking=False):
        await receiver.dispatch(domain, service, data, blocking)
        if domain == "switch" and receiver.connected:
            states["switch.relay"].state = "on"

    sensor.hass.services.async_call = dispatch
    original_sleep = asyncio.sleep

    async def fast_sleep(seconds):
        await original_sleep(0)

    monkeypatch.setattr(relay_guard.asyncio, "sleep", fast_sleep)
    return sensor, states, clock, manager, receiver


async def update(sensor, manager):
    await sensor.async_update()
    if manager._recovery_task is not None:
        await manager._recovery_task


@pytest.mark.parametrize("replacement", [None, "number.other_output"])
def test_output_changed_during_number_await_cannot_authorize_active(rig, replacement):
    sensor, states, clock, manager, receiver = rig
    states["number.other_output"] = states["number.ohmigo_test"]
    original = sensor.hass.services.async_call

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def dispatch(domain, service, data, blocking=False):
            await original(domain, service, data, blocking)
            if domain == "number":
                entered.set()
                await release.wait()

        sensor.hass.services.async_call = dispatch
        task = asyncio.create_task(sensor.async_update())
        await entered.wait()
        if replacement is None:
            sensor._config_entry.options.pop("ohmigo_entity")
        else:
            sensor._config_entry.options["ohmigo_entity"] = replacement
        await sensor.async_options_update_listener(sensor.hass, sensor._config_entry)
        release.set()
        await task
        assert len(receiver.calls) == 1
        assert receiver.calls[0][2]["entity_id"] == "number.ohmigo_test"
        assert not receiver.active
        await manager.async_check("changed_output_without_new_write")
        assert len(receiver.calls) == 1

        sensor.hass.services.async_call = original
        sensor._config_entry.options["ohmigo_entity"] = "number.other_output"
        clock[0] += timedelta(minutes=5)
        await update(sensor, manager)
        assert receiver.calls[-2][0] == "number"
        assert receiver.calls[-2][2]["entity_id"] == "number.other_output"
        assert receiver.calls[-1][0] == "switch"
        assert receiver.active

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["stabilization", "retry"])
def test_output_change_revokes_grant_before_guard_attempt(rig, monkeypatch, stage):
    sensor, states, clock, manager, receiver = rig
    fast_sleep = relay_guard.asyncio.sleep
    original = sensor.hass.services.async_call
    attempts = []

    async def delayed(seconds):
        if stage == "stabilization" and seconds == 2:
            sensor._config_entry.options["ohmigo_entity"] = "number.other_output"
        await fast_sleep(seconds)

    async def dispatch(domain, service, data, blocking=False):
        if domain == "switch":
            attempts.append(data)
            sensor._config_entry.options.pop("ohmigo_entity")
            raise RuntimeError("simulated ACTIVE failure while options change")
        await original(domain, service, data, blocking)

    monkeypatch.setattr(relay_guard.asyncio, "sleep", delayed)
    sensor.hass.services.async_call = dispatch
    asyncio.run(update(sensor, manager))
    assert len(attempts) == (0 if stage == "stabilization" else 1)
    assert not receiver.active
    assert len(receiver.calls) == 1


def test_cancelled_number_write_cannot_save_active_grant(rig):
    sensor, states, clock, manager, receiver = rig
    original = sensor.hass.services.async_call

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def dispatch(domain, service, data, blocking=False):
            await original(domain, service, data, blocking)
            if domain == "number":
                entered.set()
                await release.wait()

        sensor.hass.services.async_call = dispatch
        task = asyncio.create_task(sensor.async_update())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await manager.async_check("cancelled_output")
        assert len(receiver.calls) == 1
        assert not receiver.active
        sensor.hass.services.async_call = original
        await update(sensor, manager)
        assert receiver.active

    asyncio.run(scenario())


def test_guard_does_not_activate_without_validated_temperature_write(rig):
    sensor, states, clock, manager, receiver = rig
    states["sensor.outdoor"].state = "unavailable"

    async def scenario():
        await update(sensor, manager)
        await manager.async_check("watchdog_bypass")

    asyncio.run(scenario())
    assert receiver.calls == []


@pytest.mark.parametrize("number_renews", [False, True])
def test_normal_push_keeps_active_with_distinct_watchdog(rig, number_renews):
    sensor, states, clock, manager, receiver = rig
    receiver.number_renews = number_renews

    async def scenario():
        for minute in range(31):
            if minute:
                clock[0] += timedelta(minutes=1)
            await update(sensor, manager)
            assert receiver.active, (minute, receiver.calls)
        active = [call for call in receiver.calls if call[0] == "switch"]
        number = [call for call in receiver.calls if call[0] == "number"]
        assert len(active) == len(number) == 7
        assert all(call[3] for call in number)

    asyncio.run(scenario())


@pytest.mark.parametrize("number_renews", [False, True])
def test_invalid_sources_cannot_recover_old_command_after_watchdog(rig, number_renews):
    sensor, states, clock, manager, receiver = rig
    receiver.number_renews = number_renews

    async def scenario():
        await update(sensor, manager)
        assert receiver.active
        before = len(receiver.calls)
        states["sensor.outdoor"].state = "unavailable"
        for _ in range(4):
            clock[0] += timedelta(seconds=300)
            states["switch.relay"].state = "on" if receiver.active else "off"
            await update(sensor, manager)
            await manager.async_check("periodic")
        assert not receiver.active
        assert len(receiver.calls) == before
        states["sensor.outdoor"].state = "-4"
        await manager.async_check("source_recovered_before_output")
        assert not receiver.active
        await update(sensor, manager)
        assert receiver.active
        assert receiver.calls[-2][0] == "number"
        assert receiver.calls[-1][0] == "switch"

    asyncio.run(scenario())


def test_restored_startup_and_recovery_before_next_write(rig):
    sensor, states, clock, manager, receiver = rig

    async def scenario():
        for key in ("sensor.indoor", "sensor.outdoor"):
            states[key].attributes = {"restored": True}
        await update(sensor, manager)
        await manager.async_check("startup")
        assert receiver.calls == []
        for key in ("sensor.indoor", "sensor.outdoor"):
            states[key].attributes = {}
        await update(sensor, manager)
        assert receiver.active
        before = len(receiver.calls)
        states["sensor.outdoor"].state = "unavailable"
        await update(sensor, manager)
        states["switch.relay"].state = "off"
        states["sensor.outdoor"].state = "-4"
        clock[0] += timedelta(seconds=1)
        await update(sensor, manager)
        await manager.async_check("recovered_before_output_interval")
        assert len(receiver.calls) == before

    asyncio.run(scenario())


def test_number_failure_does_not_authorize_active(rig):
    sensor, states, clock, manager, receiver = rig
    receiver.connected = False

    async def scenario():
        await update(sensor, manager)
        receiver.connected = True
        await manager.async_check("mqtt_reconnected")
        assert not receiver.active
        assert all(call[0] == "number" for call in receiver.calls)
        await update(sensor, manager)
        assert receiver.active

    asyncio.run(scenario())


def test_safe_mode_authentic_outdoor_keeps_active(rig):
    sensor, states, clock, manager, receiver = rig
    states.pop("sensor.indoor")

    async def scenario():
        for _ in range(5):
            await update(sensor, manager)
            assert receiver.active
            assert receiver.value == -3.5
            clock[0] += timedelta(seconds=300)

    asyncio.run(scenario())


@pytest.mark.parametrize("gate", ["switch.guard", "switch.push", "switch.relay"])
def test_ineligible_grant_cannot_be_saved_for_later(rig, gate):
    sensor, states, clock, manager, receiver = rig

    async def scenario():
        states[gate].state = "unavailable" if gate == "switch.relay" else "off"
        await update(sensor, manager)
        before = len(receiver.calls)
        states[gate].state = "off" if gate == "switch.relay" else "on"
        await manager.async_check("gate_reenabled_without_write")
        assert len(receiver.calls) == before

    asyncio.run(scenario())


def test_new_grant_during_recovery_is_also_consumed(rig):
    sensor, states, clock, manager, receiver = rig
    original = sensor.hass.services.async_call

    async def dispatch(domain, service, data, blocking=False):
        await original(domain, service, data, blocking)
        if domain == "switch":
            manager._temperature_check = lambda: True

    sensor.hass.services.async_call = dispatch

    async def scenario():
        await update(sensor, manager)
        before = len(receiver.calls)
        await manager.async_check("periodic")
        assert len(receiver.calls) == before

    asyncio.run(scenario())


@pytest.mark.parametrize("minutes", [15, 20, 60, 0, float("nan")])
def test_unsafe_output_interval_cannot_authorize_active(rig, minutes):
    sensor, states, clock, manager, receiver = rig
    sensor._config_entry.options["ohmigo_interval_minutes"] = minutes

    async def scenario():
        await update(sensor, manager)
        assert not receiver.active
        assert all(call[0] != "switch" for call in receiver.calls)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["mqtt", "power"])
def test_communication_loss_bypasses_and_requires_new_delivered_write(rig, failure):
    sensor, states, clock, manager, receiver = rig

    async def scenario():
        await update(sensor, manager)
        assert receiver.active
        receiver.connected = False  # both losses mean no delivery and BYPASS
        assert not receiver.active
        states["switch.relay"].state = "off"
        clock[0] += timedelta(seconds=300)
        await update(sensor, manager)
        assert not receiver.active
        receiver.connected = True
        before = len(receiver.calls)
        await manager.async_check("reconnect")
        assert len(receiver.calls) == before
        assert not receiver.active
        await update(sensor, manager)
        assert receiver.active

    asyncio.run(scenario())


@pytest.mark.parametrize("reported_relay", ["on", "off", "unknown", "unavailable"])
def test_restored_relay_state_cannot_authorize_without_new_write(rig, reported_relay):
    sensor, states, clock, manager, receiver = rig
    states["switch.relay"].state = reported_relay
    states["switch.relay"].attributes = {"restored": True}
    asyncio.run(manager.async_check("restored_registry_state"))
    assert receiver.calls == []


def test_active_service_failures_are_bounded_and_not_independently_retried(rig):
    sensor, states, clock, manager, receiver = rig
    original = sensor.hass.services.async_call
    attempts = []

    async def dispatch(domain, service, data, blocking=False):
        if domain == "switch":
            attempts.append(data)
            raise RuntimeError("simulated ACTIVE delivery failure")
        await original(domain, service, data, blocking)

    sensor.hass.services.async_call = dispatch

    async def scenario():
        await update(sensor, manager)
        assert len(attempts) == 3
        assert not receiver.active
        await manager.async_check("periodic")
        await update(sensor, manager)
        assert len(attempts) == 3
        sensor.hass.services.async_call = original
        clock[0] += timedelta(seconds=300)
        await update(sensor, manager)
        assert receiver.active

    asyncio.run(scenario())


def test_source_flap_during_guard_stabilization_revokes_grant(rig, monkeypatch):
    sensor, states, clock, manager, receiver = rig
    listeners = []

    def subscribe(hass, entities, listener):
        listeners.append(listener)
        return lambda: listeners.remove(listener)

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", subscribe)
    fast_sleep = relay_guard.asyncio.sleep

    async def flap(seconds):
        if seconds == 2:
            states["sensor.outdoor"].state = "unavailable"
            for callback in list(listeners):
                callback(SimpleNamespace(data={"entity_id": "sensor.outdoor"}))
            states["sensor.outdoor"].state = "-3.3"
        await fast_sleep(seconds)

    monkeypatch.setattr(relay_guard.asyncio, "sleep", flap)
    asyncio.run(update(sensor, manager))
    assert not receiver.active
    assert all(call[0] == "number" for call in receiver.calls)
    assert listeners == []


def test_sensor_stall_and_backward_ha_clock_cannot_extend_active(rig):
    sensor, states, clock, manager, receiver = rig
    receiver.clock = [clock[0]]  # independent, monotonic receiver timeline

    async def scenario():
        await update(sensor, manager)
        assert receiver.active
        clock[0] -= timedelta(days=1)
        receiver.clock[0] += timedelta(seconds=900)
        states["switch.relay"].state = "off"
        await update(sensor, manager)  # temperature interval is not yet due
        await manager.async_check("periodic")
        assert not receiver.active
        assert len(receiver.calls) == 2

    asyncio.run(scenario())


def test_flap_during_number_await_does_not_authorize_active(rig, monkeypatch):
    sensor, states, clock, manager, receiver = rig
    listeners = []
    original = sensor.hass.services.async_call

    def subscribe(hass, entities, listener):
        listeners.append(listener)
        return lambda: listeners.remove(listener)

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", subscribe)

    async def dispatch(domain, service, data, blocking=False):
        await original(domain, service, data, blocking)
        if domain == "number":
            states["sensor.outdoor"].state = "unavailable"
            for callback in list(listeners):
                callback(SimpleNamespace(data={"entity_id": "sensor.outdoor"}))
            states["sensor.outdoor"].state = "-3.3"
            await asyncio.sleep(0)

    sensor.hass.services.async_call = dispatch
    asyncio.run(update(sensor, manager))
    assert all(call[0] == "number" for call in receiver.calls)
    assert not receiver.active
    assert listeners == []


def test_unload_while_number_handler_waits_cannot_activate(rig):
    sensor, states, clock, manager, receiver = rig
    original = sensor.hass.services.async_call

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def dispatch(domain, service, data, blocking=False):
            if domain == "number":
                entered.set()
                await release.wait()
            await original(domain, service, data, blocking)

        sensor.hass.services.async_call = dispatch
        task = asyncio.create_task(sensor.async_update())
        await entered.wait()
        sensor._temperature_unloaded = True
        await manager.async_stop()
        release.set()
        await task
        assert not receiver.active
        assert all(call[0] == "number" for call in receiver.calls)
        # A new instance (reload) also starts without old authorization.
        replacement = relay_guard.OhmigoRelayGuard(
            sensor.hass, sensor._config_entry, "switch.relay"
        )
        await replacement.async_check("reload")
        assert not receiver.active

    asyncio.run(scenario())


@pytest.mark.parametrize("recovery", ["new_report", "clock_catches_up"])
def test_clock_backwards_then_reload_rejects_future_reports(rig, monkeypatch, recovery):
    sensor, states, clock, manager, receiver = rig
    before_clock_change = clock[0]
    for key in ("sensor.indoor", "sensor.outdoor"):
        states[key].last_reported = before_clock_change
    clock[0] -= timedelta(hours=1)
    sensor.hass.is_running = True
    sensor.hass.bus = SimpleNamespace(async_listen_once=lambda *args: lambda: None)
    sensor._config_entry.add_update_listener = lambda callback: lambda: None

    async def no_extra():
        return None

    monkeypatch.setattr(sensor, "async_get_last_extra_data", no_extra, raising=False)

    async def scenario():
        # Fresh instance activation (reload), with old states now in the future.
        await sensor.async_added_to_hass()
        if manager._recovery_task is not None:
            await manager._recovery_task
        await manager.async_check("reload")
        assert receiver.calls == []
        assert not receiver.active
        if recovery == "new_report":
            clock[0] += timedelta(seconds=1)
            for key in ("sensor.indoor", "sensor.outdoor"):
                states[key].last_reported = clock[0]
        else:
            # Change-only sensors (#290): no new report, the clock passes it.
            clock[0] = before_clock_change - timedelta(seconds=1)
            await update(sensor, manager)
            assert receiver.calls == []  # Report still one second in the future.
            clock[0] = before_clock_change  # Clock has caught up.
        await update(sensor, manager)
        assert [call[0] for call in receiver.calls] == ["number", "switch"]
        assert receiver.active

    asyncio.run(scenario())


def test_specific_source_list_latches_change_during_number_write(rig, monkeypatch):
    sensor, _, clock, _, receiver = rig
    sources = ("sensor.outdoor", "sensor.zone")
    watched = {}
    dispatch = sensor.hass.services.async_call

    def subscribe(hass, entities, listener):
        watched.update(dict.fromkeys(entities, listener))
        return watched.clear

    async def flap(domain, service, data, blocking=False):
        await dispatch(domain, service, data, blocking)
        if domain == "number":
            assert set(watched) == set(sources)
            watched["sensor.zone"](SimpleNamespace(data={"entity_id": "sensor.zone"}))

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", subscribe)
    sensor.hass.services.async_call = flap
    receipt = asyncio.run(
        ohmigo.async_push_ohmigo(
            sensor.hass,
            sensor._config_entry,
            1.25,
            None,
            temperature_check=lambda: True,
            temperature_sources=sources,
        )
    )
    assert receipt == clock[0]
    assert [call[0] for call in receiver.calls] == ["number"]
    assert not receiver.active
    assert not watched


@pytest.mark.parametrize("stage", ["number", "stabilize", "verify"])
@pytest.mark.parametrize(
    "change",
    [
        "clock",
        "temperature",
        "source",
        "weights",
        "restored",
        "unit",
        "lost",
        "unknown_attribute",
    ],
)
def test_report_clock_during_guarded_write(rig, monkeypatch, stage, change):
    sensor, states, clock, manager, receiver = rig
    entity = "sensor.outdoor"
    original = states[entity]
    original.attributes = {
        "source_report_clock": "09:22:00",
        "unit_of_measurement": "°C",
    }
    if stage == "verify":
        states["switch.relay"].state = "on"
    listeners = []

    def subscribe(hass, entities, listener):
        assert entity in entities
        listeners.append(listener)
        return lambda: listeners.remove(listener)

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", subscribe)
    events = []
    samples = []
    monkeypatch.setattr(
        sensor, "_send_savings_sample", lambda *args, **kwargs: samples.append(kwargs)
    )

    def report():
        attrs = {**original.attributes, "source_report_clock": "09:23:00"}
        attrs.update(
            {
                "source": {"selected_source": "sensor.other"},
                "weights": {"source_weights": {"sensor.other": 1}},
                "restored": {"restored": True},
                "unit": {"unit_of_measurement": "°F"},
                "unknown_attribute": {"quality": "bad"},
            }.get(change, {})
        )
        value = {"temperature": "-3.2", "lost": "unavailable"}.get(
            change, original.state
        )
        new = SimpleNamespace(state=value, attributes=attrs)
        # Deliver both edges even if the current HA value has already recovered.
        for old_state, new_state in ((original, new), (new, original)):
            states[entity] = new_state
            for listener in list(listeners):
                events.append(new_state)
                listener(
                    SimpleNamespace(
                        data={
                            "entity_id": entity,
                            "old_state": old_state,
                            "new_state": new_state,
                        }
                    )
                )
            if change == "clock":
                break

    dispatch = sensor.hass.services.async_call
    sleep = relay_guard.asyncio.sleep

    async def write(domain, service, data, blocking=False):
        await dispatch(domain, service, data, blocking)
        if domain == "number" and stage == "number":
            report()

    async def wait(seconds):
        if (stage, seconds) in (("stabilize", 2), ("verify", 3)):
            report()
        await sleep(seconds)

    sensor.hass.services.async_call = write
    monkeypatch.setattr(relay_guard.asyncio, "sleep", wait)
    asyncio.run(update(sensor, manager))
    assert events and not listeners
    confirmed = manager.confirms_output(sensor._ohmigo_last_push, clock[0])
    assert confirmed is (change == "clock")
    assert samples[-1]["action_confirmed"] is confirmed
    assert receiver.active is (stage == "verify" or change == "clock")


def test_reload_keeps_receiver_evidence_but_never_restores_a_grant(rig, monkeypatch):
    from unittest.mock import AsyncMock
    from homeassistant.helpers import restore_state

    sensor, states, _, _, receiver = rig
    entry = sensor._config_entry
    entity = entry.options["ohmigo_entity"]
    runtime = sensor.hass.data["pumpsteer"][entry.entry_id]
    runtime["declared_receiver"] = entity
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    snapshot = sensor.extra_restore_state_data.as_dict()
    assert snapshot["declared_receiver"] == entity
    del runtime["declared_receiver"]
    sensor.hass.is_running = True
    sensor.hass.bus = SimpleNamespace(async_listen_once=lambda *args: lambda: None)
    entry.add_update_listener = lambda callback: lambda: None
    sensor.async_get_last_state = AsyncMock(return_value=None)
    sensor.async_get_last_extra_data = AsyncMock(
        return_value=SimpleNamespace(as_dict=lambda: snapshot)
    )
    states[entity].attributes = {"unit_of_measurement": "°C", "min": -40, "max": 60}
    asyncio.run(sensor.async_added_to_hass())
    assert (
        sensor.extra_state_attributes["ohmigo_resolution"]["status"] == "metadata_lost"
    )
    assert receiver.calls == [] and "receiver_receipt" not in runtime


@pytest.mark.parametrize("sensor_first", [True, False, "during"])
def test_receiver_listener_order_keeps_fresh_receipt(rig, monkeypatch, sensor_first):
    from custom_components import pumpsteer
    from unittest.mock import AsyncMock

    sensor, states, clock, manager, receiver = rig
    hass, entry = sensor.hass, sensor._config_entry
    runtime = hass.data["pumpsteer"][entry.entry_id]
    runtime["relay_entity"] = "switch.relay"
    monkeypatch.setattr(pumpsteer, "_async_sync_panel", AsyncMock())
    ohmigo.watch_receiver(hass, entry)

    async def scenario():
        states["number.next"] = SimpleNamespace(
            state="1",
            attributes={
                "unit_of_measurement": "°C",
                "step": 0.1,
                "min": -40,
                "max": 60,
            },
        )
        entry.options["ohmigo_entity"] = "number.next"
        callbacks = [
            sensor.async_options_update_listener,
            pumpsteer._async_options_updated,
        ]
        if sensor_first == "during":
            original = hass.services.async_call

            async def dispatch(domain, *args, **kwargs):
                if domain == "number":
                    await pumpsteer._async_options_updated(hass, entry)
                await original(domain, *args, **kwargs)

            hass.services.async_call = dispatch
            await callbacks[0](hass, entry)
        else:
            for callback in callbacks if sensor_first else reversed(callbacks):
                await callback(hass, entry)
        assert runtime["watched_receiver"] == "number.next"
        assert [c[0] for c in receiver.calls] == ["number", "switch"]
        assert ohmigo.output_receipts_valid(
            hass, entry, entry.options, sensor._ohmigo_last_push, clock[0]
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("repeat", [False, True])
def test_interrupted_write_revalidates_once_even_if_value_recovers(
    rig, monkeypatch, repeat
):
    sensor, states, clock, manager, receiver = rig
    listeners = []

    def track(hass, entities, callback):
        listeners.append(callback)
        return lambda: listeners.remove(callback)

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", track)
    dispatch = sensor.hass.services.async_call

    async def write(domain, service, data, blocking=False):
        await dispatch(domain, service, data, blocking)
        if domain == "number":
            original = states["sensor.outdoor"]
            changed = SimpleNamespace(state="5.2", attributes={})
            for old, new in ((original, changed), (changed, original)):
                states["sensor.outdoor"] = new
                for cb in list(listeners):
                    cb(SimpleNamespace(data={"old_state": old, "new_state": new}))

    async def scenario():
        sensor.hass.services.async_call = write
        await update(sensor, manager)
        assert not receiver.active and sensor.state is None
        assert (
            sensor.extra_state_attributes["temperature_input_status"] == "interrupted"
        )
        if not repeat:
            sensor.hass.services.async_call = dispatch
        for _ in range(3):
            clock[0] += timedelta(seconds=30)
            await update(sensor, manager)
        numbers = [c[2]["value"] for c in receiver.calls if c[0] == "number"]
        assert len(numbers) == 2 and numbers[0] == numbers[1]
        assert manager.confirms_output(sensor._ohmigo_last_push, clock[0]) is (
            not repeat
        )
        assert receiver.active is (not repeat)
        assert not listeners

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "event", ["bounce", "linkquality", "loss", "composition", "invalid_after_tick"]
)
def test_dispatch_bounce_never_confirms_or_hides_a_real_fault(rig, monkeypatch, event):
    s, states, clock, guard, receiver = rig
    listeners = []

    def track(hass, entities, callback):
        listeners.append(callback)
        return lambda: listeners.remove(callback)

    monkeypatch.setattr(relay_guard, "async_track_state_change_event", track)
    dispatch = s.hass.services.async_call

    async def write(domain, service, data, blocking=False):
        await dispatch(domain, service, data, blocking)
        if domain != "number":
            return
        key = "sensor.outdoor"
        old = states[key]
        for x in ["bounce", "loss"] if event == "invalid_after_tick" else [event]:
            new = SimpleNamespace(
                state={"bounce": "5.2", "loss": "unavailable"}.get(x, old.state),
                attributes={
                    **old.attributes,
                    **{
                        "linkquality": {"linkquality": 112},
                        "composition": {"selected_source": "other"},
                    }.get(x, {}),
                },
                last_reported=clock[0],
            )
            for state in [new, old]:
                previous = states[key]
                states[key] = state
                for cb in list(listeners):
                    cb(
                        SimpleNamespace(
                            data=dict(
                                entity_id=key, old_state=previous, new_state=state
                            )
                        )
                    )

    async def scenario():
        await update(s, guard)
        prior = s.state
        assert prior is not None
        clock[0] += timedelta(minutes=5)
        s.hass.services.async_call = write
        await update(s, guard)
        assert s.extra_state_attributes["temperature_input_status"] == "interrupted"
        assert not guard.confirms_output(s._ohmigo_last_push, clock[0])
        if event in ("bounce", "linkquality"):
            assert s.state == prior
            assert s.extra_state_attributes["receiver_state"] == "unverified"
        else:
            assert s.state is None
            assert s.extra_state_attributes["mode"] == "safe_mode"

    asyncio.run(scenario())
