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
        services=SimpleNamespace(async_services=lambda: {}),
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


def test_sections_and_all_translations(flow):
    result = step(flow, "init")
    sections = result["data_schema"]
    sections = getattr(sections, "schema", sections)
    package = Path(__file__).resolve().parents[1] / "custom_components/pumpsteer"
    for filename in (
        "strings.json",
        "translations/en.json",
        "translations/sv.json",
        "translations/se.json",
    ):
        catalog = json.loads((package / filename).read_text())
        labels = catalog["options"]["step"]["init"]["sections"]
        assert set(labels) == {str(k) for k in sections}
        for name, section in sections.items():
            fields = getattr(section.schema, "schema", section.schema)
            assert {str(k) for k in fields} == set(labels[str(name)]["data"])
            assert section.options["collapsed"]


@pytest.mark.parametrize("storage", ["data", "options"])
def test_clear_inherited_settings_without_replacing_other_groups(flow, storage):
    getattr(flow.entry, storage).update(
        modbus_service="notify.example", modbus_interval_minutes="7"
    )
    flow.entry.options["modbus_service"] = "notify.example"
    result = step(flow, "init", {"output_settings": {"modbus_interval_minutes": 7.0}})
    cfg = {**flow.entry.data, **result["data"]}
    assert "modbus_service" not in cfg
    assert cfg["modbus_interval_minutes"] == "7"
    assert cfg["indoor_temp_entity"] == "sensor.room"
    assert cfg["future_setting"] == {"keep": ["me"]}


def test_new_indoor_and_zone_in_one_submission(flow):
    flow.hass.states["sensor.second"] = flow.hass.states["sensor.room"]
    result = step(
        flow,
        "init",
        {
            "additional_sources": {
                "indoor_temp_entity_2": "sensor.second",
                "indoor_temp_name_2": "  Öst  ",
                "indoor_temp_weight_2": 2,
            },
            "room_3": {
                "zone_3_entity": "sensor.second",
                "zone_3_minimum_temperature": 8,
                "zone_3_enabled": True,
            },
        },
    )
    assert result["data"]["indoor_temp_name_2"] == "Öst"
    assert result["data"]["zone_3_enabled"] is True
    assert result["data"]["zone_3_minimum_temperature"] == 8


def test_empty_zone_and_implicit_defaults_remain_absent(flow):
    values = {
        "adaptation": {"adaptive_control_enabled": False},
        "display": {"show_panel": False, "show_estimated_savings": True},
        "room_2": {
            "zone_2_enabled": True,
            "zone_2_alarm_delay_minutes": 15,
            "zone_2_minimum_temperature": 5,
        },
        "notifications": {
            "notification_level": "all",
            "notification_cooldown_minutes": "0",
            "zone_fault_notifications": False,
        },
    }
    assert step(flow, "init", values)["data"] == flow.entry.options


def test_zone_removal_includes_legacy_and_advanced_fields(flow):
    flow.entry.data.update(
        zone_2_entity="sensor.attic",
        zone_2_profile="comfort",
        zone_2_comfort_threshold=12,
        zone_2_notify_service="notify.family",
        zone_3_entity="sensor.cellar",
    )
    result = step(flow, "init", {"room_2": {}})
    cfg = flow.entry.data | result["data"]
    assert not any(k.startswith("zone_2_") for k in cfg)
    assert cfg["zone_3_entity"] == "sensor.cellar"


def test_outage_noop_and_enabling_adaptation(flow):
    flow.hass.states["sensor.room"].state = "unavailable"
    flow.entry.data["indoor_temp_weight_1"] = "2"
    assert (
        step(flow, "init", {"basic": {**flow.entry.data, "indoor_temp_weight_1": 2}})[
            "data"
        ]
        == flow.entry.options
    )
    assert (
        step(flow, "init", {"adaptation": {"adaptive_control_enabled": True}})[
            "errors"
        ]["base"]
        == "check_control_sources"
    )
    flow.hass.states["sensor.room"].state = "20"
    assert step(flow, "init", {"adaptation": {"adaptive_control_enabled": True}})[
        "data"
    ]["adaptive_control_enabled"]


def test_duplicate_and_invalid_weight(flow):
    for changes, reason in [
        ({"indoor_temp_entity_2": "sensor.room"}, "duplicate_sensor"),
        ({"indoor_temp_weight_2": -1}, "positive_number"),
    ]:
        assert (
            step(flow, "init", {"additional_sources": changes})["errors"]["base"]
            == reason
        )


def test_calibration_uses_current_unit_and_preserves_unrelated_roles(flow):
    flow.hass.states["sensor.balance"] = SimpleNamespace(
        state="-15", attributes={"unit_of_measurement": "°min"}
    )
    flow.entry.data["heatpump_observations"] = {
        "balance": "sensor.balance",
        "future_role": "sensor.other",
    }
    form = step(flow, "init")
    assert "-15 °min" in form["description_placeholders"]["balance_reading"]
    saved = step(
        flow, "init", {"calibration": {"deficit_start": -10, "deficit_full": -50}}
    )
    obs = saved["data"]["heatpump_observations"]
    assert obs["balance_unit"] == "°min" and obs["future_role"] == "sensor.other"
    flow.entry.options.update(saved["data"])
    step(flow, "init")
    assert (
        step(flow, "init", {"observations": {"balance": "sensor.replacement"}})[
            "errors"
        ]["base"]
        == "clear_calibration"
    )


def test_concurrent_change_including_nested_values(flow):
    flow.entry.options["heatpump_observations"] = {"balance": "sensor.original"}
    step(flow, "init")
    flow.entry.options["heatpump_observations"]["balance"] = "sensor.replacement"
    assert (
        step(
            flow, "init", {"calibration": {"deficit_start": -10, "deficit_full": -50}}
        )["errors"]["base"]
        == "settings_changed"
    )


def test_unknown_saved_notification_values_remain_editable(flow):
    flow.entry.options.update(
        notification_level="retired", notification_cooldown_minutes=999
    )
    saved = step(
        flow,
        "init",
        {
            "notifications": {
                "notification_level": "all",
                "notification_cooldown_minutes": "0",
            }
        },
    )
    assert saved["data"] == flow.entry.options
