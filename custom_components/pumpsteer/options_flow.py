"""Home Assistant settings for an existing PumpSteer installation."""

import re

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers.selector import selector

from .const import (
    NOTIFICATION_COOLDOWN_CHOICES,
    NOTIFICATION_COOLDOWN_OPTION,
    NOTIFICATION_LEVEL_OPTION,
    OHMIGO_RELAY_ENTITY,
    SAVINGS_KWH_OPTION,
    SHOW_PANEL_OPTION,
)
from .heatpump_advice import ROLES, valid_limits
from .savings import MAX_KWH_PER_C_HOUR, MIN_KWH_PER_C_HOUR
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
CALIBRATION = ("deficit_start", "deficit_full", "balance_unit")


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
    """Each settings task saves only its own fields."""

    @property
    def _current(self):
        return {**self.config_entry.data, **self.config_entry.options}

    def _save(self, owned, values):
        """Clear inherited values and save the effective edit in one entry update."""
        entry = self.config_entry
        data, options = dict(entry.data), dict(entry.options)
        current = self._current
        for key in owned:
            if key not in values or values[key] in ("", None):
                if current.get(key) not in (None, ""):
                    options.pop(key, None)
                    data.pop(key, None)
            elif current.get(key) != values[key] or (
                isinstance(values[key], bool) and current.get(key) is not values[key]
            ):
                options[key] = values[key]
        if data != entry.data:
            # Removing only the option would re-enable its old value from entry.data.
            self.hass.config_entries.async_update_entry(
                entry, data=data, options=options
            )
        return self.async_create_entry(title="", data=options)

    def _form(
        self,
        step,
        fields,
        user_input,
        *,
        required=(),
        defaults=None,
        errors=None,
        prefix="",
        nested=None,
        placeholders=None,
        suggestions=None,
    ):
        current = self._current
        saved = (
            (current.get(nested) or {})
            if nested
            else {
                key: current[prefix + key] for key in fields if prefix + key in current
            }
        )
        # Two open Configure dialogs must not re-enable a disabled output or bind
        # old calibration to a replacement sensor. Compare only this form's sources.
        page = (step, prefix)
        snapshot = (saved, placeholders)
        if user_input is None:
            self._opened_form = page, snapshot
        elif (
            (opened := getattr(self, "_opened_form", None))
            and opened[0] == page
            and opened[1] != snapshot
        ):
            errors = {"base": "settings_changed"}
            user_input = None
            self._opened_form = page, snapshot
        if user_input is not None and not errors:
            self._opened_form = None
            values = {}
            for key in fields:
                value = user_input.get(key)
                if value in (None, ""):
                    continue
                if (
                    key not in saved
                    and key in (defaults or {})
                    and defaults[key] == value
                ):
                    continue
                # HA converts number fields to floats and dropdown values to strings.
                # Keep an equivalent migrated value in its original type and location.
                if key in saved and (
                    (type(value) in (int, float) and safe_float(saved[key]) == value)
                    or (
                        key == NOTIFICATION_COOLDOWN_OPTION and str(saved[key]) == value
                    )
                ):
                    value = saved[key]
                values[key] = value
            if nested:
                others = {k: v for k, v in saved.items() if k not in fields}
                result = {**others, **values}
                return self._save(
                    [nested], {nested: result} if result or nested in current else {}
                )
            return self._save(
                [prefix + key for key in fields],
                {prefix + k: v for k, v in values.items()},
            )

        suggestions = (
            {**(defaults or {}), **(suggestions or {}), **saved}
            if user_input is None
            else user_input
        )
        # A numeric legacy cooldown is equivalent to its string selector option.
        if NOTIFICATION_COOLDOWN_OPTION in suggestions:
            suggestions = {
                **suggestions,
                NOTIFICATION_COOLDOWN_OPTION: str(
                    suggestions[NOTIFICATION_COOLDOWN_OPTION]
                ),
            }
        schema = {}
        for key, field in fields.items():
            marker = vol.Required if key in required else vol.Optional
            value = suggestions.get(key)
            description = {"suggested_value": value} if value not in (None, "") else {}
            schema[marker(key, description=description)] = field
        return self.async_show_form(
            step_id=step,
            data_schema=vol.Schema(schema),
            errors=errors or {},
            description_placeholders=placeholders,
            last_step=True,
        )

    async def async_step_init(self, user_input=None):
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "temperatures",
                "prices",
                "pump",
                "zones",
                "outputs",
                "preferences",
            ],
        )

    async def async_step_temperatures(self, user_input=None):
        tasks = ["sensors"]
        if any(self._current.get(key) for key in INDOOR_KEYS[1:]):
            tasks.append("weights")
        tasks.append("report_age")
        return self.async_show_menu(step_id="temperatures", menu_options=tasks)

    async def async_step_sensors(self, user_input=None):
        primary = (INDOOR_KEYS[0], "real_outdoor_entity")
        extra = (*INDOOR_KEYS[1:], "outdoor_temp_entity_2")
        errors = {}
        if user_input is not None:
            errors = entity_errors(
                self.hass,
                user_input,
                required=primary,
                optional=extra,
                previous=self._current,
            )
            for group in (
                INDOOR_KEYS,
                ("real_outdoor_entity", "outdoor_temp_entity_2"),
            ):
                seen = set()
                for key in group:
                    if selected := user_input.get(key):
                        if selected in seen:
                            errors[key] = "duplicate_sensor"
                        seen.add(selected)
        return self._form(
            "sensors",
            dict.fromkeys((*primary, *extra), TEMPERATURE),
            user_input,
            required=primary,
            errors=errors,
        )

    async def async_step_weights(self, user_input=None):
        fields = {}
        sources = []
        current = self._current
        for i, key in enumerate(INDOOR_KEYS, 1):
            if source := current.get(key):
                fields[f"indoor_temp_weight_{i}"] = number(step="any")
                # The description is rendered as Markdown, including for migrated entries.
                shown = (
                    source
                    if isinstance(source, str)
                    and re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", source)
                    else "?"
                )
                sources.append(f"- **{i}** · `{shown}`")
        return self._positive_numbers(
            "weights", fields, user_input, placeholders={"sources": "\n".join(sources)}
        )

    async def async_step_report_age(self, user_input=None):
        age = number(step="any", unit_of_measurement="min")
        return self._positive_numbers(
            "report_age", {INDOOR_AGE: age, OUTDOOR_AGE: age}, user_input
        )

    def _positive_numbers(self, step, fields, user_input, *, placeholders=None):
        errors = {
            key: "positive_number"
            for key, value in (user_input or {}).items()
            if value is not None
            and value != safe_float(self._current.get(key))
            and (safe_float(value) or 0) <= 0
        }
        return self._form(
            step, fields, user_input, errors=errors, placeholders=placeholders
        )

    async def async_step_prices(self, user_input=None):
        fields = {
            "electricity_price_entity": SENSOR,
            "price_tomorrow_entity": SENSOR,
            "weather_entity": entity("weather"),
        }
        required = ("electricity_price_entity",)
        errors = (
            entity_errors(
                self.hass,
                user_input or {},
                required=(*required, "price_tomorrow_entity")
                if user_input.get("price_tomorrow_entity")
                else required,
                optional=("weather_entity",),
                previous=self._current,
            )
            if user_input is not None
            else {}
        )
        return self._form(
            "prices", fields, user_input, required=required, errors=errors
        )

    async def async_step_pump(self, user_input=None):
        tasks = ["observations"]
        saved = self._current.get(OBSERVATIONS) or {}
        if saved.get("balance") or any(k in saved for k in CALIBRATION):
            tasks.append("calibration")
        tasks.append("adaptation")
        return self.async_show_menu(step_id="pump", menu_options=tasks)

    async def async_step_observations(self, user_input=None):
        fields = dict.fromkeys(ROLES, SENSOR)
        fields["space_heating"] = entity("binary_sensor")
        fields["auxiliary"] = entity(["binary_sensor", "sensor"])
        errors = {}
        if user_input is not None:
            saved = self._current.get(OBSERVATIONS) or {}
            seen = set()
            for key in ROLES:
                if selected := user_input.get(key):
                    if selected in seen:
                        errors[key] = "duplicate_sensor"
                    seen.add(selected)
            if saved.get("balance") != user_input.get("balance") and any(
                saved.get(k) not in (None, "") for k in CALIBRATION
            ):
                errors["balance"] = "clear_calibration"
        return self._form(
            "observations", fields, user_input, nested=OBSERVATIONS, errors=errors
        )

    async def async_step_calibration(self, user_input=None):
        fields = {
            "balance_unit": TEXT,
            "deficit_start": number(step="any"),
            "deficit_full": number(step="any"),
        }
        errors = {}
        if user_input and any(user_input.get(k) not in (None, "") for k in fields):
            saved = self._current.get(OBSERVATIONS) or {}
            if not (
                saved.get("balance")
                and user_input.get("balance_unit", "").strip()
                and valid_limits(
                    user_input.get("deficit_start"), user_input.get("deficit_full")
                )
            ):
                errors["base"] = "invalid_calibration"
        return self._form(
            "calibration", fields, user_input, nested=OBSERVATIONS, errors=errors
        )

    async def async_step_adaptation(self, user_input=None):
        key = "adaptive_control_enabled"
        errors = {}
        current = self._current
        if user_input and user_input.get(key) and current.get(key) is not True:
            sources = [
                "indoor_temp_entity",
                "real_outdoor_entity",
                "electricity_price_entity",
            ]
            if current.get("price_tomorrow_entity"):
                sources.append("price_tomorrow_entity")
            if entity_errors(self.hass, current, required=sources):
                errors["base"] = "check_control_sources"
        return self._form(
            "adaptation",
            {key: BOOLEAN},
            user_input,
            required=(key,),
            defaults={key: False},
            errors=errors,
        )

    async def async_step_outputs(self, user_input=None):
        return self.async_show_menu(
            step_id="outputs", menu_options=["ohmigo", "generic_output"]
        )

    async def async_step_ohmigo(self, user_input=None):
        fields = {
            "ohmigo_entity": entity("number"),
            OHMIGO_RELAY_ENTITY: entity("switch"),
            "ohmigo_interval_minutes": INTERVAL,
        }
        errors = entity_errors(
            self.hass,
            user_input or {},
            optional=("ohmigo_entity", OHMIGO_RELAY_ENTITY),
            previous=self._current,
        )
        return self._form("ohmigo", fields, user_input, errors=errors)

    async def async_step_generic_output(self, user_input=None):
        return self._form(
            "generic_output",
            {
                "modbus_service": TEXT,
                "modbus_payload_template": selector({"text": {"multiline": True}}),
                "modbus_interval_minutes": INTERVAL,
            },
            user_input,
        )

    async def async_step_preferences(self, user_input=None):
        return self.async_show_menu(
            step_id="preferences", menu_options=["panel", "notifications"]
        )

    async def async_step_panel(self, user_input=None):
        return self._form(
            "panel",
            {
                SHOW_PANEL_OPTION: BOOLEAN,
                SAVINGS_KWH_OPTION: number(
                    min=MIN_KWH_PER_C_HOUR, max=MAX_KWH_PER_C_HOUR, step=0.01
                ),
            },
            user_input,
            required=(SHOW_PANEL_OPTION,),
            defaults={SHOW_PANEL_OPTION: False},
        )

    async def async_step_notifications(self, user_input=None):
        fields = {
            "notify_service": TEXT,
            NOTIFICATION_LEVEL_OPTION: choice(
                ["all", "braking_only", "off"], "notification_level"
            ),
            NOTIFICATION_COOLDOWN_OPTION: choice(
                [str(n) for n in NOTIFICATION_COOLDOWN_CHOICES], "notification_cooldown"
            ),
            "zone_notify_service": TEXT,
        }
        return self._form(
            "notifications",
            fields,
            user_input,
            defaults={
                NOTIFICATION_LEVEL_OPTION: "all",
                NOTIFICATION_COOLDOWN_OPTION: "0",
            },
        )

    async def async_step_zones(self, user_input=None):
        occupied = [i for i in range(1, 5) if self._current.get(f"zone_{i}_entity")]
        if not occupied:
            return await self.async_step_add_zone()
        tasks = [f"zone_{i}" for i in occupied]
        if len(occupied) < 4:
            tasks.append("add_zone")
        return self.async_show_menu(step_id="zones", menu_options=tasks)

    async def async_step_add_zone(self, user_input=None):
        for i in range(1, 5):
            if not self._current.get(f"zone_{i}_entity"):
                self._zone = i
                return await self.async_step_zone()
        return await self.async_step_zones()

    async def async_step_zone_1(self, user_input=None):
        self._zone = 1
        return await self.async_step_zone()

    async def async_step_zone_2(self, user_input=None):
        self._zone = 2
        return await self.async_step_zone()

    async def async_step_zone_3(self, user_input=None):
        self._zone = 3
        return await self.async_step_zone()

    async def async_step_zone_4(self, user_input=None):
        self._zone = 4
        return await self.async_step_zone()

    async def async_step_zone(self, user_input=None):
        prefix = f"zone_{self._zone}_"
        limit = number(min=-30, max=40, step=0.5, unit_of_measurement="°C")
        fields = {
            "entity": TEMPERATURE,
            "name": TEXT,
            "profile": choice(["maintenance", "comfort"], "zone_profile"),
            "threshold": limit,
            "comfort_threshold": limit,
            "climate": entity("climate"),
            "enabled": BOOLEAN,
            "alarm_delay_minutes": number(
                min=1, max=240, step=1, unit_of_measurement="min"
            ),
            "notify_service": TEXT,
        }
        saved = self._current
        new_zone = not saved.get(prefix + "entity")
        defaults = {
            "profile": "maintenance",
            "enabled": False,
            "alarm_delay_minutes": 15,
        }
        errors = {}
        if user_input is not None:
            if not new_zone and not user_input.get("entity"):
                user_input = {}
            else:
                previous = {key: saved.get(prefix + key) for key in fields}
                errors = entity_errors(
                    self.hass,
                    user_input,
                    optional=("entity", "climate"),
                    previous=previous,
                )
                if not user_input.get("entity"):
                    errors["entity"] = "required"
        return self._form(
            "zone",
            fields,
            user_input,
            prefix=prefix,
            required=("entity",) if new_zone else (),
            defaults=defaults,
            errors=errors,
            placeholders={"slot": str(self._zone)},
            suggestions={"threshold": 5, "comfort_threshold": 18} if new_zone else {},
        )
