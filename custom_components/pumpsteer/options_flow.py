"""Home Assistant settings for an existing PumpSteer installation."""

from copy import deepcopy

from uuid import uuid4

import voluptuous as vol
from homeassistant import config_entries, data_entry_flow
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers.selector import selector
from homeassistant.util import dt as dt_util

from .const import (
    AUX_HEAT_CLIMATE_ENTITY,
    AUX_HEAT_POWER_ENTITY,
    AUX_HEAT_STATUS_ENTITY,
    AUX_TEMP_ENTITY_1,
    AUX_TEMP_ENTITY_2,
    CONF_EXTERNAL_HEAT_SOURCES,
    CONTROL_STRATEGY_OPTION,
    DEFAULT_CONTROL_STRATEGY,
    EXTERNAL_HEAT_KIND_FIREPLACE,
    EXTERNAL_HEAT_KINDS,
    HEATPUMP_POWER_ENTITY,
    HEPS_EXTERNAL_HEAT_CONTROL_OPTION,
    HEPS_SOLAR_PLANNING_OPTION,
    HEPS_THERMAL_COUPLING_OPTION,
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
from .settings import MAX_FAKE_TEMP, SIGNAL_LIMIT, valid_signal_limit
from .external_heat import normalize_external_heat_sources
from .heatpump_advice import ROLES, scaled_balance, valid_limits
from .savings import MAX_KWH_PER_C_HOUR, MIN_KWH_PER_C_HOUR
from .source_names import source_labels
from .notify import (
    _notification_level,
    _notification_cooldown_minutes,
    recipient_selector,
)
from .extra_zones import zone_minimum_temperature
from .temperature_inputs import (
    INDOOR_AGE,
    INDOOR_KEYS,
    INDOOR_WEIGHT_KEYS,
    OUTDOOR_AGE,
    OUTDOOR_KEYS,
    TEMPERATURE_KEYS,
    report_cutoff,
)
from .utils import CELSIUS_UNITS, get_temperature, safe_float, temperature_from_state

_LEGACY_AUX_KEYS = (
    AUX_TEMP_ENTITY_1,
    AUX_TEMP_ENTITY_2,
    AUX_HEAT_POWER_ENTITY,
    AUX_HEAT_CLIMATE_ENTITY,
    AUX_HEAT_STATUS_ENTITY,
)
_EXT_ENTITY_FIELDS = ("temp_entity", "power_entity", "climate_entity", "status_entity")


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
PRICE_KEYS = ("electricity_price_entity", "price_tomorrow_entity")
ENTITY_DOMAINS = {
    **dict.fromkeys(TEMPERATURE_KEYS, "sensor"),
    **dict.fromkeys(PRICE_KEYS, "sensor"),
    "weather_entity": "weather",
    "ohmigo_entity": "number",
    OHMIGO_RELAY_ENTITY: "switch",
}


def _live_outdoor_backup(hass, cfg):
    primary, backup = (cfg.get(key) for key in OUTDOOR_KEYS)
    if (
        not isinstance(backup, str)
        or not backup.startswith("sensor.")
        or backup == primary
    ):
        return False
    cutoff = report_cutoff(cfg, dt_util.now(), None, outdoor=True)
    return get_temperature(hass, backup, cutoff) is not None


def _price_source_compatible(state):
    """Allow pending price lists and legacy templates without metadata."""
    attrs = state.attributes
    slots = [attrs.get(k) for k in ("today", "raw_today", "tomorrow", "raw_tomorrow")]
    if any(isinstance(value, list) for value in slots):
        return True
    if any(value is not None for value in slots):
        return False
    unit = str(attrs.get("unit_of_measurement") or "").strip().lower()
    return (
        unit.endswith(("/kwh", "/mwh"))
        or attrs.get("device_class") == "monetary"
        or (not unit and not attrs.get("device_class"))
    )


def entity_errors(
    hass, values, *, required=(), optional=(), previous=None, allow_backup=False
):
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
        domain = ENTITY_DOMAINS.get(key)
        if not isinstance(selected, str) or (
            domain and not selected.startswith(f"{domain}.")
        ):
            errors[key] = "invalid_domain"
            continue
        state = hass.states.get(selected)
        if state is None:
            errors[key] = "entity_not_found"
            continue
        unavailable = state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, "", None)
        if key in TEMPERATURE_KEYS:
            attrs = state.attributes
            if attrs.get("unit_of_measurement") not in CELSIUS_UNITS:
                errors[key] = "unsupported_unit"
                continue
            if attrs.get("device_class") not in (None, "temperature"):
                errors[key] = "invalid_temperature_source"
                continue
            unavailable = unavailable or attrs.get("restored")
            if not unavailable and temperature_from_state(state) is None:
                errors[key] = "invalid_temperature_source"
                continue
        if (
            key in PRICE_KEYS
            and not unavailable
            and not _price_source_compatible(state)
        ):
            errors[key] = "invalid_price_source"
            continue
        if key in required and unavailable:
            if (
                allow_backup
                and key == OUTDOOR_KEYS[0]
                and _live_outdoor_backup(hass, values)
            ):
                continue
            errors[key] = "entity_unavailable"
    return errors


class PumpSteerOptionsFlowHandler(config_entries.OptionsFlow):
    """Edit Base settings, optional optimization, and complementary heat sources."""

    @property
    def _current(self):
        return {**self.config_entry.data, **self.config_entry.options}

    def _save_cfg(self, old, cfg):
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
            run_prerequisite=entity("binary_sensor"),
            space_heating=entity("binary_sensor"),
            auxiliary=entity(["sensor", "binary_sensor"]),
            compressor=entity(["sensor", "binary_sensor", "switch"]),
            valve=entity(["sensor", "binary_sensor", "select", "switch", "valve"]),
            valve_heat_state=TEXT,
        )
        groups = {
            "basic": {
                **temperature(INDOOR_KEYS[0], INDOOR_WEIGHT_KEYS[0]),
                **temperature(OUTDOOR_KEYS[0]),
                "electricity_price_entity": SENSOR,
                "price_tomorrow_entity": SENSOR,
                "weather_entity": entity("weather"),
                "ohmigo_entity": entity("number"),
                OHMIGO_RELAY_ENTITY: entity("switch"),
            },
            "additional_sources": {
                **temperature(INDOOR_KEYS[1], INDOOR_WEIGHT_KEYS[1]),
                **temperature(INDOOR_KEYS[2], INDOOR_WEIGHT_KEYS[2]),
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
            "observations": roles,
            "calibration": {
                "balance_scale": number(step="any"),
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
        )
        errors = entity_errors(
            self.hass,
            cfg,
            required=required,
            optional=optional,
            previous=old,
            allow_backup=True,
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
            *INDOOR_WEIGHT_KEYS,
        ):
            if (
                cfg.get(key) is not None
                and cfg.get(key) != old.get(key)
                and (safe_float(cfg[key]) or 0) <= 0
            ):
                errors[key] = "positive_number"
        used = set()
        for role in (*ROLES, "run_prerequisite"):
            if value := obs.get(role):
                if value in used and obs != previous:
                    errors[role] = "duplicate_sensor"
                used.add(value)
        limits = ("deficit_start", "deficit_full")
        if not obs.get("balance"):
            obs.pop("balance_scale", None)
        elif (
            obs["balance"] != previous.get("balance")
            or "balance_scale" in previous
            or obs.get("balance_scale", 1) != 1
        ):
            # Explicit unity on (re)connection or after a correction must not reopen an
            # old store trained on uncorrected raw readings.
            obs["balance_scale"] = safe_float(obs.get("balance_scale", 1.0))
        else:
            obs.pop("balance_scale", None)
        if scaled_balance(1, obs) is None:
            errors["balance_scale"] = "positive_number"
        changed = any(
            obs.get(k) != previous.get(k) for k in ("balance", "balance_scale")
        )
        if changed or any(obs.get(k) != previous.get(k) for k in limits):
            if any(obs.get(k) is not None for k in limits):
                state = (
                    self.hass.states.get(obs.get("balance"))
                    if obs.get("balance")
                    else None
                )
                unit = getattr(state, "attributes", {}).get("unit_of_measurement")
                if changed and any(previous.get(k) is not None for k in limits):
                    errors["balance"] = "clear_calibration"
                elif not unit or not valid_limits(*(obs.get(k) for k in limits)):
                    errors["deficit_start"] = "invalid_calibration"
                else:
                    obs["balance_unit"] = unit
            else:
                obs.pop("balance_unit", None)
        return errors

    async def async_step_init(self, user_input=None):
        """Show the top-level menu separating Base from optional optimization."""
        cfg = self._current
        strategy = cfg.get(CONTROL_STRATEGY_OPTION, DEFAULT_CONTROL_STRATEGY)
        strategy_label = (
            "HEPS + Thermal Intelligence" if strategy == STRATEGY_HEPS else "Base"
        )
        sources_count = len(normalize_external_heat_sources(cfg))
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "basic_settings",
                "advanced_optimization",
                "external_heat_menu",
            ],
            description_placeholders={
                "strategy": strategy_label,
                "sources_count": str(sources_count),
            },
        )

    async def async_step_back_to_init(self, user_input=None):
        """Return from submenus back to the top-level options menu."""
        return await self.async_step_init()

    async def async_step_basic_settings(self, user_input=None):
        """Edit Base control sources, outputs, notifications, display, and zones."""
        old = self._current
        previous = old.get(OBSERVATIONS) or {}
        sections = self._sections(old)
        defaults = {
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
            for key in TEMPERATURE_KEYS:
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
                if cfg.get("ohmigo_entity") != old.get("ohmigo_entity"):
                    # RC.1 evidence belongs only to the original receiver.
                    cfg.pop("ohmigo_tenths", None)
                if obs or OBSERVATIONS in old:
                    cfg[OBSERVATIONS] = obs
                return self._save_cfg(old, cfg)
        self._opened = deepcopy(old)
        names = source_labels(self.hass, old)
        balance = (
            self.hass.states.get(previous["balance"])
            if previous.get("balance")
            else None
        )
        reading = scaled_balance(getattr(balance, "state", None), previous)
        placeholders = {
            "balance_reading": " ".join(
                filter(
                    None,
                    [
                        f"{reading:.12g}" if reading is not None else "—",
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
                if key == "balance_scale" and value is None and not user_input:
                    value = 1.0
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
            step_id="basic_settings",
            data_schema=vol.Schema(schema),
            errors={"base": next(iter(errors.values()))} if errors else {},
            description_placeholders=placeholders,
            last_step=True,
        )

    async def async_step_advanced_optimization(self, user_input=None):
        """Configure optional HEPS, Thermal Intelligence, solar, and pump power."""
        old = self._current
        defaults = {
            SIGNAL_LIMIT: MAX_FAKE_TEMP,
            CONTROL_STRATEGY_OPTION: DEFAULT_CONTROL_STRATEGY,
            HEPS_THERMAL_COUPLING_OPTION: False,
            HEPS_SOLAR_PLANNING_OPTION: False,
            HEPS_EXTERNAL_HEAT_CONTROL_OPTION: False,
            "adaptive_control_enabled": False,
        }
        fields = {
            SIGNAL_LIMIT: number(
                min=0, max=MAX_FAKE_TEMP, step=0.5, unit_of_measurement="°C"
            ),
            CONTROL_STRATEGY_OPTION: choice(
                [STRATEGY_BASE, STRATEGY_HEPS], "control_strategy"
            ),
            HEPS_THERMAL_COUPLING_OPTION: BOOLEAN,
            HEPS_SOLAR_PLANNING_OPTION: BOOLEAN,
            HEPS_EXTERNAL_HEAT_CONTROL_OPTION: BOOLEAN,
            SOLAR_RADIATION_ENTITY: SENSOR,
            HEATPUMP_POWER_ENTITY: SENSOR,
            "adaptive_control_enabled": BOOLEAN,
        }
        errors = {}
        if user_input is not None and getattr(self, "_opened_advanced", old) != old:
            errors["base"] = "settings_changed"
            user_input = None
        if user_input is not None:
            cfg = dict(old)
            for key in fields:
                # Legacy Base learning is never implicitly toggled by a
                # strategy change or an older client omitting its switch.
                if key == "adaptive_control_enabled" and key not in user_input:
                    continue
                value = user_input.get(key)
                if value is None or value == "":
                    cfg.pop(key, None)
                elif key not in cfg and key in defaults and defaults[key] == value:
                    continue
                else:
                    cfg[key] = value
            errors.update(
                entity_errors(
                    self.hass,
                    cfg,
                    optional=(SOLAR_RADIATION_ENTITY, HEATPUMP_POWER_ENTITY),
                    previous=old,
                )
            )
            if SIGNAL_LIMIT in cfg:
                if not valid_signal_limit(cfg[SIGNAL_LIMIT]):
                    errors[SIGNAL_LIMIT] = "invalid_signal_limit"
                elif cfg[SIGNAL_LIMIT] == MAX_FAKE_TEMP:
                    cfg.pop(SIGNAL_LIMIT)
            if cfg.get("adaptive_control_enabled") and not old.get(
                "adaptive_control_enabled"
            ):
                if entity_errors(
                    self.hass,
                    cfg,
                    allow_backup=True,
                    required=(
                        INDOOR_KEYS[0],
                        OUTDOOR_KEYS[0],
                        "electricity_price_entity",
                    ),
                ):
                    errors["adaptive_control_enabled"] = "check_control_sources"
            if not errors:
                return self._save_cfg(old, cfg)
        self._opened_advanced = deepcopy(old)
        items = {}
        for key, field in fields.items():
            if (
                key == "adaptive_control_enabled"
                and key not in old
                and key not in (user_input or {})
            ):
                continue
            value = (
                user_input.get(key)
                if user_input is not None
                else old.get(key, defaults.get(key))
            )
            desc = {"suggested_value": value} if value not in (None, "") else {}
            items[vol.Optional(key, description=desc)] = field
        return self.async_show_form(
            step_id="advanced_optimization",
            data_schema=vol.Schema(items),
            errors={"base": next(iter(errors.values()))} if errors else {},
            last_step=True,
        )

    async def async_step_external_heat_menu(self, user_input=None):
        """Show configured complementary heat sources and manage them."""
        sources = normalize_external_heat_sources(self._current)
        if sources:
            lines = []
            for src in sources:
                ents = [src[k] for k in _EXT_ENTITY_FIELDS if src.get(k)]
                lines.append(f"• {src['name']} [{src['kind']}]: {', '.join(ents)}")
            summary = "\n".join(lines)
        else:
            summary = "—"
        menu_options = ["add_external_heat"]
        if sources:
            menu_options.extend(["edit_external_heat", "remove_external_heat"])
        menu_options.append("back_to_init")
        return self.async_show_menu(
            step_id="external_heat_menu",
            menu_options=menu_options,
            description_placeholders={
                "sources_count": str(len(sources)),
                "configured_sources": summary,
            },
        )

    @staticmethod
    def _external_heat_schema(defaults_map=None):
        d = defaults_map or {}

        def _desc(key, fallback=None):
            val = d.get(key, fallback)
            return {"suggested_value": val} if val not in (None, "") else {}

        return vol.Schema(
            {
                vol.Required("name", description=_desc("name")): TEXT,
                vol.Required(
                    "kind",
                    description=_desc("kind", EXTERNAL_HEAT_KIND_FIREPLACE),
                ): choice(list(EXTERNAL_HEAT_KINDS), "external_heat_kind"),
                vol.Optional(
                    "temp_entity", description=_desc("temp_entity")
                ): TEMPERATURE,
                vol.Optional("power_entity", description=_desc("power_entity")): SENSOR,
                vol.Optional(
                    "climate_entity", description=_desc("climate_entity")
                ): entity("climate"),
                vol.Optional(
                    "status_entity", description=_desc("status_entity")
                ): entity(["sensor", "binary_sensor", "switch"]),
            }
        )

    def _validate_external_heat_form(self, raw_input, *, previous=None):
        errors = {}
        cleaned = {}
        name = (
            (raw_input.get("name") or "").strip()
            if isinstance(raw_input.get("name"), str)
            else ""
        )
        if not name:
            errors["name"] = "required"
        kind = raw_input.get("kind")
        if kind not in EXTERNAL_HEAT_KINDS:
            kind = EXTERNAL_HEAT_KIND_FIREPLACE
        for key in _EXT_ENTITY_FIELDS:
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                cleaned[key] = val.strip()
        if not cleaned:
            errors["base"] = "at_least_one_entity"
        else:
            errors.update(
                entity_errors(
                    self.hass,
                    cleaned,
                    optional=_EXT_ENTITY_FIELDS,
                    previous=previous,
                )
            )
        return name, kind, cleaned, errors

    @staticmethod
    def _store_external_heat_sources(cfg, sources):
        if sources:
            cfg[CONF_EXTERNAL_HEAT_SOURCES] = sources
        else:
            cfg.pop(CONF_EXTERNAL_HEAT_SOURCES, None)
        for key in _LEGACY_AUX_KEYS:
            cfg.pop(key, None)

    async def async_step_add_external_heat(self, user_input=None):
        """Add an observed complementary heat source."""
        errors = {}
        if user_input is not None:
            name, kind, cleaned, errors = self._validate_external_heat_form(user_input)
            if not errors:
                old = self._current
                sources = normalize_external_heat_sources(old)
                new_source = {
                    "id": uuid4().hex,
                    "name": name,
                    "kind": kind,
                    **cleaned,
                }
                sources.append(new_source)
                cfg = dict(old)
                self._store_external_heat_sources(cfg, sources)
                return self._save_cfg(old, cfg)
        return self.async_show_form(
            step_id="add_external_heat",
            data_schema=self._external_heat_schema(user_input),
            errors={"base": next(iter(errors.values()))} if errors else {},
            last_step=True,
        )

    async def async_step_edit_external_heat(self, user_input=None):
        """Select a configured complementary heat source to edit."""
        sources = normalize_external_heat_sources(self._current)
        if not sources:
            return await self.async_step_external_heat_menu()
        if user_input is not None and (sid := user_input.get("source_id")):
            if any(s["id"] == sid for s in sources):
                self._edit_source_id = sid
                return await self.async_step_edit_external_heat_details()
        options = [{"value": s["id"], "label": s["name"]} for s in sources]
        return self.async_show_form(
            step_id="edit_external_heat",
            data_schema=vol.Schema(
                {vol.Required("source_id"): selector({"select": {"options": options}})}
            ),
            last_step=False,
        )

    async def async_step_edit_external_heat_details(self, user_input=None):
        """Edit one existing complementary heat source while preserving its profile id."""
        old = self._current
        sources = normalize_external_heat_sources(old)
        target_id = getattr(self, "_edit_source_id", None)
        current_src = next((s for s in sources if s["id"] == target_id), None)
        if current_src is None:
            return await self.async_step_edit_external_heat()
        errors = {}
        if user_input is not None:
            name, kind, cleaned, errors = self._validate_external_heat_form(
                user_input, previous=current_src
            )
            if not errors:
                updated = [
                    (
                        {"id": current_src["id"], "name": name, "kind": kind, **cleaned}
                        if s["id"] == target_id
                        else s
                    )
                    for s in sources
                ]
                cfg = dict(old)
                self._store_external_heat_sources(cfg, updated)
                return self._save_cfg(old, cfg)
        return self.async_show_form(
            step_id="edit_external_heat_details",
            data_schema=self._external_heat_schema(user_input or current_src),
            errors={"base": next(iter(errors.values()))} if errors else {},
            last_step=True,
        )

    async def async_step_remove_external_heat(self, user_input=None):
        """Remove a configured complementary heat source."""
        old = self._current
        sources = normalize_external_heat_sources(old)
        if not sources:
            return await self.async_step_external_heat_menu()
        if user_input is not None and (sid := user_input.get("source_id")):
            remaining = [s for s in sources if s["id"] != sid]
            cfg = dict(old)
            self._store_external_heat_sources(cfg, remaining)
            return self._save_cfg(old, cfg)
        options = [{"value": s["id"], "label": s["name"]} for s in sources]
        return self.async_show_form(
            step_id="remove_external_heat",
            data_schema=vol.Schema(
                {vol.Required("source_id"): selector({"select": {"options": options}})}
            ),
            last_step=True,
        )
