"""Production temperature regressions ported from PumpSteer 81632a4, plus candidate output tests."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import test_safe_mode_output
import test_temperature_input_safety
from test_temperature_input_safety import _report

from custom_components.pumpsteer.sensor import MODE_PI, MODE_SAFE

control = test_temperature_input_safety.control
setup_sensor = test_safe_mode_output.setup_sensor


def test_weighted_indoor_sensors_reweight_on_loss_and_return(control):
    sensor, states, clock = control
    options = sensor._config_entry.options
    options.update(
        indoor_temp_entity_2="sensor.room2",
        indoor_temp_entity_3="sensor.room3",
        indoor_temp_weight_1=5,
        indoor_temp_weight_2=3,
        indoor_temp_weight_3=2,
    )
    states["sensor.indoor"].state = "20"
    states["sensor.room2"] = SimpleNamespace(state="22", attributes={})
    states["sensor.room3"] = SimpleNamespace(state="24", attributes={})
    _report(states, clock)
    for name in ("sensor.room2", "sensor.room3"):
        states[name].last_reported = clock[0]
        states[name].last_changed = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == pytest.approx(21.4)
    sensor._thermal_model.observe(active=True, now=clock[0], indoor=21.4, outdoor=5.0)
    assert sensor._thermal_model.segment_active is True
    clock[0] += timedelta(minutes=1)
    states["sensor.room2"].state = "unavailable"
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == pytest.approx(148 / 7)
    assert sensor._thermal_model.segment_active is False
    assert sensor._thermal_model.last_session_status == "temperature_sources_changed"
    sensor._thermal_model.observe(
        active=True, now=clock[0], indoor=148 / 7, outdoor=5.0
    )
    clock[0] += timedelta(minutes=1)
    states["sensor.room2"].state = "22"
    states["sensor.room2"].last_reported = clock[0]
    states["sensor.room2"].last_changed = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == pytest.approx(21.4)
    assert sensor._thermal_model.segment_active is False
    assert sensor._thermal_model.last_session_status == "temperature_sources_changed"


def test_outdoor_backup_failure_and_delayed_primary_return(control):
    sensor, states, clock = control
    sensor._config_entry.options["outdoor_temp_entity_2"] = "sensor.backup"
    states["sensor.backup"] = SimpleNamespace(
        state="-4", attributes={}, last_reported=clock[0], last_changed=clock[0]
    )
    _report(states, clock)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["outdoor_temperature"] == -3.3
    clock[0] += timedelta(minutes=1)
    states["sensor.outdoor"].state = "unavailable"
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["outdoor_temperature"] == -4
    clock[0] += timedelta(minutes=1)
    states["sensor.outdoor"].state = "-3.3"
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["outdoor_temperature"] == -4
    clock[0] += timedelta(minutes=1)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["outdoor_temperature"] == -3.3


def test_indoor_loss_all_enters_safe_even_with_configured_backups(control):
    sensor, states, clock = control
    sensor._config_entry.options["indoor_temp_entity_2"] = "sensor.room2"
    states["sensor.room2"] = SimpleNamespace(state="unavailable", attributes={})
    states["sensor.indoor"].state = "unavailable"
    _report(states, clock)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_SAFE


def test_expired_indoor_sensor_is_excluded_and_recovers(control):
    sensor, states, clock = control
    sensor._config_entry.options.update(
        indoor_temp_entity_2="sensor.room2",
        temperature_report_max_age_minutes=60,
    )
    states["sensor.room2"] = SimpleNamespace(state="23", attributes={})
    asyncio.run(sensor._handle_ha_started(None))
    clock[0] += timedelta(seconds=1)
    _report(states, clock)
    states["sensor.room2"].last_reported = clock[0]
    states["sensor.room2"].last_changed = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == 22
    clock[0] += timedelta(minutes=61)
    _report(states, clock)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == 21
    assert (
        sensor.extra_state_attributes["temperature_sources"]["indoor_coverage"]
        == "reduced"
    )
    clock[0] += timedelta(seconds=1)
    _report(states, clock)
    states["sensor.room2"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == 22
    assert (
        sensor.extra_state_attributes["temperature_sources"]["indoor_coverage"]
        == "complete"
    )


def test_changed_weights_invalidate_temperature_rate_history(control):
    sensor, states, clock = control
    sensor._config_entry.options.update(indoor_temp_entity_2="sensor.room2")
    states["sensor.room2"] = SimpleNamespace(state="23", attributes={})
    _report(states, clock)
    states["sensor.room2"].last_reported = clock[0]
    states["sensor.room2"].last_changed = clock[0]
    asyncio.run(sensor.async_update())
    clock[0] += timedelta(minutes=1)
    asyncio.run(sensor.async_update())
    sensor._thermal_model.observe(active=True, now=clock[0], indoor=22.0, outdoor=5.0)
    assert sensor._thermal_model.segment_active is True
    sensor._config_entry.options["indoor_temp_weight_2"] = 3
    clock[0] += timedelta(minutes=1)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == 22.5
    assert sensor._thermal_model.segment_active is False
    assert sensor._thermal_model.last_session_status == "temperature_sources_changed"


def test_incompatible_additional_temperature_unit_is_excluded(control):
    sensor, states, clock = control
    sensor._config_entry.options.update(indoor_temp_entity_2="sensor.room2")
    states["sensor.room2"] = SimpleNamespace(
        state="70", attributes={"unit_of_measurement": "°F"}, last_reported=clock[0]
    )
    _report(states, clock)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == 21
    assert (
        sensor.extra_state_attributes["temperature_sources"]["indoor_coverage"]
        == "reduced"
    )


def test_start_accepts_one_new_indoor_report_and_excludes_old_peers(control):
    sensor, states, clock = control
    sensor._config_entry.options.update(
        indoor_temp_entity_2="sensor.room2", indoor_temp_entity_3="sensor.room3"
    )
    states["sensor.room2"] = SimpleNamespace(
        state="25", attributes={}, last_reported=clock[0]
    )
    states["sensor.room3"] = SimpleNamespace(
        state="26", attributes={"restored": True}, last_reported=clock[0]
    )
    _report(states, clock)
    asyncio.run(sensor._handle_ha_started(None))
    assert sensor.extra_state_attributes["mode"] == MODE_SAFE
    clock[0] += timedelta(seconds=1)
    states["sensor.indoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_SAFE
    states["sensor.outdoor"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_PI
    assert sensor.extra_state_attributes["indoor_temperature"] == 21
    assert (
        sensor.extra_state_attributes["temperature_sources"]["indoor_coverage"]
        == "reduced"
    )


def test_outdoor_report_age_switches_to_fresh_backup_before_indoor_expires(control):
    sensor, states, clock = control
    sensor._config_entry.options["outdoor_temp_entity_2"] = "sensor.backup"
    states["sensor.backup"] = SimpleNamespace(state="-4", attributes={})
    asyncio.run(sensor._handle_ha_started(None))
    clock[0] += timedelta(seconds=1)
    _report(states, clock)
    states["sensor.backup"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["outdoor_temperature"] == -3.3
    clock[0] += timedelta(minutes=121)
    states["sensor.backup"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_PI
    assert sensor.extra_state_attributes["outdoor_temperature"] == -4
    states["sensor.outdoor"].last_reported = clock[0]
    clock[0] += timedelta(minutes=1)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["outdoor_temperature"] == -4
    clock[0] += timedelta(minutes=1)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["outdoor_temperature"] == -3.3


def test_existing_stricter_shared_age_remains_in_force_for_outdoor(control):
    sensor, states, clock = control
    sensor._config_entry.options.update(
        temperature_report_max_age_minutes=30, outdoor_temp_entity_2="sensor.backup"
    )
    states["sensor.backup"] = SimpleNamespace(state="-4", attributes={})
    asyncio.run(sensor._handle_ha_started(None))
    clock[0] += timedelta(seconds=1)
    _report(states, clock)
    states["sensor.backup"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    clock[0] += timedelta(minutes=31)
    states["sensor.indoor"].last_reported = clock[0]
    states["sensor.backup"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["outdoor_temperature"] == -4


@pytest.mark.parametrize("stage", ["forecast", "after_generic_output"])
def test_source_change_aborts_even_when_weighted_temperature_stays_equal(
    control, monkeypatch, stage
):
    sensor, states, clock = control
    sensor._config_entry.options.update(indoor_temp_entity_2="sensor.second")
    _report(states, clock)
    states["sensor.second"] = SimpleNamespace(
        state="21", attributes={}, last_reported=clock[0]
    )
    if stage == "forecast":

        async def lose_component():
            states["sensor.second"].state = "unavailable"
            return []

        monkeypatch.setattr(sensor, "_forecast_temps", lose_component)
    else:
        dispatch = sensor.hass.services.async_call

        async def lose_after_generic(domain, *args, **kwargs):
            await dispatch(domain, *args, **kwargs)
            if domain == "test_output":
                states["sensor.second"].state = "unavailable"

        monkeypatch.setattr(sensor.hass.services, "async_call", lose_after_generic)

    asyncio.run(sensor.async_update())
    assert [d for d, _, _ in sensor.hass.services.calls] == (
        [] if stage == "forecast" else ["test_output"]
    )
    assert sensor.extra_state_attributes["temperature_input_status"] == "interrupted"


def test_reload_accepts_live_reports_within_configured_age(control, monkeypatch):
    from test_temperature_input_safety import _prepare_reload

    sensor, states, clock = control
    sensor._config_entry.options.update(
        temperature_report_max_age_minutes=90,
        outdoor_temperature_report_max_age_minutes=90,
    )
    _report(states, clock)
    clock[0] += timedelta(minutes=80)
    _prepare_reload(sensor, monkeypatch)
    asyncio.run(sensor.async_added_to_hass())
    assert sensor.extra_state_attributes["mode"] == MODE_PI
    assert len(sensor.hass.services.calls) == 2

    clock[0] += timedelta(minutes=11)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_SAFE
    assert len(sensor.hass.services.calls) == 2

    _report(states, clock)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_PI
    assert len(sensor.hass.services.calls) == 4


def test_sparse_secondary_uses_base_validation_through_receiver(
    setup_sensor, monkeypatch
):
    from unittest.mock import AsyncMock

    sensor, states, clock = setup_sensor
    options = sensor._config_entry.options
    options.update(
        indoor_temp_entity_2="sensor.room",
        aggressiveness=3,
        ohmigo_interval_minutes=1,
        modbus_interval_minutes=1,
    )
    states["sensor.room"] = SimpleNamespace(state="21.2", attributes={})
    states["sensor.indoor"].state = "21.2"
    monkeypatch.setattr(
        sensor,
        "_get_prices",
        AsyncMock(
            return_value=([2, 1, 1, 1, 1, 3], ["normal"] * 5 + ["expensive"], 15, 0)
        ),
    )
    monkeypatch.setattr(sensor, "_forecast_temps", AsyncMock(return_value=[0] * 6))

    def tick(age):
        clock[0] += timedelta(minutes=1)
        _report(states, clock)
        states["sensor.room"].last_reported = clock[0] - timedelta(minutes=age)
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    for _ in range(10):
        attrs = tick(0)
    assert attrs["status"] == "ok"
    count = len(sensor.hass.services.calls)
    attrs = tick(6)
    assert attrs["status"] == "ok"
    assert len(sensor.hass.services.calls) == count + 2
    assert attrs["temperature_sources"]["indoor_coverage"] == "complete"
    assert tick(0)["status"] == "ok"

    states["sensor.room"].state = "unavailable"
    attrs = tick(0)
    assert attrs["temperature_sources"]["indoor_coverage"] == "reduced"
    assert attrs["status"] == "ok"


def test_weighted_base_requalifies_unchanged_mean_after_forecast(control, monkeypatch):
    sensor, states, clock = control
    sensor._config_entry.options.update(
        indoor_temp_entity_2="sensor.second",
        indoor_temp_entity_3="sensor.third",
        indoor_temp_weight_1=60,
        indoor_temp_weight_2=30,
        indoor_temp_weight_3=10,
    )
    _report(states, clock)
    states["sensor.indoor"].state = "20"
    states["sensor.second"] = SimpleNamespace(
        state="22", attributes={}, last_reported=clock[0]
    )
    states["sensor.third"] = SimpleNamespace(
        state="24", attributes={}, last_reported=clock[0]
    )

    async def update_components():
        states["sensor.indoor"].state = "21"
        states["sensor.second"].state = "20"
        return []

    monkeypatch.setattr(sensor, "_forecast_temps", update_components)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == 21
    assert [d for d, _, _ in sensor.hass.services.calls] == ["test_output", "number"]


def test_nonfinite_weighted_result_enters_safe(control):
    sensor, states, clock = control
    sensor._config_entry.options.update(
        indoor_temp_entity_2="sensor.second",
        indoor_temp_weight_1=1e308,
        indoor_temp_weight_2=1e308,
    )
    _report(states, clock)
    states["sensor.second"] = SimpleNamespace(
        state="21", attributes={}, last_reported=clock[0]
    )
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["mode"] == MODE_SAFE
    assert [call[2]["value"] for call in sensor.hass.services.calls] == [-3.3, -3.5]


def test_relay_watches_reported_components_of_single_composite(control, monkeypatch):
    from custom_components.pumpsteer import sensor as sensor_module

    sensor, states, clock = control
    _report(states, clock)
    states["sensor.indoor"].attributes["source_weights"] = {
        "sensor.one": 3,
        "sensor.two": 1,
    }
    observed = []

    async def push(*args, temperature_sources=None, **kwargs):
        observed.extend(temperature_sources)

    monkeypatch.setattr(sensor_module, "async_push_ohmigo", push)
    asyncio.run(sensor.async_update())
    assert set(observed) == {
        "sensor.indoor",
        "sensor.one",
        "sensor.two",
        "sensor.outdoor",
    }


@pytest.mark.parametrize("backup_available", [True, False])
def test_new_primary_needs_its_own_recovery_cycles(control, backup_available):
    sensor, states, clock = control
    entry = sensor._config_entry
    entry.options.update(
        outdoor_temp_entity_2="sensor.backup",
        indoor_temp_entity_2="sensor.room2",
        indoor_temp_weight_1=3,
    )
    for name, value in (("backup", "-4"), ("new", "-2"), ("room2", "17")):
        states[f"sensor.{name}"] = SimpleNamespace(
            state=value, attributes={}, last_reported=clock[0], last_changed=clock[0]
        )
    _report(states, clock)
    for value in ("unavailable", "-3.3"):
        states["sensor.outdoor"].state = value
        states["sensor.outdoor"].last_reported = clock[0]
        asyncio.run(sensor.async_update())
        assert sensor.extra_state_attributes["outdoor_temperature"] == -4
        clock[0] += timedelta(minutes=1)

    if not backup_available:
        states["sensor.backup"].state = "unavailable"
    entry.options["real_outdoor_entity"] = "sensor.new"
    asyncio.run(sensor.async_options_update_listener(sensor.hass, entry))
    assert sensor.extra_state_attributes["indoor_temperature"] == 20
    assert sensor.extra_state_attributes["outdoor_temperature"] == (
        -4 if backup_available else -2
    )

    # A second valid cycle can reuse the same sparse sensor report.
    clock[0] += timedelta(minutes=1)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["outdoor_temperature"] == -2


def test_old_source_cannot_be_rejuvenated_by_ha_and_weight_recovers(control):
    sensor, states, clock = control
    cfg = sensor._config_entry.options
    cfg.update(
        indoor_temp_entity_2="sensor.b",
        indoor_temp_entity_3="sensor.c",
        indoor_temp_weight_1=60,
        indoor_temp_weight_2=30,
        indoor_temp_weight_3=10,
    )
    _report(states, clock)
    room = states["sensor.indoor"]
    room.state = "18.4"
    for key, temp in [("sensor.b", "18"), ("sensor.c", "17.7")]:
        states[key] = SimpleNamespace(
            state=temp, attributes={}, last_reported=clock[0], last_changed=clock[0]
        )
    room.attributes["temperature_reported_at"] = (
        clock[0] - timedelta(hours=6)
    ).isoformat()
    asyncio.run(sensor.async_update())
    attrs = sensor.extra_state_attributes
    assert attrs["indoor_temperature"] == pytest.approx(17.925)
    assert attrs["temperature_sources"]["issues"] == {"sensor.indoor": "old"}
    assert attrs["temperature_sources"]["effective_weights"] == {
        "sensor.indoor": 0,
        "sensor.b": 0.75,
        "sensor.c": 0.25,
    }
    room.attributes["temperature_reported_at"] = clock[0].isoformat()
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == pytest.approx(18.21)


@pytest.mark.parametrize(
    "stamp", [None, "invalid", "2020-01-01T10:00:00", "future", "replay"]
)
def test_explicit_clock_fails_closed(control, stamp):
    sensor, states, clock = control
    _report(states, clock)
    if stamp == "future":
        stamp = (clock[0] + timedelta(seconds=1)).isoformat()
    if stamp == "replay":
        stamp = (clock[0] - timedelta(hours=9)).isoformat()
    states["sensor.indoor"].attributes["temperature_reported_at"] = stamp
    asyncio.run(sensor.async_update())
    assert sensor._temperature_cycle.indoor is None


def test_source_time_backup_and_fireplace(control, monkeypatch):
    sensor, states, clock = control
    _report(states, clock)
    states["sensor.outdoor"].attributes["temperature_reported_at"] = (
        clock[0] - timedelta(hours=25)
    ).isoformat()
    states["sensor.backup"] = SimpleNamespace(
        state="2", attributes={}, last_reported=clock[0]
    )
    sensor._config_entry.options["outdoor_temp_entity_2"] = "sensor.backup"
    asyncio.run(sensor.async_update())
    assert sensor._temperature_cycle.outdoor_entity == "sensor.backup"
    monkeypatch.setattr(
        sensor._external_heat, "update", lambda *a, **kw: kw["room_sources"][0]
    )
    result = sensor._read_external_heat_state(
        {},
        clock[0],
        20,
        sources=[
            dict(id="f", name="Room", kind="fireplace", temp_entity="sensor.outdoor")
        ],
    )
    assert result.age_seconds == 90000
    sensor._temperature_reported_after = clock[0] - timedelta(minutes=1)

    def reading(seconds):
        states["sensor.outdoor"].attributes["temperature_reported_at"] = (
            clock[0] - timedelta(seconds=seconds)
        ).isoformat()
        return sensor._read_external_heat_state(
            {},
            clock[0],
            20,
            sources=[
                dict(
                    id="f", name="Room", kind="fireplace", temp_entity="sensor.outdoor"
                )
            ],
        )

    assert not reading(120).valid
    assert reading(0).valid


def test_only_advancing_report_is_heartbeat(control):
    from custom_components.pumpsteer.relay_guard import _report_clock_only

    _, _, clock = control

    def report(seconds, value="18"):
        return SimpleNamespace(
            state=value,
            last_reported=clock[0],
            attributes={
                "temperature_reported_at": (
                    clock[0] - timedelta(seconds=seconds)
                ).isoformat()
            },
        )

    def heartbeat(previous, current):
        return _report_clock_only(
            SimpleNamespace(data=dict(old_state=previous, new_state=current))
        )

    assert heartbeat(report(60), report(0))
    assert not heartbeat(report(60), report(0, "19"))
    assert not heartbeat(report(0), report(60))
    assert not heartbeat(report(0), report(-1))


@pytest.mark.parametrize(
    "clock",
    [
        "2026-10-11T12:30:00+00:60",
        "2026-10-11X11:30:00Z",
        "2026-10-11T11:30:00+00:00:80",
        "2026-10-11T12:30:00-03:99",
        "2026-02-29T11:30Z",
        "0001-01-01T00:00:00+01:00",
        "2026-10-11T00:00:00+24:00",
        "2026-10-11T11:30:00Z\n",
    ],
)
def test_invalid_explicit_offset_or_date(clock):
    from custom_components.pumpsteer.utils import temperature_report_time

    assert (
        temperature_report_time(
            SimpleNamespace(
                attributes={"temperature_reported_at": clock},
                last_reported=datetime(2027, 1, 1, tzinfo=timezone.utc),
            )
        )
        is None
    )


@pytest.mark.parametrize(
    "clock",
    [
        "2026-10-11T11:30:00Z",
        "2026-10-11T12:30:00+01:00",
        "2026-10-11T06:00:00.000-0530",
        "2026-10-11 13:30+02:00",
    ],
)
def test_equivalent_source_instants(clock):
    from custom_components.pumpsteer.utils import parse_temperature_time

    assert parse_temperature_time(clock) == datetime(
        2026, 10, 11, 11, 30, tzinfo=timezone.utc
    )
