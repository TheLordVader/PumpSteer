"""Connect the three sources required for ordinary Base operation."""

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback

from .const import DOMAIN, SHOW_PANEL_OPTION
from .options_flow import (
    SENSOR,
    TEMPERATURE,
    PumpSteerOptionsFlowHandler,
    entity_errors,
)


class PumpSteerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up PumpSteer with no output destinations or adaptation enabled."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        fields = {
            "indoor_temp_entity": TEMPERATURE,
            "real_outdoor_entity": TEMPERATURE,
            "electricity_price_entity": SENSOR,
        }
        errors = {}
        if user_input is not None:
            errors = entity_errors(self.hass, user_input, required=fields)
            if not errors:
                return self.async_create_entry(
                    title="PumpSteer",
                    data=user_input,
                    options={SHOW_PANEL_OPTION: True},
                )
        schema = vol.Schema({vol.Required(key): field for key, field in fields.items()})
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
