"""Descriptive low load must never certify passive building losses."""

from datetime import datetime, UTC, timedelta
from types import SimpleNamespace as NS
import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401
from test_heps_integration import _setup_heps
from test_min_brake_price import step
from custom_components.pumpsteer.thermal_model import ThermalModel
from custom_components.pumpsteer import telemetry
from custom_components.pumpsteer.response import ResponseHistory

START = datetime(2026, 1, 1, tzinfo=UTC)


def feed(m, t, x=18, rooms=None):
    m.observe(
        START.timestamp() + t * 60,
        key="a",
        indoor=x,
        outdoor=0,
        target=18,
        load="low",
        braking=False,
        clean=True,
        floor=None,
        rooms=rooms or {"a": x},
    )


def history(m):
    return [x.settled for x in m.events if x.settled]


def test_signed_forward_only_and_no_window_across_boot():
    m = ResponseHistory()
    for i, d in enumerate([0.1, 0, -0.1, 0.2]):
        for t in range(0, 200, 5):
            feed(m, 240 * i + t, 18 - d * max(0, min(1, (t - 30) / 60)))
        m.interrupt()
    rows = history(m)
    assert len(rows) == 4 and rows[0][-1] is None
    assert [round(r[4], 4) for r in rows] == [0.1, 0, -0.1, 0.2]
    assert [round(r[-1], 4) for r in rows[1:]] == [0.1, 0.05, 0]
    for t in range(1000, 1081, 5):
        feed(m, t)
    old = ThermalModel()
    state = old.export_state()
    state["low_load_v1"] = rows.copy()
    state["low_load_v1"] += [[1], [1, 3600, 1, 4, 0, float("nan")], None]
    old.restore_state(state)
    assert old.export_state()["low_load_v1"] == rows
    m.restore(m.export())
    feed(m, 1090)
    assert history(m) == rows
    assert not old.tau_valid and not old.clean_session_count and not old.segment_active


@pytest.mark.parametrize("bad", ["gap", "spike", "swap", "local", "reverse", "nan"])
def test_window_breaks(bad):
    m = ResponseHistory()
    for t in range(0, 91, 5):
        if bad == "gap" and 40 <= t <= 50:
            continue
        if t == 45:
            if bad == "reverse":
                feed(m, 39)
            if bad == "nan":
                feed(m, t, float("nan"))
            if bad == "swap":
                feed(m, t, rooms={"x": 18})
        feed(
            m,
            t,
            18.5 if bad == "spike" and t == 45 else 18,
            {"a": 19 if bad == "local" and t == 45 else 18, "b": 18},
        )
    assert not history(m)


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "stale",
        "silent_zero",
        "on",
        "stale_off",
        "unavailable",
        "missing",
        "exc",
        "heat",
        "no_data",
        "no_price_control",
        "base",
        "solar",
        "mixed",
        "aux_idle",
        "stop_only",
        "silent_all",
        "zero_live",
        "fire",
    ],
)
def test_no_price_peak(request, monkeypatch, case):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    opts = s._config_entry.options
    opts.update(
        heatpump_power_entity="sensor.sum",
        aggressiveness=0 if case == "no_price_control" else 3,
        control_strategy="base" if case == "base" else "heps",
    )
    if case == "fire":
        opts["external_heat_sources"] = [
            dict(kind="fireplace", id="fire", temp_entity="sensor.stove")
        ]
    if case == "stop_only":
        opts.pop("heatpump_power_entity")
        opts["heatpump_compressor_entity"] = "binary_sensor.c"
    if case == "no_data":
        opts.pop("heatpump_power_entity")
    if case in ("on", "stale_off"):
        opts["heatpump_compressor_entity"] = "binary_sensor.c"
    if case == "exc":
        monkeypatch.setattr(telemetry, "assess_plant_state", lambda *a: 1 / 0)
    if case == "solar":
        monkeypatch.setattr(s, "_current_solar_wm2", lambda *a: (0, 200))
    if case in ("mixed", "aux_idle"):
        opts["external_heat_sources"] = [
            dict(kind="aux_heatpump", id="aux", power_entity="sensor.aux")
        ]
    start = c[0]
    for t in range(0, 91, 5):
        c[0] = start + timedelta(minutes=t)

        d["sensor.indoor"].last_reported = c[0]

        def reading(x, aged=False):
            return NS(
                state=str(x),
                attributes={"unit_of_measurement": "W"},
                last_reported=c[0] - timedelta(hours=1 if aged else 0),
            )

        d["sensor.stove"] = reading(19 + min(t / 6, 6))
        d["sensor.stove"].attributes = {"unit_of_measurement": "°C"}
        d["sensor.stove"].last_changed = c[0]
        d["sensor.sum"] = reading(0 if case in ("silent_all", "zero_live") else 100)
        d["sensor.aux"] = reading(9 if case == "aux_idle" else 1800)
        d["sensor.sum"].attributes["entity_id"] = ["sensor.a", "sensor.b"]
        d["sensor.a"] = reading(
            0 if case in ("silent_all", "zero_live") else 100,
            case in ("stale", "silent_all"),
        )
        d["sensor.b"] = reading(0, case in ("silent_zero", "silent_all", "zero_live"))
        d["binary_sensor.c"] = reading(
            "on" if case == "on" else "off", case == "stale_off"
        )
        if t == 45:
            if case == "missing":
                del d["sensor.b"]
            if case == "unavailable":
                d["sensor.b"].state = "unavailable"
            if case == "heat":
                d["sensor.a"].state = "900"
        a = step(s, d, c, [1.0] * 48, categories=["normal"] * 48)
        assert a["mode"] == "normal"
    assert len(history(s._response)) == int(
        case
        in ("ok", "silent_zero", "no_price_control", "base", "aux_idle", "stop_only")
    )
    assert not s._thermal_model.tau_valid and not s._thermal_model.clean_session_count
    if case == "silent_zero":
        assert not telemetry.recent_witness(s.hass, "sensor.sum", c[0], power=True)


def test_ring_and_late_sample():
    m = ResponseHistory()
    for i in range(34):
        for t in (0, 15, 30, 45, 60, 75, 89, 94):
            feed(m, 120 * i + t, 18.0 - 0.1 * t / 60)
    rows = history(m)
    assert len(rows) == 30 and rows[-1][1] == 3840
    assert round(rows[-1][4], 4) == round(rows[-1][5], 4) == 0.1
    assert not hasattr(m, "tau_valid") and "forward_errors" not in m.export()


def test_no_future_training_on_clock_rollback():
    m = ResponseHistory()
    for start in [300, 0, 350, 500]:
        for t in range(0, 91, 5):
            feed(m, start + t)
        m.interrupt()
    assert len(history(m)) == 2
