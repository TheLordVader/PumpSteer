"""Regression cases for forward validation, heat reserve and output reporting."""

from datetime import datetime, timedelta, UTC
from types import SimpleNamespace as NS
import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401
from test_heps_integration import _setup_heps
from test_min_brake_price import step
from test_thermal_model_unified import _feed_segment
from custom_components.pumpsteer.thermal_model import ThermalModel
from custom_components.pumpsteer.strategy import MODE_PI


def test_forward_skill_in_new_conditions():
    model = ThermalModel()
    for i, tau in enumerate((85, 85, 85, 85, 45, 45)):
        _feed_segment(
            model, datetime(2026, 1, i + 1, tzinfo=UTC), duration_min=90, k=1 / tau
        )
        if i == 3:
            assert model.tau_valid
        saved = model.export_state()
        restored = ThermalModel()
        restored.restore_state(saved)
        assert restored.tau_valid == model.tau_valid
        model = restored
    errors, flat, prior = map(sum, zip(*model._scores[-2:]))
    assert flat > errors > 4 * prior
    assert not model.tau_valid
    saved["forward_errors"] = [[0.001, 0.2]] * 5
    model.restore_state(saved)
    assert not model.tau_valid and model.clean_session_count == 6
    saved["forward_errors"] = [[0.1, 0.2, 0.1]] * 5
    model.restore_state(saved)
    assert not model.tau_valid
    model.set_prior_tau_hours(70)
    assert not model._scores and model.clean_session_count == 6


@pytest.mark.parametrize(
    "kind",
    [
        "confirmed",
        "active",
        "stale",
        "unknown",
        "missing",
        "stale_sum",
        "all_silent",
        "old_nonzero",
        "restored",
        "busy",
    ],
)
def test_quiet_phases(request, monkeypatch, kind):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        heatpump_power_entity="sensor.sum",
        heatpump_compressor_entity="binary_sensor.run",
    )
    old = c[0] - timedelta(hours=1)

    def state(value, t):
        return NS(state=value, attributes={"unit_of_measurement": "W"}, last_reported=t)

    d["sensor.sum"] = state("110", old if kind == "stale_sum" else c[0])
    d["sensor.sum"].attributes["entity_id"] = ["sensor.a", "sensor.b", "sensor.c"]
    d["sensor.a"] = state("5" if kind == "old_nonzero" else "0", old)
    d["sensor.b"] = state("unavailable" if kind == "missing" else "0", old)
    d["sensor.b"].attributes["restored"] = kind == "restored"
    d["sensor.c"] = state(
        "2000" if kind == "busy" else "110", old if kind == "all_silent" else c[0]
    )
    d["binary_sensor.run"] = state(
        {"active": "on", "unknown": "unknown"}.get(kind, "off"),
        old if kind == "stale" else c[0],
    )
    s._update_thermal_learning(
        active=True, reason="economic_brake", now=c[0], indoor=18, outdoor=0
    )
    assert s._thermal_model.segment_active == (kind in ("confirmed", "stale_sum"))


@pytest.mark.parametrize("strategy", ["base", "heps"])
def test_cold_limit_cancels_brake(request, monkeypatch, strategy):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=True)
    s._config_entry.options.update(control_strategy=strategy, ohmigo_interval_minutes=5)

    def tick():
        return step(
            s,
            d,
            c,
            [4.0] * 16 + [0.1] * 32,
            categories=["expensive"] * 16 + ["cheap"] * 32,
        )

    d["sensor.outdoor"].state = "-19.9"
    tick()
    c[0] += timedelta(minutes=5)
    assert tick()["price_offset_c"] > 0
    d["sensor.outdoor"].state = "-20"
    c[0] += timedelta(seconds=30)
    a = tick()
    assert a["mode"] == MODE_PI and a["price_offset_c"] == 0 and float(s.state) == -20
    assert s._ohmigo_last_push == c[0]
    assert not s._memory.heps_applied and not s._memory.brake_ramp


def test_taper_below_cap(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        min_brake_price=1.5, max_simulated_outdoor_temperature=15, target_temperature=18
    )
    d["sensor.outdoor"].state = "12"
    d["sensor.indoor"].state = "18"

    def tick(n):
        return step(
            s,
            d,
            c,
            [4.0] * n + [0.5] * 32,
            categories=["expensive"] * n + ["normal"] * 32,
        )

    tick(4)
    c[0] += timedelta(minutes=15)
    assert tick(2)["signal_limited"]
    c[0] += timedelta(seconds=870)
    a = tick(1)
    assert not a["signal_limited"]
    assert a["price_offset_c"] == a["brake_factor"] == a["heps_applied_strength"] == 0


@pytest.mark.parametrize("value", ["2.1", "5"])
def test_change_during_receiver_call(request, monkeypatch, value):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(aggressiveness=0, ohmigo_interval_minutes=5)
    call = s.hass.services.async_call

    async def interrupt(domain, *args, **kwargs):
        await call(domain, *args, **kwargs)
        if domain == "number":
            d["sensor.outdoor"].state = value

    s.hass.services.async_call = interrupt
    a = step(s, d, c, [1.0] * 48)
    assert a["temperature_input_status"] == "interrupted" and s.state is None
    s.hass.services.async_call = call
    for _ in range(2):
        c[0] += timedelta(seconds=30)
        step(s, d, c, [1.0] * 48)
    assert s.state is not None
    # An interrupted transfer lacks a receipt even at the same setpoint.
    assert len([1 for dom, _, _ in s.hass.services.calls if dom == "number"]) == 2
