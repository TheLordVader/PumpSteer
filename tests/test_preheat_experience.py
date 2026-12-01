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
            start + seconds,
            margin + change * seconds / 3600,
            -3,
            water,
            True,
            start + seconds,
        )


def test_single_water_pair_can_only_train_one_pi_hour(request):
    sensor, states, _ = request.getfixturevalue("setup_sensor")
    roles = {
        "space_heating": "binary_sensor.heat",
        "supply": "sensor.supply",
        "return": "sensor.return",
    }
    cfg = {"heatpump_observations": roles}
    sensor._advice_config = roles
    sensor._advice_since = T - timedelta(hours=2)
    states["sensor.supply"] = state("33", "°C")
    states["sensor.return"] = state("29", "°C")
    del states["sensor.supply"].attributes["measurement_time"]
    del states["sensor.return"].attributes["measurement_time"]
    heat = states["binary_sensor.heat"] = state("on")
    del heat.attributes["measurement_time"]
    model = PreheatExperience()
    for minute in range(121):
        now = T + timedelta(minutes=minute)
        heat.last_reported = now
        inputs = sensor._adaptive_pump_inputs(cfg, now)
        model.begin(now.timestamp(), "config")
        model.observe(
            now.timestamp(), 0.2, -3, inputs.water_delta, True, now.timestamp()
        )
    assert [row.inputs[2] for row in model.hours] == [4, None]


def test_score_requires_previously_completed_predictions_and_falls_back():
    model = PreheatExperience()
    for i in range(2):
        hour(model, i * 4800)
    assert model.boost_factor(0.2, -3, None, 0.6)[0] == 1
    hour(model, 2 * 4800)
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
        m.observe(t, 0.2, -3, None, i != 4, t)
    assert not m.hours
    for i in range(13, 30):
        t = i * 300
        m.begin(t, "config")
        m.observe(t, 0.2, -3, None, True, None)
    assert not m.hours
    hour(m, 10000, 0)
    assert len(m.hours) == 1 and m.hours[0].change == 0
    m.begin(14000, "changed")
    assert not m.hours and m.start is None
    hour(m, 15000)
    m.begin(14500, "config")
    assert not m.hours and m.start is None


@pytest.mark.parametrize("rise", [0, 0.25])
def test_sparse_real_reports_set_the_hourly_rate(rise):
    model = PreheatExperience()
    for minute in range(76):
        now = minute * 60
        model.begin(now, "house")
        # Repeated HA polls between the two real receipts do not provide an end.
        received = now if minute == 75 else 0
        margin = 0.2 + rise if minute == 75 else 0.2
        model.observe(now, margin, -3, None, True, received)
        if minute < 75:
            assert not model.hours
    assert len(model.hours) == 1
    assert model.hours[0].ended == 75 * 60
    assert model.hours[0].change == pytest.approx(rise / 1.25)


def test_hourly_receipts_before_the_control_poll_are_comparable():
    model = PreheatExperience()
    for minute in range(62):
        now = minute * 60
        model.begin(now, "house")
        stamp = None if minute == 0 else 55 if minute < 61 else 3655
        model.observe(now, 0.2, -3, None, True, stamp)
    assert len(model.hours) == 1
    assert model.hours[0].ended == 3660
    assert model.hours[0].change == 0


def test_long_gap_between_reports_reanchors_without_inventing_hours():
    model = PreheatExperience()
    for minute in range(181):
        now = minute * 60
        received = 0 if minute < 120 else 7200 if minute < 180 else now
        model.begin(now, "house")
        model.observe(now, 0.2 + received / 36000, -3, None, True, received)
        if minute < 180:
            assert not model.hours
    assert len(model.hours) == 1
    assert model.hours[0].change == pytest.approx(0.1)


def test_pi_hour_starts_after_the_last_held_brake_has_been_replaced():
    model = PreheatExperience()
    for minute in range(76):
        now = minute * 60
        model.begin(now, "house")
        writes = {0: {"gos"}, 15: {"ohmigo"}}.get(minute, set())
        model.observe(
            now, 0.2, -3, None, True, now, paths={"gos", "ohmigo"}, sent=writes
        )
        if minute < 75:
            assert not model.hours
    assert len(model.hours) == 1 and model.hours[0].change == 0


def test_updates_every_55_minutes_yield_a_comparable_hourly_rate():
    model = PreheatExperience()
    for minute in range(111):
        now = minute * 60
        stamp = (minute // 55) * 55 * 60
        model.begin(now, "house")
        model.observe(now, stamp / 36000, -3, None, True, stamp)
    assert len(model.hours) == 1
    assert model.hours[0].ended == 110 * 60
    assert model.hours[0].change == pytest.approx(0.1)


def test_late_weighted_room_value_is_dated_at_the_observation_tick():
    model = PreheatExperience()
    for minute in range(121):
        now = minute * 60
        model.begin(now, "house")
        # At two hours, the current weighted temperature includes a new room
        # report, but its slowest contributor last reported 70 minutes in.
        stamp = 70 * 60 if minute == 120 else 0
        model.observe(now, 0.2, -3, None, True, stamp)
    assert not model.hours


def test_plain_pi_requires_a_starting_report_after_the_previous_mode():
    model = PreheatExperience()
    for minute in range(141):
        now = minute * 60
        model.begin(now, "house")
        # The first PI tick still holds a real report from the preceding mode.
        received = 0 if minute < 80 else 4800 if minute < 140 else now
        model.observe(now, 0.2, -3, None, minute > 0, received)
        if minute < 140:
            assert not model.hours
    assert len(model.hours) == 1


def test_sensor_scores_sparse_unchanged_room_reports_only_once(request, monkeypatch):
    sensor, states, clock = request.getfixturevalue("setup_sensor")
    sensor._config_entry.options.update(
        aggressiveness=3,
        target_temperature=21,
        adaptive_control_enabled=True,
        temperature_report_max_age_minutes=360,
    )
    categories = ["normal"] * 6
    monkeypatch.setattr(
        sensor, "_get_prices", AsyncMock(return_value=([2] * 6, categories, 15, 0))
    )
    monkeypatch.setattr(sensor, "_forecast_temps", AsyncMock(return_value=[0] * 6))
    start = clock[0]
    # Both actual sensors can hold their unchanged state for over an hour.
    states["sensor.indoor"].state = "20.8"
    states["sensor.outdoor"].last_reported = start
    for minute in range(131):
        clock[0] = start + timedelta(minutes=minute)
        if minute in (0, 10, 75, 130):
            states["sensor.indoor"].last_reported = clock[0]
        if minute == 100:
            states["sensor.outdoor"].last_reported = clock[0]
        categories[:] = ["expensive" if 80 <= minute < 90 else "normal"] * 6
        asyncio.run(sensor.async_update())
        assert sensor.extra_state_attributes["status"] == "ok"
        assert len(sensor._experience.hours) == (0 if minute < 75 else 1)
        assert len(sensor._recovery.history) == (0 if minute < 130 else 1)
    assert sensor._experience.hours[0].change == 0
    assert sensor._recovery.history[0][0] == clock[0].timestamp()
    assert sensor._recovery.history[0][1] > 0


def test_price_mode_without_a_brake_offset_cannot_train_recovery(request, monkeypatch):
    sensor, states, clock = request.getfixturevalue("setup_sensor")
    sensor._config_entry.options.update(
        aggressiveness=3,
        target_temperature=21,
        adaptive_control_enabled=True,
        brake_delta_c=0,
    )
    states["sensor.indoor"].state = "21"
    categories = ["expensive"] * 6
    monkeypatch.setattr(
        sensor, "_get_prices", AsyncMock(return_value=([2] * 6, categories, 15, 0))
    )
    monkeypatch.setattr(sensor, "_forecast_temps", AsyncMock(return_value=[0] * 6))
    for minute in range(50):
        clock[0] += timedelta(minutes=1)
        for key in ("sensor.indoor", "sensor.outdoor"):
            states[key].last_reported = clock[0]
        if minute == 10:
            categories[:] = ["normal"] * 6
        asyncio.run(sensor.async_update())
        if minute < 10:
            assert sensor.extra_state_attributes["price_offset_c"] == 0
        assert sensor._recovery.braking_since is None
    assert not sensor._recovery.history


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
        states["sensor.flow"] = state("33", "°C", 301)
    elif bad == "future":
        states["sensor.flow"].attributes["measurement_time"] = T + timedelta(seconds=1)
    elif bad == "old_source":
        states["sensor.flow"].attributes["measurement_time"] = T - timedelta(minutes=61)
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
    assert sensor._adaptive_pump_inputs(
        {"heatpump_observations": cfg}, T
    ).water_delta == (4 if bad == "ok" else None)


def test_legacy_preheat_option_alone_keeps_base_output(request, monkeypatch):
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
    # An obsolete switch stored by an older installation must never bypass
    # the single adaptive opt-in and bounded output path.
    assert original == learned
    assert base._pi._integral == candidate._pi._integral
    assert candidate.extra_state_attributes["mode"] == "preheating"
    assert not candidate._experience.hours
    assert "adaptive_delta_c" not in candidate.extra_state_attributes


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
        adaptive_control_enabled=True,
        heatpump_observations=observations,
    )
    # The test records the bounded continuous signal. Receiver quantization
    # is exercised separately by the paired transport tests.
    sensor._config_entry.options.pop("ohmigo_entity")
    sensor._config_entry.options.pop("modbus_service")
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
        states["sensor.outdoor"].last_reported = clock[0]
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
                attributes={"unit_of_measurement": unit},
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
    assert attrs["mode"] == "preheating"
    assert attrs["adaptive_reason"] == "pi_rise"
    assert 0 < attrs["adaptive_delta_c"] <= 1
    attrs = tick(t + 60, 21.2, 6, "off")
    assert attrs["adaptive_delta_c"] == 0
    attrs = tick(t + 120, 21.2, 6)
    assert attrs["adaptive_reason"] == "pi_rise"
