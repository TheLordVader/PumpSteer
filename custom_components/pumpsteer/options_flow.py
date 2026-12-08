"""Home Assistant settings for an existing PumpSteer installation."""

from copy import deepcopy

import voluptuous as vol
from homeassistant import config_entries, data_entry_flow
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers.selector import selector

from .const import (
    AUX_HEAT_CLIMATE_ENTITY,
    AUX_HEAT_POWER_ENTITY,
    AUX_HEAT_STATUS_ENTITY,
    AUX_TEMP_ENTITY_1,
    AUX_TEMP_ENTITY_2,
    CONTROL_STRATEGY_OPTION,
    DEFAULT_CONTROL_STRATEGY,
    EXTERNAL_HEAT_KEYS,
    HEATPUMP_POWER_ENTITY,
    NAME_KEYS,
    NAME_OPTIONS,
    NOTIFICATION_COOLDOWN_CHOICES,
    NOTIFICATION_COOLDOWN_OPTION,
    NOTIFICATION_LEVEL_OPTION,
    OHMIGO_RELAY_ENTITY,
    SAVINGS_KWH_OPTION,
    SHOW_PANEL_OPTION,
    SHOW_ESTIMATED_SAVINGS_OPTION,
    SOLAR_RADIATION_ENTITY,
    STRATEGY_BASE,
    STRATEGY_HEPS,
)
from .heatpump_advice import ROLES, valid_limits
from .savings import MAX_KWH_PER_C_HOUR, MIN_KWH_PER_C_HOUR
from .source_names import source_labels
from .notify import (
    _notification_level,
    _notification_cooldown_minutes,
    recipient_selector,
)
from .extra_zones import zone_minimum_temperature
from .temperature_inputs import INDOOR_AGE, INDOOR_KEYS, OUTDOOR_AGE
from .utils import safe_float


def entity(domain, **filters):
    return selector({"entity": {"domain": domain, **filters}})


def number(**options):
    return selector({"number": {"mode": "box", **options}})


def choice(options, translation):
    return selector({"select": {"options": options, "translation_key": translation}})


TEMPERATURE = entity("sensor", device_class="temperature")
SENSOR = entity("sensor")
TEXT = selector({"text": {}})
BOOLEAN = selector({"boolean": {}})
INTERVAL = number(min=1, max=60, step=1, unit_of_measurement="min")
OBSERVATIONS = "heatpump_observations"
OUTDOOR_KEYS = ("real_outdoor_entity", "outdoor_temp_entity_2")


def entity_errors(hass, values, *, required=(), optional=(), previous=None):
    """Check newly selected entities. Required sources must be reporting a state."""
    errors = {}
    for key in (*required, *optional):
        selected = values.get(key)
        if not selected:
            if key in required:
                errors[key] = "required"
            continue
        if previous and selected == previous.get(key):
            continue
        state = hass.states.get(selected)
        if state is None:
            errors[key] = "entity_not_found"
        elif key in required and state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            errors[key] = "entity_unavailable"
    return errors


class PumpSteerOptionsFlowHandler(config_entries.OptionsFlow):
    """Edit the existing entry in one native dialog."""

    @property
    def _current(self):
        return {**self.config_entry.data, **self.config_entry.options}

    def _sections(self, cfg):
        def temperature(key, weight=None):
            fields = {key: TEMPERATURE, NAME_KEYS[key]: TEXT}
            if weight:
                fields[weight] = number(step="any")
            return fields

        def recipient(key):
            return recipient_selector(self.hass, cfg.get(key))

        roles = dict.fromkeys(ROLES, SENSOR)
        roles.update(
            space_heating=entity("binary_sensor"),
            auxiliary=entity(["sensor", "binary_sensor"]),
            compressor=entity(["sensor", "binary_sensor", "switch"]),
            valve=entity(["sensor", "binary_sensor", "select", "switch", "valve"]),
            valve_heat_state=TEXT,
        )
        groups = {
            "basic": {
                **temperature(INDOOR_KEYS[0], "indoor_temp_weight_1"),
                **temperature(OUTDOOR_KEYS[0]),
                "electricity_price_entity": SENSOR,
                "price_tomorrow_entity": SENSOR,
                "weather_entity": entity("weather"),
                "ohmigo_entity": entity("number"),
                OHMIGO_RELAY_ENTITY: entity("switch"),
            },
            "additional_sources": {
                **temperature(INDOOR_KEYS[1], "indoor_temp_weight_2"),
                **temperature(INDOOR_KEYS[2], "indoor_temp_weight_3"),
                **temperature(OUTDOOR_KEYS[1]),
                INDOOR_AGE: number(step="any", unit_of_measurement="min"),
                OUTDOOR_AGE: number(step="any", unit_of_measurement="min"),
            },
            "output_settings": {
                "ohmigo_interval_minutes": INTERVAL,
                "modbus_service": TEXT,
                "modbus_payload_template": selector({"text": {"multiline": True}}),
                "modbus_interval_minutes": INTERVAL,
            },
            "adaptation": {
                CONTROL_STRATEGY_OPTION: choice(
                    [STRATEGY_HEPS, STRATEGY_BASE], "control_strategy"
                ),
                "adaptive_control_enabled": BOOLEAN,
            },
            "observations": roles,
            "external_heat_sources": {
                AUX_TEMP_ENTITY_1: TEMPERATURE,
                AUX_TEMP_ENTITY_2: TEMPERATURE,
                AUX_HEAT_POWER_ENTITY: SENSOR,
                AUX_HEAT_CLIMATE_ENTITY: entity("climate"),
                AUX_HEAT_STATUS_ENTITY: entity(["sensor", "binary_sensor", "switch"]),
                SOLAR_RADIATION_ENTITY: SENSOR,
                HEATPUMP_POWER_ENTITY: SENSOR,
            },
            "calibration": {
                "deficit_start": number(step="any"),
                "deficit_full": number(step="any"),
            },
            "display": {
                SHOW_PANEL_OPTION: BOOLEAN,
                SHOW_ESTIMATED_SAVINGS_OPTION: BOOLEAN,
                SAVINGS_KWH_OPTION: number(
                    min=MIN_KWH_PER_C_HOUR, max=MAX_KWH_PER_C_HOUR, step=0.01
                ),
            },
            "notifications": {
                "notify_service": recipient("notify_service"),
                NOTIFICATION_LEVEL_OPTION: choice(
                    ["all", "braking_only", "off"], "notification_level"
                ),
                NOTIFICATION_COOLDOWN_OPTION: choice(
                    [str(n) for n in NOTIFICATION_COOLDOWN_CHOICES],
                    "notification_cooldown",
                ),
                "zone_notify_service": recipient("zone_notify_service"),
                "zone_trend_notifications": BOOLEAN,
                "zone_fault_notifications": BOOLEAN,
            },
        }
        advanced = {}
        for i in range(1, 5):
            prefix = f"zone_{i}_"
            groups[f"room_{i}"] = {
                prefix + "entity": TEMPERATURE,
                prefix + "name": TEXT,
                prefix + "minimum_temperature": number(
                    min=-30, max=40, step="any", unit_of_measurement="°C"
                ),
                prefix + "enabled": BOOLEAN,
                prefix + "alarm_delay_minutes": number(
                    min=1, max=240, step=1, unit_of_measurement="min"
                ),
            }
            advanced[prefix + "climate"] = entity("climate")
            advanced[prefix + "notify_service"] = recipient(prefix + "notify_service")
        groups["room_advanced"] = advanced
        return groups

    def _validate(self, cfg, old, obs, previous):
        required = (INDOOR_KEYS[0], OUTDOOR_KEYS[0], "electricity_price_entity")
        if cfg.get("price_tomorrow_entity"):
            required += ("price_tomorrow_entity",)
        optional = (
            *INDOOR_KEYS[1:],
            OUTDOOR_KEYS[1],
            "weather_entity",
            "ohmigo_entity",
            OHMIGO_RELAY_ENTITY,
            *EXTERNAL_HEAT_KEYS,
        )
        errors = entity_errors(
            self.hass, cfg, required=required, optional=optional, previous=old
        )
        for group in (INDOOR_KEYS, OUTDOOR_KEYS):
            for key in group:
                if (
                    cfg.get(key)
                    and cfg.get(key) != old.get(key)
                    and any(
                        cfg[key] == cfg.get(other) for other in group if other != key
                    )
                ):
                    errors[key] = "duplicate_sensor"
        for key in (
            INDOOR_AGE,
            OUTDOOR_AGE,
            *(f"indoor_temp_weight_{i}" for i in range(1, 4)),
        ):
            if (
                cfg.get(key) is not None
                and cfg.get(key) != old.get(key)
                and (safe_float(cfg[key]) or 0) <= 0
            ):
                errors[key] = "positive_number"
        if cfg.get("adaptive_control_enabled") and not old.get(
            "adaptive_control_enabled"
        ):
            if entity_errors(
                self.hass,
                cfg,
                required=required,
            ):
                errors["adaptive_control_enabled"] = "check_control_sources"
        used = set()
        for role in ROLES:
            if value := obs.get(role):
                if value in used and obs != previous:
                    errors[role] = "duplicate_sensor"
                used.add(value)
        limits = ("deficit_start", "deficit_full")
        if any(obs.get(k) != previous.get(k) for k in ("balance", *limits)):
            if any(obs.get(k) is not None for k in limits):
                state = (
                    self.hass.states.get(obs.get("balance"))
                    if obs.get("balance")
                    else None
                )
                unit = getattr(state, "attributes", {}).get("unit_of_measurement")
                if obs.get("balance") != previous.get("balance") and any(
                    previous.get(k) is not None for k in limits
                ):
                    errors["balance"] = "clear_calibration"
                elif not unit or not valid_limits(*(obs.get(k) for k in limits)):
                    errors["deficit_start"] = "invalid_calibration"
                else:
                    obs["balance_unit"] = unit
            else:
                obs.pop("balance_unit", None)
        return errors

    async def async_step_init(self, user_input=None):
        old = self._current
        previous = old.get(OBSERVATIONS) or {}
        sections = self._sections(old)
        defaults = {
            CONTROL_STRATEGY_OPTION: DEFAULT_CONTROL_STRATEGY,
            "adaptive_control_enabled": False,
            SHOW_PANEL_OPTION: False,
            SHOW_ESTIMATED_SAVINGS_OPTION: True,
            NOTIFICATION_LEVEL_OPTION: "all",
            NOTIFICATION_COOLDOWN_OPTION: "0",
            "zone_trend_notifications": False,
            "zone_fault_notifications": False,
        }
        for i in range(1, 5):
            prefix = f"zone_{i}_"
            configured = bool(old.get(prefix + "entity"))
            defaults.update(
                {
                    prefix + "enabled": not configured,
                    prefix + "alarm_delay_minutes": 15,
                    prefix + "minimum_temperature": zone_minimum_temperature(
                        old, prefix
                    )
                    if configured
                    else 5,
                }
            )
        # Older installations may store a retired selector value. Show its
        # effective behavior without rewriting the value during unrelated edits.
        effective_price_options = {
            NOTIFICATION_LEVEL_OPTION: _notification_level(self.config_entry),
            NOTIFICATION_COOLDOWN_OPTION: str(
                _notification_cooldown_minutes(self.config_entry)
            ),
        }
        errors = {}
        if user_input is not None and getattr(self, "_opened", old) != old:
            errors["base"] = "settings_changed"
            user_input = None
        if user_input is not None:
            cfg = dict(old)
            obs = dict(previous)
            for section, fields in sections.items():
                if section not in user_input:
                    continue
                submitted = user_input[section]
                destination = obs if section in ("observations", "calibration") else cfg
                for key in fields:
                    value = submitted.get(key)
                    if (
                        key in effective_price_options
                        and value == effective_price_options[key]
                    ):
                        continue
                    if key in NAME_OPTIONS and isinstance(value, str):
                        value = value.strip()
                    if value is None or value == "":
                        destination.pop(key, None)
                    elif (
                        key not in destination
                        and key in defaults
                        and defaults[key] == value
                    ):
                        continue
                    elif key in destination and (
                        value == destination[key]
                        or (
                            key == NOTIFICATION_COOLDOWN_OPTION
                            and str(destination[key]) == value
                        )
                        or (
                            type(value) in (float, int)
                            and safe_float(destination[key]) == value
                        )
                    ):
                        continue
                    else:
                        destination[key] = value
            for key in (*INDOOR_KEYS, *OUTDOOR_KEYS):
                if old.get(key) and not cfg.get(key):
                    cfg.pop(NAME_KEYS[key], None)
            for i in range(1, 5):
                prefix = f"zone_{i}_"
                section = f"room_{i}"
                if section not in user_input:
                    continue
                if not cfg.get(prefix + "entity"):
                    if old.get(prefix + "entity"):
                        for key in list(cfg):
                            if key.startswith(prefix):
                                cfg.pop(key)
                    else:
                        for key in list(cfg):
                            if key.startswith(prefix) and key not in old:
                                cfg.pop(key)
                    continue
                raw = user_input[section]
                minimum = raw.get(prefix + "minimum_temperature")
                if minimum is None:
                    if (
                        not old.get(prefix + "entity")
                        or defaults[prefix + "minimum_temperature"] is not None
                    ):
                        errors[prefix + "minimum_temperature"] = "required"
                else:
                    cfg[prefix + "minimum_temperature"] = minimum
                if not old.get(prefix + "entity"):
                    cfg[prefix + "enabled"] = raw.get(prefix + "enabled", True)
                errors.update(
                    entity_errors(
                        self.hass,
                        cfg,
                        optional=(prefix + "entity", prefix + "climate"),
                        previous=old,
                    )
                )
            errors.update(self._validate(cfg, old, obs, previous))
            if not errors:
                if obs or OBSERVATIONS in old:
                    cfg[OBSERVATIONS] = obs
                data = dict(self.config_entry.data)
                options = dict(self.config_entry.options)
                for key in old.keys() - cfg.keys():
                    options.pop(key, None)
                    data.pop(key, None)
                options.update({key: v for key, v in cfg.items() if old.get(key) != v})
                if data != self.config_entry.data:
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=data, options=options
                    )
                return self.async_create_entry(title="", data=options)
        self._opened = deepcopy(old)
        names = source_labels(self.hass, old)
        balance = (
            self.hass.states.get(previous["balance"])
            if previous.get("balance")
            else None
        )
        placeholders = {
            "balance_reading": " ".join(
                filter(
                    None,
                    [
                        str(getattr(balance, "state", "—")),
                        getattr(balance, "attributes", {}).get("unit_of_measurement"),
                    ],
                )
            ),
            **{
                f"room_{i}": (
                    " · " + name if (name := names.get(f"zone_{i}_entity")) else ""
                )
                for i in range(1, 5)
            },
        }
        schema = {}
        for section, fields in sections.items():
            items = {}
            for key, field in fields.items():
                saved = previous if section in ("observations", "calibration") else old
                values = (user_input or {}).get(section)
                value = (
                    values.get(key)
                    if values is not None
                    else effective_price_options.get(
                        key, saved.get(key, defaults.get(key))
                    )
                )
                if key == NOTIFICATION_COOLDOWN_OPTION and value is not None:
                    value = str(value)
                desc = {"suggested_value": value} if value not in (None, "") else {}
                marker = (
                    vol.Required
                    if key
                    in (INDOOR_KEYS[0], OUTDOOR_KEYS[0], "electricity_price_entity")
                    else vol.Optional
                )
                items[marker(key, description=desc)] = field
            schema[vol.Optional(section)] = data_entry_flow.section(
                vol.Schema(items),
                {"collapsed": not bool(fields.keys() & errors.keys())},
            )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),
            errors={"base": next(iter(errors.values()))} if errors else {},
            description_placeholders=placeholders,
            last_step=True,
        )
