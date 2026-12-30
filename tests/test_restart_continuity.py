"""Cross-cycle regressions with actual quarter prices, HA fixtures and JSON restore."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.helpers import restore_state
from restore_helpers import boot
from test_safe_mode_output import setup_sensor  # noqa: F401

from custom_components.pumpsteer.sensor import PumpSteerSensor

HIGH = [1.33] * 2 + [1.0] * 94


@pytest.fixture
def run(request, monkeypatch):
    base, states, clock = request.getfixturevalue("setup_sensor")
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    entry = base._config_entry
    entry.options.update(
        control_strategy="heps",
        aggressiveness=3,
        house_inertia=2,
        target_temperature=18.0,
        summer_threshold=15.0,
        max_simulated_outdoor_temperature=15.0,
        ohmigo_interval_minutes=1,
        outdoor_temp_entity_2="sensor.backup",
        indoor_temp_entity_2="sensor.second",
    )
    entry.options.pop("modbus_service")
    states["number.ohmigo_test"].attributes.update(
        step=0.1, min=-40, max=40, unit_of_measurement="°C"
    )
    start = datetime(2026, 12, 22, tzinfo=UTC)
    clock[0] = start

    def cycle(m, prices=None, primary=2, second=18.4, indoor=18.4, unit="SEK/kWh"):
        clock[0] = start + timedelta(minutes=m)
        for k, v in {
            "indoor": indoor,
            "outdoor": primary,
            "backup": 2,
            "second": second,
        }.items():
            states["sensor." + k] = SimpleNamespace(
                state=str(v), attributes={}, last_reported=clock[0]
            )
        states["sensor.price"] = SimpleNamespace(
            state="1",
            attributes={"today": prices or [1.0] * 96, "unit_of_measurement": unit},
            last_reported=clock[0],
        )
        asyncio.run(cycle.sensor.async_update())
        return cycle.sensor.extra_state_attributes

    def save():
        return json.loads(json.dumps(cycle.sensor.extra_restore_state_data.as_dict()))

    def restart():
        data = save()
        cycle.sensor = PumpSteerSensor(base.hass, entry)
        boot(cycle.sensor, monkeypatch, data)

    cycle.sensor = PumpSteerSensor(base.hass, entry)
    cycle.save = save
    cycle.restart = restart
    return cycle


def test_transient_backup_does_not_consume_primary_memory(run):
    run.sensor._pi.restore_integral(-6)
    run(0)
    run.restart()
    assert (
        run(1, primary="unavailable", indoor="unavailable", second="unavailable")[
            "mode"
        ]
        == "safe_mode"
    )
    assert run(2)["pi_i_term"] > -1
    assert run(3)["pi_i_term"] == -6
    assert run.sensor.state == 9.0


@pytest.mark.parametrize("elapsed,restore", [(30, True), (30.01, False)])
def test_partial_before_stop_keeps_original_deadline(run, elapsed, restore):
    run.sensor._pi.restore_integral(-6)
    run(0)
    saved = run.save()
    run(2, second="unavailable")
    assert run.save()["last_control_t"] == saved["last_control_t"]
    run.restart()
    run(10, second="unavailable")
    run.restart()
    result = run(elapsed, [2.5] * 8 + [1.0] * 88)
    assert (result["pi_i_term"] == -6) == restore
    assert result["heps_applied_strength"] > 0


@pytest.mark.parametrize(
    "case", ["continue", "tail", "price", "unit", "end", "comfort", "new"]
)
def test_restart_only_continues_proven_active_block(run, case):
    for m in (0, 5, 10, 14):
        assert run(m, HIGH)["mode"] == "braking"
    if case == "tail":
        tail = run(15)
        assert tail["heps_desired_strength"] == 0 and tail["heps_applied_strength"] > 0
    run.restart()
    prices = HIGH.copy()
    if case == "price":
        prices[1] = 1.31
    if case == "new":
        prices = [2.5] * 8 + [1.0] * 88
    temp = 16.5 if case == "comfort" else 18.4
    a = run(
        31 if case == "end" else 16,
        prices,
        indoor=temp,
        second=temp,
        unit="EUR/kWh" if case == "unit" else "SEK/kWh",
    )
    if case == "continue":
        assert a["heps_reason"] == "economic_brake"
        assert a["heps_applied_strength"] == pytest.approx(0.264, abs=0.001)
        assert run.sensor.state == 6.7
    elif case == "new":
        assert a["heps_desired_strength"] == 1
    else:
        assert a["heps_applied_strength"] == 0
        if case in ("tail", "price", "unit"):
            assert a["heps_reason"] == "short_spike"


def test_heps_skips_unused_base_outlook(run, monkeypatch):
    from custom_components.pumpsteer import forecast

    calls = []

    def temperatures():
        run.sensor._last_forecast_points = [SimpleNamespace(outdoor_temp=2)]
        return [2]

    async def read():
        return temperatures()

    monkeypatch.setattr(run.sensor, "_forecast_temps", read)
    monkeypatch.setattr(
        forecast, "analyze_thermal_outlook", lambda *a, **kw: calls.append(1)
    )
    assert run(0, HIGH)["mode"] == "braking"
    assert not calls


def test_primary_keeps_identity_after_repeated_fallback_boot(run):
    run.sensor._pi.restore_integral(-6)
    run(0)
    saved = run.save()
    for i in [3, 10]:
        run.restart()
        assert run(i, primary="unavailable")["pi_i_term"] > -1
        assert run.save()["last_control_t"] == saved["last_control_t"]
    assert run(14)["pi_i_term"] > -1
    assert run(15)["pi_i_term"] == -6


def test_changed_target_during_backup_invalidates_prior_context(run):
    run.sensor._pi.restore_integral(-6)
    run(0)
    run.restart()
    opts = run.sensor._config_entry.options
    opts["target_temperature"] = 19
    assert run(2, primary="unavailable")["pi_i_term"] > 0
    opts["target_temperature"] = 18
    run(3)
    assert run(4)["pi_i_term"] > -1


@pytest.mark.parametrize("damage", ["missing", "corrupt", "expired"])
def test_block_evidence_fails_closed_independently_of_pi(run, damage):
    run.sensor._pi.restore_integral(-6)
    for m in (0, 5, 10, 14):
        run(m, HIGH)
    if damage == "missing":
        run.sensor._memory.snapshot.pop("heps_block")
    elif damage == "expired":
        run.sensor._memory.snapshot["heps_block"][0] = 0
    else:
        run.sensor._memory.snapshot["heps_block"] = [[], {}]
    run.restart()
    a = run(16, HIGH)
    assert a["heps_reason"] == "short_spike" and a["pi_i_term"] == -6


def test_continuation_across_midnight_after_yesterday_leaves_feed(run):
    # The first day still contains tomorrow. After midnight it disappears.
    run.sensor._pi.restore_integral(-6)

    def prices(day):
        async def read(_cfg, now):
            from custom_components.pumpsteer.price_planner import PriceInterval

            start = datetime(2026, 12, 22, 23, 45, tzinfo=UTC)
            run.sensor._current_price_unit = "SEK/kWh"
            run.sensor._current_price = HIGH[day]
            run.sensor._heps_intervals = [
                PriceInterval(
                    start + timedelta(minutes=15 * j),
                    start + timedelta(minutes=15 * j + 15),
                    v,
                )
                for j, v in enumerate(HIGH)
                if j >= day
            ]
            return HIGH, ["normal"] * 96, 15, day

        run.sensor._get_prices = read

    prices(0)
    for m in (1425, 1430, 1435, 1439):
        assert run(m, HIGH)["mode"] == "braking"
    run.restart()
    prices(1)
    assert run(1441, HIGH)["heps_reason"] == "economic_brake"


def test_base_skips_outlook_if_boost_disabled(run, monkeypatch):
    from custom_components.pumpsteer import forecast

    run.sensor._config_entry.options.update(
        control_strategy="base", preheat_boost_enabled=False
    )
    run.sensor = PumpSteerSensor(run.sensor.hass, run.sensor._config_entry)
    reads = []

    async def weather():
        run.sensor._last_forecast_points = [SimpleNamespace(outdoor_temp=2)]
        return [2]

    monkeypatch.setattr(run.sensor, "_forecast_temps", weather)
    monkeypatch.setattr(
        forecast, "analyze_thermal_outlook", lambda *a, **kw: reads.append(True)
    )
    a = run(0, [1.0] * 8 + [3.0] * 12 + [1.0] * 76)
    assert a["preheat_enabled"] is False
    assert not reads


def test_base_price_search_stops_at_lookahead(run):
    from custom_components.pumpsteer.electricity_price import (
        PRICE_EXPENSIVE,
        PRICE_NORMAL,
    )

    now = datetime(2026, 1, 1, 0, 2, tzinfo=UTC)
    for minutes in (15, 60):
        slots = 360 // minutes
        for n in (1, slots, slots + 1):
            cats = [PRICE_NORMAL] * n + [PRICE_EXPENSIVE]
            expected = n * minutes - 2 if n <= slots else None
            assert (
                run.sensor._minutes_until_expensive(cats, 0, minutes, now) == expected
            )


@pytest.mark.parametrize("strategy", ["base", "heps"])
def test_removed_overlay_cannot_intercept_or_restore(run, monkeypatch, strategy):
    option = "adaptive_control_enabled"
    opts = run.sensor._config_entry.options
    opts.update(control_strategy=strategy)

    def sequence():
        run.sensor = PumpSteerSensor(run.sensor.hass, run.sensor._config_entry)
        run.sensor._pi.restore_integral(-1.5)
        rows = []
        for minute in (0, 5, 10, 14, 16, 29, 32, 60):
            a = run(minute, HIGH)
            rows.append(
                (a["mode"], a["pi_i_term"], a["price_offset_c"], run.sensor.state)
            )
        return rows

    first = sequence()
    opts[option] = True
    assert sequence() == first
    saved = run.save()
    saved.update(adaptive_recovery_json="{}", adaptive_experience_json="{}")
    run.sensor = PumpSteerSensor(run.sensor.hass, run.sensor._config_entry)
    from unittest.mock import AsyncMock

    retired = {
        "adaptive_active",
        "experience_hours",
        "thermal_tau_ci_low_hours",
        "thermal_tau_ci_high_hours",
        "heps_adaptive_active",
    }
    last = SimpleNamespace(
        state="3",
        attributes={**dict.fromkeys(retired, True), "thermal_tau_iqr_low_hours": 20},
    )
    monkeypatch.setattr(
        run.sensor, "async_get_last_state", AsyncMock(return_value=last), raising=False
    )
    boot(run.sensor, monkeypatch, saved)
    assert run.sensor.extra_state_attributes["thermal_tau_iqr_low_hours"] == 20
    assert retired.isdisjoint(run.sensor.extra_state_attributes)
    output = run(61, HIGH)
    assert option in opts
    assert not any(
        key.startswith(("experience_", "adaptive_"))
        for key in output.keys() | run.save().keys()
    )
    assert not hasattr(run.sensor, "_experience")
    assert not hasattr(run.sensor, "_recovery")


def test_unreadable_ha_restore_does_not_block_first_base_output(request, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    sensor, states, _ = request.getfixturevalue("setup_sensor")
    states["sensor.price"] = SimpleNamespace(
        state="1", attributes={"today": [1.0] * 96}
    )
    sensor.hass.is_running = True
    sensor._config_entry.add_update_listener = lambda f: lambda: None
    monkeypatch.setattr(sensor, "async_write_ha_state", Mock(), raising=False)
    for method in ("async_get_last_state", "async_get_last_extra_data"):
        monkeypatch.setattr(
            sensor, method, AsyncMock(side_effect=OSError("read failed")), raising=False
        )
    asyncio.run(sensor.async_added_to_hass())
    assert sensor.extra_state_attributes["status"] == "ok"
    assert any(domain == "number" for domain, _, _ in sensor.hass.services.calls)


def test_restart_retains_only_completed_braking_samples(request, monkeypatch):
    from datetime import timedelta
    from custom_components.pumpsteer.sensor import PumpSteerSensor

    sensor, _, clock = request.getfixturevalue("setup_sensor")
    model = sensor._thermal_model
    for m in range(0, 51, 5):
        model.observe(
            active=True,
            now=clock[0] + timedelta(minutes=m),
            indoor=21.0 - m * 0.01,
            outdoor=2.0,
        )
    model.observe(
        active=False,
        now=clock[0] + timedelta(minutes=55),
        indoor=20.45,
        outdoor=2.0,
    )
    qualified = model.clean_session_count
    assert qualified == 1
    # Start an incomplete in-progress segment; restart must retain only completed sessions.
    model.observe(
        active=True,
        now=clock[0] + timedelta(minutes=60),
        indoor=20.45,
        outdoor=2.0,
    )
    assert model.segment_active is True
    monkeypatch.setattr(restore_state, "ExtraStoredData", object, raising=False)
    saved = sensor.extra_restore_state_data.as_dict()
    fresh = PumpSteerSensor(sensor.hass, sensor._config_entry)
    boot(fresh, monkeypatch, saved)
    new = fresh._thermal_model
    assert new.clean_session_count == qualified == 1
    assert new.segment_active is False
    assert new.export_state()["sessions"] == model.export_state()["sessions"]


@pytest.mark.parametrize("dropout", ["partial_indoor", "backup_outdoor"])
def test_deferred_restart_preserves_heps_block_until_sensors_recover(run, dropout):
    for m in (0, 5, 10, 14):
        assert run(m, HIGH)["mode"] == "braking"
    assert "heps_block" in run.save()
    run.restart()

    if dropout == "partial_indoor":
        first = run(16, HIGH, second="unavailable")
        assert first["heps_reason"] == "short_spike"
        assert "heps_block" in run.sensor._memory.snapshot
        recovered = run(17, HIGH, second=18.4)
    else:
        first = run(16, HIGH, primary="unavailable")
        assert first["heps_reason"] == "short_spike"
        assert "heps_block" in run.sensor._memory.snapshot
        # Primary outdoor requires two consecutive valid cycles to reclaim control.
        assert run(17, HIGH, primary=2)["heps_reason"] == "short_spike"
        assert "heps_block" in run.sensor._memory.snapshot
        recovered = run(18, HIGH, primary=2)

    assert recovered["mode"] == "braking"
    assert recovered["heps_reason"] == "economic_brake"
    expected_strength = 0.265 if dropout == "partial_indoor" else 0.266
    assert recovered["heps_applied_strength"] == pytest.approx(
        expected_strength, abs=0.001
    )
    assert run.sensor.state == 6.7


@pytest.mark.parametrize("strategy", ["base", "heps"])
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_interrupted_output_does_not_renew_control_time(
    run, strategy, partial, restart
):
    run.sensor._config_entry.options["control_strategy"] = strategy
    run.sensor._pi.restore_integral(-6)
    run(0)
    previous = run.sensor._memory.last_control_t
    saved = run.save()
    services = run.sensor.hass.services
    original = services.async_call

    async def interrupt(*args, **kwargs):
        run.sensor.hass.states.get("sensor.outdoor").state = "unavailable"

    services.async_call = interrupt
    result = run(29, second="unavailable" if partial else 18.4)
    services.async_call = original
    assert result["temperature_input_status"] == "interrupted"
    stamp = run.sensor._memory.last_control_t
    interrupted = run.save()
    if restart:
        run.restart()
    assert run(31)["pi_i_term"] > -1
    assert stamp == previous
    assert interrupted["last_control_t"] == saved["last_control_t"]


@pytest.mark.parametrize("strategy", ["base", "heps"])
def test_valid_report_during_write_keeps_last_publication_and_retries_once(
    run, strategy, monkeypatch
):
    s = run.sensor
    s._config_entry.options.update(control_strategy=strategy, ohmigo_interval_minutes=5)
    run(0)
    previous = s.state
    stamp = run.save()["last_control_t"]
    sent = s.hass.services.async_call
    model = s._response
    model.observe(
        s._memory.last_control_t.timestamp(),
        key="history",
        indoor=18,
        outdoor=2,
        target=18,
        load="low",
        braking=False,
        floor=None,
        clean=True,
    )
    window = model.active["low"]
    original = s._external_heat.observe_composition
    changes = []

    def record(identity):
        changes.append(identity)
        return original(identity)

    monkeypatch.setattr(s._external_heat, "observe_composition", record)

    async def race(*args, **kw):
        await sent(*args, **kw)
        s.hass.states.get("sensor.outdoor").state = "4"

    s.hass.services.async_call = race
    a = run(5, primary=3)
    assert s.state == previous and previous is not None
    assert a["receiver_state"] == "unverified"
    assert run.save()["last_control_t"] == stamp
    assert model.active["low"] is window and None not in changes
    s.hass.services.async_call = sent
    assert run(5.5, primary=4)["outdoor_temperature"] == 4
    run(6, primary=4)
    assert sum(c[0] == "number" for c in s.hass.services.calls) == 3


@pytest.mark.parametrize("strategy", ["base", "heps"])
def test_active_output_ceiling_prevents_only_further_negative_windup(run, strategy):
    s = run.sensor
    s._config_entry.options.update(control_strategy=strategy)
    s._pi.restore_integral(-4)
    run(0, primary=12)
    run(5, primary=12)
    assert s.state == 15
    assert s._pi.integral == -4
    run(10, primary=12, indoor=17.8, second=17.8)
    assert s._pi.integral > -4
    run(20, primary=2, indoor=19, second=19)
    assert s._pi.integral < -4


@pytest.mark.parametrize("enabled", [False, True])
def test_preheat_ceiling_memory_only_when_unused(run, enabled):
    s = run.sensor
    s._config_entry.options.update(
        preheat_boost_enabled=enabled, max_preheat_rise_c=1.5
    )
    s._pi.restore_integral(-4)
    run(0, indoor=18, second=18)
    s._config_entry.options["max_preheat_rise_c"] = 0.5
    run.restart()
    run(1, indoor=18, second=18)
    assert (run.sensor._pi.integral == -4) is (not enabled)
