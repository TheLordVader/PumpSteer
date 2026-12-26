"""Winter baseline and actual receiver-grid accounting."""

from datetime import timedelta
import pytest
from test_safe_mode_output import setup_sensor  # noqa:F401
from test_heps_integration import _setup_heps
from test_min_brake_price import step
from custom_components.pumpsteer import ohmigo


@pytest.mark.parametrize("strategy", ["base", "heps"])
@pytest.mark.parametrize(
    "outdoor,expected", [(-20, -20), (-25, -25), (-30, -30), (-34, -30)]
)
def test_winter_baseline_and_safe_agree(
    request, monkeypatch, strategy, outdoor, expected
):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=True)
    s._config_entry.options.update(control_strategy=strategy, target_temperature=18)
    d["number.ohmigo_test"].attributes.update(
        min=-30, max=70, step=0.1, unit_of_measurement="°C"
    )
    d["sensor.indoor"].state = "17"
    d["sensor.outdoor"].state = str(outdoor)
    s._pi.restore_integral(2.0)
    for _ in range(2):
        a = step(s, d, c, [4.0] * 16 + [0.1] * 32)
        assert a["cold_limit"] and a["price_offset_c"] == 0 and s.state == expected
        assert s._pi.integral == 2.0
        c[0] += timedelta(seconds=30)
    d["sensor.indoor"].state = "unavailable"
    step(s, d, c, [1.0] * 48)
    assert s.state == expected
    assert [v["value"] for dom, _, v in s.hass.services.calls if dom == "number"] == [
        expected,
        expected,
    ]


def test_unsupported_receiver_does_not_authorize_output(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    d["number.ohmigo_test"].attributes.update(
        min=-10, max=40, step=0.1, unit_of_measurement="°C"
    )
    d["sensor.outdoor"].state = "-25"
    step(s, d, c, [1.0] * 48)
    assert not [x for x in s.hass.services.calls if x[0] == "number"]
    assert (
        ohmigo.receiver_diagnostics(s.hass, s._config_entry, "number.ohmigo_test")[
            "status"
        ]
        == "range"
    )


@pytest.mark.parametrize("tenths", [False, True])
def test_unlimited_brake_uses_actual_grid(request, monkeypatch, tenths):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    if tenths:
        d["number.ohmigo_test"].attributes.update(
            min=-30, max=70, step=0.1, unit_of_measurement="°C"
        )
    a = dict(price_offset_c=0.16, brake_factor=0.01, heps_applied_strength=0.01)
    s._limit_output(10.16, "braking", a, s._cfg(), {"ohmigo"}, 10.0)
    assert not a["signal_limited"] and a["price_offset_c"] == (0.2 if tenths else 0)
    if not tenths:
        assert a["brake_factor"] == a["heps_applied_strength"] == 0


@pytest.mark.parametrize("strategy", ["base", "heps"])
@pytest.mark.parametrize("target", [18, 21])
def test_cold_curve_bias_yields_to_comfort_without_erasing_memory(
    request, monkeypatch, strategy, target
):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor._config_entry.options.update(
        control_strategy=strategy,
        target_temperature=target,
        eco_setback_c=0.5,
        max_comfort_drop_c=1.0,
    )
    states["sensor.outdoor"].state = "-25"
    sensor._pi.restore_integral(-6.0)
    outputs = []
    for gap in (0, 0.25, 0.5, 1.0):
        states["sensor.indoor"].state = str(target - gap)
        a = step(sensor, states, clock, [1.0] * 48)
        assert a["cold_limit"] and a["price_offset_c"] == 0 and sensor._pi.integral < -5
        outputs.append(sensor.state)
        clock[0] += timedelta(seconds=30)
    assert outputs[0] > outputs[1] > outputs[2] == outputs[3] == -25.0
