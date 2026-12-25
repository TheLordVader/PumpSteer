"""Boot a controller from synthetic HA restore data without a scheduled tick."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock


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
