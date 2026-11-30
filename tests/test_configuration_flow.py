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
        value: SimpleNamespace(state="1", attributes={})
        for value in instance.entry.data.values()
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
    assert schema_keys(step(setup, "user")) == {
        *flow.entry.data,
        "indoor_temp_name_1",
        "outdoor_temp_name_1",
    }
    flow.hass.states["sensor.out"].state = "unavailable"
    assert step(setup, "user", flow.entry.data)["errors"] == {
        "real_outdoor_entity": "entity_unavailable"
    }
    flow.hass.states["sensor.out"].state = "-2"
    result = step(setup, "user", flow.entry.data)
    assert result["data"] == flow.entry.data and result["options"] == {
        "show_panel": True
    }
    named = step(
        setup,
        "user",
        {
            **flow.entry.data,
            "indoor_temp_name_1": "  Kök  ",
            "outdoor_temp_name_1": "   ",
        },
    )
    assert named["data"] == flow.entry.data
    assert named["options"] == {"show_panel": True, "indoor_temp_name_1": "Kök"}


def test_contextual_navigation_and_existing_generic_output_fields(flow):
    assert step(flow, "init")["menu_options"] == [
        "temperatures",
        "prices",
        "pump",
        "zones",
        "outputs",
        "preferences",
    ]
    flow.hass.states["sensor.room"].attributes["friendly_name"] = "Kitchen"
    menu = step(flow, "temperatures")
    assert menu["menu_options"] == [
        "indoor_1",
        "add_indoor",
        "outdoor",
        "backup_outdoor",
        "report_age",
    ]
    assert menu["description_placeholders"]["indoor_temp_entity"] == " · Kitchen"
    flow.entry.data["indoor_temp_entity_3"] = "sensor.attic"
    flow.entry.options["indoor_temp_name_3"] = "Loft"
    menu = step(flow, "temperatures")
    assert menu["menu_options"][:3] == ["indoor_1", "indoor_3", "add_indoor"]
    assert menu["description_placeholders"]["indoor_temp_entity_3"] == " · Loft"
    assert step(flow, "add_indoor")["step_id"] == "indoor_2"
    assert schema_keys(step(flow, "indoor_3")) == {
        "indoor_temp_entity_3",
        "indoor_temp_name_3",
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
        ("indoor_1", {"indoor_temp_entity": "sensor.room"}),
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
    assert step(flow, "indoor_2", {"indoor_temp_entity_2": "sensor.room"})[
        "errors"
    ] == {"indoor_temp_entity_2": "duplicate_sensor"}
    assert step(flow, "backup_outdoor", {"outdoor_temp_entity_2": "sensor.missing"})[
        "errors"
    ] == {"outdoor_temp_entity_2": "entity_not_found"}
    flow.hass.states["sensor.out"].state = "unavailable"
    flow.hass.states["sensor.backup"] = SimpleNamespace(state="-4", attributes={})
    result = step(
        flow,
        "backup_outdoor",
        {"outdoor_temp_entity_2": "sensor.backup", "outdoor_temp_name_2": " Norr "},
    )
    assert result["data"]["outdoor_temp_entity_2"] == "sensor.backup"
    assert result["data"]["outdoor_temp_name_2"] == "Norr"
    flow.entry.options.update(result["data"])
    removed = step(flow, "backup_outdoor", {"outdoor_temp_name_2": "Norr"})
    assert "outdoor_temp_entity_2" not in removed["data"]
    assert "outdoor_temp_name_2" not in removed["data"]


def test_migrated_weights_age_and_cooldown_keep_location_and_type(flow):
    flow.entry.data.update(
        indoor_temp_entity_2="sensor.annex",
        indoor_temp_weight_1=5678,
        temperature_report_max_age_minutes="10081.25",
        notification_cooldown_minutes=60,
    )
    for task, values in [
        (
            "indoor_1",
            {"indoor_temp_entity": "sensor.room", "indoor_temp_weight_1": 5678.0},
        ),
        ("report_age", {"temperature_report_max_age_minutes": 10081.25}),
        ("notifications", {"notification_cooldown_minutes": "60"}),
    ]:
        assert step(flow, task, values)["data"] == flow.entry.options
    flow.hass.config_entries.async_update_entry.assert_not_called()
    assert step(
        flow,
        "indoor_2",
        {"indoor_temp_entity_2": "sensor.annex", "indoor_temp_weight_2": 0},
    )["errors"] == {"indoor_temp_weight_2": "positive_number"}


@pytest.mark.parametrize("old_weight", [None, "5678.50", -3, 0])
def test_rename_during_outage_keeps_migrated_weight_type_and_other_inputs(
    flow, old_weight
):
    flow.entry.data["indoor_temp_entity_2"] = "sensor.room"  # Migrated duplicate.
    if old_weight is not None:
        flow.entry.data["indoor_temp_weight_2"] = old_weight
    saved = dict(flow.entry.data)
    flow.hass.states.clear()
    fields = {"indoor_temp_entity_2": "sensor.room", "indoor_temp_name_2": "  Annex  "}
    if old_weight is not None:
        fields["indoor_temp_weight_2"] = float(old_weight)
    step(flow, "indoor_2")
    result = step(flow, "indoor_2", fields)
    assert result["data"] == {**flow.entry.options, "indoor_temp_name_2": "Annex"}
    assert flow.entry.data == saved
    flow.hass.config_entries.async_update_entry.assert_not_called()


def test_single_slot_clear_alias_and_remove_source_preserve_saved_weight(flow):
    flow.entry.data.update(
        indoor_temp_entity_3="sensor.attic",
        indoor_temp_name_3="Old",
        indoor_temp_weight_3="2.50",
    )
    flow.entry.options["indoor_temp_name_3"] = "Override"
    fields = {"indoor_temp_entity_3": "sensor.attic", "indoor_temp_weight_3": 2.5}
    result = step(flow, "indoor_3", {**fields, "indoor_temp_name_3": "  "})
    assert "indoor_temp_name_3" not in {**flow.entry.data, **result["data"]}
    assert flow.entry.data["indoor_temp_weight_3"] == "2.50"
    flow.entry.options.update(result["data"])
    assert (
        step(flow, "indoor_3")["description_placeholders"]["source"]
        == " · sensor.attic"
    )
    removed = step(flow, "indoor_3", {"indoor_temp_weight_3": 2.5})
    effective = {**flow.entry.data, **removed["data"]}
    assert "indoor_temp_entity_3" not in effective
    assert effective["indoor_temp_weight_3"] == "2.50"


def test_open_sensor_edit_cannot_rename_a_concurrent_replacement(flow):
    step(flow, "outdoor")
    flow.entry.options["real_outdoor_entity"] = "sensor.new"
    stale = step(
        flow,
        "outdoor",
        {"real_outdoor_entity": "sensor.out", "outdoor_temp_name_1": "Roof"},
    )
    assert stale["errors"] == {"base": "settings_changed"}
    assert stale["description_placeholders"]["source"] == " · sensor.new"
    assert "outdoor_temp_name_1" not in flow.entry.options


def test_zone_alias_is_optional_and_dynamic_names_remain_in_plain_text(flow):
    source = "sensor.room"
    friendly = "[Loft](https://example.invalid)"
    flow.hass.states[source].attributes["friendly_name"] = friendly
    flow.entry.data["zone_1_entity"] = source
    menu = step(flow, "zones")
    assert menu["description_placeholders"]["zone_1"] == f" · {friendly}"
    form = step(flow, "zone_1")
    assert form["description_placeholders"]["source"] == f" · {friendly}"
    result = step(flow, "zone", {"entity": source, "name": "  Loft  "})
    assert result["data"] == {**flow.entry.options, "zone_1_name": "Loft"}
    flow.entry.options.update(result["data"])
    assert step(flow, "zone_1")["description_placeholders"]["source"] == " · Loft"
    cleared = step(flow, "zone", {"entity": source, "name": " "})
    assert "zone_1_name" not in cleared["data"]
    assert flow.entry.data["zone_1_entity"] == source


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
    assert step(flow, "zones")["description_placeholders"]["zone_3"] == " · Cellar"
    assert step(flow, "add_zone")["description_placeholders"] == {
        "slot": "1",
        "source": "",
    }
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
            # HA renders descriptions and field help as Markdown. Sensor names
            # belong in native text labels, where arbitrary names stay literal.
            name_keys = set(result.get("description_placeholders") or {}) - {"slot"}
            for description in (
                labels.get("description", ""),
                *labels.get("data_description", {}).values(),
            ):
                assert all("{" + key + "}" not in description for key in name_keys)
