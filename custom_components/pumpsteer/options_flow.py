"""Home Assistant settings for an existing PumpSteer installation."""

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers.selector import selector

from .const import (
    NAME_KEYS,
    NAME_OPTIONS,
    NOTIFICATION_COOLDOWN_CHOICES,
    NOTIFICATION_COOLDOWN_OPTION,
    NOTIFICATION_LEVEL_OPTION,
    OHMIGO_RELAY_ENTITY,
    SAVINGS_KWH_OPTION,
    SHOW_PANEL_OPTION,
)
from .heatpump_advice import ROLES, valid_limits
from .savings import MAX_KWH_PER_C_HOUR, MIN_KWH_PER_C_HOUR
from .source_names import source_labels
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
        if user_input is None:
            self._opened_form = page, saved
        elif (
            (opened := getattr(self, "_opened_form", None))
            and opened[0] == page
            and opened[1] != saved
        ):
            errors = {"base": "settings_changed"}
            user_input = None
            self._opened_form = page, saved
        if user_input is not None and not errors:
            self._opened_form = None
            values = {}
            for key in fields:
                value = user_input.get(key)
                if prefix + key in NAME_OPTIONS and isinstance(value, str):
                    value = value.strip()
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
        current = self._current
        labels = source_labels(self.hass, current)
        tasks = ["indoor_1"]
        tasks.extend(
            f"indoor_{i}"
            for i, key in enumerate(INDOOR_KEYS[1:], 2)
            if current.get(key)
        )
        if any(not current.get(key) for key in INDOOR_KEYS[1:]):
            tasks.append("add_indoor")
        tasks.extend(("outdoor", "backup_outdoor", "report_age"))
        # HA renders menu labels and form titles as plain text.
        return self.async_show_menu(
            step_id="temperatures",
            menu_options=tasks,
            description_placeholders={
                key: f" · {labels[key]}" if key in labels else ""
                for key in (*INDOOR_KEYS, *OUTDOOR_KEYS)
            },
        )

    async def async_step_add_indoor(self, user_input=None):
        for i, key in enumerate(INDOOR_KEYS[1:], 2):
            if not self._current.get(key):
                return self._indoor_sensor(i, None)
        return await self.async_step_temperatures()

    async def async_step_indoor_1(self, user_input=None):
        return self._indoor_sensor(1, user_input)

    async def async_step_indoor_2(self, user_input=None):
        return self._indoor_sensor(2, user_input)

    async def async_step_indoor_3(self, user_input=None):
        return self._indoor_sensor(3, user_input)

    def _indoor_sensor(self, slot, user_input):
        return self._temperature_sensor(
            f"indoor_{slot}",
            INDOOR_KEYS,
            slot - 1,
            user_input,
            f"indoor_temp_weight_{slot}",
        )

    async def async_step_outdoor(self, user_input=None):
        return self._temperature_sensor("outdoor", OUTDOOR_KEYS, 0, user_input)

    async def async_step_backup_outdoor(self, user_input=None):
        return self._temperature_sensor("backup_outdoor", OUTDOOR_KEYS, 1, user_input)

    def _temperature_sensor(self, step, group, index, user_input, weight=None):
        current = self._current
        key = group[index]
        alias = NAME_KEYS[key]
        fields = {key: TEMPERATURE, alias: TEXT}
        if weight:
            fields[weight] = number(step="any")
        required = not index or not current.get(key)
        errors = {}
        if user_input is not None:
            selected = user_input.get(key)
            errors = entity_errors(
                self.hass,
                user_input,
                required=(key,) if index == 0 else (),
                optional=(key,) if index else (),
                previous=current,
            )
            if (
                selected
                and selected != current.get(key)
                and any(
                    selected == current.get(other) for other in group if other != key
                )
            ):
                errors[key] = "duplicate_sensor"
            if not selected:
                if required:
                    errors[key] = "required"
                else:
                    user_input = {**user_input, alias: ""}
            if weight:
                errors.update(self._positive_errors((weight,), user_input))
        label = source_labels(self.hass, current).get(key)
        return self._form(
            step,
            fields,
            user_input,
            required=(key,) if required else (),
            errors=errors,
            placeholders={"source": f" · {label}" if label else ""},
        )

    async def async_step_report_age(self, user_input=None):
        age = number(step="any", unit_of_measurement="min")
        fields = {INDOOR_AGE: age, OUTDOOR_AGE: age}
        return self._form(
            "report_age",
            fields,
            user_input,
            errors=self._positive_errors(fields, user_input or {}),
        )

    def _positive_errors(self, keys, values):
        current = self._current
        return {
            key: "positive_number"
            for key in keys
            if (value := values.get(key)) is not None
            and value != current.get(key)
            and value != safe_float(current.get(key))
            and (safe_float(value) or 0) <= 0
        }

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
            "zone_trend_notifications": BOOLEAN,
            "zone_fault_notifications": BOOLEAN,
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
        labels = source_labels(self.hass, self._current)
        return self.async_show_menu(
            step_id="zones",
            menu_options=tasks,
            description_placeholders={
                f"zone_{i}": f" · {label}"
                if (label := labels.get(f"zone_{i}_entity"))
                else ""
                for i in occupied
            },
        )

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
        label = source_labels(self.hass, saved).get(prefix + "entity")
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
            placeholders={
                "slot": str(self._zone),
                "source": f" · {label}" if label else "",
            },
            suggestions={"threshold": 5, "comfort_threshold": 18} if new_zone else {},
        )
