"""Exercise elapsed time with real folds and gaps, never wall-clock timedelta ticks."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo
import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401
from custom_components.pumpsteer.control_ramps import (
    slew_rate_step,
    brake_ramp_step,
    elapsed_seconds,
)
from custom_components.pumpsteer.control_memory import PreheatBudget
from custom_components.pumpsteer.sensor import PumpSteerSensor
from custom_components.pumpsteer.price_planner import (
    PriceInterval,
    clip_intervals_from_now,
)

ZONE = ZoneInfo("Europe/Stockholm")
SPRING = datetime(2026, 3, 29, 1, tzinfo=UTC)
FALL = datetime(2026, 10, 25, 1, tzinfo=UTC)


@pytest.mark.parametrize("pivot", [SPRING, FALL])
def test_elapsed_ramps_and_budget(pivot):
    before = (pivot - timedelta(seconds=30)).astimezone(ZONE)
    now = pivot.astimezone(ZONE)
    y, last = slew_rate_step(0.85, 0, before, now, 10, 10)
    assert y == pytest.approx(0.8) and last is now
    assert slew_rate_step(y, 0, last, before, 10, 10) == (y, last)
    assert slew_rate_step(y, 0, last, now, 10, 10) == (y, last)
    for hold in (0, 1):
        value, *_ = brake_ramp_step(0.85, before, before, False, now, 10, 10, hold)
        assert value == pytest.approx(0.85 if hold else 0.8)
    budget = PreheatBudget()
    budget.record_preheat(
        before, pivot + timedelta(hours=1), pivot + timedelta(hours=2)
    )
    budget.advance(now)
    assert budget.used_minutes == 0.5


@pytest.mark.parametrize("pivot", [SPRING, FALL])
def test_exact_elapsed_horizon(pivot):
    start = pivot - timedelta(minutes=15)
    iv = PriceInterval(start, start + timedelta(hours=4), 1)
    clipped = clip_intervals_from_now(
        [iv], start.astimezone(ZONE), max_horizon_minutes=60
    )
    assert len(clipped) == 1
    assert clipped[0].duration_minutes == 60


@pytest.mark.parametrize("pivot", [SPRING, FALL])
@pytest.mark.parametrize("preheat", [False, True])
def test_sensor_matches_same_absolute_prices(request, pivot, preheat):
    base, states, clock = request.getfixturevalue("setup_sensor")
    entry = base._config_entry
    entry.options.update(
        control_strategy="heps",
        aggressiveness=3,
        house_inertia=2,
        target_temperature=18.0,
        summer_threshold=15.0,
        max_simulated_outdoor_temperature=15.0,
        ohmigo_interval_minutes=1,
        preheat_boost_enabled=preheat,
    )
    entry.options.pop("modbus_service", None)
    states["number.ohmigo_test"].attributes.update(
        step=0.1, min=-40, max=40, unit_of_measurement="°C"
    )
    states["switch.preheat"] = SimpleNamespace(
        state="on" if preheat else "off", attributes={}
    )

    def run(zone):
        clock[0] = pivot.astimezone(zone)
        sensor = PumpSteerSensor(base.hass, entry)
        sensor._forecast_temps = AsyncMock(return_value=[2.0] * 24)
        day = clock[0].replace(hour=0, fold=0)
        length = int(((day + timedelta(days=1)).timestamp() - day.timestamp()) / 900)
        slot = int((pivot.timestamp() - day.timestamp()) / 900)
        prices = [1.0] * length
        if preheat:
            prices[slot - 1 : slot + 11] = [0.4 + i / 10 for i in range(8)] + [5.0] * 4
        else:
            prices[slot - 4 : slot] = [5.0] * 4
        states["sensor.price"] = SimpleNamespace(
            state="1",
            attributes=dict(
                today=prices, tomorrow=[1.0] * 96, unit_of_measurement="SEK/kWh"
            ),
        )
        rows = {}
        for minute in range(-5 if preheat else -60, 46, 5):
            clock[0] = (pivot + timedelta(minutes=minute)).astimezone(zone)
            for name, value in (("indoor", 18 if preheat else 18.38), ("outdoor", 2)):
                states["sensor." + name] = SimpleNamespace(
                    state=str(value), attributes={}, last_reported=clock[0]
                )
            base.hass.services.calls.clear()
            asyncio.run(sensor.async_update())
            a = sensor.extra_state_attributes
            assert a["status"] == "ok"
            rows[minute] = (
                a["heps_desired_strength"],
                a["heps_applied_strength"],
                sensor.state,
                sensor._heps_preheat_used_minutes,
                a["price_reference"],
                a["pi_i_term"],
                [x[2]["value"] for x in base.hass.services.calls if x[0] == "number"],
            )
        return rows

    local = run(ZONE)
    reference = run(UTC)
    if preheat:
        assert local[0][3] == 5
    else:
        assert local[-5][1:3] == (0.858, 15.0)
        assert local[0][:2] == (0, 0.667)
        assert local[45][:3] == (0, 0, 3.4)
    assert local == reference


@pytest.mark.parametrize("pivot", [SPRING, FALL])
def test_reporting_and_savings_use_real_minutes(pivot):
    from custom_components.pumpsteer.savings import SavingsEstimator, SavingsSample
    from custom_components.pumpsteer.telemetry import read_state_timing
    from custom_components.pumpsteer.temperature_inputs import report_cutoff

    def at(m):
        return (pivot + timedelta(minutes=m)).astimezone(ZONE)

    now = at(0)
    report = at(-1)
    state = SimpleNamespace(
        state="on", attributes={}, last_reported=report, last_changed=at(-3)
    )
    hass = SimpleNamespace(states={"sensor.test": state})
    assert read_state_timing(hass, "sensor.test", now, at(-2))[1:] == (
        60.0,
        180.0,
        True,
    )
    state.last_reported = now
    assert not read_state_timing(hass, "sensor.test", report, None)[3]
    assert (
        report_cutoff({}, now, at(-4), outdoor=False).timestamp() == at(-4).timestamp()
    )
    assert report_cutoff({}, now, at(-5), outdoor=False) is None
    est = SavingsEstimator()
    for tick in (report, now):
        est.update(
            SavingsSample(
                now=tick, offset_c=5, price=2, reference_price=1, kwh_per_c_hour=0.1
            )
        )
    assert est.total == pytest.approx(0.5 / 60)


def test_outlook_classifies_real_utc_points_in_ha_zone(monkeypatch):
    from custom_components.pumpsteer import forecast

    monkeypatch.setattr(forecast.dt_util, "as_local", lambda t: t.astimezone(ZONE))

    def point(t, temp):
        return forecast.ForecastPoint(t, None, temp, None, None)

    # 04:00 UTC on the spring transition is already 06:00 local.
    points = [
        point(SPRING + timedelta(hours=2), 2),
        point(SPRING + timedelta(hours=3), 20),
    ]
    outlook = forecast.analyze_thermal_outlook(points, 15)
    assert (outlook.night_min_temp, outlook.day_max_temp) == (2, 20)
    assert outlook.precool_risk


def test_solar_fallback_uses_ha_session_hour_not_host_hour():
    from test_heps_thermal_self_learning import _run_brake_session
    from custom_components.pumpsteer.thermal_model import ThermalModel

    instant = datetime(2026, 6, 6, 18, tzinfo=UTC)
    for zone, weight in [(ZONE, 1.0), (UTC, 0.5)]:
        model = ThermalModel()
        assert _run_brake_session(
            model, instant.astimezone(zone), 60, lambda m: 18.0 - 0.025 * 18 * m / 60.0
        )
        assert model.export_clean_sessions()[-1][2] == weight


def test_elapsed_preserves_subsecond_samples():
    before = datetime(2026, 12, 23, 23, 15, 18, tzinfo=ZONE)
    assert (
        elapsed_seconds(before + timedelta(seconds=30, microseconds=1), before)
        == 30.000001
    )


@pytest.mark.parametrize("pivot", [SPRING, FALL])
def test_zone_startup_outdoor_age_uses_elapsed_time(monkeypatch, pivot):
    from unittest.mock import Mock
    from homeassistant.util import dt as dt_util
    from custom_components.pumpsteer.extra_zones import ExtraZoneController
    from custom_components.pumpsteer.temperature_inputs import report_cutoff

    start = (pivot - timedelta(minutes=2)).astimezone(ZONE)
    now = (pivot + timedelta(minutes=1)).astimezone(ZONE)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    sensor = Mock(_temperature_unloaded=False)
    sensor._entry_options.return_value = {"zone_1_entity": "sensor.zone"}
    sensor._temperature_cutoff.side_effect = lambda cfg, outdoor: report_cutoff(
        cfg, now, start, outdoor=outdoor
    )
    ctrl = ExtraZoneController(sensor, track_state_change=Mock())
    ctrl._extra_zones = Mock()
    ctrl._extra_zones.observe.return_value = ({}, [])
    ctrl._extra_zones.alarm_deadline.return_value = None
    ctrl.observe()
    assert ctrl._extra_zones.observe.call_args.kwargs["outdoor_max_age_minutes"] == 3


def test_budget_expires_at_second_fold_boundary():
    data = {
        "heps_peak_start": "2026-10-25T02:55:00+02:00",
        "heps_peak_end": "2026-10-25T02:05:00+01:00",
        "heps_used_minutes": 70,
    }
    for t, expected in [(FALL, 70), (FALL + timedelta(minutes=5), 0)]:
        budget = PreheatBudget()
        budget.restore(data, t.astimezone(ZONE))
        assert budget.used_minutes == expected


def test_half_hour_dst_does_not_accept_incomplete_hourly_day():
    from custom_components.pumpsteer.electricity_price import price_day_matches_slots

    zone = ZoneInfo("Australia/Lord_Howe")
    day = datetime(2026, 10, 4, 2, 35, tzinfo=zone)
    assert price_day_matches_slots([1] * 94, day, 15)
    for count in (23, 24):
        assert not price_day_matches_slots([1] * count, day, 60)
