"""Offline decision, chronology, receiver and fallback checks."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_heatpump_advice import T, state
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.preheat_experience import PreheatExperience
from custom_components.pumpsteer.sensor import PumpSteerSensor


def hour(model, start, change=0.2, water=None, margin=0.2):
    for seconds in range(0, 3601, 300):
        model.begin(start + seconds, "config")
        model.observe(
            start + seconds, margin + change * seconds / 3600, -3, water, True, True
        )


def test_score_requires_previously_completed_predictions_and_falls_back():
    model = PreheatExperience()
    for i in range(9):
        hour(model, i * 4800)
    assert model.boost_factor(0.2, -3, None, 0.6)[0] == 1
    hour(model, 9 * 4800)
    assert model.boost_factor(0.2, -3, None, 0.6)[0] == pytest.approx(0.5)
    assert model.boost_factor(0.2, 7, None, 0.6)[0] == 1
    assert model.boost_factor(0, -3, None, 0.6)[0] == 1
    assert model.boost_factor(0.2, -3, 111, 0.6)[2] == "room"
    model.begin(9 * 4800 + 8 * 86400, "config")
    assert not model.hours


def test_water_has_to_beat_both_alternatives_on_paired_prior_predictions():
    model = PreheatExperience()
    for i in range(26):
        hot = i % 2
        hour(model, i * 4800, 0.2 if hot else -0.2, 6 if hot else 2)
    factor, change, source = model.boost_factor(0.2, -3, 6, 0.6)
    assert (source, change) == ("water", pytest.approx(0.2))
    assert factor == pytest.approx(0.5)
    assert model.boost_factor(0.2, -3, 2, 0.6)[0] == 1
    assert model.boost_factor(0.2, -3, None, 0.6)[0] == 1
    flat = PreheatExperience()
    for i in range(15):
        hour(flat, i * 4800, 0.1, 4)
    assert flat.boost_factor(0.2, -3, 4, 0.6)[2] == "room"


def test_interruption_report_gap_config_and_clock():
    m = PreheatExperience()
    for i in range(13):
        t = i * 300
        m.begin(t, "config")
        m.observe(t, 0.2, -3, None, i != 4, True)
    assert not m.hours
    for i in range(13, 30):
        t = i * 300
        m.begin(t, "config")
        m.observe(t, 0.2, -3, None, True, False)
    assert m.start is None and not m.hours
    hour(m, 10000, 0)
    assert len(m.hours) == 1 and m.hours[0].change == 0
    m.begin(14000, "changed")
    assert not m.hours and m.start is None
    hour(m, 15000)
    m.begin(14500, "config")
    assert not m.hours and m.start is None


@pytest.mark.parametrize(
    "bad",
    [
        "ok",
        "missing",
        "mode_off",
        "wrong_unit",
        "skew",
        "future",
        "old_source",
        "restored",
        "alias",
        "before_mode",
        "new_config",
    ],
)
def test_optional_water_qualification(request, bad):
    sensor, states, _ = request.getfixturevalue("setup_sensor")
    cfg = {
        "space_heating": "binary_sensor.space",
        "supply": "sensor.flow",
        "return": "sensor.ret",
    }
    states.update(
        {
            "binary_sensor.space": state("on"),
            "sensor.flow": state("33", "°C"),
            "sensor.ret": state("29", "°C"),
        }
    )
    sensor._advice_config = cfg.copy()
    sensor._advice_since = T - timedelta(hours=1)
    if bad == "missing":
        del states["sensor.ret"]
    elif bad == "mode_off":
        states["binary_sensor.space"].state = "off"
    elif bad == "wrong_unit":
        states["sensor.flow"].attributes["unit_of_measurement"] = "°F"
    elif bad == "skew":
        states["sensor.flow"] = state("33", "°C", 121)
    elif bad == "future":
        states["sensor.flow"].attributes["measurement_time"] = T + timedelta(seconds=1)
    elif bad == "old_source":
        states["sensor.flow"].attributes["measurement_time"] = T - timedelta(minutes=7)
    elif bad == "restored":
        states["sensor.flow"].attributes["restored"] = True
    elif bad == "alias":
        cfg["return"] = cfg["supply"]
        sensor._advice_config = cfg.copy()
    elif bad == "before_mode":
        states["binary_sensor.space"].last_changed = T
        states["sensor.flow"] = state("33", "°C", 1)
    elif bad == "new_config":
        sensor._advice_since = T
    assert sensor._water_for_experience(T, {"heatpump_observations": cfg}) == (
        4 if bad == "ok" else None
    )


def test_learned_boost_uses_only_base_output_and_reverts(request, monkeypatch):
    base, states, clock = request.getfixturevalue("setup_sensor")
    opts = base._config_entry.options
    opts.update(aggressiveness=3, target_temperature=21, preheat_boost_enabled=True)
    candidate = PumpSteerSensor(
        base.hass,
        SimpleNamespace(
            data={},
            entry_id="candidate",
            options={**opts, "experience_preheat_enabled": True},
        ),
    )
    start = clock[0]
    cats = ["normal"] * 3
    for controller in (base, candidate):
        monkeypatch.setattr(
            controller, "_get_prices", AsyncMock(return_value=([1, 1, 3], cats, 15, 0))
        )
        monkeypatch.setattr(
            controller, "_forecast_temps", AsyncMock(return_value=[0] * 6)
        )
        monkeypatch.setattr(
            controller,
            "_push_validated_temperature",
            AsyncMock(wraps=controller._push_validated_temperature),
        )

    def tick(t, temp, reported=True):
        clock[0] = start + timedelta(seconds=t)
        states["sensor.indoor"].state = str(temp)
        if reported:
            states["sensor.indoor"].last_reported = clock[0]
        for controller in (base, candidate):
            asyncio.run(controller.async_update())
        return tuple(
            c._push_validated_temperature.await_args.args[0] for c in (base, candidate)
        )

    for i in range(11):
        for step in range(13):
            original, learned = tick(i * 4800 + step * 300, 21.2 + 0.2 * step / 12)
            assert original == learned
    t = 11 * 4800
    cats[2] = "expensive"
    original, learned = tick(t, 21.2)
    # Inspect the two simulated receivers on a tick when both outputs are due.
    sends = candidate.hass.services.calls[-4:]
    assert [entry[0] for entry in sends] == ["test_output", "number"] * 2
    assert sends[2][2]["value"] > sends[0][2]["value"]
    assert sends[3][2]["value"] > sends[1][2]["value"]
    attrs = candidate.extra_state_attributes
    assert attrs["mode"] == "preheating" and attrs["experience_source"] == "room"
    assert 0.5 <= attrs["experience_boost_factor"] < 1
    assert learned > original
    assert base._pi._integral == candidate._pi._integral
    assert base._preheat_ramp == candidate._preheat_ramp
    for dt, temp, report in [(360, 21.2, False), (420, 20.9, True)]:
        original, learned = tick(t + dt, temp, report)
        assert original == learned
    cats[:] = ["expensive"] * 3
    original, learned = tick(t + 540, 21.2)
    assert original == learned and candidate.extra_state_attributes["mode"] == "braking"
    assert base._brake_ramp == candidate._brake_ramp
    original, learned = tick(t + 600, "unavailable")
    assert (
        original == learned and candidate.extra_state_attributes["mode"] == "safe_mode"
    )
    cats[:] = ["normal", "normal", "expensive"]
    candidate._config_entry.options["experience_preheat_enabled"] = False
    original, learned = tick(t + 660, 21.2)
    assert original == learned and not candidate._experience.hours


def test_controller_uses_water_only_while_verified(request, monkeypatch):
    sensor, states, clock = request.getfixturevalue("setup_sensor")
    observations = {
        "space_heating": "binary_sensor.space",
        "supply": "sensor.flow",
        "return": "sensor.ret",
    }
    sensor._config_entry.options.update(
        aggressiveness=3,
        target_temperature=21,
        experience_preheat_enabled=True,
        heatpump_observations=observations,
    )
    cats = ["normal"] * 3
    start = clock[0]
    monkeypatch.setattr(
        sensor, "_get_prices", AsyncMock(return_value=([1, 1, 3], cats, 15, 0))
    )
    monkeypatch.setattr(sensor, "_forecast_temps", AsyncMock(return_value=[0] * 6))

    def tick(t, indoor, delta, mode="on"):
        clock[0] = start + timedelta(seconds=t)
        states["sensor.indoor"].state = str(indoor)
        states["sensor.indoor"].last_reported = clock[0]
        for eid, value, unit in (
            ("binary_sensor.space", mode, None),
            ("sensor.flow", str(30 + delta), "°C"),
            ("sensor.ret", "30", "°C"),
        ):
            previous = states.get(eid)
            changed_at = (
                previous.last_changed
                if previous and previous.state == value
                else clock[0]
            )
            states[eid] = SimpleNamespace(
                state=value,
                last_changed=changed_at,
                last_reported=clock[0],
                attributes={"unit_of_measurement": unit, "measurement_time": clock[0]},
            )
        asyncio.run(sensor.async_update())
        return sensor.extra_state_attributes

    tick(0, 21.2, 2)
    for i in range(26):
        hot = i % 2
        for step in range(13):
            tick(
                (i + 1) * 4800 + step * 300,
                21.2 + (0.2 if hot else -0.2) * step / 12,
                6 if hot else 2,
            )
    cats[2] = "expensive"
    t = 27 * 4800
    attrs = tick(t, 21.2, 6)
    assert attrs["mode"] == "preheating" and attrs["experience_source"] == "water"
    assert attrs["experience_boost_factor"] < 1
    attrs = tick(t + 60, 21.2, 6, "off")
    assert attrs["experience_boost_factor"] == 1
    attrs = tick(t + 120, 21.2, 6)
    assert (
        attrs["experience_source"] == "water" and attrs["experience_boost_factor"] < 1
    )
