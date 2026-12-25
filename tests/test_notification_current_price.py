"""Tests for exact current-price propagation into braking notifications."""

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ha_test_stubs  # noqa: F401

from custom_components.pumpsteer.notify import (
    MODE_NOTIFICATIONS,
    _notification_content,
)
from custom_components.pumpsteer.sensor import PumpSteerSensor


class _DummyState:
    def __init__(self, state=None, attributes=None):
        self.state = state
        self.attributes = attributes or {}


class _DummyStates:
    def __init__(self, mapping):
        self._mapping = mapping

    def get(self, entity_id):
        return self._mapping.get(entity_id)


class _DummyHass:
    def __init__(self):
        self.states = _DummyStates(
            {
                "sensor.price": _DummyState(
                    "2.31",
                    {
                        "today": [0.40, 2.31] + [0.80] * 94,
                        "unit_of_measurement": "SEK/kWh",
                    },
                ),
                "sensor.price_tomorrow": _DummyState(
                    "1.00",
                    {"tomorrow": []},
                ),
            }
        )


def _make_sensor():
    entry = SimpleNamespace(
        entry_id="test-entry",
        data={},
        options={
            "electricity_price_entity": "sensor.price",
            "price_tomorrow_entity": "sensor.price_tomorrow",
        },
    )
    return PumpSteerSensor(_DummyHass(), entry)


def test_current_price_comes_from_same_snapshot_and_slot(monkeypatch):
    sensor = _make_sensor()
    now = datetime(2026, 9, 29, 10, 15, tzinfo=timezone.utc)

    from custom_components.pumpsteer import electricity_price as price_module

    monkeypatch.setattr(price_module, "detect_price_interval_minutes", lambda _: 15)
    monkeypatch.setattr(
        price_module,
        "compute_price_slot_index",
        lambda _now, _interval, _count: 1,
    )
    monkeypatch.setattr(
        price_module,
        "filter_short_peaks",
        lambda categories, _interval, _minimum: categories,
    )

    prices, categories, _interval, current_slot = asyncio.run(
        sensor._get_prices(sensor._cfg(), now)
    )

    assert current_slot == 1
    assert prices[current_slot] == 2.31
    assert categories[current_slot] == "expensive"
    assert sensor._current_price == prices[current_slot]
    assert sensor._current_price_unit == "SEK/kWh"

    attrs = sensor._base_attrs(20.0, 21.0, 5.0, categories[current_slot], 3)
    assert attrs["current_price"] == 2.31
    assert attrs["current_price_unit"] == "SEK/kWh"


def test_braking_notification_includes_exact_price_and_unit():
    state = _DummyState(
        attributes={
            "mode": "braking",
            "current_price": 2.31,
            "current_price_unit": "SEK/kWh",
        }
    )

    title, message = _notification_content("braking", state)

    assert title == MODE_NOTIFICATIONS["braking"][0]
    assert message == (
        "Electricity is expensive — heating has been reduced.\n"
        "Current price: 2.31 SEK/kWh"
    )


def test_braking_notification_falls_back_when_price_missing():
    state = _DummyState(attributes={"mode": "braking"})

    assert _notification_content("braking", state) == MODE_NOTIFICATIONS["braking"]


def test_braking_notification_falls_back_for_invalid_price():
    state = _DummyState(
        attributes={
            "mode": "braking",
            "current_price": "unavailable",
            "current_price_unit": "SEK/kWh",
        }
    )

    assert _notification_content("braking", state) == MODE_NOTIFICATIONS["braking"]


def test_preheating_notification_includes_current_price():
    state = _DummyState(
        attributes={
            "mode": "preheating",
            "current_price": 0.25,
            "current_price_unit": "SEK/kWh",
        }
    )

    title, message = _notification_content("preheating", state)
    assert title == MODE_NOTIFICATIONS["preheating"][0]
    assert message == (
        "Heating is being boosted ahead of an upcoming expensive period.\n"
        "Current price: 0.25 SEK/kWh"
    )


def test_preheating_notification_without_price_keeps_useful_message():
    state = _DummyState(attributes={"mode": "preheating"})
    assert (
        _notification_content("preheating", state) == MODE_NOTIFICATIONS["preheating"]
    )


def test_one_snapshot_per_source_even_with_unit_and_tomorrow(monkeypatch):
    sensor = _make_sensor()
    now = datetime(2026, 9, 29, 10, 15, tzinfo=timezone.utc)
    get = sensor.hass.states.get
    reads = []

    def read(key):
        reads.append(key)
        return get(key)

    monkeypatch.setattr(sensor.hass.states, "get", read)
    cfg = sensor._cfg()
    asyncio.run(sensor._get_prices(cfg, now))
    assert reads == ["sensor.price", "sensor.price_tomorrow"]
    reads.clear()
    cfg.pop("price_tomorrow_entity")
    asyncio.run(sensor._get_prices(cfg, now))
    assert reads == ["sensor.price"]


def test_thresholds_hold_while_current_slot_reprices_and_refresh_after_grace():
    sensor = _make_sensor()
    cfg = sensor._cfg()

    def read(day, hour, minute, price):
        now = datetime(2026, 9, day, hour, minute, tzinfo=timezone.utc)
        sensor.hass.states._mapping[cfg["electricity_price_entity"]] = _DummyState(
            str(price), {"today": [price] * 96}
        )
        asyncio.run(sensor._get_prices(cfg, now))
        assert sensor._current_price == price
        return sensor._base_attrs(20, 21, 5, "normal", 3)["p80"]

    assert read(29, 12, 0, 1) == 1
    assert read(29, 12, 1, 2) == 1
    assert read(30, 0, 14, 3) == 1
    assert read(30, 0, 15, 4) == 4
    cfg["electricity_price_entity"] = "sensor.other"
    assert read(30, 0, 16, 5) == 5
