"""Names are resolved from the visible HA sources without touching the entity registry."""

from types import SimpleNamespace

import pytest

from custom_components.pumpsteer import source_names as names


@pytest.fixture
def registries(monkeypatch):
    state, entity, device, area = {}, {}, {}, {}
    hass = SimpleNamespace(states=state)
    monkeypatch.setattr(
        names.er, "async_get", lambda h: SimpleNamespace(async_get=entity.get)
    )
    monkeypatch.setattr(
        names.dr, "async_get", lambda h: SimpleNamespace(async_get=device.get)
    )
    monkeypatch.setattr(
        names.ar, "async_get", lambda h: SimpleNamespace(async_get_area=area.get)
    )
    return hass, entity, device, area


def test_priority_and_live_registry_changes(registries):
    hass, entities, devices, areas = registries
    ident = "sensor.board_temperature"
    key = "indoor_temp_entity"
    alias = names.NAME_KEYS[key]
    cfg = {key: ident, alias: "  Min egen  "}
    entry = entities[ident] = SimpleNamespace(
        name=None, original_name="Temperatur", device_id="d", area_id="office"
    )
    dev = devices["d"] = SimpleNamespace(
        name="Kort", name_by_user="Skrivbord", area_id="living"
    )
    areas.update(
        office=SimpleNamespace(name="Kontor"), living=SimpleNamespace(name="Vardagsrum")
    )
    hass.states[ident] = SimpleNamespace(
        attributes={"friendly_name": "Kort temperatur"}
    )

    def label():
        return names.source_labels(hass, cfg)[key]

    assert label() == "Min egen"
    cfg[alias] = "   "
    assert label() == "Kontor"
    entry.name = "Rumsgivare"
    assert label() == "Kontor"
    entry.area_id = None
    assert label() == "Vardagsrum"
    areas["living"].name = "Salong"
    assert label() == "Salong"
    dev.area_id = None
    assert label() == "Rumsgivare"
    entry.name = None
    assert label() == "Skrivbord"
    dev.name_by_user = " "
    assert label() == "Kort"
    dev.name = None
    assert label() == "Kort temperatur"
    del hass.states[ident]
    assert label() == "Temperatur"
    del entities[ident]
    assert label() == ident


def test_all_roles_collisions_and_read_permissions(registries):
    hass, _, _, _ = registries
    keys = list(names.NAME_KEYS)
    cfg = {key: f"sensor.t{n}" for n, key in enumerate(keys)}
    for entity in cfg.values():
        hass.states[entity] = SimpleNamespace(
            attributes={"friendly_name": "Temperatur"}
        )
    cfg[names.NAME_KEYS[keys[0]]] = "Temperatur"
    labels = names.source_labels(hass, cfg)
    assert len(labels) == len(set(labels.values())) == 9
    assert labels[keys[0]] == "Temperatur"
    assert all(labels[key] == f"Temperatur [{cfg[key]}]" for key in keys[1:])
    # No indication of another user's sensor, including via collision suffixes.
    assert names.source_labels(hass, cfg, lambda entity: entity == cfg[keys[0]]) == {
        keys[0]: "Temperatur"
    }
    # The same thermometer may also be watched in an extra zone.
    cfg = {
        "real_outdoor_entity": "sensor.out",
        "zone_1_entity": "sensor.out",
        "zone_2_name": "Unused",
        "zone_3_entity": None,
    }
    assert set(names.source_labels(hass, cfg).values()) == {"sensor.out"}


def test_roommates_use_distinct_device_names_before_entity_ids(registries):
    hass, entities, devices, areas = registries
    areas["room"] = SimpleNamespace(name="Kök")
    cfg = {"indoor_temp_entity": "sensor.a", "zone_1_entity": "sensor.b"}
    for ident, label in [("sensor.a", "Köksfönster"), ("sensor.b", "Köksdörr")]:
        entities[ident] = SimpleNamespace(
            name=None, original_name="Temperatur", device_id=ident, area_id=None
        )
        devices[ident] = SimpleNamespace(name=label, name_by_user=None, area_id="room")
    assert names.source_labels(hass, cfg) == {
        "indoor_temp_entity": "Köksfönster",
        "zone_1_entity": "Köksdörr",
    }
    cfg["zone_1_name"] = "Kök"
    assert names.source_labels(hass, cfg) == {
        "indoor_temp_entity": "Köksfönster",
        "zone_1_entity": "Kök",
    }


def test_user_labels_that_look_like_a_disambiguated_name(registries):
    hass, _, _, _ = registries
    cfg = {
        "zone_1_entity": "sensor.a",
        "zone_1_name": "Kök",
        "zone_2_entity": "sensor.b",
        "zone_2_name": "KÖK",
        "real_outdoor_entity": "sensor.c",
        "outdoor_temp_name_1": "Kök [sensor.a]",
    }
    result = names.source_labels(hass, cfg)
    assert len({v.casefold() for v in result.values()}) == len(result) == 3
