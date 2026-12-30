"""Actionable zone alerts only use qualified, passive observations."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import asyncio

import pytest

from custom_components.pumpsteer.extra_zones import (
    ExtraZones,
    zone_notification_message,
)
from test_temperature_input_safety import _report, control as control
from test_safe_mode_output import setup_sensor  # noqa: F401


def test_temperature_notice_with_qualified_thermostat_and_heat_response():
    alert = {
        "event": "temperature",
        "name": "Annex",
        "temperature": 18.2,
        "threshold": 19.0,
        "trend_c_per_hour": -0.4,
        "climate_setpoint": 20.0,
        "climate_temperature_unit": "°C",
        "climate_configured": True,
        "heat_demand": True,
        "heat_demand_source": "heating_demand",
        "heat_response_qualified": True,
    }
    message = zone_notification_message(alert, "sv")
    assert message == "Annex: Temperaturlarm. 18,2 °C. Gräns 19,0 °C."


@pytest.mark.parametrize(
    "attributes",
    [
        {"hvac_action": "heating", "heating_demand": 0},
        {"hvac_action": "heating", "valve_position": 30, "heating_demand": 0},
        {"pi_heating_demand": 30, "heating_demand": 0},
    ],
)
def test_contradictory_explicit_thermostat_signals_are_unknown(attributes):
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [
        {
            "entity": "sensor.room",
            "threshold": 10,
            "enabled": True,
            "climate": "climate.room",
            "alarm_delay_minutes": 1,
        }
    ]
    sensor = SimpleNamespace(
        state="9", attributes={"unit_of_measurement": "°C"}, last_reported=now
    )
    climate = SimpleNamespace(state="heat", attributes=attributes, last_reported=now)
    live = {"sensor.room": sensor, "climate.room": climate}
    monitor.observe(now, cfg, live)
    sensor.last_reported = climate.last_reported = now + timedelta(minutes=1)
    _, alerts = monitor.observe(sensor.last_reported, cfg, live)
    assert alerts[0]["heat_demand"] is None
    assert "värmebegäran" not in zone_notification_message(alerts[0], "sv")


def test_unknown_thermostat_and_unqualified_trend_are_not_guessed():
    alert = {
        "event": "temperature",
        "name": "Room",
        "temperature": 4.0,
        "threshold": 5.0,
        "climate_configured": False,
        "heat_demand": None,
        "trend_c_per_hour": None,
        "heat_response_qualified": False,
    }
    msg = zone_notification_message(alert, "en")
    assert msg == "Room: Low temperature. 4.0 °C. Limit 5.0 °C."
    assert "trend" not in msg.lower()
    assert "no recovery" not in msg.lower()
    assert "valve is open" not in msg.lower()


def test_simultaneous_temperature_and_heat_shortage_produce_one_notice():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    config = [
        {
            "entity": "sensor.room",
            "name": "Room",
            "threshold": 10,
            "enabled": True,
            "climate": "climate.room",
            "alarm_delay_minutes": 30,
        }
    ]
    temperature = SimpleNamespace(state="9", attributes={"unit_of_measurement": "°C"})
    climate = SimpleNamespace(
        state="heat",
        attributes={
            "hvac_action": "heating",
            "temperature": 20,
            "temperature_unit": "°C",
        },
    )
    for minute in range(31):
        now = start + timedelta(minutes=minute)
        temperature.last_reported = climate.last_reported = now
        _, alerts = monitor.observe(
            now, config, {"sensor.room": temperature, "climate.room": climate}
        )
    assert len(alerts) == 1
    assert alerts[0]["event"] == "temperature"
    assert alerts[0]["related_events"] == ["heat_shortage"]
    assert alerts[0]["heat_response_qualified"] is True
    assert alerts[0]["trend_c_per_hour"] == pytest.approx(0)


def test_queued_notice_drops_thermostat_claim_after_signal_is_lost():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [
        {
            "entity": "sensor.room",
            "threshold": 10,
            "enabled": True,
            "climate": "climate.room",
            "alarm_delay_minutes": 1,
        }
    ]
    sensor = SimpleNamespace(state="9", attributes={"unit_of_measurement": "°C"})
    climate = SimpleNamespace(
        state="heat",
        attributes={
            "hvac_action": "heating",
            "temperature": 20,
            "temperature_unit": "°C",
        },
    )
    live = {"sensor.room": sensor, "climate.room": climate}
    for minute in (0, 1):
        now = start + timedelta(minutes=minute)
        sensor.last_reported = climate.last_reported = now
        _, alerts = monitor.observe(now, cfg, live)
    del live["climate.room"]
    payload = monitor.notification_payload(alerts[0], now, live)
    assert payload["heat_demand"] is None
    assert payload["climate_setpoint"] is None
    assert "begär värme" not in zone_notification_message(payload, "sv")


def test_queued_alarm_is_not_sent_after_the_room_sensor_changes():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [
        {
            "entity": "sensor.room",
            "threshold": 10,
            "enabled": True,
            "alarm_delay_minutes": 1,
        }
    ]
    sensor = SimpleNamespace(state="9", attributes={"unit_of_measurement": "°C"})
    for minute in (0, 1):
        now = start + timedelta(minutes=minute)
        sensor.last_reported = now
        _, alerts = monitor.observe(now, cfg, {"sensor.room": sensor})
    sensor.state = "unavailable"
    assert monitor.notification_payload(alerts[0], now, {"sensor.room": sensor}) is None


def test_no_recovery_notice_when_alarm_never_delivered():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [
        {
            "entity": "sensor.room",
            "threshold": 10,
            "enabled": True,
            "alarm_delay_minutes": 1,
        }
    ]
    sensor = SimpleNamespace(state="9", attributes={"unit_of_measurement": "°C"})
    for minute in (0, 1):
        now = start + timedelta(minutes=minute)
        sensor.last_reported = now
        _, alerts = monitor.observe(now, cfg, {"sensor.room": sensor})
    assert alerts[0]["event"] == "temperature"
    sensor.state = "11"
    sensor.last_reported += timedelta(minutes=1)
    _, recovery = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    assert not any(alert["event"] == "recovery" for alert in recovery)


def test_no_recovery_notice_after_an_undelivered_sensor_fault():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [{"entity": "sensor.room", "threshold": 10, "enabled": True}]
    _, alerts = monitor.observe(start + timedelta(minutes=61), cfg, {})
    # Startup grace is counted from the first observation, not construction.
    assert not alerts
    now = start + timedelta(minutes=122)
    _, alerts = monitor.observe(now, cfg, {})
    assert [alert["event"] for alert in alerts] == ["sensor_fault"]
    sensor = SimpleNamespace(
        state="11",
        attributes={"unit_of_measurement": "°C"},
        last_reported=now + timedelta(minutes=1),
    )
    _, recovery = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    assert not any(alert["event"] == "recovery" for alert in recovery)


def test_legacy_recovery_without_delivery_evidence_is_not_asserted():
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.room", "threshold": 10, "enabled": True}]
    saved = {
        "1": {
            "entity": "sensor.room",
            "threshold": 10,
            "profile": "maintenance",
            "enabled": True,
            "alarm_delay_minutes": 15,
            "climate": None,
            "events": {},
            "notifications_sent": {},
            "episode_active": False,
            "recovery_pending": True,
        }
    }
    monitor = ExtraZones(saved, started_at=now)
    now += timedelta(seconds=1)
    sensor = SimpleNamespace(
        state="11", attributes={"unit_of_measurement": "°C"}, last_reported=now
    )
    _, alerts = monitor.observe(now, cfg, {"sensor.room": sensor})
    assert not any(alert["event"] == "recovery" for alert in alerts)


def test_delivery_acknowledged_after_recovery_still_queues_recovery():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [
        {
            "entity": "sensor.room",
            "threshold": 10,
            "enabled": True,
            "alarm_delay_minutes": 1,
        }
    ]
    sensor = SimpleNamespace(state="9", attributes={"unit_of_measurement": "°C"})
    for minute in (0, 1):
        now = start + timedelta(minutes=minute)
        sensor.last_reported = now
        _, alerts = monitor.observe(now, cfg, {"sensor.room": sensor})
    alert = alerts[0]
    sensor.state = "11"
    sensor.last_reported += timedelta(minutes=1)
    _, recovery = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    assert not recovery
    assert monitor.mark_delivered(alert)
    _, recovery = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    assert [item["event"] for item in recovery] == ["recovery"]


def test_late_delivery_during_second_unconfirmed_drop_still_recovers():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [
        {
            "entity": "sensor.room",
            "threshold": 10,
            "enabled": True,
            "alarm_delay_minutes": 1,
        }
    ]
    sensor = SimpleNamespace(state="9", attributes={"unit_of_measurement": "°C"})
    for seconds, value in ((0, "9"), (60, "9")):
        sensor.state = value
        sensor.last_reported = start + timedelta(seconds=seconds)
        _, alerts = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    alarm = alerts[0]
    for seconds, value in ((61, "11"), (62, "9")):
        sensor.state = value
        sensor.last_reported = start + timedelta(seconds=seconds)
        _, alerts = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
        assert not alerts
    assert monitor.mark_delivered(alarm)
    sensor.state = "11"
    sensor.last_reported = start + timedelta(seconds=63)
    _, alerts = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    assert [alert["event"] for alert in alerts] == ["recovery"]


def test_late_delivery_episode_survives_restart_before_next_observation():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [
        {
            "entity": "sensor.room",
            "threshold": 10,
            "enabled": True,
            "alarm_delay_minutes": 1,
        }
    ]
    sensor = SimpleNamespace(state="9", attributes={"unit_of_measurement": "°C"})
    for seconds, value in ((0, "9"), (60, "9")):
        sensor.state = value
        sensor.last_reported = start + timedelta(seconds=seconds)
        _, alerts = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    alarm = alerts[0]
    for seconds, value in ((61, "11"), (62, "9")):
        sensor.state = value
        sensor.last_reported = start + timedelta(seconds=seconds)
        saved, _ = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    saved["1"].update(monitor.mark_delivered(alarm))
    restarted = ExtraZones(saved, started_at=sensor.last_reported)
    sensor.state = "11"
    sensor.last_reported = start + timedelta(seconds=63)
    _, alerts = restarted.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    assert [alert["event"] for alert in alerts] == ["recovery"]


def test_late_delivery_from_old_episode_does_not_acknowledge_new_alarm():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [
        {
            "entity": "sensor.room",
            "threshold": 10,
            "enabled": True,
            "alarm_delay_minutes": 1,
        }
    ]
    sensor = SimpleNamespace(state="9", attributes={"unit_of_measurement": "°C"})
    for seconds, value in ((0, "9"), (60, "9")):
        sensor.state = value
        sensor.last_reported = start + timedelta(seconds=seconds)
        _, alerts = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    old_alert = alerts[0]
    for seconds, value in ((61, "11"), (62, "9"), (122, "9")):
        sensor.state = value
        sensor.last_reported = start + timedelta(seconds=seconds)
        _, alerts = monitor.observe(sensor.last_reported, cfg, {"sensor.room": sensor})
    assert [a["event"] for a in alerts] == ["temperature"]
    assert monitor.mark_delivered(old_alert) is None
    assert monitor.notification_current(alerts[0])


def test_old_heat_shortage_is_not_renotified_without_new_trend_coverage():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [
        {
            "entity": "sensor.room",
            "threshold": 10,
            "enabled": True,
            "climate": "climate.room",
            "alarm_delay_minutes": 1,
        }
    ]
    sensor = SimpleNamespace(state="9", attributes={"unit_of_measurement": "°C"})
    climate = SimpleNamespace(state="heat", attributes={"hvac_action": "heating"})
    live = {"sensor.room": sensor, "climate.room": climate}
    for minute in range(31):
        now = start + timedelta(minutes=minute)
        sensor.last_reported = climate.last_reported = now
        _, alerts = monitor.observe(now, cfg, live)
        for alert in alerts:
            if alert["event"] == "temperature":
                monitor.mark_sent(1, "temperature")
    assert any(alert["event"] == "heat_shortage" for alert in alerts)
    now += timedelta(minutes=36)
    sensor.last_reported = climate.last_reported = now
    status, alerts = monitor.observe(now, cfg, live)
    assert status["1"]["trend_quality"] == "insufficient_data"
    assert not any(alert["event"] == "heat_shortage" for alert in alerts)


@pytest.mark.parametrize("recipient", ["notify.family", "entity:notify.family"])
@pytest.mark.parametrize("alias", ["Garage", ""])
def test_controller_sends_one_combined_alert_and_one_recovery(
    control, recipient, alias
):
    sensor, all_states, clock = control
    sensor._config_entry.options.update(
        zone_1_entity="sensor.zone",
        zone_1_name=alias,
        zone_1_threshold=10,
        zone_1_enabled=True,
        zone_1_climate="climate.zone",
        zone_1_alarm_delay_minutes=30,
        zone_1_notify_service=recipient,
        zone_notify_service="notify.other",
    )
    all_states["sensor.zone"] = SimpleNamespace(
        state="9", attributes={"unit_of_measurement": "°C", "friendly_name": "Annex"}
    )
    all_states["climate.zone"] = SimpleNamespace(
        state="heat",
        attributes={
            "hvac_action": "heating",
            "temperature": 20,
            "temperature_unit": "°C",
        },
    )

    async def cycle():
        for minute in range(31):
            if minute:
                clock[0] += timedelta(minutes=1)
            _report(all_states, clock)
            for entity in ("sensor.zone", "climate.zone"):
                all_states[entity].last_reported = clock[0]
            await sensor.async_update()
            await asyncio.gather(
                *(task for _, task in sensor._zone_controller._notify_tasks.values())
            )
        messages = [
            c[2]["message"] for c in sensor.hass.services.calls if c[0] == "notify"
        ]
        assert len(messages) == 1
        call = next(c for c in sensor.hass.services.calls if c[0] == "notify")
        if recipient.startswith("entity:"):
            assert call[1] == "send_message" and call[2]["entity_id"] == "notify.family"
        else:
            assert call[1] == "family" and "entity_id" not in call[2]
        assert messages[0].startswith(f"{alias or 'Annex'}: Temperaturlarm")
        assert "20,0 °C" not in messages[0]
        assert sensor._zone_controller.diagnostics["1"]["notifications_sent"][
            "heat_shortage"
        ]
        clock[0] += timedelta(minutes=1)
        _report(all_states, clock)
        all_states["sensor.zone"].state = "11"
        for entity in ("sensor.zone", "climate.zone"):
            all_states[entity].last_reported = clock[0]
        await sensor.async_update()
        await asyncio.gather(
            *(task for _, task in sensor._zone_controller._notify_tasks.values())
        )
        messages = [
            c[2]["message"] for c in sensor.hass.services.calls if c[0] == "notify"
        ]
        assert len(messages) == 2
        assert "Återhämtning" in messages[-1]
        assert sensor.extra_state_attributes["mode"] == "normal"

    asyncio.run(cycle())


def test_controller_recovers_after_alarm_delivery_finishes_late(control, monkeypatch):
    sensor, all_states, clock = control
    sensor._config_entry.options.update(
        zone_1_entity="sensor.zone",
        zone_1_name="Garage",
        zone_1_threshold=10,
        zone_1_enabled=True,
        zone_1_alarm_delay_minutes=1,
        zone_1_notify_service="notify.family",
    )
    all_states["sensor.zone"] = SimpleNamespace(
        state="9", attributes={"unit_of_measurement": "°C"}
    )

    async def scenario():
        sent = []
        started, release = asyncio.Event(), asyncio.Event()
        original = sensor.hass.services.async_call

        async def delayed(domain, service, data, blocking=False):
            if domain == "notify":
                sent.append(data["message"])
                if len(sent) == 1:
                    started.set()
                    await release.wait()
            else:
                await original(domain, service, data, blocking=blocking)

        monkeypatch.setattr(sensor.hass.services, "async_call", delayed)
        for minute in (0, 1):
            if minute:
                clock[0] += timedelta(minutes=1)
            _report(all_states, clock)
            all_states["sensor.zone"].last_reported = clock[0]
            await sensor.async_update()
        await started.wait()
        clock[0] += timedelta(minutes=1)
        _report(all_states, clock)
        all_states["sensor.zone"].state = "11"
        all_states["sensor.zone"].last_reported = clock[0]
        await sensor.async_update()
        assert len(sent) == 1
        release.set()
        await asyncio.gather(
            *(task for _, task in sensor._zone_controller._notify_tasks.values())
        )
        await sensor.async_update()
        await asyncio.gather(
            *(task for _, task in sensor._zone_controller._notify_tasks.values())
        )
        assert len(sent) == 2
        assert "Temperaturlarm" in sent[0] and "Återhämtning" in sent[1]

    asyncio.run(scenario())


def test_four_zone_options_edit_preserves_pi_memory_and_base_outputs(control):
    sensor, states, clock = control
    options = sensor._config_entry.options
    asyncio.run(sensor.async_options_update_listener(sensor.hass, sensor._config_entry))
    base_config = sensor._cfg()
    memory = sensor._memory.snapshot.copy()
    calls = list(sensor.hass.services.calls)
    for slot in range(1, 5):
        entity = f"sensor.room_{slot}"
        options.update(
            {
                f"zone_{slot}_entity": entity,
                f"zone_{slot}_profile": "comfort" if slot == 4 else "maintenance",
                f"zone_{slot}_comfort_threshold": 18,
                f"zone_{slot}_threshold": 5,
                f"zone_{slot}_enabled": slot != 2,
            }
        )
        states[entity] = SimpleNamespace(
            state="10", attributes={"unit_of_measurement": "°C"}, last_reported=clock[0]
        )
    options["zone_3_minimum_temperature"] = 11
    asyncio.run(sensor.async_options_update_listener(sensor.hass, sensor._config_entry))
    zones = sensor.extra_state_attributes["extra_temperature_zones"]
    assert list(zones) == ["1", "2", "3", "4"]
    assert [zone["status"] for zone in zones.values()] == [
        "normal",
        "disabled",
        "pending",
        "pending",
    ]
    assert [zone["threshold"] for zone in zones.values()] == [5, 5, 11, 18]
    assert sensor._cfg() == base_config
    assert sensor._memory.snapshot == memory
    assert sensor.hass.services.calls == calls
    for key in list(options):
        if key.startswith("zone_"):
            del options[key]
    asyncio.run(sensor.async_options_update_listener(sensor.hass, sensor._config_entry))
    assert "extra_temperature_zones" not in sensor.extra_state_attributes
    assert sensor.hass.services.calls == calls


@pytest.mark.parametrize("storage", ["legacy_extra_data", "legacy_state_attributes"])
def test_controller_restores_delivered_episode_and_requires_new_report(
    control, monkeypatch, storage
):
    from homeassistant.helpers import restore_state
    from test_temperature_input_safety import _prepare_reload

    sensor, states, clock = control
    sensor._config_entry.options.update(
        zone_4_entity="sensor.garage",
        zone_4_enabled=True,
        zone_4_threshold=5,
        zone_notify_service="notify.household",
    )
    old = {
        "4": {
            "entity": "sensor.garage",
            "enabled": True,
            "threshold": 5,
            "alarm_active": True,
            "notification_sent": True,
            "temperature": 4,
        }
    }
    _prepare_reload(sensor, monkeypatch)
    states["sensor.garage"] = SimpleNamespace(
        state="7", attributes={"unit_of_measurement": "°C"}, last_reported=clock[0]
    )
    _report(states, clock)
    if storage == "legacy_extra_data":

        async def last_extra():
            return SimpleNamespace(as_dict=lambda: {"extra_temperature_zones": old})

        sensor.async_get_last_extra_data = last_extra
    else:

        async def last_state():
            return SimpleNamespace(
                state="0", attributes={"extra_temperature_zones": old}
            )

        sensor.async_get_last_state = last_state

    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)

    async def scenario():
        await sensor.async_added_to_hass()
        zone = sensor.extra_state_attributes["extra_temperature_zones"]["4"]
        assert zone["alarm_active"] and zone["status"] == "unavailable"
        assert zone["temperature"] is None
        assert not [call for call in sensor.hass.services.calls if call[0] == "notify"]
        clock[0] += timedelta(minutes=1)
        states["sensor.garage"].last_reported = clock[0]
        _report(states, clock)
        await sensor.async_update()
        await asyncio.gather(
            *(t for _, t in sensor._zone_controller._notify_tasks.values())
        )
        await sensor.async_update()
        sent = [call for call in sensor.hass.services.calls if call[0] == "notify"]
        assert len(sent) == 1 and sent[0][1] == "household"
        assert "Återhämtning" in sent[0][2]["message"]
        saved = sensor.extra_restore_state_data.as_dict()["extra_temperature_zones"][
            "4"
        ]
        assert saved["notifications_sent"]["recovery"]
        assert not saved["episode_active"] and not saved["recovery_pending"]
        assert "temperature" not in saved

    asyncio.run(scenario())


def test_malformed_zone_state_cannot_prevent_brake_snapshot(control, monkeypatch):
    from homeassistant.helpers import restore_state

    sensor, _, _ = control
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    sensor._memory.brake_ramp = 0.5
    sensor._zone_controller.restore = {
        "1": {"entity": [], "events": 3},
        "2": {"entity": "sensor.test", "last_event_at": "x" * 65536, "events": []},
        "3": ["not a record"],
    }
    data = sensor.extra_restore_state_data.as_dict()
    assert data["brake_ramp"] == 0.5
    assert data["extra_temperature_zones"] == {"2": {"entity": "sensor.test"}}


def test_zone_delivery_failure_retries_and_unload_cancels_pending_retry(
    control, monkeypatch
):
    sensor, states, clock = control
    sensor._config_entry.options.update(
        zone_1_entity="sensor.zone",
        zone_1_enabled=True,
        zone_1_threshold=5,
        zone_1_alarm_delay_minutes=1,
        zone_notify_service="notify.family",
    )
    room = states["sensor.zone"] = SimpleNamespace(
        state="4", attributes={"unit_of_measurement": "°C"}, last_reported=clock[0]
    )

    async def scenario():
        entered, cancelled = asyncio.Event(), asyncio.Event()
        original = sensor.hass.services.async_call
        attempts = []

        async def notify(domain, service, data, **kwargs):
            if domain != "notify":
                return await original(domain, service, data, **kwargs)
            attempts.append(service)
            if len(attempts) == 1:
                raise RuntimeError("simulated delivery failure")
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        monkeypatch.setattr(sensor.hass.services, "async_call", notify)
        await sensor.async_update()
        clock[0] += timedelta(minutes=1)
        room.last_reported = clock[0]
        await sensor.async_update()
        await asyncio.gather(
            *(task for _, task in sensor._zone_controller._notify_tasks.values())
        )
        assert not sensor.extra_state_attributes["extra_temperature_zones"]["1"][
            "notification_sent"
        ]
        await sensor.async_update()
        await asyncio.wait_for(entered.wait(), 1)
        await sensor.async_will_remove_from_hass()
        assert cancelled.is_set()
        assert not sensor._zone_controller._notify_tasks
        assert attempts == ["family", "family"]
        assert all(call[0] != "climate" for call in sensor.hass.services.calls)
        assert not sensor.extra_state_attributes["extra_temperature_zones"]["1"][
            "episode_notified"
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize("enabled", [False, True])
def test_fault_notification_requires_opt_in_and_is_sent_once(control, enabled):
    sensor, states, clock = control
    cfg = sensor._config_entry.options
    cfg.update(
        zone_1_entity="sensor.zone",
        zone_1_enabled=True,
        zone_1_threshold=5,
        zone_notify_service="notify.family",
    )
    if enabled:
        cfg["zone_fault_notifications"] = True
    room = states["sensor.zone"] = SimpleNamespace(
        state="8", attributes={"unit_of_measurement": "°C"}, last_reported=clock[0]
    )

    async def cycle():
        sensor._observe_zones()
        clock[0] += timedelta(hours=2)
        sensor._observe_zones()
        assert not sensor._zone_controller.diagnostics["1"]["events"]["sensor_fault"]
        room.state = "unavailable"
        for _ in range(2):
            sensor._observe_zones()
            await asyncio.gather(
                *(task for _, task in sensor._zone_controller._notify_tasks.values())
            )
        assert sensor._zone_controller.diagnostics["1"]["events"]["sensor_fault"]
        room.state = "8"
        room.last_reported = clock[0]
        sensor._observe_zones()
        await asyncio.gather(
            *(task for _, task in sensor._zone_controller._notify_tasks.values())
        )
        messages = [
            data["message"]
            for domain, _, data in sensor.hass.services.calls
            if domain == "notify"
        ]
        assert len(messages) == (2 if enabled else 0)

    asyncio.run(cycle())


@pytest.mark.parametrize("interrupt", [None, "5", "unavailable"])
def test_zone_timer_and_state_changes_without_a_second_low_report(
    control, monkeypatch, interrupt
):
    from custom_components.pumpsteer import sensor as sensor_module

    sensor, states, clock = control
    cfg = sensor._config_entry.options
    cfg.update(
        zone_1_entity="sensor.zone",
        zone_1_enabled=True,
        zone_1_threshold=5,
        zone_1_alarm_delay_minutes=2,
        zone_notify_service="notify.family",
    )
    room = states["sensor.zone"] = SimpleNamespace(
        state="4", attributes={"unit_of_measurement": "°C"}, last_reported=clock[0]
    )
    listeners = {}
    timers = {}

    def listen(_hass, entities, callback):
        assert entities == {"sensor.zone"}
        listeners["change"] = callback
        return lambda: listeners.pop("change", None)

    def schedule(_hass, delay, callback):
        assert delay == 120
        timers["alarm"] = callback
        return lambda: timers.pop("alarm", None)

    monkeypatch.setattr(sensor_module, "async_track_state_change_event", listen)
    monkeypatch.setattr(sensor_module, "async_call_later", schedule)

    async def cycle():
        sensor._observe_zones()
        assert "alarm" in timers
        clock[0] += timedelta(minutes=1)
        if interrupt is not None:
            room.state = interrupt
            room.last_reported = clock[0]
            listeners["change"](None)
            assert "alarm" not in timers
        clock[0] += timedelta(minutes=1)
        if "alarm" in timers:
            timers["alarm"](clock[0])
        await asyncio.gather(
            *(task for _, task in sensor._zone_controller._notify_tasks.values())
        )
        messages = [
            data["message"]
            for domain, _, data in sensor.hass.services.calls
            if domain == "notify"
        ]
        assert len(messages) == (1 if interrupt is None else 0)
        await sensor.async_will_remove_from_hass()
        assert not timers and not listeners

    asyncio.run(cycle())
