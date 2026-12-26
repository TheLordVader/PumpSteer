"""Forward-only cooling evidence, elapsed PI learning and receiver-level release."""

from datetime import datetime, UTC, timedelta
from types import SimpleNamespace as NS
import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401
from test_heps_integration import _setup_heps
from test_min_brake_price import step
from test_thermal_model_unified import _feed_segment
from custom_components.pumpsteer.control_memory import ControlMemory
from custom_components.pumpsteer.thermal_model import ThermalModel

START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize("period", [30, 300, 900])
def test_elapsed_baseline(period):
    m = ControlMemory(steady_i=-4, steady_i_samples=20)
    for t in range(0, 3601, period):
        m.update_steady_baseline(0, 0, START + timedelta(seconds=t))
    assert m.steady_i_samples == 32
    assert m.steady_i == pytest.approx(-4 * 0.98**12)
    m.update_steady_baseline(-5, 0.25, START + timedelta(minutes=65))
    m.update_steady_baseline(-5, 0, START + timedelta(minutes=70))
    assert m.steady_i_samples == 32


def test_forward_validation():
    m = ThermalModel()
    for i in range(3):
        _feed_segment(m, START + timedelta(days=i), duration_min=90)
    assert m.tau_valid
    saved = m.export_state()
    m = ThermalModel()
    m.restore_state(saved)
    assert m.tau_valid
    del saved["forward_errors"]
    m.restore_state(saved)
    assert not m.tau_valid
    for i in range(3, 5):
        _feed_segment(m, START + timedelta(days=i), duration_min=90)
        assert m.tau_valid == (i == 4)
    saved = m.export_state()
    saved["forward_errors"] = [[1.0, 0.2]] * 3
    m.restore_state(saved)
    assert not m.tau_valid


@pytest.mark.parametrize(
    "kind",
    [
        "sum",
        "old",
        "stale_phase",
        "active_phase",
        "fresh_on",
        "old_on",
        "missing",
        "restored",
    ],
)
def test_witness_chain(request, monkeypatch, kind):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        heatpump_power_entity="sensor.sum",
        heatpump_observations={"compressor": "binary_sensor.c"},
    )
    phases = ["sensor.a", "sensor.b", "sensor.c"]
    for day in range(3):
        start = c[0] + timedelta(days=day)
        old = start - timedelta(hours=2)
        for t in range(0, 100, 5):
            now = start + timedelta(minutes=t)
            d["sensor.sum"] = NS(
                state="0.11",
                attributes={
                    "unit_of_measurement": "kW",
                    "entity_id": [] if kind == "old" else phases,
                },
                last_reported=old,
            )
            for e in phases:
                d[e] = NS(
                    state="40",
                    attributes={"unit_of_measurement": "W"},
                    last_reported=now,
                )
            if kind == "missing":
                del d[phases[0]]
            if kind == "restored":
                d[phases[0]].attributes["restored"] = True
            if kind == "active_phase":
                d[phases[0]].state = "1200"
            if kind == "stale_phase":
                d[phases[0]].last_reported = old
            d["binary_sensor.c"] = NS(
                state="on" if kind.endswith("on") else "off",
                attributes={},
                last_reported=now if kind == "fresh_on" else old,
            )
            s._update_thermal_learning(
                active=t <= 90, reason="probe", now=now, indoor=20 - t / 120, outdoor=0
            )
    good = kind in ("sum", "old_on")
    assert s._thermal_model.clean_session_count == (3 if good else 0)
    assert s._thermal_model.tau_valid == good


@pytest.mark.parametrize("strategy", ["base", "heps"])
def test_release_sent_once(request, monkeypatch, strategy):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    opts = s._config_entry.options
    opts.update(
        min_brake_price=1.5, ohmigo_interval_minutes=5, control_strategy=strategy
    )

    def tick(p):
        return step(
            s,
            d,
            c,
            [p] * 16 + [0.1] * 32,
            categories=["expensive"] * 16 + ["cheap"] * 32,
        )

    tick(4)
    c[0] += timedelta(minutes=5)
    assert tick(4)["price_offset_c"] > 0
    assert s._ohmigo_last_push == c[0]
    basis = s._control_basis(s._cfg(), 21, 3)
    opts["min_brake_price"] = 1.6
    assert s._control_basis(s._cfg(), 21, 3) == basis and basis

    def writes():
        return [v for domain, _, v in s.hass.services.calls if domain == "number"]

    before = len(writes())
    c[0] += timedelta(seconds=30)
    assert tick(1)["brake_price_blocked"]
    assert s._ohmigo_last_push == c[0]
    assert len(writes()) == before + 1
    c[0] += timedelta(seconds=30)
    tick(1)
    assert len(writes()) == before + 1


@pytest.mark.parametrize("strategy", ["base", "heps"])
def test_no_charge_for_ineligible_peak(request, monkeypatch, strategy):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=True)
    s._config_entry.options.update(control_strategy=strategy, min_brake_price=0.7344)
    a = step(
        s,
        d,
        c,
        [0.04] * 4 + [0.60] * 8 + [0.2] * 20,
        categories=["cheap"] * 4 + ["expensive"] * 8 + ["normal"] * 20,
    )
    assert a["mode"] == "normal" and not a["price_offset_c"]


def test_base_second_peak_within_actual_ramp(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        control_strategy="base", min_brake_price=0.7344, house_inertia=6
    )
    a = step(
        s,
        d,
        c,
        [0.8, 0.7, 3.5, 3.5, 0.1],
        categories=["normal", "expensive", "expensive", "expensive", "cheap"],
    )
    assert a["minutes_until_expensive"] == 30
    assert a["price_offset_c"] > 0


@pytest.mark.parametrize("strategy", ["base", "heps"])
def test_predicted_floor_step_tapers(request, monkeypatch, strategy):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(control_strategy=strategy, min_brake_price=1.5)

    def tick(n):
        return step(
            s,
            d,
            c,
            [4] * n + [0.5] * 32,
            categories=["expensive"] * n + ["normal"] * 32,
        )

    tick(3)
    c[0] += timedelta(minutes=10)
    before = tick(2)["price_offset_c"]
    c[0] += timedelta(minutes=4, seconds=30)
    assert 0 <= tick(1)["price_offset_c"] < before
