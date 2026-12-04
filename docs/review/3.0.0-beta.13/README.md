# PumpSteer 3.0.0-beta.13 review

The existing indoor temperature entity (`sensor.pumpsteer_indoor_temperature`, translation key `indoor_temperature`) now exposes configured and effective sensor weight attributes derived directly from the controller's `TemperatureInputs` snapshot. No control logic changed and no new entities were added.

## Exposed attributes on `indoor_temperature`

- `configured_sensors`: Ordered list of configured indoor entity IDs (deduplicated across slots).
- `active_sensors`: Subset of `configured_sensors` actively contributing to the current control cycle (`indoor_temperature` is available and weight > 0).
- `configured_weights`: Mapping `{entity_id: weight}` for the configured indoor slots.
- `effective_weights`: Mapping `{entity_id: weight}` normalized over the active sensors (`0.0` for inactive sensors or when all indoor sensors drop out), rounded to 4 decimal places.
- `sensors`: Ordered list of dicts `{entity_id, configured_weight, effective_weight, active}` for Jinja loops.

Individual sensor temperature readings are intentionally omitted to preserve Home Assistant entity-permission scoping from beta.12. All attributes clear to `None` when the cycle is interrupted, errored, cancelled, or unloaded.

## Example Jinja template for dynamic weight bars

```jinja2
{% set entity = 'sensor.pumpsteer_indoor_temperature' %}
{% for s in state_attr(entity, 'sensors') or [] %}
  {{ state_attr(s.entity_id, 'friendly_name') or s.entity_id }}:
  {{ (s.effective_weight * 100) | round(0) }}%
  ({{ 'active' if s.active else 'inactive' }}, cfg {{ s.configured_weight }})
{% endfor %}
```

## Local verification

- `python3 -m py_compile` passed on `temperature_inputs.py`, `sensor.py`, `settings.py`, and `tests/test_input_temperature_sensors.py`.
- `python3 scripts/check_version.py` and `python3 scripts/check_version.py --tag v3.0.0-beta.13` passed (`3.0.0-beta.13`).
- `node --test tests/test_panel.mjs`: 15/15 passed.
- Targeted offline Python tests (`test_input_temperature_sensors.py`: 25, `test_temperature_composition.py`: 16, `test_temperature_input_safety.py`: 44, `test_release_version.py`: 27): 112/112 passed via a temporary stdlib test runner (`pytest` and `ruff` are not installed on CT 208).
