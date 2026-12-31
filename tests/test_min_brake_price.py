"""Price floor is a veto, not an instruction to brake or preheat."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
import pytest

from test_safe_mode_output import setup_sensor  # noqa: F401
from test_heps_integration import _setup_heps, _set_intervals
from custom_components.pumpsteer.price_planner import (
    plan_heps_step,
    build_heps_price_plan,
)
from custom_components.pumpsteer.strategy import MODE_BRAKING, MODE_PI, MODE_PREHEAT


def step(sensor, states, clock, prices, *, categories=None, unit="EUR/kWh"):
    for eid in ["sensor.indoor", "sensor.outdoor"]:
        states[eid].last_reported = clock[0]
    _set_intervals(sensor, prices, clock[0])
    get = sensor._get_prices

    async def price_data(cfg, now):
        p, c, interval, i = await get(cfg, now)
        sensor._current_price_unit = unit
        return p, categories or c, interval, i

    sensor._get_prices = price_data
    asyncio.run(sensor.async_update())
    return sensor.extra_state_attributes


@pytest.mark.parametrize("strategy", ["base", "heps"])
@pytest.mark.parametrize("unit,scale", [("EUR/kWh", 1), ("ct/kWh", 100)])
def test_floor_equal_allowed_and_drop_cancels_ramps(
    request, monkeypatch, strategy, unit, scale
):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        control_strategy=strategy, min_brake_price=1.5 * scale
    )

    def tick(p):
        return step(
            s,
            d,
            c,
            [p * scale] * 8 + [0.1 * scale] * 16,
            categories=["expensive"] * 8 + ["cheap"] * 16,
            unit=unit,
        )

    a = tick(1.5)
    assert a["mode"] == MODE_BRAKING and not a["brake_price_blocked"]
    c[0] += timedelta(minutes=4)
    assert tick(2)["price_offset_c"] > 0
    c[0] += timedelta(seconds=30)
    a = tick(1.4999)
    assert a["mode"] == MODE_PI and a["brake_price_blocked"]
    assert (
        a["price_offset_c"] == 0
        and not s._memory.heps_applied
        and not s._memory.brake_ramp
    )
    assert not s._memory.heps_actively_braking
    c[0] += timedelta(seconds=30)
    assert tick(-0.1)["mode"] == MODE_PI


def test_base_no_anticipation_or_bridge_below_floor(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(control_strategy="base", min_brake_price=1.5)
    s._memory.was_braking_last_cycle = True
    s._memory.brake_ramp = 0.8
    for p, peak in [(1.0, 4.0), (1.51, 1.52 - 0.1)]:
        a = step(s, d, c, [p] + [peak] * 8, categories=["normal"] + ["expensive"] * 8)
        assert a["mode"] == MODE_PI and a["price_offset_c"] == 0
        c[0] += timedelta(seconds=30)


@pytest.mark.parametrize("strategy", ["base", "heps"])
def test_charge_is_still_possible(request, monkeypatch, strategy):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=True)
    s._config_entry.options.update(control_strategy=strategy, min_brake_price=1.5)
    a = step(
        s,
        d,
        c,
        [0.1] * 4 + [5.0] * 8 + [1.0] * 16,
        categories=["cheap"] * 4 + ["expensive"] * 8 + ["normal"] * 16,
    )
    assert a["mode"] == MODE_PREHEAT and a["price_offset_c"] < 0
    assert a["brake_price_blocked"]


def test_heps_price_block_truncates_and_plan_releases(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    params = dict(
        target_temp=21,
        outdoor_now=2,
        summer_threshold=15,
        house_inertia=2,
        aggressiveness=3,
        min_brake_price=1.5,
    )
    s._config_entry.options.update(min_brake_price=1.5)
    step(s, d, c, [3.0] * 3 + [1.49] * 3 + [3.0] * 4 + [0.1] * 16)
    dec = plan_heps_step(s._heps_intervals, c[0], **params)
    assert dec.action == "braking" and dec.scheduled_block_minutes == 45
    plan = build_heps_price_plan(s._heps_intervals, c[0], **params)
    assert all(r["planned_action"] == "normal" for r in plan[3:6])
    assert plan[6]["planned_action"] == "braking"
    assert s._price_plan[3]["reason"] == "below_brake_price"


def test_external_relief_without_price_brake(request, monkeypatch):
    s, d, c = _setup_heps(request, monkeypatch, preheat_on=False)
    s._config_entry.options.update(
        min_brake_price=1.0,
        heps_external_heat_control_enabled=True,
        external_heat_sources=[
            dict(id="fire", kind="fireplace", power_entity="sensor.aux")
        ],
    )
    d["sensor.aux"] = SimpleNamespace(
        state="1800",
        attributes={"unit_of_measurement": "W"},
        last_reported=c[0],
        last_updated=c[0],
        last_changed=c[0],
    )
    a = step(s, d, c, [0.5] * 8 + [0.1] * 16)
    assert (
        a["brake_price_blocked"]
        and a["external_heat_active"]
        and "external_heat_relief_c" not in a
        and a["price_offset_c"] == 0
    )
