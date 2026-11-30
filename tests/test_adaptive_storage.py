"""The optional learner cannot prevent Base dispatch or ramp persistence."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.helpers import restore_state
from test_adaptive_base import pair  # noqa: F401
from test_safe_mode_output import setup_sensor  # noqa: F401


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
    _, sensor, states, clock, _, _ = pair
    sensor.hass.is_running = True
    sensor._config_entry.add_update_listener = lambda f: lambda: None
    monkeypatch.setattr(sensor, "async_write_ha_state", Mock(), raising=False)
    for method in ("async_get_last_state", "async_get_last_extra_data"):
        monkeypatch.setattr(
            sensor, method, AsyncMock(side_effect=OSError("read failed")), raising=False
        )
    asyncio.run(sensor.async_added_to_hass())
    assert not sensor.hass.services.calls
    clock[0] += timedelta(seconds=1)
    for key in ("sensor.indoor", "sensor.outdoor"):
        states[key].last_reported = clock[0]
    asyncio.run(sensor.async_update())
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
