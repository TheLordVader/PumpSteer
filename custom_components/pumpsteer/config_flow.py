"""Connect the three sources required for ordinary Base operation."""

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback

from .const import DOMAIN, NAME_KEYS, SHOW_PANEL_OPTION
from .options_flow import (
    SENSOR,
    TEMPERATURE,
    TEXT,
    PumpSteerOptionsFlowHandler,
    entity_errors,
)
from .temperature_inputs import INDOOR_KEYS, OUTDOOR_KEYS


class PumpSteerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up PumpSteer with no output destinations or adaptation enabled."""

    VERSION = 1
    MINOR_VERSION = 2

    async def async_step_user(self, user_input=None):
        indoor, outdoor = INDOOR_KEYS[0], OUTDOOR_KEYS[0]
        price = "electricity_price_entity"
        schema = vol.Schema(
            {
                vol.Required(indoor): TEMPERATURE,
                vol.Optional(NAME_KEYS[indoor]): TEXT,
                vol.Required(outdoor): TEMPERATURE,
                vol.Optional(NAME_KEYS[outdoor]): TEXT,
                vol.Required(price): SENSOR,
            }
        )
        errors = {}
        if user_input is not None:
            required = (indoor, outdoor, price)
            errors = entity_errors(self.hass, user_input, required=required)
            if not errors:
                options = {SHOW_PANEL_OPTION: True}
                for key in (NAME_KEYS[indoor], NAME_KEYS[outdoor]):
                    if name := (user_input.get(key) or "").strip():
                        options[key] = name
                return self.async_create_entry(
                    title="PumpSteer",
                    data={key: user_input[key] for key in required},
                    options=options,
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            last_step=True,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return PumpSteerOptionsFlowHandler()
