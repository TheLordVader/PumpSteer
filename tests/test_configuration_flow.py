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
        return {"type": "menu", **kwargs}

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_create_entry(self, **kwargs):
        return {"type": "create_entry", **kwargs}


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
    menu = step(flow, "init")
    assert menu["type"] == "menu"
    assert menu["menu_options"] == [
        "basic_settings",
        "advanced_optimization",
        "external_heat_menu",
    ]
    basic = step(flow, "basic_settings")
    sections = getattr(basic["data_schema"], "schema", basic["data_schema"])
    # Include the compatibility checkbox in the translation coverage check.
    flow.entry.options["adaptive_control_enabled"] = True
    adv = step(flow, "advanced_optimization")
    adv_fields = {
        str(k) for k in getattr(adv["data_schema"], "schema", adv["data_schema"])
    }
    ext_menu = step(flow, "external_heat_menu")
    add_form = step(flow, "add_external_heat")
    add_fields = {
        str(k)
        for k in getattr(add_form["data_schema"], "schema", add_form["data_schema"])
    }

    flow.entry.options["external_heat_sources"] = [
        {
            "id": "src_1",
            "name": "Kamin",
            "kind": "fireplace",
            "temp_entity": "sensor.room",
        }
    ]
    ext_menu_pop = step(flow, "external_heat_menu")
    assert set(ext_menu_pop["menu_options"]) == {
        "add_external_heat",
        "edit_external_heat",
        "remove_external_heat",
        "back_to_init",
    }
    edit_pick = step(flow, "edit_external_heat")
    edit_pick_fields = {
        str(k)
        for k in getattr(edit_pick["data_schema"], "schema", edit_pick["data_schema"])
    }
    flow._edit_source_id = "src_1"
    edit_details = step(flow, "edit_external_heat_details")
    edit_details_fields = {
        str(k)
        for k in getattr(
            edit_details["data_schema"], "schema", edit_details["data_schema"]
        )
    }
    remove_pick = step(flow, "remove_external_heat")
    remove_fields = {
        str(k)
        for k in getattr(
            remove_pick["data_schema"], "schema", remove_pick["data_schema"]
        )
    }

    package = Path(__file__).resolve().parents[1] / "custom_components/pumpsteer"
    for filename in (
        "strings.json",
        "translations/en.json",
        "translations/sv.json",
        "translations/se.json",
    ):
        catalog = json.loads((package / filename).read_text())
        steps = catalog["options"]["step"]
        assert set(steps["init"]["menu_options"]) == set(menu["menu_options"])
        assert set(steps["external_heat_menu"]["menu_options"]) == {
            "add_external_heat",
            "edit_external_heat",
            "remove_external_heat",
            "back_to_init",
        }
        assert set(ext_menu["menu_options"]) == {"add_external_heat", "back_to_init"}
        labels = steps["basic_settings"]["sections"]
        assert set(labels) == {str(k) for k in sections}
        for name, section in sections.items():
            fields = getattr(section.schema, "schema", section.schema)
            assert {str(k) for k in fields} == set(labels[str(name)]["data"])
            assert section.options["collapsed"]
        assert set(steps["advanced_optimization"]["data"]) == adv_fields
        assert set(steps["add_external_heat"]["data"]) == add_fields
        assert set(steps["edit_external_heat"]["data"]) == edit_pick_fields
        assert set(steps["edit_external_heat_details"]["data"]) == edit_details_fields
        assert set(steps["remove_external_heat"]["data"]) == remove_fields
        for area in ("config", "options"):
            assert {
                "invalid_domain",
                "invalid_temperature_source",
                "unsupported_unit",
                "invalid_price_source",
            } <= catalog[area]["error"].keys()
        assert "at_least_one_entity" in catalog["options"]["error"]
        assert set(catalog["selector"]["control_strategy"]["options"]) == {
            "base",
            "heps",
        }
        assert set(catalog["selector"]["external_heat_kind"]["options"]) == {
            "fireplace",
            "aux_heatpump",
            "other",
        }


@pytest.mark.parametrize("storage", ["data", "options"])
def test_clear_inherited_settings_without_replacing_other_groups(flow, storage):
    getattr(flow.entry, storage).update(
        modbus_service="notify.example", modbus_interval_minutes="7"
    )
    flow.entry.options["modbus_service"] = "notify.example"
    result = step(
        flow, "basic_settings", {"output_settings": {"modbus_interval_minutes": 7.0}}
    )
    cfg = {**flow.entry.data, **result["data"]}
    assert "modbus_service" not in cfg
    assert cfg["modbus_interval_minutes"] == "7"
    assert cfg["indoor_temp_entity"] == "sensor.room"
    assert cfg["future_setting"] == {"keep": ["me"]}


def test_new_indoor_and_zone_in_one_submission(flow):
    flow.hass.states["sensor.second"] = flow.hass.states["sensor.room"]
    result = step(
        flow,
        "basic_settings",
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
    assert step(flow, "basic_settings", values)["data"] == flow.entry.options
    adv_defaults = {
        "control_strategy": "base",
        "heps_thermal_coupling_enabled": False,
        "heps_solar_planning_enabled": False,
        "heps_external_heat_control_enabled": False,
        "adaptive_control_enabled": False,
    }
    assert (
        step(flow, "advanced_optimization", adv_defaults)["data"] == flow.entry.options
    )


def test_zone_removal_includes_legacy_and_advanced_fields(flow):
    flow.entry.data.update(
        zone_2_entity="sensor.attic",
        zone_2_profile="comfort",
        zone_2_comfort_threshold=12,
        zone_2_notify_service="notify.family",
        zone_3_entity="sensor.cellar",
    )
    result = step(flow, "basic_settings", {"room_2": {}})
    cfg = flow.entry.data | result["data"]
    assert not any(k.startswith("zone_2_") for k in cfg)
    assert cfg["zone_3_entity"] == "sensor.cellar"


def test_outage_noop_and_enabling_adaptation(flow):
    flow.hass.states["sensor.room"].state = "unavailable"
    flow.entry.data["indoor_temp_weight_1"] = "2"
    assert (
        step(
            flow,
            "basic_settings",
            {"basic": {**flow.entry.data, "indoor_temp_weight_1": 2}},
        )["data"]
        == flow.entry.options
    )
    assert (
        step(flow, "advanced_optimization", {"adaptive_control_enabled": True})[
            "errors"
        ]["base"]
        == "check_control_sources"
    )
    flow.hass.states["sensor.room"].state = "20"
    assert step(flow, "advanced_optimization", {"adaptive_control_enabled": True})[
        "data"
    ]["adaptive_control_enabled"]


def test_duplicate_and_invalid_weight(flow):
    for changes, reason in [
        ({"indoor_temp_entity_2": "sensor.room"}, "duplicate_sensor"),
        ({"indoor_temp_weight_2": -1}, "positive_number"),
    ]:
        assert (
            step(flow, "basic_settings", {"additional_sources": changes})["errors"][
                "base"
            ]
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
    form = step(flow, "basic_settings")
    assert "-15 °min" in form["description_placeholders"]["balance_reading"]
    saved = step(
        flow,
        "basic_settings",
        {"calibration": {"deficit_start": -10, "deficit_full": -50}},
    )
    obs = saved["data"]["heatpump_observations"]
    assert obs["balance_unit"] == "°min" and obs["future_role"] == "sensor.other"
    flow.entry.options.update(saved["data"])
    step(flow, "basic_settings")
    assert (
        step(
            flow, "basic_settings", {"observations": {"balance": "sensor.replacement"}}
        )["errors"]["base"]
        == "clear_calibration"
    )


def test_concurrent_change_including_nested_values(flow):
    flow.entry.options["heatpump_observations"] = {"balance": "sensor.original"}
    step(flow, "basic_settings")
    flow.entry.options["heatpump_observations"]["balance"] = "sensor.replacement"
    assert (
        step(
            flow,
            "basic_settings",
            {"calibration": {"deficit_start": -10, "deficit_full": -50}},
        )["errors"]["base"]
        == "settings_changed"
    )


def test_unknown_saved_notification_values_remain_editable(flow):
    flow.entry.options.update(
        notification_level="retired", notification_cooldown_minutes=999
    )
    saved = step(
        flow,
        "basic_settings",
        {
            "notifications": {
                "notification_level": "all",
                "notification_cooldown_minutes": "0",
            }
        },
    )
    assert saved["data"] == flow.entry.options


def test_unlimited_external_heat_sources_crud_shared_sensor_and_strategy_switch(flow):
    for eid in (
        "sensor.kok",
        "sensor.kakelugn",
        "sensor.llvp_1",
        "climate.llvp_1",
        "sensor.llvp_2",
        "sensor.solrum",
    ):
        flow.hass.states[eid] = SimpleNamespace(state="20", attributes={})

    # Validation: must pick at least one sensor/status entity
    bad = step(flow, "add_external_heat", {"name": "Tom källa", "kind": "fireplace"})
    assert bad["errors"]["base"] == "at_least_one_entity"

    # Add 4 sources, explicitly reusing sensor.room (same physical sensor as indoor_temp_entity)
    entries = [
        {"name": "Köksspis", "kind": "fireplace", "temp_entity": "sensor.kok"},
        {
            "name": "Salong kakelugn",
            "kind": "fireplace",
            "temp_entity": "sensor.kakelugn",
        },
        {
            "name": "Hall LLVP",
            "kind": "aux_heatpump",
            "power_entity": "sensor.llvp_1",
            "climate_entity": "climate.llvp_1",
        },
        {"name": "Vardagsrum kamin", "kind": "fireplace", "temp_entity": "sensor.room"},
        {
            "name": "Källare LLVP",
            "kind": "aux_heatpump",
            "power_entity": "sensor.llvp_2",
        },
    ]
    for item in entries:
        res = step(flow, "add_external_heat", item)
        assert res["type"] == "create_entry"
        flow.entry.options = res["data"]

    srcs = flow.entry.options["external_heat_sources"]
    assert len(srcs) == 5
    assert [s["name"] for s in srcs] == [e["name"] for e in entries]
    assert srcs[3]["temp_entity"] == "sensor.room"
    kak_id = srcs[1]["id"]

    # Edit preserves profile id even when renaming
    pick_res = step(flow, "edit_external_heat", {"source_id": kak_id})
    assert pick_res["step_id"] == "edit_external_heat_details"
    edited = step(
        flow,
        "edit_external_heat_details",
        {
            "name": "Gammal kakelugn",
            "kind": "fireplace",
            "temp_entity": "sensor.kakelugn",
        },
    )
    flow.entry.options = edited["data"]
    assert any(
        s["id"] == kak_id and s["name"] == "Gammal kakelugn"
        for s in flow.entry.options["external_heat_sources"]
    )

    # Remove one source
    removed = step(flow, "remove_external_heat", {"source_id": kak_id})
    flow.entry.options = removed["data"]
    assert len(flow.entry.options["external_heat_sources"]) == 4

    # Enable HEPS, then switch back to Base preserving other form fields: external sources & solar stay intact
    flow.entry.options = step(
        flow,
        "advanced_optimization",
        {
            "control_strategy": "heps",
            "heps_thermal_coupling_enabled": True,
            "solar_radiation_entity": "sensor.solrum",
        },
    )["data"]
    assert flow.entry.options["control_strategy"] == "heps"
    flow.entry.options = step(
        flow,
        "advanced_optimization",
        {
            "control_strategy": "base",
            "heps_thermal_coupling_enabled": True,
            "solar_radiation_entity": "sensor.solrum",
        },
    )["data"]
    assert flow.entry.options["control_strategy"] == "base"
    assert flow.entry.options["solar_radiation_entity"] == "sensor.solrum"
    assert len(flow.entry.options["external_heat_sources"]) == 4


@pytest.mark.parametrize("outage", ["unknown", "unavailable"])
def test_backup_covers_changed_primary_and_adaptive_activation(flow, outage):
    from datetime import timedelta
    from homeassistant.util import dt as dt_util

    flow.hass.states["sensor.new"] = SimpleNamespace(state=outage, attributes={})
    backup = SimpleNamespace(
        state="0",
        attributes={"unit_of_measurement": "°C"},
        last_reported=dt_util.now() - timedelta(minutes=30),
    )
    flow.hass.states["sensor.backup"] = backup
    values = {"basic": {**flow.entry.data, "real_outdoor_entity": "sensor.new"}}
    assert (
        step(flow, "basic_settings", values)["errors"]["base"] == "entity_unavailable"
    )
    values["additional_sources"] = {"outdoor_temp_entity_2": "sensor.backup"}
    for attr, value in (("unit_of_measurement", "°F"), ("restored", True)):
        backup.attributes[attr] = value
        assert (
            step(flow, "basic_settings", values)["errors"]["base"]
            == "entity_unavailable"
        )
        backup.attributes.pop(attr)
    backup.last_reported -= timedelta(hours=4)
    assert (
        step(flow, "basic_settings", values)["errors"]["base"] == "entity_unavailable"
    )
    backup.last_reported += timedelta(hours=4)
    flow.entry.options = step(flow, "basic_settings", values)["data"]
    assert flow.entry.options["real_outdoor_entity"] == "sensor.new"
    assert flow.entry.options["outdoor_temp_entity_2"] == "sensor.backup"
    enable = {"adaptive_control_enabled": True}
    backup.state = "unknown"
    assert (
        step(flow, "advanced_optimization", enable)["errors"]["base"]
        == "check_control_sources"
    )
    backup.state = "-2"
    assert step(flow, "advanced_optimization", enable)["data"][
        "adaptive_control_enabled"
    ]


@pytest.mark.parametrize(
    "field,entity,value,attrs,error",
    [
        ("indoor_temp_entity", "number.room", "21", {}, "invalid_domain"),
        ("electricity_price_entity", "weather.home", "sunny", {}, "invalid_domain"),
        ("electricity_price_entity", "sensor.price", "", {}, "entity_unavailable"),
        (
            "real_outdoor_entity",
            "sensor.out",
            "32",
            {"unit_of_measurement": "°F"},
            "unsupported_unit",
        ),
        (
            "indoor_temp_entity",
            "sensor.room",
            "0",
            {"restored": True},
            "entity_unavailable",
        ),
        ("indoor_temp_entity", "sensor.room", "nan", {}, "invalid_temperature_source"),
        ("real_outdoor_entity", "sensor.out", "61", {}, "invalid_temperature_source"),
        (
            "indoor_temp_entity",
            "sensor.room",
            "15",
            {"device_class": "humidity"},
            "invalid_temperature_source",
        ),
    ],
)
def test_setup_rejects_unusable_sources(flow, field, entity, value, attrs, error):
    setup = Setup()
    setup.hass = flow.hass
    flow.hass.states[entity] = SimpleNamespace(state=value, attributes=attrs)
    result = step(setup, "user", {**flow.entry.data, field: entity})
    assert result["errors"] == {field: error}


@pytest.mark.parametrize(
    "key,entity",
    [
        ("weather_entity", "sensor.room"),
        ("ohmigo_entity", "sensor.out"),
        ("ohmigo_relay_entity", "number.relay"),
        ("price_tomorrow_entity", "number.price"),
    ],
)
def test_basic_settings_reject_wrong_domains_without_saving(flow, key, entity):
    flow.hass.states[entity] = SimpleNamespace(state="1", attributes={})
    result = step(flow, "basic_settings", {"basic": {**flow.entry.data, key: entity}})
    assert result["errors"] == {"base": "invalid_domain"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize(
    "key", ["indoor_temp_entity_2", "indoor_temp_entity_3", "outdoor_temp_entity_2"]
)
def test_optional_temperature_contract_and_legacy_noop(flow, key):
    extra = SimpleNamespace(state="20", attributes={"unit_of_measurement": "K"})
    flow.hass.states["sensor.extra"] = extra
    values = {"additional_sources": {key: "sensor.extra"}}
    assert step(flow, "basic_settings", values)["errors"] == {
        "base": "unsupported_unit"
    }
    extra.attributes = {}
    extra.state = "unavailable"
    assert step(flow, "basic_settings", values)["data"][key] == "sensor.extra"
    flow.entry.options[key] = "sensor.extra"
    extra.attributes = {"unit_of_measurement": "K"}
    step(flow, "basic_settings")  # Reopen after saving the optional sensor.
    assert step(flow, "basic_settings", {"display": {"show_panel": True}})["data"] == {
        **flow.entry.options,
        "show_panel": True,
    }


def test_price_sensor_contract_allows_pending_slots_and_unlabelled_sources(flow):
    setup = Setup()
    setup.hass = flow.hass
    price = flow.hass.states["sensor.price"]
    price.attributes = {"unit_of_measurement": "°C", "device_class": "temperature"}
    assert step(setup, "user", flow.entry.data)["errors"] == {
        "electricity_price_entity": "invalid_price_source"
    }
    for attrs in (
        {},
        {"unit_of_measurement": "SEK/kWh"},
        {"unit_of_measurement": "öre", "raw_today": []},
        {"today": [0.0]},
    ):
        price.attributes = attrs
        assert step(setup, "user", flow.entry.data)["data"] == flow.entry.data


def test_native_settings_preserve_weights_and_unknown_options(flow):
    flow.entry.options.update(
        indoor_temp_weight_1=60,
        indoor_temp_weight_2=30,
        indoor_temp_weight_3=10,
        control_strategy="heps",
        external_heat_sources=[{"id": "stove"}],
    )
    old = dict(flow.entry.options)
    flow.hass.states["sensor.room"].state = "unavailable"
    assert step(flow, "basic_settings", {"display": {"show_panel": True}})["data"] == {
        **old,
        "show_panel": True,
    }


@pytest.mark.parametrize(
    "attrs",
    [
        {"unit_of_measurement": "V"},
        {"unit_of_measurement": "V", "today": (230,)},
        {"today": (1, 2)},
    ],
)
def test_bad_price_metadata_is_rejected_before_save(flow, attrs):
    flow.hass.states["sensor.bad"] = SimpleNamespace(state="230", attributes=attrs)
    result = step(
        flow,
        "basic_settings",
        {"basic": {**flow.entry.data, "electricity_price_entity": "sensor.bad"}},
    )
    assert result["errors"] == {"base": "invalid_price_source"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


def test_ohmigo_has_no_resolution_option(flow):
    receiver = SimpleNamespace(
        state="1",
        attributes={"unit_of_measurement": "°C", "min": -40, "max": 60, "step": 0.5},
    )
    flow.hass.states["number.out"] = receiver
    values = {
        "basic": {**flow.entry.data, "ohmigo_entity": "number.out"},
    }
    assert "ohmigo_tenths" not in step(flow, "basic_settings", values)["data"]


def test_old_tenths_evidence_does_not_follow_replacement_receiver(flow):
    flow.entry.options.update(ohmigo_entity="number.old", ohmigo_tenths=True)
    flow.hass.states["number.new"] = SimpleNamespace(state="0", attributes={})
    result = step(
        flow,
        "basic_settings",
        {"basic": {**flow.entry.data, "ohmigo_entity": "number.new"}},
    )
    assert result["data"]["ohmigo_entity"] == "number.new"
    assert "ohmigo_tenths" not in result["data"]
    assert result["data"]["future_setting"] == {"keep": ["me"]}


def test_balance_scaling_round_trip(flow):
    flow.hass.states["sensor.balance"] = SimpleNamespace(
        state="-661", attributes={"unit_of_measurement": "°min"}
    )
    key = "heatpump_observations"
    flow.entry.data[key] = {"balance": "sensor.balance"}

    def save(calibration):
        step(flow, "basic_settings")
        result = step(flow, "basic_settings", {"calibration": calibration})
        if "data" in result:
            flow.entry.options.update(result["data"])
        return result

    assert key not in save({"balance_scale": 1})["data"]
    for v in (0, -1, float("inf")):
        assert save({"balance_scale": v})["errors"]["base"] == "positive_number"
    assert (
        save({"balance_scale": 0.1, "deficit_start": -50, "deficit_full": -100})[
            "data"
        ][key]["balance_scale"]
        == 0.1
    )
    assert (
        "-66.1 °min"
        in step(flow, "basic_settings")["description_placeholders"]["balance_reading"]
    )
    assert (
        save({"balance_scale": 1, "deficit_start": -50, "deficit_full": -100})[
            "errors"
        ]["base"]
        == "clear_calibration"
    )
    assert save({})["data"][key]["balance_scale"] == 1


@pytest.mark.parametrize("scale", [1.0, None, 0.1])
def test_balance_reconnect_keeps_legacy_store_separate(flow, scale):
    key = "heatpump_observations"
    original = {"balance": "sensor.balance", "compressor": "binary_sensor.comp"}
    flow.entry.data[key] = original.copy()

    def save(roles, calibration):
        step(flow, "basic_settings")
        result = step(
            flow, "basic_settings", {"observations": roles, "calibration": calibration}
        )
        flow.entry.options.update(result["data"])
        return flow.entry.options[key]

    corrected = save(original, {"balance_scale": 0.1})
    assert save({"compressor": original["compressor"]}, {}) == {
        "compressor": original["compressor"]
    }
    restored = save(original, {} if scale is None else {"balance_scale": scale})
    assert restored == {**original, "balance_scale": scale or 1.0}
    assert (restored == corrected) == (scale == 0.1)
    assert save(original, {"balance_scale": scale or 1.0}) == restored


def test_optional_prerequisite_never_supplies_compressor(flow):
    step(flow, "basic_settings")
    roles = {"run_prerequisite": "binary_sensor.circulation"}
    result = step(flow, "basic_settings", {"observations": roles})
    assert result["data"]["heatpump_observations"] == roles
    flow.entry.options.update(result["data"])
    step(flow, "basic_settings")
    dup = dict(roles, compressor=roles["run_prerequisite"])
    assert (
        step(flow, "basic_settings", {"observations": dup})["errors"]["base"]
        == "duplicate_sensor"
    )


@pytest.mark.parametrize("value", [-1, 25.5, 10.1, True, float("nan"), "wrong"])
def test_invalid_signal_limit(flow, value):
    assert (
        step(
            flow, "advanced_optimization", {"max_simulated_outdoor_temperature": value}
        )["errors"]["base"]
        == "invalid_signal_limit"
    )


def test_optional_signal_limit(flow):
    key = "max_simulated_outdoor_temperature"
    for value in (0, 15, 17.5, 25, None):
        saved = step(flow, "advanced_optimization", {key: value})["data"]
        if value in (25, None):
            assert key not in saved
        else:
            assert saved[key] == value


def test_new_setup_hides_retiring_base_learning_and_preserves_old_choice(flow):
    key = "adaptive_control_enabled"
    assert key not in schema_keys(step(flow, "advanced_optimization"))
    flow.entry.options.update({key: True, "control_strategy": "heps"})
    assert key in schema_keys(step(flow, "advanced_optimization"))
    result = step(flow, "advanced_optimization", {"control_strategy": "heps"})
    assert result["data"][key] is True
