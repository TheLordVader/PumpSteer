import ha_test_stubs  # noqa: F401
import asyncio
import json
import pytest
from datetime import datetime, UTC, timedelta
from types import SimpleNamespace as NS
from test_safe_mode_output import setup_sensor  # noqa: F401
from test_restart_continuity import run  # noqa: F401
from test_heps_integration import _setup_heps, _set_intervals
from test_thermal_model_unified import _feed_segment
from custom_components.pumpsteer.thermal_model import ThermalModel
from custom_components.pumpsteer import telemetry

t0 = datetime(2026, 12, 22, tzinfo=UTC)


def test_migration():
    m = ThermalModel()
    m.restore_state(
        dict(
            thermal_clean_sessions_json=json.dumps(
                [[0.012, 120, 1, 0.25, True, False]] * 4
            )
        )
    )
    n = ThermalModel()
    n.restore_state(m.export_state())
    assert n.clean_session_count == m.clean_session_count > 0
    assert n.export_state()["sessions"] == m.export_state()["sessions"]


def test_solar():
    m = ThermalModel()
    _feed_segment(m, t0, duration_min=60, solar_wm2=180)
    n = ThermalModel()
    n.restore_state(m.export_state())
    assert n.clean_session_count == m.clean_session_count > 0
    assert n.export_state()["sessions"] == m.export_state()["sessions"]


def test_uncertain():
    m = ThermalModel()
    for i in range(3):
        _feed_segment(
            m,
            t0 + timedelta(days=i),
            duration_min=60,
            sh_power_kw=0.1,
            compressor_on=True,
        )
    assert not m.tau_valid


def test_partial_indoor_excludes_steady_i(request):
    cycle = request.getfixturevalue("run")
    cycle.sensor._pi.restore_integral(-4)
    for i in range(12):
        cycle(i / 2, indoor=18.0, second="unavailable")
    assert not cycle.sensor._memory.steady_i_samples


def test_interrupted_cycle_excludes_steady_i(request):
    cycle = request.getfixturevalue("run")
    cycle.sensor._pi.restore_integral(-4)
    cycle(0, indoor=18.0, second=18.0)
    before = cycle.sensor._memory.steady_i_samples

    async def stop(*args, **kwargs):
        cycle.sensor.hass.states.get("sensor.outdoor").state = "unavailable"

    cycle.sensor.hass.services.async_call = stop
    cycle(29, indoor=18.0, second=18.0)
    assert cycle.sensor._memory.steady_i_samples == before


def test_compressor_path(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        heatpump_observations={"compressor": "binary_sensor.comp"}
    )
    d["binary_sensor.comp"] = NS(state="on", attributes={}, last_reported=c[0])
    seen = []
    real = telemetry.read_heatpump_power_and_compressor

    def measure(hass, cfg):
        result = real(hass, cfg)
        seen.append(result)
        return result

    monkeypatch.setattr(telemetry, "read_heatpump_power_and_compressor", measure)
    _set_intervals(s, [3.5] * 8 + [1.0] * 48, c[0])
    asyncio.run(s.async_update())
    assert seen[-1][1] is True


def test_optout(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        heps_solar_planning_enabled=False, heps_thermal_coupling_enabled=False
    )
    for i in range(5):
        _feed_segment(
            s._thermal_model, t0 + timedelta(days=i), duration_min=60, k=0.012
        )
    c[0] = datetime(2026, 3, 22, 10, tzinfo=UTC)
    for k in ["sensor.outdoor", "sensor.indoor"]:
        d[k].last_reported = c[0]
    s.hass.config = NS(latitude=59, longitude=18)

    async def weather():
        s._last_forecast_points = [
            NS(
                timestamp=c[0] + timedelta(hours=i),
                outdoor_temp=2.0,
                cloud_coverage=0.0,
            )
            for i in range(24)
        ]
        return [2.0] * 24

    s._forecast_temps = weather
    _set_intervals(s, [3.5] * 8 + [1.0] * 48, c[0])
    asyncio.run(s.async_update())
    a = s.extra_state_attributes
    assert not a["heps_thermal_active"] and not any(
        i.solar_wm2 for i in s._heps_intervals
    )


def test_disabled_to_enabled(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        external_heat_sources=[
            dict(id="hp", kind="aux_heatpump", power_entity="sensor.aux")
        ]
    )
    d["sensor.aux"] = NS(
        state="1800",
        attributes={"unit_of_measurement": "W"},
        last_reported=c[0],
        last_updated=c[0],
        last_changed=c[0],
    )
    _set_intervals(s, [1.5] * 48, c[0])
    asyncio.run(s.async_update())
    assert not s.extra_state_attributes["heps_external_heat_control_enabled"]


@pytest.mark.parametrize("stale", [False, True])
def test_configured_meter_gap_is_not_idle(request, monkeypatch, stale):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor._config_entry.options.update(heatpump_power_entity="sensor.meter")
    args = dict(active=True, reason="active", now=clock[0], indoor=18, outdoor=2)
    if stale:
        states["sensor.meter"] = NS(
            state="60",
            attributes={"unit_of_measurement": "W"},
            last_reported=clock[0] - timedelta(hours=1),
        )
    sensor._update_thermal_learning(**args)
    assert not sensor._thermal_learning_active
    assert sensor._thermal_learning_reason == "heatpump_unknown"
    states["sensor.meter"] = NS(
        state="60", attributes={"unit_of_measurement": "W"}, last_reported=clock[0]
    )
    sensor._update_thermal_learning(**args)
    assert sensor._thermal_learning_active


@pytest.mark.parametrize("initial", [0, -3.2])
def test_paid_auxiliary_observation_only(request, monkeypatch, initial):
    sensor, states, clock = _setup_heps(request, monkeypatch, preheat_on=False)
    sensor._config_entry.options.update(
        heps_external_heat_control_enabled=True,
        external_heat_sources=[
            dict(id="hp", kind="aux_heatpump", power_entity="sensor.aux")
        ],
    )
    states["sensor.aux"] = NS(
        state="1800",
        attributes={"unit_of_measurement": "W"},
        last_reported=clock[0],
        last_updated=clock[0],
        last_changed=clock[0],
    )
    sensor._pi.restore_integral(initial)
    _set_intervals(sensor, [1.5] * 48, clock[0])
    asyncio.run(sensor.async_update())
    attrs = sensor.extra_state_attributes
    assert attrs["external_heat_active"]
    assert attrs["external_heat_cost_kind"] == "purchased"
    assert "external_heat_relief_c" not in attrs
    assert attrs["price_offset_c"] == 0


def test_learned_curve_bias_survives_charge_but_not_invalid_restore(
    request, monkeypatch
):
    s, _, clock = _setup_heps(request, monkeypatch, preheat_on=True)
    mem = s._memory
    mem.steady_i_samples = 20
    mem.steady_i = -3.2
    s._pi.restore_integral(-6)
    s._pi.clear_negative_integral(mem.learned_offset)
    assert s._pi.integral == -3.2
    mem.resume_from = clock[0]
    assert mem.learned_offset == 0
    mem.discard_pending()
    assert mem.steady_i_samples == 0 and mem.learned_offset == 0


@pytest.mark.parametrize(
    "prices", [[1.5] * 48, [0.25] * 8 + [2.5] * 12 + [0.5] * 28, [3] * 8 + [0.2] * 40]
)
def test_heps_electric_heat_is_observation_only(request, monkeypatch, prices):
    def trace(enabled):
        s, d, c = _setup_heps(request, monkeypatch, preheat_on=True)
        s._config_entry.options.update(
            heps_external_heat_control_enabled=True,
            external_heat_sources=[
                dict(
                    id="hp",
                    kind="aux_heatpump",
                    power_entity="sensor.aux",
                    climate_entity="climate.hp",
                )
            ]
            if enabled
            else [],
        )
        s._pi.restore_integral(-3.2)
        _set_intervals(s, prices, c[0])
        rows = []
        for i in range(10):
            c[0] += timedelta(seconds=30)
            for eid in ["sensor.indoor", "sensor.outdoor"]:
                d[eid].last_reported = c[0]
            for eid, value, attrs in [
                ("sensor.aux", "516", {"unit_of_measurement": "W"}),
                ("climate.hp", "heat", {"hvac_action": "idle"}),
            ]:
                d[eid] = NS(
                    state=value,
                    attributes=attrs,
                    last_reported=c[0],
                    last_updated=c[0],
                    last_changed=c[0],
                )
            asyncio.run(s.async_update())
            a = s.extra_state_attributes
            assert "external_heat_relief_c" not in a
            if enabled:
                assert a["external_heat_active"]
                assert s._last_external_heat_state.learning_inhibited
                assert not s._memory.steady_i_samples
            rows.append(
                (
                    s.state,
                    s._pi.integral,
                    a["mode"],
                    a["price_offset_c"],
                    a["heps_reason"],
                )
            )
        return rows

    assert trace(False) == trace(True)
