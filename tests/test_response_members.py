"""Regression cases for HA aggregate power provenance. No device I/O."""

from types import SimpleNamespace as NS
from datetime import datetime, timezone
import pytest
from homeassistant.helpers import entity_registry as er
from custom_components.pumpsteer import response_monitor as rm


@pytest.fixture
def sample(monkeypatch):
    members = ["sensor.a", "sensor.b", "sensor.c"]
    entries = {
        s: NS(
            platform="meter",
            unique_id=s,
            id=s,
            device_id="meter",
            config_entry_id="config",
        )
        for s in members + ["sensor.d"]
    }
    entries["sensor.sum"] = NS(platform="min_max", config_entry_id="helper")
    registry = NS(async_get=entries.get)
    monkeypatch.setattr(er, "async_get", lambda h: registry)
    monkeypatch.setattr(
        er, "async_validate_entity_ids", lambda reg, ids: list(ids), raising=False
    )
    helper = NS(
        domain="min_max", data={}, options={"type": "sum", "entity_ids": members}
    )

    def state(t):
        return NS(
            state="1000",
            attributes={"unit_of_measurement": "W"},
            last_reported=datetime.fromtimestamp(t, timezone.utc),
            last_changed=datetime.fromtimestamp(1, timezone.utc),
        )

    states = {s: state(10000) for s in entries}
    states["number.rx"] = state(10000)
    hass = NS(
        data={},
        states=NS(get=states.get),
        config_entries=NS(async_get_entry=lambda key: helper),
    )
    cfg = {"heatpump_power_entity": "sensor.sum", "ohmigo_entity": "number.rx"}
    c = NS(
        hass=hass,
        _entry_options=lambda: cfg,
        _temperature_unloaded=False,
        _config_entry=NS(entry_id="test"),
        _attributes=dict(
            status="ok", mode="normal", indoor_temperature=20, target_temperature=20
        ),
    )

    def session(hass, key):
        m = rm.Monitor()
        return NS(monitor=m, save=lambda: None, stop=m.interrupt, store=NS(key=key))

    monkeypatch.setattr(rm, "Session", session)
    monkeypatch.setattr(rm, "meter_readings", lambda *a: None)

    def tick(t):
        states["sensor.sum"] = state(t)
        rm._update(c, t)
        return getattr(c, "_response_session", None)

    tick.controller = c
    tick.config = cfg
    tick.attrs = c._attributes
    return tick, states, members, entries, state


def test_stale_numeric_phase_cannot_enter_fresh_total(sample):
    tick, states, members, entries, state = sample
    session = tick(10000)
    states["sensor.a"] = state(100)
    tick(10030)
    assert not session.monitor.points
    states["sensor.a"] = state(10060)
    assert tick(10060).monitor.points[-1] == (10060, 1)


def test_same_helper_new_members_isolate_and_restore(sample):
    tick, states, members, entries, state = sample
    original = tick(10000)
    original.monitor.scores["30"] = [3, 1, 2]
    members.reverse()
    assert tick(10030) is original
    members[0] = "sensor.d"
    changed = tick(10060)
    assert changed.store.key != original.store.key
    assert changed.monitor.scores["30"][0] == 0
    members[0] = "sensor.c"
    assert tick(10090).monitor.scores["30"] == [3, 1, 2]


@pytest.mark.parametrize("age", [0, 299, 300, 3600, -1])
def test_report_clock_not_value_change_clock(sample, age):
    tick, states, members, entries, state = sample
    states["sensor.b"] = state(10000 - age)
    assert bool(tick(10000)) is (0 <= age < 300)


def test_same_value_keeps_learning_but_lost_reports_interrupt(sample):
    tick, states, members, entries, state = sample
    original = tick(10000)
    states["number.rx"].state = "1001"
    for t in range(10030, 11861, 30):
        for member in members:
            states[member] = state(t)
        tick(t)
    assert original.monitor.summary()["steps"] == 1
    states["number.rx"].state = "1002"
    tick(11890)
    assert original.monitor.pending
    for t in range(11920, 12161, 30):
        for member in members[1:]:
            states[member] = state(t)
        tick(t)
    assert not original.monitor.pending and not original.monitor.points
    states["sensor.a"] = state(12190)
    assert tick(12190) is original
    assert original.monitor.summary()["steps"] == 1


def test_replacement_at_same_address_isolated(sample):
    tick, states, members, entries, state = sample
    original = tick(10000)
    entries[members[0]].unique_id = "replacement"
    assert tick(10030) is not original


@pytest.mark.parametrize(
    "case", ["duplicate", "missing", "self", "restored", "unknown", "nested"]
)
def test_failed_resolution_never_uses_legacy_sum(sample, case):
    tick, states, members, entries, state = sample
    original = tick(10000)
    if case == "duplicate":
        members.append(members[0])
    if case == "missing":
        del entries[members[0]]
    if case == "self":
        members.append("sensor.sum")
    if case == "restored":
        states[members[0]].attributes["restored"] = True
    if case == "unknown":
        states[members[0]].state = "unavailable"
    if case == "nested":
        entries[members[0]].platform = "min_max"
    assert tick(10030) is None
    assert not original.monitor.points


def test_scale_profiles_are_separate_and_reversible(sample):
    tick, _, _, _, _ = sample
    obs = {"balance": "sensor.balance"}
    tick.config["heatpump_observations"] = obs
    original = tick(10000)
    assert original.monitor.model.observe_step(
        rm.PumpState(10, 1, None, -661), rm.PumpState(1810, 2)
    )
    obs["balance_scale"] = 0.1
    corrected = tick(10030)
    assert corrected is not original and not corrected.monitor.summary()["steps"]
    obs["balance_scale"] = 1.0
    repaired = tick(10060)
    assert repaired is not original and repaired is not corrected
    assert not repaired.monitor.summary()["steps"]
    obs["balance_scale"] = 0.1
    assert tick(10090) is corrected
    assert original.monitor.summary()["steps"] == 1


@pytest.mark.parametrize("value, interrupted", [("on", True), ("45", False)])
def test_binary_restart_between_ticks_not_modulation(sample, value, interrupted):
    tick, states, _, _, state = sample
    tick.config["heatpump_observations"] = {"compressor": "sensor.comp"}
    tick.attrs["heatpump_advice"] = {"reported": {"compressor": "on"}}
    states["sensor.comp"] = state(10000)
    m = tick(10000).monitor
    m.pending.append((rm.PumpState(10000, 1), {30}))
    states["sensor.comp"].state = value
    states["sensor.comp"].last_changed = datetime.fromtimestamp(10010, timezone.utc)
    tick(10030)
    assert bool(m.pending) is not interrupted


def test_prerequisite_excludes_nonzero_standby_and_restart(sample):
    tick, states, members, _, state = sample
    original = tick(10000)
    tick.config["heatpump_observations"] = {"run_prerequisite": "binary_sensor.loop"}
    loop = states["binary_sensor.loop"] = state(10000)
    loop.state = "off"
    m = tick(10000).monitor
    assert m is not original.monitor and m.excluded == "standby"
    states["number.rx"].state = "2"
    assert tick(10030).monitor.excluded == "standby"
    loop.state = "on"
    loop.last_reported = loop.last_changed = datetime.fromtimestamp(10060, timezone.utc)
    assert tick(10090).monitor.excluded == "starting"
    for t in range(10120, 13601, 30):
        for k in members:
            states[k] = state(t)
        tick(t)
    assert not m.summary()["steps"]
    states["number.rx"].state = "3"
    tick(13610)
    assert m.pending
    loop.last_changed = loop.last_reported = datetime.fromtimestamp(13620, timezone.utc)
    tick(13630)
    assert m.excluded == "starting" and not m.pending
    loop.attributes["restored"] = True
    tick(13640)
    assert m.excluded == "unknown_mode"
    tick.config.pop("heatpump_observations")
    assert tick(13650) is original


def test_reconnected_binary_compressor_rejects_power_before_start(sample):
    tick, states, _, _, state = sample
    tick.config["heatpump_observations"] = {"compressor": "binary_sensor.running"}
    comp = states["binary_sensor.running"] = state(10000)
    comp.state = "on"
    comp.last_changed = comp.last_reported
    tick.attrs["heatpump_advice"] = {"reported": {"compressor": "on"}}
    m = tick(10000).monitor
    assert not m.points
    tick(10030)
    assert list(m.points) == [(10030, 1)]


def test_partial_indoor_replaces_standby_and_resumes(sample):
    tick, states, _, _, state = sample
    tick.config["heatpump_observations"] = {"run_prerequisite": "binary_sensor.loop"}
    loop = states["binary_sensor.loop"] = state(10000)
    loop.state = "off"
    m = tick(10000).monitor
    assert m.excluded == "standby"
    loop.state = "on"
    tick.controller._temperature_cycle = NS(coverage={"indoor_coverage": "reduced"})
    tick(10030)
    assert tick.controller._response_summary["excluded"] == "indoor_coverage"
    tick.controller._temperature_cycle.coverage["indoor_coverage"] = "complete"
    loop.last_changed = loop.last_reported = datetime.fromtimestamp(10050, timezone.utc)
    assert tick(10060).monitor.excluded == "starting"
