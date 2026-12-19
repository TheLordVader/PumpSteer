import pytest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from custom_components.pumpsteer.extra_zones import ExtraZones, zone_restore_data


def test_alarm_requires_continuous_reports_and_hysteresis():
    monitor = ExtraZones()
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    config = [
        {"entity": "sensor.garage", "name": "Garage", "threshold": 5, "enabled": True}
    ]
    state = SimpleNamespace(
        state="4", attributes={"unit_of_measurement": "°C"}, last_reported=start
    )
    for minute in range(16):
        now = start + timedelta(minutes=minute)
        state.last_reported = now
        result, alerts = monitor.observe(now, config, {"sensor.garage": state})
        assert bool(alerts) == (minute == 15)
        if alerts:
            monitor.mark_sent(1)
    assert result["1"]["status"] == "alarm"
    state.state = "5.2"
    state.last_reported = now + timedelta(minutes=1)
    assert (
        monitor.observe(state.last_reported, config, {"sensor.garage": state})[0]["1"][
            "status"
        ]
        == "alarm"
    )
    state.state = "5.5"
    assert (
        monitor.observe(state.last_reported, config, {"sensor.garage": state})[0]["1"][
            "status"
        ]
        == "normal"
    )


def test_restart_keeps_dispatched_alarm_but_restarts_unqualified_interval():
    now = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.garage", "threshold": 5, "enabled": True}]
    state = SimpleNamespace(
        state="4", attributes={"unit_of_measurement": "°C"}, last_reported=now
    )
    monitor = ExtraZones()
    for minute in range(16):
        state.last_reported = now + timedelta(minutes=minute)
        result, alerts = monitor.observe(
            state.last_reported, cfg, {"sensor.garage": state}
        )
    assert alerts
    monitor.mark_sent(1)
    saved, _ = monitor.observe(state.last_reported, cfg, {"sensor.garage": state})
    resumed = ExtraZones(saved)
    state.last_reported += timedelta(minutes=1)
    result, alerts = resumed.observe(state.last_reported, cfg, {"sensor.garage": state})
    assert result["1"]["status"] == "alarm"
    assert not alerts
    pending = ExtraZones()
    pending.observe(
        now,
        cfg,
        {
            "sensor.garage": SimpleNamespace(
                state="4", attributes={"unit_of_measurement": "°C"}, last_reported=now
            )
        },
    )
    restarted = ExtraZones()
    state.last_reported = now + timedelta(minutes=15)
    assert not restarted.observe(state.last_reported, cfg, {"sensor.garage": state})[1]


def test_trend_needs_real_reports_across_half_an_hour_and_drops_on_gap():
    monitor = ExtraZones()
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.garage", "threshold": 5, "enabled": True}]
    state = SimpleNamespace(
        state="10", attributes={"unit_of_measurement": "°C"}, last_reported=start
    )
    for minute in range(31):
        now = start + timedelta(minutes=minute)
        state.last_reported = now
        state.state = str(10 - minute / 30)
        result, _ = monitor.observe(now, cfg, {"sensor.garage": state})
        if minute < 30:
            assert result["1"]["trend_quality"] == "insufficient_data"
    assert result["1"]["trend_c_per_hour"] == pytest.approx(-2)
    assert result["1"]["estimated_hours_to_threshold"] == pytest.approx(2)
    result, _ = monitor.observe(
        now + timedelta(minutes=36), cfg, {"sensor.garage": state}
    )
    assert result["1"]["trend_quality"] == "insufficient_data"


def test_profile_change_resets_evidence_and_optional_climate_is_passive():
    monitor = ExtraZones()
    now = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [
        {
            "entity": "sensor.garage",
            "threshold": 5,
            "comfort_threshold": 18,
            "profile": "maintenance",
            "enabled": True,
            "climate": "climate.garage",
        }
    ]
    states = {
        "sensor.garage": SimpleNamespace(
            state="10", attributes={"unit_of_measurement": "°C"}, last_reported=now
        ),
        "climate.garage": SimpleNamespace(
            state="heat",
            attributes={"temperature": 19, "hvac_action": "heating"},
            last_reported=now,
        ),
    }
    first, _ = monitor.observe(now, cfg, states)
    assert first["1"]["threshold"] == 5
    assert first["1"]["climate_action"] == "heating"
    cfg[0]["profile"] = "comfort"
    second, alerts = monitor.observe(now, cfg, states)
    assert second["1"]["threshold"] == 18
    assert second["1"]["status"] == "pending"
    assert not alerts
    assert second["1"]["trend_quality"] == "insufficient_data"
    del states["climate.garage"]
    third, _ = monitor.observe(now, cfg, states)
    assert third["1"]["climate_status"] == "unavailable"
    assert third["1"]["temperature"] == 10


def test_separate_forecast_fault_recovery_and_restart_deduplication():
    monitor = ExtraZones()
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.zone", "threshold": 5, "enabled": True}]
    state = SimpleNamespace(
        state="7", attributes={"unit_of_measurement": "°C"}, last_reported=start
    )
    for minute in range(31):
        state.last_reported = start + timedelta(minutes=minute)
        state.state = str(7 - minute / 30)
        result, alerts = monitor.observe(
            state.last_reported, cfg, {"sensor.zone": state}
        )
    assert result["1"]["events"]["forecast"]
    assert alerts[0]["event"] == "forecast"
    monitor.mark_sent(1, "forecast")
    saved, alerts = monitor.observe(state.last_reported, cfg, {"sensor.zone": state})
    assert not alerts
    resumed = ExtraZones(saved)
    resumed.observe(state.last_reported, cfg, {})
    result, alerts = resumed.observe(
        state.last_reported + timedelta(minutes=61), cfg, {}
    )
    assert [a["event"] for a in alerts] == ["sensor_fault"]
    resumed.mark_sent(1, "sensor_fault")
    state.last_reported += timedelta(minutes=62)
    state.state = "8"
    result, alerts = resumed.observe(state.last_reported, cfg, {"sensor.zone": state})
    assert [a["event"] for a in alerts] == ["recovery"]
    resumed.mark_sent(1, "recovery")
    assert not resumed.observe(state.last_reported, cfg, {"sensor.zone": state})[1]


def test_heat_demand_response_and_outdoor_relative_trend_are_observations():
    monitor = ExtraZones()
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [
        {
            "entity": "sensor.zone",
            "threshold": 10,
            "enabled": True,
            "climate": "climate.zone",
        }
    ]
    states = {
        "sensor.zone": SimpleNamespace(
            state="9", attributes={"unit_of_measurement": "°C"}
        ),
        "climate.zone": SimpleNamespace(
            state="heat", attributes={"hvac_action": "heating", "temperature": 12}
        ),
    }
    outdoor = SimpleNamespace(state="0", attributes={"unit_of_measurement": "°C"})
    for minute in range(31):
        now = start + timedelta(minutes=minute)
        for state in [*states.values(), outdoor]:
            state.last_reported = now
        states["sensor.zone"].state = str(9 - minute / 30)
        outdoor.state = str(-minute / 30)
        result, alerts = monitor.observe(now, cfg, states, outdoor=outdoor)
        for alert in alerts:
            monitor.mark_sent(1, alert["event"])
    assert result["1"]["events"]["heat_shortage"]
    assert result["1"]["heat_response"] == "suspected_insufficient"
    assert abs(result["1"]["relative_trend_c_per_hour"]) < 1e-8
    states["climate.zone"].attributes = {"temperature": 12}
    result, _ = monitor.observe(now, cfg, states, outdoor=outdoor)
    assert result["1"]["heat_demand"] is None
    assert result["1"]["events"]["heat_shortage"]
    assert result["1"]["heat_response"] == "insufficient_data"
    assert result["1"]["temperature"] == 8


def test_delay_config_and_disabled_zone_do_not_raise_or_recover():
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [
        {
            "entity": "sensor.zone",
            "threshold": 5,
            "enabled": True,
            "alarm_delay_minutes": 2,
        }
    ]
    monitor = ExtraZones()
    state = SimpleNamespace(state="4", attributes={"unit_of_measurement": "°C"})
    for minute in range(3):
        state.last_reported = start + timedelta(minutes=minute)
        result, alerts = monitor.observe(
            state.last_reported, cfg, {"sensor.zone": state}
        )
    assert result["1"]["events"]["temperature"]
    monitor.mark_sent(1)
    cfg[0]["enabled"] = False
    result, alerts = monitor.observe(state.last_reported, cfg, {})
    assert not alerts
    assert not any(result["1"]["events"].values())


def test_noisy_endpoint_drop_is_not_a_credible_forecast():
    monitor = ExtraZones()
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.zone", "threshold": 5, "enabled": True}]
    state = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
    for minute in range(31):
        state.last_reported = start + timedelta(minutes=minute)
        state.state = str(6 if minute == 30 else 10 + (minute % 2))
        result, _ = monitor.observe(state.last_reported, cfg, {"sensor.zone": state})
    assert result["1"]["estimated_hours_to_threshold"] is None
    assert not result["1"]["events"]["forecast"]


def test_forecast_crossing_threshold_does_not_report_recovery_during_alarm_delay():
    monitor = ExtraZones()
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.zone", "threshold": 5, "enabled": True}]
    state = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
    for minute in range(62):
        state.last_reported = start + timedelta(minutes=minute)
        state.state = str(7 - minute / 30)
        result, alerts = monitor.observe(
            state.last_reported, cfg, {"sensor.zone": state}
        )
        assert all(a["event"] != "recovery" for a in alerts)
        for alert in alerts:
            monitor.mark_sent(1, alert["event"])
    assert result["1"]["status"] == "pending"


@pytest.mark.parametrize(
    "attrs,expected",
    [
        ({"temperature": 20}, None),
        ({"valve_position": 60}, True),
        ({"pi_heating_demand": 0}, False),
        ({"valve_position": 200}, None),
        ({"hvac_action": "idle", "valve_position": 50}, False),
    ],
)
def test_optional_climate_uses_only_reported_demand(attrs, expected):
    now = datetime(2026, 10, 31, tzinfo=timezone.utc)
    states = {
        "sensor.zone": SimpleNamespace(
            state="8", attributes={"unit_of_measurement": "°C"}, last_reported=now
        ),
        "climate.zone": SimpleNamespace(
            state="heat", attributes=attrs, last_reported=now
        ),
    }
    cfg = [
        {
            "entity": "sensor.zone",
            "threshold": 5,
            "enabled": True,
            "climate": "climate.zone",
        }
    ]
    result, alerts = ExtraZones().observe(now, cfg, states)
    assert result["1"]["heat_demand"] is expected
    assert result["1"]["temperature"] == 8
    assert not alerts


def test_independent_zones_rearm_after_recovery_and_reset_after_source_change():
    now = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [
        {
            "entity": "sensor.a",
            "threshold": 5,
            "enabled": True,
            "alarm_delay_minutes": 1,
        },
        {"entity": "sensor.b", "threshold": 5, "enabled": True},
    ]
    a = SimpleNamespace(
        state="4", attributes={"unit_of_measurement": "°C"}, last_reported=now
    )
    b = SimpleNamespace(
        state="10", attributes={"unit_of_measurement": "°C"}, last_reported=now
    )
    monitor = ExtraZones()
    for minute in range(2):
        a.last_reported = b.last_reported = now + timedelta(minutes=minute)
        result, alerts = monitor.observe(
            a.last_reported, cfg, {"sensor.a": a, "sensor.b": b}
        )
    assert [(v["slot"], v["event"]) for v in alerts] == [(1, "temperature")]
    monitor.mark_sent(1)
    a.state = "6"
    a.last_reported += timedelta(seconds=1)
    _, alerts = monitor.observe(a.last_reported, cfg, {"sensor.a": a, "sensor.b": b})
    assert [v["event"] for v in alerts] == ["recovery"]
    monitor.mark_sent(1, "recovery")
    a.state = "4"
    for minute in (2, 3):
        a.last_reported = b.last_reported = now + timedelta(minutes=minute)
        _, alerts = monitor.observe(
            a.last_reported, cfg, {"sensor.a": a, "sensor.b": b}
        )
    assert [v["event"] for v in alerts] == ["temperature"]
    cfg[0]["entity"] = "sensor.b"
    result, alerts = monitor.observe(a.last_reported, cfg, {"sensor.b": b})
    assert result["1"]["status"] == "normal"
    assert not alerts


@pytest.mark.parametrize(
    "state,attrs,offset",
    [
        ("nan", {"unit_of_measurement": "°C"}, 0),
        ("5", {"unit_of_measurement": "°F"}, 0),
        ("5", {"unit_of_measurement": "°C", "restored": True}, 0),
        ("5", {"unit_of_measurement": "°C"}, 1),
    ],
)
def test_unqualified_temperature_is_a_fault_not_temperature_evidence(
    state, attrs, offset
):
    now = datetime(2026, 10, 31, tzinfo=timezone.utc)
    reading = SimpleNamespace(
        state=state, attributes=attrs, last_reported=now + timedelta(seconds=offset)
    )
    result, alerts = ExtraZones().observe(
        now,
        [{"entity": "sensor.zone", "threshold": 10, "enabled": True}],
        {"sensor.zone": reading},
    )
    assert result["1"]["temperature"] is None
    assert not alerts


def test_sparse_climate_reports_do_not_prove_continuous_heat_demand():
    monitor = ExtraZones()
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [
        {
            "entity": "sensor.zone",
            "threshold": 10,
            "enabled": True,
            "climate": "climate.zone",
        }
    ]
    room = SimpleNamespace(state="8", attributes={"unit_of_measurement": "°C"})
    climate = SimpleNamespace(
        state="heat", attributes={"hvac_action": "heating"}, last_reported=start
    )
    for minute in range(0, 41, 5):
        now = start + timedelta(minutes=minute)
        room.last_reported = now
        if minute % 10 == 0:
            climate.last_reported = now
        result, _ = monitor.observe(
            now, cfg, {"sensor.zone": room, "climate.zone": climate}
        )
    assert not result["1"]["events"]["heat_shortage"]


def test_failed_recovery_is_cancelled_when_temperature_falls_again():
    now = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [
        {
            "entity": "sensor.zone",
            "threshold": 5,
            "enabled": True,
            "alarm_delay_minutes": 1,
        }
    ]
    room = SimpleNamespace(
        state="4", attributes={"unit_of_measurement": "°C"}, last_reported=now
    )
    monitor = ExtraZones()
    monitor.observe(now, cfg, {"sensor.zone": room})
    room.last_reported += timedelta(minutes=1)
    monitor.observe(room.last_reported, cfg, {"sensor.zone": room})
    monitor.mark_sent(1)
    room.state = "5.5"
    room.last_reported += timedelta(seconds=1)
    saved, alerts = monitor.observe(room.last_reported, cfg, {"sensor.zone": room})
    assert [a["event"] for a in alerts] == ["recovery"]
    for current in (monitor, ExtraZones(saved)):
        room.state = "4"
        _, alerts = current.observe(room.last_reported, cfg, {"sensor.zone": room})
        assert not alerts


def test_disabling_alarms_keeps_passive_temperature_trend_available():
    monitor = ExtraZones()
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.zone", "threshold": 10, "enabled": False}]
    room = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
    for minute in range(31):
        room.state = str(9 - minute / 30)
        room.last_reported = start + timedelta(minutes=minute)
        result, alerts = monitor.observe(room.last_reported, cfg, {"sensor.zone": room})
        assert not alerts
    assert result["1"]["trend_c_per_hour"] == pytest.approx(-2)
    assert not any(result["1"]["events"].values())


def test_startup_grace_then_sensor_fault():
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [{"entity": "sensor.z", "threshold": 5, "enabled": True}]
    assert not monitor.observe(start, cfg, {})[1]
    assert [
        a["event"] for a in monitor.observe(start + timedelta(minutes=61), cfg, {})[1]
    ] == ["sensor_fault"]


def test_forecast_does_not_recover_from_an_old_report_after_gap():
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [{"entity": "sensor.z", "threshold": 5, "enabled": True}]
    state = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
    for minute in range(31):
        state.state = str(7 - minute / 30)
        state.last_reported = start + timedelta(minutes=minute)
        result, alerts = monitor.observe(state.last_reported, cfg, {"sensor.z": state})
    assert result["1"]["events"]["forecast"]
    monitor.mark_sent(1, "forecast")
    result, alerts = monitor.observe(
        state.last_reported + timedelta(minutes=36), cfg, {"sensor.z": state}
    )
    assert not result["1"]["events"]["forecast"]
    assert not alerts


@pytest.mark.parametrize("interval,forecast", [(10, True), (15, True), (30, False)])
def test_forecast_degrades_with_sparse_reports(interval, forecast):
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [{"entity": "sensor.z", "threshold": 5, "enabled": True}]
    state = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
    for n in range(7):
        state.last_reported = start + timedelta(minutes=n * interval)
        state.state = str(7 - n * interval / 60)
        result, _ = monitor.observe(state.last_reported, cfg, {"sensor.z": state})
    assert result["1"]["events"]["forecast"] is forecast


def test_sample_history_is_bounded_under_rapid_reports():
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [{"entity": "sensor.z", "threshold": 5, "enabled": True}]
    state = SimpleNamespace(state="10", attributes={"unit_of_measurement": "°C"})
    for n in range(1000):
        state.last_reported = start + timedelta(seconds=n)
        monitor.observe(state.last_reported, cfg, {"sensor.z": state})
    assert len(monitor._zones[1]["samples"]) <= 128


def test_relative_trend_requires_new_outdoor_reports():
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.z", "threshold": 5, "enabled": True}]
    room = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
    outdoor = SimpleNamespace(
        state="0", attributes={"unit_of_measurement": "°C"}, last_reported=start
    )
    monitor = ExtraZones()
    for minute in range(31):
        room.last_reported = start + timedelta(minutes=minute)
        room.state = str(10 - minute / 30)
        result, _ = monitor.observe(
            room.last_reported,
            cfg,
            {"sensor.z": room},
            outdoor=outdoor,
            outdoor_max_age_minutes=120,
        )
    assert result["1"]["trend_c_per_hour"] == pytest.approx(-2)
    assert result["1"]["relative_trend_c_per_hour"] is None


def test_restart_does_not_clear_alarm_from_pre_restart_report():
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [
        {
            "entity": "sensor.z",
            "threshold": 5,
            "enabled": True,
            "alarm_delay_minutes": 1,
        }
    ]
    state = SimpleNamespace(
        state="4", attributes={"unit_of_measurement": "°C"}, last_reported=start
    )
    monitor = ExtraZones()
    monitor.observe(start, cfg, {"sensor.z": state})
    state.last_reported += timedelta(minutes=1)
    monitor.observe(state.last_reported, cfg, {"sensor.z": state})
    monitor.mark_sent(1)
    saved, _ = monitor.observe(state.last_reported, cfg, {"sensor.z": state})
    # HA retained this old healthy state through the controller reload.
    state.state = "6"
    resumed = ExtraZones(saved, started_at=state.last_reported + timedelta(minutes=1))
    result, alerts = resumed.observe(
        state.last_reported + timedelta(minutes=1), cfg, {"sensor.z": state}
    )
    assert result["1"]["alarm_active"] and not alerts
    state.last_reported += timedelta(minutes=2)
    result, alerts = resumed.observe(state.last_reported, cfg, {"sensor.z": state})
    assert not result["1"]["alarm_active"]
    assert [a["event"] for a in alerts] == ["recovery"]


def test_rapid_real_reports_preserve_sufficient_trend_span():
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    monitor = ExtraZones()
    cfg = [{"entity": "sensor.z", "threshold": 5, "enabled": True}]
    room = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
    for seconds in range(3601):
        room.last_reported = start + timedelta(seconds=seconds)
        room.state = str(7 - seconds / 3600)
        result, _ = monitor.observe(room.last_reported, cfg, {"sensor.z": room})
    assert result["1"]["trend_c_per_hour"] == pytest.approx(-1)
    assert result["1"]["events"]["forecast"]
    assert len(monitor._zones[1]["samples"]) <= 128


def test_relative_trend_accepts_slightly_asynchronous_observed_reports():
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.z", "threshold": 5, "enabled": True}]
    room = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
    outdoor = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
    monitor = ExtraZones()
    for minute in range(31):
        room.last_reported = start + timedelta(minutes=minute)
        room.state = str(10 - minute / 30)
        outdoor.last_reported = room.last_reported + timedelta(seconds=30)
        outdoor.state = str(-minute / 30)
        result, _ = monitor.observe(
            outdoor.last_reported, cfg, {"sensor.z": room}, outdoor=outdoor
        )
    assert result["1"]["relative_trend_c_per_hour"] == pytest.approx(0)


def test_invalid_high_temperature_cannot_clear_alarm():
    now = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [
        {
            "entity": "sensor.zone",
            "threshold": 5,
            "enabled": True,
            "alarm_delay_minutes": 1,
        }
    ]
    state = SimpleNamespace(
        state="4", attributes={"unit_of_measurement": "°C"}, last_reported=now
    )
    monitor = ExtraZones()
    monitor.observe(now, cfg, {"sensor.zone": state})
    state.last_reported += timedelta(minutes=1)
    monitor.observe(state.last_reported, cfg, {"sensor.zone": state})
    monitor.mark_sent(1)
    state.state = "999"
    state.last_reported += timedelta(minutes=1)
    result, alerts = monitor.observe(state.last_reported, cfg, {"sensor.zone": state})
    assert result["1"]["alarm_active"]
    assert not any(a["event"] == "recovery" for a in alerts)


@pytest.mark.parametrize("interval", [40, 61])
def test_temperature_alarm_expires_before_the_next_sensor_report(interval):
    monitor = ExtraZones()
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.room", "threshold": 5, "enabled": True}]
    state = SimpleNamespace(
        state="4", attributes={"unit_of_measurement": "°C"}, last_reported=start
    )
    temperature_alerts = []
    for minute in range(241):
        now = start + timedelta(minutes=minute)
        if minute % interval == 0:
            state.last_reported = now
        result, alerts = monitor.observe(now, cfg, {"sensor.room": state})
        for alert in alerts:
            if alert["event"] == "temperature":
                temperature_alerts.append(minute)
                monitor.mark_sent(1)
    assert temperature_alerts == [15]
    assert result["1"]["status"] == "alarm"


def test_saving_effective_minimum_keeps_active_alarm_and_trend():
    now = datetime(2026, 10, 31, tzinfo=timezone.utc)
    cfg = {
        "entity": "sensor.room",
        "enabled": True,
        "profile": "comfort",
        "threshold": 5,
        "comfort_threshold": 18,
    }
    state = SimpleNamespace(
        state="17", attributes={"unit_of_measurement": "°C"}, last_reported=now
    )
    states = {"sensor.room": state}
    monitor = ExtraZones()
    for minute in range(31):
        state.last_reported = now + timedelta(minutes=minute)
        active, alerts = monitor.observe(state.last_reported, [cfg], states)
        for alert in alerts:
            monitor.mark_delivered(alert)
    assert active["1"]["threshold"] == 18
    assert active["1"]["trend_quality"] == "observational"
    saved_time = active["1"]["last_event_at"]
    cfg["minimum_temperature"] = 18
    active, alerts = monitor.observe(state.last_reported, [cfg], states)
    assert not alerts and active["1"]["notification_sent"]
    assert active["1"]["last_event_at"] == saved_time
    assert active["1"]["trend_quality"] == "observational"

    # Beta 8 compares both the profile name and active threshold on rollback.
    snapshot = zone_restore_data(active)
    assert snapshot["1"]["profile"] == "comfort"
    assert snapshot["1"]["threshold"] == cfg["comfort_threshold"]
    assert snapshot["1"]["notification_sent"]
    del cfg["profile"], cfg["comfort_threshold"]
    restored = ExtraZones(snapshot)
    active, alerts = restored.observe(state.last_reported, [cfg], states)
    assert (
        not alerts and active["1"]["alarm_active"] and active["1"]["notification_sent"]
    )
    assert active["1"]["last_event_at"] == saved_time
    cfg["minimum_temperature"] = 16
    active, alerts = restored.observe(state.last_reported, [cfg], states)
    assert not alerts and active["1"]["status"] == "normal"
    assert active["1"]["threshold"] == 16


def test_zone_source_order_survives_gap_and_restore():
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    cfg = [dict(entity="sensor.zone", threshold=5, enabled=True, alarm_delay_minutes=1)]
    monitor = ExtraZones()
    states = {}

    def observe(minute, value, stamp):
        now = start + timedelta(minutes=minute)
        states["sensor.zone"] = SimpleNamespace(
            state=str(value),
            last_reported=now,
            attributes={
                "unit_of_measurement": "°C",
                "temperature_reported_at": (
                    start + timedelta(minutes=stamp)
                ).isoformat(),
            },
        )
        data, events = monitor.observe(now, cfg, states)
        return data, [a for a in events if monitor.notification_payload(a, now, states)]

    observe(0, 4, 0)
    data, events = observe(1, 4, 0)
    assert events[0]["event"] == "temperature"
    monitor.mark_sent(1)
    for minute, value, stamp in [
        (2, 6, -1),
        (3, 6, -1),
        (4, "unavailable", 4),
        (5, 6, 0),
    ]:
        data, events = observe(minute, value, stamp)
        assert data["1"]["alarm_active"]
        assert not any(a["event"] == "recovery" for a in events)
    monitor = ExtraZones(zone_restore_data(data))
    data, events = observe(6, 6, -1)
    assert data["1"]["alarm_active"]
    assert not any(a["event"] == "recovery" for a in events)
    data, events = observe(7, 6, 7)
    assert not data["1"]["alarm_active"]
    assert [a["event"] for a in events] == ["recovery"]
    states["sensor.zone"].attributes["temperature_reported_at"] = start.isoformat()
    assert (
        monitor.notification_payload(events[0], start + timedelta(minutes=8), states)
        is None
    )


def test_zone_legacy_receipt_cannot_go_backwards():
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    cfg = [dict(entity="sensor.zone", threshold=5, enabled=True, alarm_delay_minutes=1)]
    monitor = ExtraZones()
    state = SimpleNamespace(
        state="4", last_reported=start, attributes={"unit_of_measurement": "°C"}
    )
    for n in range(2):
        monitor.observe(start + timedelta(minutes=n), cfg, {"sensor.zone": state})
    monitor.mark_sent(1)
    state.last_reported = start - timedelta(seconds=1)
    state.state = "7"
    data, events = monitor.observe(
        start + timedelta(minutes=2), cfg, {"sensor.zone": state}
    )
    assert data["1"]["alarm_active"]
    assert not any(a["event"] == "recovery" for a in events)


def test_b11_01_sensor_fault_payload_respects_timestamp_ordering_and_contradiction():
    monitor = ExtraZones()
    start = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.zone", "name": "Zone", "threshold": 8, "enabled": True}]

    def state_at(temp, report_at, last_reported=None):
        return SimpleNamespace(
            state=str(temp),
            attributes={
                "unit_of_measurement": "°C",
                "temperature_reported_at": report_at.isoformat(),
            },
            last_reported=last_reported or report_at,
        )

    t0 = start
    res, alerts = monitor.observe(t0, cfg, {"sensor.zone": state_at(10.0, t0)})
    assert res["1"]["status"] == "normal" and not alerts

    # Older timestamp triggers sensor_fault; async payload recheck keeps it deliverable.
    old_state = state_at(
        9.5, t0 - timedelta(minutes=5), last_reported=t0 + timedelta(minutes=1)
    )
    res_old, alerts_old = monitor.observe(
        t0 + timedelta(minutes=1), cfg, {"sensor.zone": old_state}
    )
    assert res_old["1"]["events"]["sensor_fault"] is True
    assert any(a["event"] == "sensor_fault" for a in alerts_old)
    fault_alert = next(a for a in alerts_old if a["event"] == "sensor_fault")
    assert (
        monitor.notification_payload(
            fault_alert, t0 + timedelta(minutes=2), {"sensor.zone": old_state}
        )
        is not None
    )

    # Identical repeated report is still valid and suppresses the queued fault.
    same_state = state_at(10.0, t0, last_reported=t0 + timedelta(minutes=2))
    assert (
        monitor.notification_payload(
            fault_alert, t0 + timedelta(minutes=2), {"sensor.zone": same_state}
        )
        is None
    )

    # Same timestamp with a contradicting value triggers sensor_fault and keeps payload.
    contradict = state_at(11.0, t0, last_reported=t0 + timedelta(minutes=3))
    res_c, alerts_c = monitor.observe(
        t0 + timedelta(minutes=3), cfg, {"sensor.zone": contradict}
    )
    assert res_c["1"]["events"]["sensor_fault"] is True
    fault_c = next(a for a in alerts_c if a["event"] == "sensor_fault")
    assert (
        monitor.notification_payload(
            fault_c, t0 + timedelta(minutes=4), {"sensor.zone": contradict}
        )
        is not None
    )

    # Genuine newer valid reading clears fault notification delivery.
    recovered = state_at(10.2, t0 + timedelta(minutes=5))
    assert (
        monitor.notification_payload(
            fault_c, t0 + timedelta(minutes=5), {"sensor.zone": recovered}
        )
        is None
    )


def test_b11_01_ongoing_cold_alarm_unaffected_by_older_report():
    monitor = ExtraZones()
    start = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    cfg = [{"entity": "sensor.zone", "name": "Zone", "threshold": 8, "enabled": True}]

    def state_at(temp, report_at, last_reported=None):
        return SimpleNamespace(
            state=str(temp),
            attributes={
                "unit_of_measurement": "°C",
                "temperature_reported_at": report_at.isoformat(),
            },
            last_reported=last_reported or report_at,
        )

    for minute in range(16):
        now = start + timedelta(minutes=minute)
        fresh = state_at(6.0, now)
        res, alerts = monitor.observe(now, cfg, {"sensor.zone": fresh})
    cold_alert = next(a for a in alerts if a["event"] == "temperature")
    assert res["1"]["alarm_active"] is True

    older = state_at(12.0, start, last_reported=start + timedelta(minutes=16))
    res_after, _ = monitor.observe(
        start + timedelta(minutes=16), cfg, {"sensor.zone": older}
    )
    assert res_after["1"]["alarm_active"] is True
    assert (
        monitor.notification_payload(
            cold_alert, start + timedelta(minutes=16), {"sensor.zone": fresh}
        )
        is not None
    )
