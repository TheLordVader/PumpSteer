"""Drive the candidate through Base and its simulated HA output services."""

import asyncio
import math
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.adaptive import (
    RecoveryExperience,
    bounded_price_signal,
    cheaper_window,
)
from custom_components.pumpsteer.sensor import PumpSteerSensor


@pytest.fixture
def pair(request, monkeypatch):
    base, states, clock = request.getfixturevalue("setup_sensor")
    base._config_entry.options.update(
        aggressiveness=3,
        target_temperature=21,
        ohmigo_interval_minutes=1,
        modbus_interval_minutes=1,
    )
    opts = {**base._config_entry.options, "adaptive_control_enabled": True}
    candidate = PumpSteerSensor(
        base.hass, SimpleNamespace(data={}, entry_id="candidate", options=opts)
    )
    prices = [2, 1, 1, 1, 1, 3]
    categories = ["normal"] * 5 + ["expensive"]
    for s in (base, candidate):
        monkeypatch.setattr(
            s, "_get_prices", AsyncMock(return_value=(prices, categories, 15, 0))
        )
        monkeypatch.setattr(s, "_forecast_temps", AsyncMock(return_value=[0] * 6))

    def tick(temp=21.2, fresh=True):
        clock[0] += timedelta(minutes=1)
        states["sensor.indoor"].state = str(temp)
        for key in ("sensor.outdoor", "sensor.indoor"):
            states[key].last_reported = (
                clock[0] if fresh else clock[0] - timedelta(minutes=6)
            )
        calls = []
        for s in (base, candidate):
            base.hass.services.calls.clear()
            asyncio.run(s.async_update())
            calls.append({d: data["value"] for d, _, data in base.hass.services.calls})
        return calls

    return base, candidate, states, clock, categories, tick


def test_all_phases_outcomes_and_switch_off(pair):
    base, s, _states, _clock, cats, tick = pair
    assert "adaptive_learning" not in s.extra_state_attributes
    tick()
    for _ in range(10):
        a, b = tick()
    assert s.extra_state_attributes["adaptive_reason"] == "cheaper"
    assert 0 < b["test_output"] - a["test_output"] <= 1
    assert abs(s.extra_state_attributes["adaptive_delta_c"]) <= 1
    cats[:] = ["expensive"] * 6
    for _ in range(25):
        a, b = tick(20)
    first = s.extra_state_attributes["adaptive_delta_c"]
    assert -1 <= first < 0 and s.extra_state_attributes["adaptive_reason"] == "brake"
    assert a["number"] > b["number"]
    assert base._brake_ramp == s._brake_ramp and base._pi._integral == s._pi._integral
    cats[:] = ["normal"] * 6
    a, b = tick(20)
    assert s.extra_state_attributes["adaptive_reason"] == "recovery"
    assert a["test_output"] > b["test_output"]
    for _ in range(30):
        tick(20)
    assert len(s._recovery.history) == 1
    learned = s._recovery.history[0][1]
    assert learned > 0
    assert s.extra_state_attributes["adaptive_learning"] == {
        "pi_hours": 0,
        "pi_change_c_per_hour": None,
        "recoveries": 1,
        "recovery_shortfall_pct": round(100 * learned),
    }
    assert s._recovery.fraction("braking", 0.2, False, False, 0, 1)[0] > 0.125 * 0.2
    cats[:] = ["expensive"] * 6
    tick(20)
    assert s.extra_state_attributes["adaptive_completed_recoveries"] == 1
    s._config_entry.options["adaptive_control_enabled"] = False
    a, b = tick(20)
    assert "adaptive_learning" not in s.extra_state_attributes
    assert (
        a == b
        and base._brake_ramp == s._brake_ramp
        and base._pi._integral == s._pi._integral
    )
    assert "adaptive_delta_c" not in s.extra_state_attributes


def test_failure_stale_inputs_and_base_safe_mode(pair, monkeypatch):
    _base, s, _states, _clock, _cats, tick = pair
    tick()
    tick(fresh=False)  # A healthy sensor can keep its value for six minutes.
    assert s.extra_state_attributes["adaptive_reason"] == "cheaper"
    a, b = tick()
    assert s.extra_state_attributes["adaptive_reason"] == "cheaper"
    monkeypatch.setattr(s._recovery, "fraction", lambda *args: 1 / 0)
    a, b = tick()
    assert a == b and s.extra_state_attributes["adaptive_reason"] == "fallback"
    assert s.extra_state_attributes["adaptive_fallback_reason"] == "error"
    a, b = tick("unavailable")
    assert a == b and s.extra_state_attributes["mode"] == "safe_mode"
    assert s._recovery.braking_since is None


def test_known_output_problem_and_return(pair, monkeypatch):
    _, s, states, _clock, _cats, tick = pair
    tick()
    states["switch.push"].state = "off"
    a, b = tick()
    assert a == b and s.extra_state_attributes["adaptive_reason"] == "fallback"
    states["switch.push"].state = "on"
    a, b = tick()
    assert a == b
    tick()
    assert s.extra_state_attributes["adaptive_reason"] == "cheaper"
    original = s.hass.services.async_call

    async def broken(domain, *args, **kw):
        if domain == "test_output":
            raise RuntimeError("simulated GOS failure")
        return await original(domain, *args, **kw)

    monkeypatch.setattr(s.hass.services, "async_call", broken)
    tick()
    tick()
    assert s.extra_state_attributes["adaptive_reason"] == "fallback"
    monkeypatch.setattr(s.hass.services, "async_call", original)
    tick()
    tick()
    assert s.extra_state_attributes["adaptive_reason"] == "cheaper"


def test_sensor_only_and_pump_qualification(pair):
    _, s, states, clock, cats, tick = pair
    opts = s._config_entry.options
    for key in ("modbus_service", "ohmigo_entity"):
        opts.pop(key)
    obs = {
        "space_heating": "binary_sensor.space",
        "auxiliary": "sensor.aux",
        "balance": "sensor.balance",
        "balance_unit": "DM",
        "deficit_start": -100,
        "deficit_full": -200,
    }
    opts["heatpump_observations"] = obs
    tick()

    def inputs(on):
        for key, val, unit in [
            ("space_heating", on, None),
            ("auxiliary", "20", "%"),
            ("balance", "-200", "DM"),
        ]:
            t = clock[0] + timedelta(minutes=1)
            states[obs[key]] = SimpleNamespace(
                state=val,
                last_reported=t,
                last_changed=clock[0],
                attributes={"measurement_time": t, "unit_of_measurement": unit},
            )

    inputs("on")
    tick()
    assert s.extra_state_attributes["adaptive_reason"] == "aux"
    cats[:] = ["expensive"] * 6
    inputs("on")
    tick(20.8)
    assert s.extra_state_attributes["adaptive_reason"] == "deficit"
    inputs("off")
    tick(20.8)
    assert s.extra_state_attributes["adaptive_reason"] == "brake"
    inputs("on")
    del states["sensor.balance"].attributes["measurement_time"]
    tick(20.8)
    assert s.extra_state_attributes["adaptive_reason"] == "deficit"


def observe_transfer(model, now, mode, shortfall, reported_at):
    command = 1 if mode == "braking" else 0
    model.observe(now, mode, shortfall, reported_at, {"sensor": (command, 0)})


def test_persistence_context_expiry_and_interruption():
    e = RecoveryExperience()
    for t in range(0, 3001, 60):
        e.begin(t, "house")
        observe_transfer(e, t, "braking" if t < 1200 else "normal", 0.6, t)
    saved = e.dump()
    assert len(saved["history"]) == 1
    new = RecoveryExperience()
    new.restore(saved, 3900)
    new.begin(3900, "house")
    assert new.history == e.history and new.released is None
    new.begin(4000, "new")
    assert not new.history
    new.restore(saved, 8 * 86400)
    assert not new.history
    for data in [
        None,
        {"version": 2, "context": "house", "history": [[1, float("nan")]]},
        {"version": 2, "context": "house", "history": [[99999, 1]]},
    ]:
        new.restore(data, 4000)
        assert not new.history
    for t in range(0, 1201, 60):
        new.begin(t, "house")
        observe_transfer(new, t, "braking", 1, t)
    new.begin(1600, "house")
    observe_transfer(new, 1600, "normal", 1, 1600)
    assert new.braking_since is None and not new.history


def test_recovery_from_short_brake_waits_for_actual_post_release_report():
    model = RecoveryExperience()
    # A short but real brake at a slot boundary, then continuous normal control.
    for minute in range(46):
        now = minute * 60
        model.begin(now, "house")
        received = 0 if minute < 45 else now
        observe_transfer(
            model, now, "braking" if minute < 5 else "normal", 0.5, received
        )
        if minute < 45:
            assert not model.history
    assert list(model.history) == [(45 * 60, 0.5)]


@pytest.mark.parametrize("interruption", [None, "preheating", "brake_hold"])
def test_recovery_does_not_score_a_late_or_interrupted_endpoint(interruption):
    model = RecoveryExperience()
    for minute in range(71):
        now = minute * 60
        model.begin(now, "house")
        mode = "braking" if minute < 5 else "normal"
        if interruption and minute == 15:
            mode = interruption
        # During uninterrupted recovery the next report is more than an hour
        # after release. In the two interrupted runs it arrives at 40 minutes.
        received = now if minute == (45 if interruption else 70) else 0
        observe_transfer(model, now, mode, 0.5, received)
    assert not model.history


def test_recovery_does_not_backdate_a_weighted_room_value():
    model = RecoveryExperience()
    for minute in range(67):
        now = minute * 60
        model.begin(now, "house")
        oldest_room_receipt = 50 * 60 if minute == 66 else 0
        observe_transfer(
            model, now, "braking" if minute < 5 else "normal", 0.5, oldest_room_receipt
        )
    assert not model.history


def test_restore_discards_outcomes_from_poll_time_learner():
    model = RecoveryExperience()
    model.restore({"context": "house", "history": [[1000, 1]]}, 5000)
    assert not model.history


def test_price_window_cannot_cross_expensive_slot():
    assert cheaper_window([3, 1, 2, 4], ["normal"] * 3 + ["expensive"], 0, 15)
    assert not cheaper_window(
        [3, 1, 4, 1], ["normal", "normal", "expensive", "normal"], 0, 15
    )
    assert not cheaper_window([3, 1], ["normal", "normal"], 0, 15)


def test_guard_and_non_price_modes_retain_base(pair):
    base, candidate, _, _, cats, tick = pair
    tick()
    guard = SimpleNamespace(confirms_output=lambda _stamp, _now: False)
    # This guard has no verified write. The guard suite exercises real receipts.
    from custom_components.pumpsteer.ohmigo import adaptive_output_ready

    now = candidate._ohmigo_last_push
    runtime = candidate.hass.data["pumpsteer"]["candidate"]
    runtime["relay_guard"] = guard
    assert not adaptive_output_ready(
        candidate.hass, candidate._config_entry, candidate._cfg(), now, now
    )
    del runtime["relay_guard"]
    cats[:] = ["normal"] * len(cats)
    original, adapted = tick(20.8)
    assert original == adapted and candidate.extra_state_attributes["mode"] == "normal"
    assert candidate.extra_state_attributes["adaptive_delta_c"] == 0
    base._config_entry.options["aggressiveness"] = 0
    candidate._config_entry.options["aggressiveness"] = 0
    cats[:] = ["expensive"] * len(cats)
    original, adapted = tick(20)
    assert (
        original == adapted
        and "adaptive_reason" not in candidate.extra_state_attributes
    )


@pytest.mark.parametrize(
    ("outputs", "brake", "last_brake", "expected"),
    [
        ("both", 4.0, 4, 0),  # Entire brake falls between GOS and Ohmigo writes.
        ("ohmigo", 0.2, 22, 0),  # Positive raw request rounds to PI on the wire.
        ("sensor", 0.04, 22, 0),  # The published sensor still displays PI.
        ("gos", 0.2, 22, 1),  # GOS receives the unrounded template input.
        ("ohmigo", 4.0, 22, 1),
        ("sensor", 4.0, 22, 1),
    ],
)
def test_recovery_requires_a_transferred_price_brake(
    request, monkeypatch, outputs, brake, last_brake, expected
):
    sensor, states, clock = request.getfixturevalue("setup_sensor")
    opts = sensor._config_entry.options
    opts.update(
        aggressiveness=3,
        target_temperature=21,
        adaptive_control_enabled=True,
        ohmigo_interval_minutes=10,
        modbus_interval_minutes=7,
    )
    if outputs not in ("both", "ohmigo"):
        opts.pop("ohmigo_entity")
    if outputs not in ("both", "gos"):
        opts.pop("modbus_service")
    states["sensor.outdoor"].state = "0"
    categories = ["normal"] * 6
    monkeypatch.setattr(
        sensor, "_get_prices", AsyncMock(return_value=([2] * 6, categories, 15, 0))
    )
    monkeypatch.setattr(sensor, "_forecast_temps", AsyncMock(return_value=[0] * 6))
    monkeypatch.setattr(sensor, "_pi_output", lambda *args, **kwargs: 0)
    monkeypatch.setattr(sensor, "_brake_temp", lambda *args, **kwargs: brake)
    start = clock[0]
    brake_calls = []
    for minute in range(90):
        clock[0] = start + timedelta(minutes=minute)
        states["sensor.outdoor"].last_reported = clock[0]
        states["sensor.indoor"].last_reported = clock[0]
        expensive = 2 <= minute <= last_brake
        categories[:] = ["expensive" if expensive else "normal"] * 6
        sensor.hass.services.calls.clear()
        asyncio.run(sensor.async_update())
        if expensive:
            assert sensor.extra_state_attributes["mode"] == "braking"
            brake_calls.extend(sensor.hass.services.calls)
    assert len(sensor._recovery.history) == expected
    if outputs == "both":
        assert not brake_calls
    if outputs == "ohmigo":
        commands = [payload["value"] for _, _, payload in brake_calls]
        assert commands and bool(max(commands)) == bool(expected)


def test_one_output_cannot_release_another_outputs_brake():
    model = RecoveryExperience()
    model.observe(0, "braking", 0, 0, {"ohmigo": (4, 0)})
    model.observe(60, "normal", 0, 60, {"gos": (0, 0)})
    model.observe(120, "normal", 0, 120, {"ohmigo": (4, 0)})
    assert model.released is None
    model.observe(180, "normal", 0, 180, {"ohmigo": (3.5, 0)})
    assert model.released == 180
    model.observe(1980, "normal", 0.2, 1980, {})
    assert list(model.history) == [(1980, 0.2)]


def test_floor_and_signal_bound(pair):
    base, candidate, _, _, cats, tick = pair
    cats[:] = ["expensive"] * len(cats)
    for _ in range(25):
        tick(21)
    for _ in range(40):
        original, adapted = tick(17)
        assert (
            base._brake_ramp == candidate._brake_ramp
            and base._pi._integral == candidate._pi._integral
        )
        assert 0 <= original["test_output"] - adapted["test_output"] <= 1.0000001
    assert candidate._brake_ramp == 0 and original == adapted


def test_overlay_limits_on_gos_input_and_ohmigo_command(pair, monkeypatch):
    base, candidate, _, _, categories, tick = pair
    for sensor in (base, candidate):
        sensor._config_entry.options["ohmigo_interval_minutes"] = 5
    decision = candidate._adaptive_decision
    signals = {}

    def record(now, mode, nominal, pi, extra):
        signals.update(nominal=nominal, pi=pi)
        return decision(now, mode, nominal, pi, extra)

    monkeypatch.setattr(candidate, "_adaptive_decision", record)
    changed = set()
    for minute in range(160):
        phase = minute % 80
        categories[:] = (
            ["normal"] * 5 + ["expensive"]
            if phase < 30
            else ["expensive"] * 6
            if phase < 65
            else ["normal"] * 6
        )
        indoor = 21.2 if phase < 30 else 20.2 + (minute % 9) * 0.03
        signals.clear()
        ordinary, adapted = tick(indoor)
        if not signals:
            assert ordinary == adapted
            continue
        for output in ordinary:
            nominal, pi = signals["nominal"], signals["pi"]
            if output == "number":
                nominal, pi = round(2 * nominal) / 2, round(2 * pi) / 2
            assert ordinary[output] == nominal
            delta = adapted[output] - nominal
            assert abs(delta) <= min(1, abs(pi - nominal) * 0.25)
            assert delta * (pi - nominal) >= 0
            if delta:
                changed.add(output)
    assert changed == {"number", "test_output"}


@pytest.mark.parametrize("sign", [-1, 1])
def test_half_degree_ties_and_clipped_base(sign):
    # Both parities of ties-to-even, and one float on either side.
    for tie in (0.25, 0.75, 1.25, 1.75):
        for base in (math.nextafter(tie, 0), tie, math.nextafter(tie, 2)):
            base *= sign
            for pi in (-20.0, -1.75, -0.25, 0.25, 1.75, 25.0):
                for fraction in (0, 0.125, 0.25, 1):
                    adapted = bounded_price_signal(base, pi, fraction, ohmigo=True)
                    for nominal, reference, value in (
                        (base, pi, adapted),
                        tuple(round(x * 2) / 2 for x in (base, pi, adapted)),
                    ):
                        assert abs(value - nominal) <= min(
                            1, abs(reference - nominal) / 4
                        )
                        assert (value - nominal) * (reference - nominal) >= 0
    for bound in (-20.0, 25.0):
        assert bounded_price_signal(bound, bound, 0.25, ohmigo=True) == bound
    # The Ohmigo cap only restricts configured Ohmigo paths. An unmodified
    # GOS template can accept this in-between value without quantization.
    assert bounded_price_signal(0.25, 1.25, 0.25, ohmigo=False) == 0.5
    assert bounded_price_signal(0.25, 1.25, 0.25, ohmigo=True) == 0.25


def test_sparse_base_sources_backup_and_actual_expiry(pair):
    base, candidate, states, clock, _categories, tick = pair
    for sensor in (base, candidate):
        sensor._config_entry.options.update(
            indoor_temp_entity_2="sensor.second",
            outdoor_temp_entity_2="sensor.backup",
            temperature_report_max_age_minutes=60,
            outdoor_temperature_report_max_age_minutes=40,
        )
    report = clock[0] - timedelta(minutes=19)
    states["sensor.second"] = SimpleNamespace(
        state="21.2", attributes={}, last_reported=report
    )
    states["sensor.backup"] = SimpleNamespace(
        state="-3.3", attributes={}, last_reported=report
    )
    tick()
    states["sensor.outdoor"].state = "unavailable"
    for _ in range(3):
        tick(fresh=False)
    assert candidate.extra_state_attributes["adaptive_reason"] == "cheaper"
    assert candidate._temperature_cycle.outdoor_entity == "sensor.backup"
    assert candidate._temperature_cycle.indoor_report_time == report.timestamp()
    clock[0] += timedelta(minutes=100)
    for device in (base, candidate):
        asyncio.run(device.async_update())
        assert device.extra_state_attributes["mode"] == "safe_mode"
    assert candidate._recovery.braking_since is None
    states["sensor.outdoor"].state = "-3.3"
    for _ in range(4):
        tick()
    assert candidate._temperature_cycle.coverage["indoor_coverage"] == "reduced"
    assert candidate.extra_state_attributes["adaptive_reason"] == "cheaper"


@pytest.mark.parametrize("second_room", [False, True])
def test_composite_republish_alone_is_not_a_new_outcome(pair, second_room):
    _, sensor, states, clock, _, tick = pair
    before = clock[0]
    if second_room:
        sensor._config_entry.options["indoor_temp_entity_2"] = "sensor.second"
        states["sensor.second"] = SimpleNamespace(
            state="21", attributes={}, last_reported=before
        )
    states["sensor.leaf"] = SimpleNamespace(
        state="21.2", attributes={}, last_reported=before
    )
    states["sensor.indoor"].attributes["source_weights"] = {"sensor.leaf": 1}
    tick()
    tick()
    assert sensor._temperature_cycle.indoor_report_time == before.timestamp()
    # A leaf update also needs to reach its published aggregate.
    clock[0] += timedelta(seconds=10)
    states["sensor.leaf"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor._temperature_cycle.indoor_report_time is None
    states["sensor.indoor"].last_reported = clock[0]
    if second_room:
        states["sensor.second"].last_reported = clock[0]
    asyncio.run(sensor.async_update())
    assert sensor._temperature_cycle.indoor_report_time == clock[0].timestamp()


def test_passive_options_preserve_experience_and_control_edits_reset_it(pair):
    _, sensor, _, clock, _, tick = pair
    tick()
    tick()
    learner = sensor._recovery
    learner.history.append((clock[0].timestamp(), 0.8))
    sensor._config_entry.options.update(
        show_panel=True,
        show_estimated_savings=False,
        savings_kwh_per_c_hour=0.12,
        notification_level="off",
    )
    asyncio.run(sensor.async_options_update_listener(sensor.hass, sensor._config_entry))
    assert sensor._recovery is learner and len(learner.history) == 1
    sensor._config_entry.options["target_temperature"] = 19
    asyncio.run(sensor.async_options_update_listener(sensor.hass, sensor._config_entry))
    assert sensor._recovery is not learner and not sensor._recovery.history


def test_valid_restored_base_ramp_is_independent_of_adaptive_switch(pair):
    base, candidate, _states, clock, categories, tick = pair
    categories[:] = ["expensive"] * 6
    for sensor in (base, candidate):
        sensor._restored_ramp_pending = True
        old = clock[0] - timedelta(hours=2)
        sensor._last_control_t = sensor._brake_last_t = (
            sensor._brake_last_expensive_t
        ) = old
        sensor._was_braking_last_cycle = True
        sensor._brake_ramp = 0.9
    ordinary, enabled = tick()
    assert ordinary == enabled
    assert base._brake_ramp == candidate._brake_ramp >= 0.9


@pytest.mark.parametrize(
    ("minute", "seconds", "expected"), [(3, 65, "cheaper"), (14, 3, "fallback")]
)
def test_decision_uses_current_price_slot_after_await(
    pair, monkeypatch, minute, seconds, expected
):
    _, sensor, _, clock, _, tick = pair
    clock[0] = clock[0].replace(hour=0, minute=minute - 2, second=58, microsecond=0)
    tick()  # First Base dispatch establishes transport readiness.

    async def delayed_forecast():
        clock[0] += timedelta(seconds=seconds)
        return [0] * 6

    monkeypatch.setattr(sensor, "_forecast_temps", delayed_forecast)
    tick()
    assert sensor.extra_state_attributes["adaptive_reason"] == expected
    if expected == "fallback":
        assert (
            sensor.extra_state_attributes["adaptive_fallback_reason"] == "cycle_changed"
        )


def test_three_quiet_weighted_rooms_keep_regulating_without_creating_outcomes(pair):
    base, candidate, states, clock, _, _ = pair
    for controller in (base, candidate):
        controller._config_entry.options.update(
            indoor_temp_entity_2="sensor.middle",
            indoor_temp_entity_3="sensor.lower",
            indoor_temp_weight_1=60,
            indoor_temp_weight_2=30,
            indoor_temp_weight_3=10,
            temperature_report_max_age_minutes=60,
            ohmigo_interval_minutes=5,
        )
    for name, value in (
        ("sensor.indoor", "21.2"),
        ("sensor.middle", "21.0"),
        ("sensor.lower", "21.1"),
    ):
        states[name] = SimpleNamespace(
            state=value, attributes={}, last_reported=clock[0]
        )
    changed_commands = []
    for minute in range(26):
        clock[0] += timedelta(minutes=1)
        states["sensor.outdoor"].last_reported = clock[0]
        commands = []
        for controller in (base, candidate):
            controller.hass.services.calls.clear()
            asyncio.run(controller.async_update())
            commands.append(
                [
                    d["value"]
                    for domain, _, d in controller.hass.services.calls
                    if domain == "number"
                ]
            )
        if minute >= 5:
            assert candidate.extra_state_attributes["adaptive_reason"] == "cheaper"
            assert candidate._temperature_cycle.indoor == pytest.approx(21.13)
        if commands[0] != commands[1]:
            changed_commands.append(minute)
            assert 0 < commands[1][0] - commands[0][0] <= 1
    assert any(minute >= 15 for minute in changed_commands)
    assert not candidate._experience.hours and not candidate._recovery.history


def test_delayed_decision_drops_expired_pump_input_but_keeps_room_control(
    pair, monkeypatch
):
    _, sensor, states, clock, _, tick = pair
    clock[0] = clock[0].replace(hour=0, minute=7, second=0, microsecond=0)
    roles = {"space_heating": "binary_sensor.heat", "auxiliary": "sensor.aux"}
    sensor._config_entry.options["heatpump_observations"] = roles
    tick()
    clock[0] += timedelta(minutes=1)
    for entity, value, unit in (
        ("binary_sensor.heat", "on", None),
        ("sensor.aux", "20", "%"),
    ):
        states[entity] = SimpleNamespace(
            state=value,
            last_reported=clock[0],
            last_changed=clock[0],
            attributes={"measurement_time": clock[0], "unit_of_measurement": unit},
        )
    tick()
    assert sensor.extra_state_attributes["adaptive_reason"] == "aux"

    for _ in range(55):
        tick()
    assert sensor.extra_state_attributes["adaptive_reason"] == "aux"

    async def delayed_forecast():
        clock[0] += timedelta(minutes=4)
        return [0] * 6

    # The pump data is valid when this cycle begins and expires during the await.
    monkeypatch.setattr(sensor, "_forecast_temps", delayed_forecast)
    tick()
    assert sensor.extra_state_attributes["adaptive_reason"] == "cheaper"


@pytest.mark.parametrize(
    ("field", "replacement", "path"),
    [
        ("ohmigo_entity", "number.changed", "ohmigo"),
        ("modbus_service", "changed.set_value", "gos"),
        ("modbus_payload_template", "{{ {'value': fake_temp, 'channel': 2} }}", "gos"),
    ],
)
@pytest.mark.parametrize("failed_first_attempt", [False, True])
def test_changed_destination_receives_base_before_adaptation(
    pair, monkeypatch, field, replacement, path, failed_first_attempt
):
    base, candidate, _, _, _, tick = pair

    class RouteTemplate:
        def __init__(self, text, _hass):
            self.text = text

        def async_render(self, variables):
            data = {"value": variables["fake_temp"]}
            if "channel" in self.text:
                data["channel"] = 2
            return data

    from homeassistant.helpers import template

    monkeypatch.setattr(template, "Template", RouteTemplate)
    for controller in (base, candidate):
        opts = controller._config_entry.options
        opts["ohmigo_interval_minutes"] = opts["modbus_interval_minutes"] = 5
        if path == "ohmigo":
            del opts["modbus_service"]
        else:
            del opts["ohmigo_entity"]
    tick()
    for _ in range(7):
        tick()
    assert candidate.extra_state_attributes["adaptive_reason"] == "cheaper"
    for controller in (base, candidate):
        controller._config_entry.options[field] = replacement
        asyncio.run(
            controller.async_options_update_listener(
                controller.hass, controller._config_entry
            )
        )
    for _ in range(2):
        assert tick() == [{}, {}]
    if failed_first_attempt:
        with monkeypatch.context() as patch:
            patch.setattr(
                candidate.hass.services,
                "async_call",
                AsyncMock(side_effect=RuntimeError("test failed dispatch")),
            )
            assert tick() == [{}, {}]
        assert candidate.extra_state_attributes["adaptive_reason"] == "fallback"
    first, adapted = tick()
    assert first and first == adapted
    domain, service, data = candidate.hass.services.calls[-1]
    if field == "ohmigo_entity":
        assert data["entity_id"] == replacement
    elif field == "modbus_service":
        assert f"{domain}.{service}" == replacement
    else:
        assert data["channel"] == 2
    assert candidate.extra_state_attributes["adaptive_reason"] == "fallback"
    for _ in range(5):
        first, adapted = tick()
    assert first and adapted
    assert candidate.extra_state_attributes["adaptive_reason"] == "cheaper"
    assert first != adapted


def test_display_names_preserve_adaptive_memory_and_decisions(pair):
    reference, renamed, _, clock, prices, tick = pair
    reference._config_entry.options["adaptive_control_enabled"] = True
    for _ in range(10):
        original, candidate = tick()
        assert candidate == original
    for sensor in (reference, renamed):
        sensor._recovery.history.append((clock[0].timestamp(), 0.6))
    original_cfg = renamed._cfg()
    learners = (renamed._experience, renamed._recovery)
    confirmed = renamed._confirmed_output_destinations.copy()
    last_push = renamed._ohmigo_last_push
    previous_calls = list(renamed.hass.services.calls)
    renamed._config_entry.options.update(
        indoor_temp_name_1="Vardagsrum",
        indoor_temp_name_2="Kontor",
        indoor_temp_name_3="Hall",
        outdoor_temp_name_1="Trädgård",
        outdoor_temp_name_2="Reserv",
        zone_1_name="Källare",
    )
    asyncio.run(
        renamed.async_options_update_listener(renamed.hass, renamed._config_entry)
    )
    assert renamed._cfg() == original_cfg
    assert (renamed._experience, renamed._recovery) == learners
    assert renamed._recovery.history == reference._recovery.history
    assert renamed._confirmed_output_destinations == confirmed
    assert renamed._ohmigo_last_push == last_push
    assert renamed.hass.services.calls == previous_calls
    for category, temperature in (
        ("normal", 21.2),
        ("expensive", 20.1),
        ("normal", 20.1),
    ):
        prices[:] = [category] * len(prices)
        original, candidate = tick(temperature)
        assert candidate == original
        assert (
            renamed.extra_state_attributes["adaptive_reason"]
            == reference.extra_state_attributes["adaptive_reason"]
        )
        assert renamed._recovery.history == reference._recovery.history
        assert renamed._experience.hours == reference._experience.hours


def test_transient_disturbances_preserve_learned_history_without_polluting(pair):
    from custom_components.pumpsteer.preheat_experience import Hour

    _, sensor, states, clock, _, tick = pair
    sensor._config_entry.options.update(
        indoor_temp_entity_2="sensor.second",
        outdoor_temp_entity_2="sensor.backup",
        indoor_temp_weight_1=3,
        indoor_temp_weight_2=1,
    )
    states["sensor.second"] = SimpleNamespace(
        state="21.0", attributes={}, last_reported=clock[0]
    )
    states["sensor.backup"] = SimpleNamespace(
        state="-3.3", attributes={}, last_reported=clock[0]
    )
    tick()
    tick()
    rec_item = (clock[0].timestamp(), 0.4)
    exp_item = Hour(clock[0].timestamp() - 60, (0.2, -3.3, None), 0.12, 0.03, None)
    sensor._recovery.history.append(rec_item)
    sensor._experience.hours.append(exp_item)

    # Indoor dropout and backup outdoor switch must interrupt ongoing observation
    # without erasing existing 7-day history.
    states["sensor.second"].state = "unavailable"
    states["sensor.outdoor"].state = "unavailable"
    for _ in range(3):
        tick()
    assert list(sensor._recovery.history) == [rec_item]
    assert list(sensor._experience.hours) == [exp_item]
    assert sensor._recovery.braking_since is None
    assert sensor._experience.start is None


def test_irrelevant_options_preserve_memory_while_regime_edits_reset(pair):
    from custom_components.pumpsteer.preheat_experience import Hour

    _, sensor, _, clock, _, tick = pair
    tick()
    tick()
    rec_item = (clock[0].timestamp(), 0.4)
    exp_item = Hour(clock[0].timestamp() - 60, (0.2, -3.3, None), 0.12, 0.03, None)
    sensor._recovery.history.append(rec_item)
    sensor._experience.hours.append(exp_item)

    # Irrelevant control options keep both memories intact.
    sensor._config_entry.options.update(
        ohmigo_interval_minutes=10,
        temperature_report_max_age_minutes=120,
        weather_entity="weather.other",
        electricity_price_entity="sensor.price_other",
    )
    asyncio.run(sensor.async_options_update_listener(sensor.hass, sensor._config_entry))
    assert list(sensor._recovery.history) == [rec_item]
    assert list(sensor._experience.hours) == [exp_item]

    # Changing water telemetry resets PreheatExperience only, keeping Recovery.
    sensor._config_entry.options["heatpump_observations"] = {
        "supply": "sensor.supply_new",
        "return": "sensor.return_new",
    }
    asyncio.run(sensor.async_options_update_listener(sensor.hass, sensor._config_entry))
    assert list(sensor._recovery.history) == [rec_item]
    assert not sensor._experience.hours

    # Conservative regime edits (target, aggressiveness, inertia) reset both.
    sensor._experience.hours.append(exp_item)
    sensor._config_entry.options["target_temperature"] = 19.5
    asyncio.run(sensor.async_options_update_listener(sensor.hass, sensor._config_entry))
    assert not sensor._recovery.history
    assert not sensor._experience.hours


def test_tenths_adaptive_wire_limit():
    for i in range(-400, 501):
        base = i / 20
        for distance in (-5.01, -1.25, -0.39, -0.1, 0.1, 0.39, 1.25, 5.01):
            pi = base + distance
            actual = bounded_price_signal(base, pi, 0.25, ohmigo=True, tenths=True)
            assert abs(actual - base) <= min(1, abs(pi - base) / 4)
            assert (actual - base) * (pi - base) >= 0
            b, p, a = (round(round(v, 1) * 10) for v in (base, pi, actual))
            assert abs(a - b) * 4 <= min(40, abs(p - b))
