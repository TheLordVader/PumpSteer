"""The optional learner cannot prevent Base dispatch or ramp persistence."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.helpers import restore_state
import test_adaptive_base
from test_safe_mode_output import setup_sensor  # noqa: F401


pair = test_adaptive_base.pair


def boot(sensor, monkeypatch, data):
    sensor.hass.is_running = True
    sensor._config_entry.add_update_listener = lambda f: lambda: None
    read = AsyncMock(return_value=SimpleNamespace(as_dict=lambda: data))
    monkeypatch.setattr(sensor, "async_get_last_extra_data", read, raising=False)
    # Pause the scheduled control tick to inspect exactly what startup restored.
    with monkeypatch.context() as patch:
        patch.setattr(sensor, "async_update", AsyncMock())
        patch.setattr(sensor, "async_write_ha_state", Mock(), raising=False)
        asyncio.run(sensor.async_added_to_hass())


@pytest.mark.parametrize("stored", ["malformed", "{}", {"history": []}])
def test_bad_learning_restore_preserves_base(pair, monkeypatch, stored):
    base_sensor, sensor, _, _, _, tick = pair
    fail = Mock(side_effect=OSError("injected restore failure"))
    monkeypatch.setattr(sensor._recovery, "restore", fail)
    key = (
        "adaptive_recovery_json" if isinstance(stored, str) else "adaptive_recovery_v1"
    )
    boot(base_sensor, monkeypatch, {"brake_ramp": 0.4})
    boot(sensor, monkeypatch, {"brake_ramp": 0.4, key: stored})
    assert sensor._brake_ramp == 0.4
    fail.assert_not_called()
    tick()
    base, actual = tick()
    assert actual == base and "number" in actual
    assert sensor.extra_state_attributes["status"] == "ok"
    assert sensor.extra_state_attributes["adaptive_reason"] == "fallback"
    assert sensor._pending_recovery is None


@pytest.mark.parametrize("enabled", [True, False])
def test_broken_save_cannot_break_base(pair, monkeypatch, enabled):
    _, sensor, _, clock, _, tick = pair
    sensor._config_entry.options["adaptive_control_enabled"] = enabled
    tick()
    tick()
    sensor._recovery.history.append((clock[0].timestamp(), 0.3))
    fail = Mock(side_effect=OSError("injected dump failure"))
    monkeypatch.setattr(sensor._recovery, "dump", fail)
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    _, actual = tick()
    assert "number" in actual and sensor.extra_state_attributes["status"] == "ok"
    assert fail.call_count == int(enabled)
    saved = sensor.extra_restore_state_data.as_dict()
    assert saved["brake_ramp"] == sensor._brake_ramp
    assert "adaptive_recovery_json" not in saved
    assert fail.call_count == int(enabled)
    assert "number" in tick()[1]


def test_history_round_trip_is_bounded_and_deferred(pair, monkeypatch):
    _, sensor, _, clock, _, tick = pair
    tick()
    tick()
    item = (clock[0].timestamp(), 0.3)
    sensor._recovery.history.append(item)
    tick()
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    data = sensor.extra_restore_state_data.as_dict()
    assert len(data["adaptive_recovery_json"]) <= 1024
    sensor._recovery.history.clear()
    boot(sensor, monkeypatch, data)
    assert not sensor._recovery.history
    tick()
    tick()
    assert list(sensor._recovery.history) == [item]


def test_unreadable_ha_restore_does_not_block_first_base_output(pair, monkeypatch):
    _, sensor, _, _, _, _ = pair
    sensor.hass.is_running = True
    sensor._config_entry.add_update_listener = lambda f: lambda: None
    monkeypatch.setattr(sensor, "async_write_ha_state", Mock(), raising=False)
    for method in ("async_get_last_state", "async_get_last_extra_data"):
        monkeypatch.setattr(
            sensor, method, AsyncMock(side_effect=OSError("read failed")), raising=False
        )
    asyncio.run(sensor.async_added_to_hass())
    assert sensor.extra_state_attributes["status"] == "ok"
    assert any(domain == "number" for domain, _, _ in sensor.hass.services.calls)


def test_broken_observation_leaves_next_base_cycle_available(pair, monkeypatch):
    base_sensor, sensor, _, _, _, tick = pair
    tick()
    monkeypatch.setattr(
        sensor._recovery,
        "observe",
        Mock(side_effect=OSError("injected observation failure")),
    )
    _, actual = tick()
    assert "number" in actual and sensor.extra_state_attributes["status"] == "ok"
    assert not sensor._recovery.history
    sensor._config_entry.options["adaptive_control_enabled"] = False
    base, actual = tick()
    assert actual == base and sensor._brake_ramp == base_sensor._brake_ramp


def test_experience_round_trip_is_bounded_and_deferred(pair, monkeypatch):
    from custom_components.pumpsteer.preheat_experience import Hour

    _, sensor, _, clock, _, tick = pair
    tick()
    tick()
    hour = Hour(
        clock[0].timestamp() - 60,
        (0.2, -3.3, None),
        0.15,
        0.05,
        None,
    )
    sensor._experience.hours.append(hour)
    tick()
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    data = sensor.extra_restore_state_data.as_dict()
    assert len(data["adaptive_experience_json"]) <= 4096
    sensor._experience.hours.clear()
    boot(sensor, monkeypatch, data)
    assert not sensor._experience.hours
    tick()
    tick()
    assert len(sensor._experience.hours) == 1
    restored = sensor._experience.hours[0]
    assert restored.inputs == (0.2, -3.3, None)
    assert restored.change == pytest.approx(0.15)
    assert restored.room_error == pytest.approx(0.05)


@pytest.mark.parametrize("stored", ["malformed", "{}", '{"version": 1, "hours": [1]}'])
def test_bad_experience_restore_preserves_base(pair, monkeypatch, stored):
    base_sensor, sensor, _, _, _, tick = pair
    boot(base_sensor, monkeypatch, {"brake_ramp": 0.4})
    boot(sensor, monkeypatch, {"brake_ramp": 0.4, "adaptive_experience_json": stored})
    tick()
    base, actual = tick()
    assert "number" in actual
    if stored == "malformed":
        assert actual == base
    assert sensor.extra_state_attributes["status"] == "ok"
    assert not sensor._experience.hours
    assert sensor._pending_experience is None


def test_broken_experience_save_cannot_break_base(pair, monkeypatch):
    from custom_components.pumpsteer.preheat_experience import Hour

    _, sensor, _, clock, _, tick = pair
    tick()
    tick()
    sensor._experience.hours.append(
        Hour(clock[0].timestamp(), (0.2, -3.3, None), 0.1, None, None)
    )
    fail = Mock(side_effect=OSError("injected experience dump failure"))
    monkeypatch.setattr(sensor._experience, "dump", fail)
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    _, actual = tick()
    assert "number" in actual and sensor.extra_state_attributes["status"] == "ok"
    saved = sensor.extra_restore_state_data.as_dict()
    assert "adaptive_experience_json" not in saved


def test_disabled_restart_preserves_completed_experience(pair, monkeypatch):
    _, sensor, _, clock, _, tick = pair
    from custom_components.pumpsteer.preheat_experience import Hour
    from custom_components.pumpsteer.sensor import PumpSteerSensor

    tick()
    tick()
    sensor._experience.hours.append(
        Hour(clock[0].timestamp() - 60, (0.2, -3, None), 0.1, 0.1, None)
    )
    sensor._recovery.history.append((clock[0].timestamp(), 0.1))
    tick()
    entry = sensor._config_entry
    entry.options["adaptive_control_enabled"] = False
    asyncio.run(sensor.async_options_update_listener(sensor.hass, entry))
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    saved = sensor.extra_restore_state_data.as_dict()
    fresh = PumpSteerSensor(sensor.hass, entry)
    boot(fresh, monkeypatch, saved)
    again = fresh.extra_restore_state_data.as_dict()
    for key in ("adaptive_experience_json", "adaptive_recovery_json"):
        assert again[key] == saved[key]
    assert fresh._experience.start is None and fresh._recovery.released is None


def test_restart_retains_only_completed_braking_samples(pair, monkeypatch):
    from datetime import timedelta
    from custom_components.pumpsteer.sensor import PumpSteerSensor

    _, sensor, _, clock, _, _ = pair
    model = sensor._thermal_model
    model.start_validation_session(clock[0], 21, 2)
    for m in range(1, 16):
        model.update_validation_session(
            clock[0] + timedelta(minutes=m), 21 - m * 0.01, 2
        )
        model.record_temp(clock[0] + timedelta(minutes=m), 21 - m * 0.01)
        model.collect_braking_sample(21 - m * 0.01, 2)
    assert model.end_validation_session(clock[0] + timedelta(minutes=15), 20.85)
    qualified = model.pending_samples
    assert qualified > 0
    model.start_validation_session(clock[0] + timedelta(minutes=16), 20.84, 2)
    assert model.collect_braking_sample(20.84, 2)
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    saved = sensor.extra_restore_state_data.as_dict()
    fresh = PumpSteerSensor(sensor.hass, sensor._config_entry)
    boot(fresh, monkeypatch, saved)
    new = fresh._thermal_model
    assert new.pending_samples == qualified == model.pending_samples - 1
    assert not new.validation_session_active
    new.record_temp(clock[0] + timedelta(hours=2), 20)
    assert not new.collect_braking_sample(20, 2)
    assert new.export_braking_samples() == model.export_braking_samples()
