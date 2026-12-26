"""Cold protection, receiver cycles, and independent power observations."""

from datetime import timedelta
import json
from types import SimpleNamespace
import pytest
from homeassistant.helpers import restore_state
from restore_helpers import boot
from test_safe_mode_output import setup_sensor  # noqa: F401
from test_heps_integration import _setup_heps
from test_min_brake_price import step
from custom_components.pumpsteer import telemetry
from custom_components.pumpsteer.sensor import PumpSteerSensor
from custom_components.pumpsteer.strategy import _braking_temperature

PRICES = [4.0] * 16 + [0.1] * 32


@pytest.mark.parametrize("strategy", ["base", "heps"])
def test_winter_hysteresis(request, monkeypatch, strategy):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        control_strategy=strategy,
        target_temperature=18,
        eco_setback_c=0.5,
        max_comfort_drop_c=1.0,
    )
    s._pi.restore_integral(-6.0)
    d["sensor.indoor"].state = "17.55"
    values = []
    for temp in [-20.1, -19.9] * 10:
        d["sensor.outdoor"].state = str(temp)
        a = step(s, d, c, PRICES)
        assert a.get("cold_limit") and a["price_offset_c"] == 0
        values.append(s.state)
        c[0] += timedelta(minutes=5)
    assert max(values) - min(values) < 0.5
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    data = json.loads(json.dumps(s.extra_restore_state_data.as_dict()))
    restored = PumpSteerSensor(s.hass, s._config_entry)
    boot(restored, monkeypatch, data)
    assert step(restored, d, c, PRICES).get("cold_limit")
    c[0] += timedelta(seconds=30)
    d["sensor.outdoor"].state = "-19.5"
    assert not step(restored, d, c, PRICES).get("cold_limit")


def test_heps_cooling_reduces_brake(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(eco_setback_c=0.5, max_comfort_drop_c=1.0)
    for _ in range(4):
        step(s, d, c, PRICES)
        c[0] += timedelta(minutes=5)
    d["sensor.indoor"].state = "20.8"
    a = step(s, d, c, PRICES)
    assert 0 < a["heps_comfort_factor"] < 0.36
    assert a["heps_applied_strength"] <= a["heps_comfort_factor"] + 0.001


@pytest.mark.parametrize(
    "change", ["weights", "target", "partial", "gap", "clock", "warming"]
)
def test_no_false_cooling(request, monkeypatch, change):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    inputs = SimpleNamespace(complete_indoor=True, indoor_composition=(("a", 1),))
    s._temperature_cycle = inputs
    ctx = SimpleNamespace(indoor=20.0, target=20.0, ramp_out=15, now=c[0])
    assert _braking_temperature(s, ctx) == 20
    ctx.now += timedelta(minutes={"gap": 16, "clock": -1}.get(change, 1))
    ctx.indoor = 20.1 if change == "warming" else 19.8
    if change == "weights":
        inputs.indoor_composition = (("b", 1),)
    if change == "target":
        ctx.target = 19.0
    if change == "partial":
        inputs.complete_indoor = False
    assert _braking_temperature(s, ctx) == ctx.indoor


@pytest.mark.parametrize("unit,value", [("W", 850), ("kW", 0.85)])
def test_direct_meter_without_phases(request, monkeypatch, unit, value):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    state = d["sensor.total"] = SimpleNamespace(
        state=str(value), attributes={"unit_of_measurement": unit}, last_reported=c[0]
    )

    def live():
        return telemetry.recent_witness(s.hass, "sensor.total", c[0], power=True)

    assert live()
    assert telemetry.read_heatpump_power_and_compressor(
        s.hass, {"heatpump_power_entity": "sensor.total"}
    ) == (0.85, None)
    c[0] += timedelta(minutes=16)
    assert not live()
    state.last_reported = c[0]
    assert live()
    state.attributes["restored"] = True
    assert not live()
    state.attributes.pop("restored")
    state.state = "unavailable"
    assert not live()
