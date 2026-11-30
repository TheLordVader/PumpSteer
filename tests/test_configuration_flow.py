"""Exercise the native configuration tasks and the settings each task can change."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import voluptuous as vol

from custom_components.pumpsteer.config_flow import PumpSteerConfigFlow
from custom_components.pumpsteer.options_flow import PumpSteerOptionsFlowHandler


class Options(PumpSteerOptionsFlowHandler):
    @property
    def config_entry(self):
        return self.entry

    def async_show_menu(self, **kwargs):
        return kwargs

    def async_show_form(self, **kwargs):
        return kwargs

    def async_create_entry(self, **kwargs):
        return kwargs


class Setup(PumpSteerConfigFlow):
    def async_show_form(self, **kwargs):
        return kwargs

    def async_create_entry(self, **kwargs):
        return kwargs

    def add_suggested_values_to_schema(self, schema, suggestions):
        return schema


def step(flow, name, values=None):
    return asyncio.run(getattr(flow, f"async_step_{name}")(values))


def schema_keys(result):
    schema = result["data_schema"]
    return set(map(str, getattr(schema, "schema", schema)))


@pytest.fixture
def flow(monkeypatch):
    instance = Options()
    instance.entry = SimpleNamespace(
        data={
            "indoor_temp_entity": "sensor.room",
            "real_outdoor_entity": "sensor.out",
            "electricity_price_entity": "sensor.price",
        },
        options={"future_setting": {"keep": ["me"]}},
    )
    states = {
        value: SimpleNamespace(state="1") for value in instance.entry.data.values()
    }

    def update(entry, *, data, options):
        entry.data, entry.options = data, options

    instance.hass = SimpleNamespace(
        states=states,
        config_entries=SimpleNamespace(async_update_entry=Mock(side_effect=update)),
    )
    # The main suite uses lightweight selector/voluptuous stubs.
    if not hasattr(vol, "Marker"):
        for name in ("Optional", "Required"):
            monkeypatch.setattr(vol, name, lambda key, **kwargs: key)
    return instance


def test_setup_requires_three_sources_preserves_output_off_and_opens_panel(flow):
    setup = Setup()
    setup.hass = flow.hass
    assert schema_keys(step(setup, "user")) == set(flow.entry.data)
    flow.hass.states["sensor.out"].state = "unavailable"
    assert step(setup, "user", flow.entry.data)["errors"] == {
        "real_outdoor_entity": "entity_unavailable"
    }
    flow.hass.states["sensor.out"].state = "-2"
    result = step(setup, "user", flow.entry.data)
    assert result["data"] == flow.entry.data and result["options"] == {
        "show_panel": True
    }


def test_contextual_navigation_and_existing_generic_output_fields(flow):
    assert step(flow, "init")["menu_options"] == [
        "temperatures",
        "prices",
        "pump",
        "zones",
        "outputs",
        "preferences",
    ]
    assert step(flow, "temperatures")["menu_options"] == ["sensors", "report_age"]
    flow.entry.data["indoor_temp_entity_3"] = "sensor.attic"
    assert step(flow, "temperatures")["menu_options"] == [
        "sensors",
        "weights",
        "report_age",
    ]
    weights = step(flow, "weights")
    assert weights["description_placeholders"]["sources"].splitlines() == [
        "- **1** · `sensor.room`",
        "- **3** · `sensor.attic`",
    ]
    assert schema_keys(weights) == {
        "indoor_temp_weight_1",
        "indoor_temp_weight_3",
    }
    assert step(flow, "pump")["menu_options"] == ["observations", "adaptation"]
    assert schema_keys(step(flow, "generic_output")) == {
        "modbus_service",
        "modbus_payload_template",
        "modbus_interval_minutes",
    }


@pytest.mark.parametrize(
    ("task", "values"),
    [
        ("adaptation", {"adaptive_control_enabled": False}),
        ("weights", {}),
        ("report_age", {}),
        ("ohmigo", {}),
        ("generic_output", {}),
        ("observations", {}),
        (
            "notifications",
            {"notification_level": "all", "notification_cooldown_minutes": "0"},
        ),
        ("panel", {"show_panel": False}),
    ],
)
def test_unchanged_forms_leave_implicit_defaults_implicit(flow, task, values):
    assert step(flow, task, values)["data"] == flow.entry.options
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize(
    ("task", "stored", "keep", "remove"),
    [
        (
            "prices",
            {"weather_entity": "weather.old", "price_tomorrow_entity": "sensor.extra"},
            {"electricity_price_entity": "sensor.price"},
            ["weather_entity", "price_tomorrow_entity"],
        ),
        (
            "ohmigo",
            {
                "ohmigo_entity": "number.old",
                "ohmigo_interval_minutes": 17,
                "ohmigo_relay_entity": "switch.relay",
            },
            {"ohmigo_interval_minutes": 17},
            ["ohmigo_entity", "ohmigo_relay_entity"],
        ),
        (
            "generic_output",
            {
                "modbus_service": "mqtt.publish",
                "modbus_payload_template": "old",
                "modbus_interval_minutes": 7,
            },
            {"modbus_interval_minutes": 7},
            ["modbus_service", "modbus_payload_template"],
        ),
        (
            "report_age",
            {"temperature_report_max_age_minutes": 12001.5},
            {},
            ["temperature_report_max_age_minutes"],
        ),
        (
            "notifications",
            {
                "notify_service": "notify.phone",
                "zone_notify_service": "notify.rooms",
                "notification_cooldown_minutes": 60,
            },
            {"notification_cooldown_minutes": "60"},
            ["notify_service", "zone_notify_service"],
        ),
    ],
)
@pytest.mark.parametrize("in_data", [True, False])
def test_clear_selected_fields_in_data_or_options_without_resurrecting_sources(
    flow, task, stored, keep, remove, in_data
):
    (flow.entry.data if in_data else flow.entry.options).update(stored)
    if in_data:
        # Removing an option alone would uncover an older source underneath it.
        flow.entry.options[remove[0]] = stored[remove[0]]
    result = step(flow, task, keep)
    effective = {**flow.entry.data, **result["data"]}
    assert not set(remove) & effective.keys()
    for key in set(stored) - set(remove):
        assert effective[key] == stored[key]
        assert type(effective[key]) is type(stored[key])
    assert effective["future_setting"] == {"keep": ["me"]}
    assert effective["indoor_temp_entity"] == "sensor.room"
    if in_data:
        flow.hass.config_entries.async_update_entry.assert_called_once()
        assert flow.entry.options == result["data"]


def test_missing_optional_giver_and_duplicate_sensor_leave_original_inputs(flow):
    base = {
        k: flow.entry.data[k] for k in ("indoor_temp_entity", "real_outdoor_entity")
    }
    assert step(flow, "sensors", {**base, "indoor_temp_entity_2": "sensor.room"})[
        "errors"
    ] == {"indoor_temp_entity_2": "duplicate_sensor"}
    assert step(flow, "sensors", {**base, "outdoor_temp_entity_2": "sensor.missing"})[
        "errors"
    ] == {"outdoor_temp_entity_2": "entity_not_found"}
    flow.hass.states["sensor.out"].state = "unavailable"
    flow.hass.states["sensor.backup"] = SimpleNamespace(state="-4")
    result = step(flow, "sensors", {**base, "outdoor_temp_entity_2": "sensor.backup"})
    assert result["data"]["outdoor_temp_entity_2"] == "sensor.backup"
    flow.entry.options.update(result["data"])
    assert "outdoor_temp_entity_2" not in step(flow, "sensors", base)["data"]


def test_migrated_weights_age_and_cooldown_keep_location_and_type(flow):
    flow.entry.data.update(
        indoor_temp_entity_2="sensor.annex",
        indoor_temp_weight_1=5678,
        temperature_report_max_age_minutes="10081.25",
        notification_cooldown_minutes=60,
    )
    for task, values in [
        ("weights", {"indoor_temp_weight_1": 5678.0}),
        ("report_age", {"temperature_report_max_age_minutes": 10081.25}),
        ("notifications", {"notification_cooldown_minutes": "60"}),
    ]:
        assert step(flow, task, values)["data"] == flow.entry.options
    flow.hass.config_entries.async_update_entry.assert_not_called()
    assert step(flow, "weights", {"indoor_temp_weight_2": 0})["errors"] == {
        "indoor_temp_weight_2": "positive_number"
    }


def test_adaptation_off_during_outage_and_checks_sources_before_enabling(flow):
    flow.entry.data["adaptive_control_enabled"] = True
    flow.hass.states.clear()
    result = step(flow, "adaptation", {"adaptive_control_enabled": False})
    assert result["data"] == {**flow.entry.options, "adaptive_control_enabled": False}
    flow.entry.options.update(result["data"])
    assert step(flow, "adaptation", {"adaptive_control_enabled": True})["errors"]


def test_calibrated_sensor_replacement_requires_clearing_only_calibration(flow):
    old = {
        "balance": "sensor.balance",
        "future": {"unit": 1},
        "deficit_start": -1,
        "deficit_full": -5,
        "balance_unit": "DM",
    }
    flow.entry.data["heatpump_observations"] = old
    assert "calibration" in step(flow, "pump")["menu_options"]
    assert step(flow, "observations", {"balance": "sensor.new"})["errors"] == {
        "balance": "clear_calibration"
    }
    assert step(flow, "calibration", {"deficit_start": -1})["errors"]
    result = step(flow, "calibration", {})
    assert result["data"]["heatpump_observations"] == {
        "future": {"unit": 1},
        "balance": "sensor.balance",
    }
    flow.entry.options.update(result["data"])
    assert step(flow, "observations", {"balance": "sensor.new"})["data"][
        "heatpump_observations"
    ] == {"future": {"unit": 1}, "balance": "sensor.new"}
    assert step(flow, "observations", {"supply": "sensor.x", "return": "sensor.x"})[
        "errors"
    ]
    assert step(flow, "observations", {})["data"]["heatpump_observations"] == {
        "future": {"unit": 1}
    }
    assert flow.entry.data["heatpump_observations"] == old


def test_monitor_rooms_use_existing_slots_and_preserve_other_rooms(flow):
    flow.entry.data.update(
        zone_3_name="Cellar", zone_3_entity="sensor.cellar", zone_3_enabled=True
    )
    flow.entry.options.update(zone_3_threshold=5, zone_4_entity="sensor.attic")
    assert step(flow, "zones")["menu_options"] == ["zone_3", "zone_4", "add_zone"]
    assert step(flow, "add_zone")["description_placeholders"] == {"slot": "1"}
    flow.hass.states["sensor.room2"] = SimpleNamespace(state="17")
    result = step(
        flow,
        "zone",
        {
            "entity": "sensor.room2",
            "profile": "maintenance",
            "enabled": False,
            "alarm_delay_minutes": 15,
            "threshold": 5,
            "comfort_threshold": 18,
        },
    )
    assert result["data"]["zone_1_entity"] == "sensor.room2"
    assert result["data"]["zone_1_threshold"] == 5
    assert "zone_1_enabled" not in result["data"]
    step(flow, "zone_3")
    removed = step(flow, "zone", {"entity": "", "name": "Cellar", "threshold": 5})
    effective = {**flow.entry.data, **removed["data"]}
    assert not any(key.startswith("zone_3_") for key in effective)
    assert effective["zone_4_entity"] == "sensor.attic"


def test_open_calibration_cannot_attach_limits_to_a_replacement_sensor(flow):
    flow.entry.data["heatpump_observations"] = {"balance": "sensor.original"}
    step(flow, "calibration")
    flow.entry.options["heatpump_observations"] = {"balance": "sensor.replacement"}
    result = step(
        flow,
        "calibration",
        {"balance_unit": "DM", "deficit_start": -10, "deficit_full": -50},
    )
    assert result["errors"] == {"base": "settings_changed"}
    assert flow.entry.options["heatpump_observations"] == {
        "balance": "sensor.replacement"
    }


def test_open_output_form_cannot_reactivate_disconnected_receiver(flow):
    flow.entry.options["ohmigo_entity"] = "number.original"
    flow.hass.states["number.original"] = SimpleNamespace(state="1")
    step(flow, "ohmigo")
    flow.entry.options.pop("ohmigo_entity")
    result = step(
        flow,
        "ohmigo",
        {"ohmigo_entity": "number.original", "ohmigo_interval_minutes": 10},
    )
    assert result["errors"] == {"base": "settings_changed"}
    assert "ohmigo_entity" not in flow.entry.options


def test_all_native_steps_have_matching_translations(flow):
    package = Path(__file__).resolve().parents[1] / "custom_components/pumpsteer"
    flow.entry.data.update(
        indoor_temp_entity_2="sensor.2",
        indoor_temp_entity_3="sensor.3",
        heatpump_observations={"balance": "sensor.balance"},
        zone_1_entity="sensor.cellar",
    )
    catalogs = [
        json.loads((package / name).read_text())
        for name in (
            "strings.json",
            "translations/en.json",
            "translations/sv.json",
            "translations/se.json",
        )
    ]
    assert catalogs[0]["options"] == catalogs[1]["options"]
    assert catalogs[2]["options"] == catalogs[3]["options"]
    for catalog in catalogs:
        steps = catalog["options"]["step"]
        for name, labels in steps.items():
            if name == "zone":
                step(flow, "zone_1")
            result = step(flow, name)
            if "menu_options" in result:
                assert set(result["menu_options"]) <= set(labels["menu_options"])
            else:
                assert schema_keys(result) == set(labels["data"])
