"""Production temperature regressions ported from PumpSteer 81632a4, plus candidate output tests."""

import asyncio
from datetime import timedelta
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
    clock[0] += timedelta(minutes=1)
    states["sensor.room2"].state = "unavailable"
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == pytest.approx(148 / 7)
    assert len(sensor._thermal_model._temp_history) == 1
    clock[0] += timedelta(minutes=1)
    states["sensor.room2"].state = "22"
    states["sensor.room2"].last_reported = clock[0]
    states["sensor.room2"].last_changed = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == pytest.approx(21.4)
    assert len(sensor._thermal_model._temp_history) == 1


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
    assert len(sensor._thermal_model._temp_history) == 2
    sensor._config_entry.options["indoor_temp_weight_2"] = 3
    clock[0] += timedelta(minutes=1)
    asyncio.run(sensor.async_update())
    assert sensor.extra_state_attributes["indoor_temperature"] == 22.5
    assert len(sensor._thermal_model._temp_history) == 1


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
        adaptive_control_enabled=True,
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
    assert attrs["adaptive_reason"] == "cheaper"
    count = len(sensor.hass.services.calls)
    attrs = tick(6)
    assert attrs["adaptive_reason"] == "cheaper"
    assert len(sensor.hass.services.calls) == count + 2
    assert attrs["temperature_sources"]["indoor_coverage"] == "complete"
    assert tick(0)["adaptive_reason"] == "cheaper"

    states["sensor.room"].state = "unavailable"
    attrs = tick(0)
    assert attrs["temperature_sources"]["indoor_coverage"] == "reduced"
    assert attrs["adaptive_reason"] == "fallback"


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
