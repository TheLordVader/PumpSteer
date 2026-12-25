"""Tests for the observational savings estimate (savings.py)."""

from datetime import UTC, datetime, timedelta

import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.savings import (
    MAX_SAMPLE_SECONDS,
    SavingsEstimator,
    SavingsSample,
    price_scale_to_currency,
)

T0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)


def sample(t, offset, price, ref=1.0, k=0.1):
    return SavingsSample(
        now=t, offset_c=offset, price=price, reference_price=ref, kwh_per_c_hour=k
    )


def test_first_sample_only_sets_clock():
    est = SavingsEstimator()
    assert est.update(sample(T0, 5.0, 2.0)) == 0.0
    assert est.total == 0.0
    assert est.last_t == T0


def test_braking_at_expensive_price_is_positive():
    est = SavingsEstimator()
    est.update(sample(T0, 5.0, 2.0))
    # 60 s steps for one hour: 0.1 kWh/°C·h * 5 °C * 1 h = 0.5 kWh shifted.
    for i in range(1, 61):
        est.update(sample(T0 + timedelta(minutes=i), 5.0, 2.0))
    assert est.reduced_kwh == pytest.approx(0.5)
    assert est.added_kwh == 0.0
    # 0.5 kWh * (2.0 - 1.0) = 0.5
    assert est.total == pytest.approx(0.5)


def test_preheat_at_cheap_price_is_positive():
    est = SavingsEstimator()
    est.update(sample(T0, -2.0, 0.4))
    est.update(sample(T0 + timedelta(minutes=5), -2.0, 0.4))
    kwh = 0.1 * 2.0 * 5 / 60
    assert est.added_kwh == pytest.approx(kwh)
    assert est.total == pytest.approx(kwh * 0.6)


def test_preheat_at_expensive_price_counts_as_cost():
    est = SavingsEstimator()
    est.update(sample(T0, -2.0, 1.5))
    est.update(sample(T0 + timedelta(minutes=5), -2.0, 1.5))
    assert est.total < 0.0


def test_long_gap_is_capped():
    est = SavingsEstimator()
    est.update(sample(T0, 5.0, 2.0))
    est.update(sample(T0 + timedelta(hours=3), 5.0, 2.0))
    expected_kwh = 0.1 * 5.0 * MAX_SAMPLE_SECONDS / 3600
    assert est.reduced_kwh == pytest.approx(expected_kwh)


@pytest.mark.parametrize(
    "price,ref,k",
    [(None, 1.0, 0.1), (2.0, None, 0.1), (float("nan"), 1.0, 0.1), (2.0, 1.0, 0.0)],
)
def test_missing_or_invalid_inputs_add_nothing_but_advance_clock(price, ref, k):
    est = SavingsEstimator()
    est.update(sample(T0, 5.0, 2.0))
    t1 = T0 + timedelta(minutes=1)
    assert est.update(sample(t1, 5.0, price, ref, k)) == 0.0
    assert est.total == 0.0
    assert est.last_t == t1


def test_clock_going_backwards_adds_nothing():
    est = SavingsEstimator()
    est.update(sample(T0, 5.0, 2.0))
    assert est.update(sample(T0 - timedelta(minutes=1), 5.0, 2.0)) == 0.0


@pytest.mark.parametrize(
    "unit,factor",
    [
        ("SEK/kWh", 1.0),
        ("öre/kWh", 0.01),
        ("EUR/kWh", 1.0),
        ("c/kWh", 0.01),
        (None, 1.0),
        ("", 1.0),
    ],
)
def test_price_scale(unit, factor):
    assert price_scale_to_currency(unit) == factor


def test_unconfirmed_action_credits_nothing_and_does_not_catch_up():
    est = SavingsEstimator()
    est.update(sample(T0, 5.0, 2.0))
    t1 = T0 + timedelta(minutes=5)
    assert (
        est.update(
            SavingsSample(
                now=t1,
                offset_c=5.0,
                price=2.0,
                reference_price=1.0,
                kwh_per_c_hour=0.1,
                action_confirmed=False,
                accounting_basis="unconfirmed_output",
            )
        )
        == 0.0
    )
    assert est.total == 0.0
    assert est.reduced_kwh == 0.0
    assert est.last_t == t1
    assert est.last_action_confirmed is False
    assert est.last_accounting_basis == "unconfirmed_output"
    assert est.unconfirmed_seconds == 300.0
    # Next confirmed sample only integrates its own 5-minute interval.
    t2 = t1 + timedelta(minutes=5)
    est.update(sample(t2, 5.0, 2.0))
    assert est.reduced_kwh == pytest.approx(0.1 * 5.0 * 5 / 60)


def test_controller_credits_savings_only_after_confirmed_output(request, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import custom_components.pumpsteer as integration_init
    from custom_components.pumpsteer import ohmigo
    from custom_components.pumpsteer.savings_sensor import PumpSteerSavingsSensor

    sensor, states, clock = request.getfixturevalue("setup_sensor")
    entry = sensor._config_entry
    entry.options.update(
        ohmigo_entity="number.ohmigo",
        ohmigo_interval_minutes=1,
        savings_kwh_per_c_hour=0.1,
    )
    entry.options.pop("modbus_service", None)
    states["number.ohmigo"] = SimpleNamespace(state="0", attributes={})
    states["sensor.price"] = SimpleNamespace(
        state="5.0",
        attributes={
            "raw_today": [{"value": 5.0 if i == 12 else 1.0} for i in range(24)]
        },
    )

    savings = PumpSteerSavingsSensor(
        sensor.hass, entry.entry_id, sensor._attr_device_info
    )
    savings.hass = sensor.hass
    savings.async_write_ha_state = lambda: None
    monkeypatch.setattr(savings, "async_get_last_state", AsyncMock(return_value=None))
    asyncio.run(savings.async_added_to_hass())

    # Cycle 1 sets initial clock; Cycle 2 succeeds and confirms Ohmigo output.
    asyncio.run(sensor.async_update())
    clock[0] += timedelta(minutes=5)
    for name in ("sensor.indoor", "sensor.outdoor"):
        states[name].last_reported = clock[0]
        states[name].last_changed = clock[0]
    asyncio.run(sensor.async_update())
    confirmed_total = savings.native_value
    assert confirmed_total > 0.0
    assert savings.extra_state_attributes["estimate_only"] is True
    assert savings.extra_state_attributes["verified_economic_benefit"] is False
    assert savings.extra_state_attributes["action_confirmed"] is True
    assert (
        savings.extra_state_attributes["accounting_basis"]
        == "confirmed_output_estimate"
    )

    # Failed Ohmigo dispatch must not credit additional savings.
    clock[0] += timedelta(minutes=5)
    for name in ("sensor.indoor", "sensor.outdoor"):
        states[name].last_reported = clock[0]
        states[name].last_changed = clock[0]
    with monkeypatch.context() as patch:
        patch.setattr(
            sensor.hass.services,
            "async_call",
            AsyncMock(side_effect=RuntimeError("ohmigo down")),
        )
        asyncio.run(sensor.async_update())
    assert savings.native_value == confirmed_total
    assert savings.extra_state_attributes["action_confirmed"] is False
    assert savings.extra_state_attributes["accounting_basis"] == "unconfirmed_output"
    assert savings.extra_state_attributes["unconfirmed_minutes"] == 5.0

    # Unload clears per-entry GOS push state.
    ohmigo._modbus_last_push_by_entry[entry.entry_id] = clock[0]
    sensor.hass.config_entries = SimpleNamespace(
        async_unload_platforms=AsyncMock(return_value=True),
        async_entries=lambda _d: [],
    )
    sensor.hass.data = {"pumpsteer": {entry.entry_id: {}}}
    asyncio.run(integration_init.async_unload_entry(sensor.hass, entry))
    assert entry.entry_id not in ohmigo._modbus_last_push_by_entry


def test_heps_counterfactual_savings_and_transparent_method_transition(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from custom_components.pumpsteer.savings_sensor import PumpSteerSavingsSensor

    # 1. HEPS recovery_hold: current price (1.50) < daily mean (2.00), but > recovery (0.48 / 0.88 = 0.545)
    est = SavingsEstimator()
    t0 = datetime(2026, 12, 8, 1, 0, tzinfo=UTC)
    est.update(
        SavingsSample(
            now=t0,
            offset_c=10.0,
            price=1.50,
            reference_price=0.48,
            kwh_per_c_hour=0.1,
            shift_efficiency=0.88,
            method="heps_shifted_kwh_x_counterfactual",
        )
    )
    val_brake = est.update(
        SavingsSample(
            now=t0 + timedelta(minutes=5),
            offset_c=10.0,
            price=1.50,
            reference_price=0.48,
            kwh_per_c_hour=0.1,
            shift_efficiency=0.88,
            method="heps_shifted_kwh_x_counterfactual",
        )
    )
    assert val_brake > 0.0

    # 2. HEPS preheat: current price (0.50) vs expensive block (3.00) with shift_efficiency=0.80
    val_preheat = est.update(
        SavingsSample(
            now=t0 + timedelta(minutes=10),
            offset_c=-4.0,
            price=0.50,
            reference_price=3.00,
            kwh_per_c_hour=0.1,
            shift_efficiency=0.80,
            method="heps_shifted_kwh_x_counterfactual",
        )
    )
    assert val_preheat == pytest.approx(-4 * 0.1 * 5 / 60 * 0.50)

    # 3. Sensor restores beta.1 total & transparently records transition to HEPS counterfactual method
    hass = SimpleNamespace(config=SimpleNamespace(currency="SEK"))
    sensor = PumpSteerSavingsSensor(hass, "entry_1", {})
    sensor.async_write_ha_state = lambda: None
    restored_state = SimpleNamespace(
        state="13.959",
        attributes={
            "reduced_kwh": 30.659,
            "added_kwh": 2.837,
            "method": "shifted_kwh_x_price_minus_daily_mean",
        },
    )
    monkeypatch.setattr(
        sensor, "async_get_last_state", AsyncMock(return_value=restored_state)
    )
    asyncio.run(sensor.async_added_to_hass())

    assert sensor.native_value == 13.959
    assert (
        sensor.extra_state_attributes["method"]
        == "shifted_kwh_x_price_minus_daily_mean"
    )
    assert sensor.extra_state_attributes["previous_method"] is None

    sensor._handle_sample(
        SavingsSample(
            now=t0,
            offset_c=0.0,
            price=1.50,
            reference_price=0.48,
            kwh_per_c_hour=0.07,
            shift_efficiency=0.88,
            method="heps_shifted_kwh_x_counterfactual",
        )
    )
    sensor._handle_sample(
        SavingsSample(
            now=t0 + timedelta(minutes=5),
            offset_c=10.0,
            price=1.50,
            reference_price=0.48,
            kwh_per_c_hour=0.07,
            shift_efficiency=0.88,
            method="heps_shifted_kwh_x_counterfactual",
        )
    )
    attrs = sensor.extra_state_attributes
    assert attrs["method"] == "heps_shifted_kwh_x_counterfactual"
    assert attrs["previous_method"] == "shifted_kwh_x_price_minus_daily_mean"
    assert attrs["method_changed_at"] == t0.isoformat()
    assert attrs["total_at_method_change"] == 13.959
    assert attrs["total_since_method_change"] > 0.0
    assert attrs["estimate_only"] is True
    assert attrs["verified_economic_benefit"] is False
    assert attrs["metric_role"] == "estimated_price_shift_only"
    assert attrs["not_for_verified_cost_comparison"] is True
    assert attrs["double_count_guard"] == "preheat_energy_ledger"


def test_heps_savings_energy_ledger_prevents_preheat_brake_double_counting(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from custom_components.pumpsteer.savings_sensor import PumpSteerSavingsSensor

    est = SavingsEstimator()
    t0 = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)
    est.update(
        SavingsSample(
            now=t0,
            offset_c=-4.0,
            preheat_window=(t0.timestamp() + 600, t0.timestamp() + 1200),
            price=0.50,
            reference_price=3.00,
            kwh_per_c_hour=0.1,
            shift_efficiency=0.80,
            method="heps_shifted_kwh_x_counterfactual",
        )
    )
    pre_val = est.update(
        SavingsSample(
            now=t0 + timedelta(minutes=5),
            offset_c=-4.0,
            preheat_window=(t0.timestamp() + 600, t0.timestamp() + 1200),
            price=0.50,
            reference_price=3.00,
            kwh_per_c_hour=0.1,
            shift_efficiency=0.80,
            method="heps_shifted_kwh_x_counterfactual",
        )
    )
    assert pre_val == pytest.approx(-est.added_kwh * 0.50)
    credited_preheat_kwh = est.preheat_credit_kwh
    assert credited_preheat_kwh == pytest.approx(est.added_kwh * 0.80)

    total_before_brake = est.total
    brake_val = est.update(
        SavingsSample(
            now=t0 + timedelta(minutes=10),
            offset_c=4.0,
            price=3.00,
            reference_price=0.50,
            kwh_per_c_hour=0.1,
            shift_efficiency=0.88,
            method="heps_shifted_kwh_x_counterfactual",
        )
    )
    assert est.paired_kwh == pytest.approx(credited_preheat_kwh)
    assert brake_val == pytest.approx(
        est.reduced_kwh * 3.00 - (est.reduced_kwh - credited_preheat_kwh) * 0.50 / 0.88
    )
    assert est.total == pytest.approx(total_before_brake + brake_val)

    surplus_val = est.update(
        SavingsSample(
            now=t0 + timedelta(minutes=15),
            offset_c=4.0,
            price=3.00,
            reference_price=0.50,
            kwh_per_c_hour=0.1,
            shift_efficiency=0.88,
            method="heps_shifted_kwh_x_counterfactual",
        )
    )
    assert surplus_val > 0.0

    hass = SimpleNamespace(config=SimpleNamespace(currency="SEK"))
    sensor = PumpSteerSavingsSensor(hass, "entry_2", {})
    sensor.async_write_ha_state = lambda: None
    restored_state = SimpleNamespace(
        state="5.0",
        attributes={
            "reduced_kwh": 2.0,
            "added_kwh": 1.0,
            "paired_preheat_brake_kwh": 0.9,
            "pending_preheat_credit_kwh": 0.1,
            "method": "heps_shifted_kwh_x_counterfactual",
        },
    )
    monkeypatch.setattr(
        sensor, "async_get_last_state", AsyncMock(return_value=restored_state)
    )
    asyncio.run(sensor.async_added_to_hass())
    attrs = sensor.extra_state_attributes
    assert attrs["paired_preheat_brake_kwh"] == pytest.approx(0.9)
    assert attrs["pending_preheat_credit_kwh"] == pytest.approx(0.1)


def test_windowed_preheat_expiry_restart_and_unconfirmed_brake(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from custom_components.pumpsteer.savings_sensor import PumpSteerSavingsSensor

    start = datetime(2026, 1, 1, tzinfo=UTC)
    window = (start.timestamp() + 600, start.timestamp() + 1200)

    def tick(m, offset, confirmed=True):
        return SavingsSample(
            start + timedelta(minutes=m),
            offset,
            1 if offset < 0 else 4,
            2,
            0.1,
            action_confirmed=confirmed,
            method="heps_shifted_kwh_x_counterfactual",
            shift_efficiency=0.8,
            preheat_window=window,
        )

    def make():
        return PumpSteerSavingsSensor(
            SimpleNamespace(config=SimpleNamespace(currency="SEK")), "test", {}
        )

    sensor = make()
    sensor._estimator.update(tick(0, 0))
    assert sensor._estimator.update(tick(5, -3)) == pytest.approx(-0.025)
    saved = SimpleNamespace(
        state=str(sensor.native_value), attributes=sensor.extra_state_attributes
    )
    for minute in (15, 20):
        loaded = make()
        monkeypatch.setattr(
            loaded, "async_get_last_state", AsyncMock(return_value=saved)
        )
        asyncio.run(loaded.async_added_to_hass())
        ledger = loaded._estimator
        assert ledger.update(tick(8, 3)) == 0
        assert ledger.update(tick(10, 3, False)) == 0
        assert ledger.total == pytest.approx(-0.025)
        ledger.update(tick(minute, 3))
        assert ledger.paired_kwh == pytest.approx(0.02 if minute == 15 else 0)
        assert ledger.preheat_credit_kwh == 0
        assert ledger.total == pytest.approx(
            -0.025 + 0.025 * 4 - (0.025 - ledger.paired_kwh) * 2 / 0.8
        )


def test_revised_peak_preserves_prepaid_heat_until_disjoint_block():
    ledger = SavingsEstimator()
    start = datetime(2026, 12, 15, tzinfo=UTC)

    def buy(m, left, right):
        return ledger.update(
            SavingsSample(
                start + timedelta(minutes=m),
                -3,
                0.5,
                5,
                0.1,
                shift_efficiency=0.8,
                method="heps_shifted_kwh_x_counterfactual",
                preheat_window=(
                    start.timestamp() + left * 60,
                    start.timestamp() + right * 60,
                ),
            )
        )

    buy(0, 60, 120)
    buy(5, 60, 120)
    buy(10, 60, 135)
    buy(15, 45, 120)
    assert ledger.preheat_credit_kwh == pytest.approx(0.06)
    assert ledger.pending_window == (
        start.timestamp() + 45 * 60,
        start.timestamp() + 135 * 60,
    )
    buy(20, 135, 180)
    assert ledger.preheat_credit_kwh == pytest.approx(0.02)
    assert ledger.total == pytest.approx(-0.05)


def test_idle_samples_advance_clock_without_republishing_or_masking_receipt():
    from types import SimpleNamespace
    from dataclasses import replace
    from custom_components.pumpsteer.savings_sensor import PumpSteerSavingsSensor

    sensor = PumpSteerSavingsSensor(SimpleNamespace(), "demo", {})
    writes = []
    sensor.async_write_ha_state = lambda: writes.append(sensor.native_value)
    for i in range(10):
        sensor._handle_sample(sample(T0 + timedelta(minutes=i), 0, 2))
    assert writes == [0]
    sensor._handle_sample(sample(T0 + timedelta(minutes=10), 3, 2))
    assert writes == [0, 0.005]
    sensor._handle_sample(
        replace(sample(T0 + timedelta(minutes=11), 0, 2), action_confirmed=False)
    )
    assert len(writes) == 3
    assert sensor.extra_state_attributes["unconfirmed_minutes"] == 1
