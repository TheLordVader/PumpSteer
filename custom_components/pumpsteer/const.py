"""Constants for PumpSteer."""

DOMAIN = "pumpsteer"
OHMIGO_RELAY_ENTITY = "ohmigo_relay_entity"

# Control strategy selection (safe Base default vs optional HEPS + Thermal Intelligence).
CONTROL_STRATEGY_OPTION = "control_strategy"
STRATEGY_HEPS = "heps"
STRATEGY_BASE = "base"
DEFAULT_CONTROL_STRATEGY = STRATEGY_BASE
HEPS_THERMAL_COUPLING_OPTION = "heps_thermal_coupling_enabled"
HEPS_SOLAR_PLANNING_OPTION = "heps_solar_planning_enabled"
HEPS_EXTERNAL_HEAT_CONTROL_OPTION = "heps_external_heat_control_enabled"

# User-configurable economic comfort bounds (relative to target_temperature, °C).
CONF_MIN_BRAKE_PRICE = "min_brake_price"
CONF_ECO_SETBACK_C = "eco_setback_c"
CONF_MAX_COMFORT_DROP_C = "max_comfort_drop_c"
CONF_MAX_PREHEAT_RISE_C = "max_preheat_rise_c"

# Dashboard panel and savings estimate (optional, observational only).
SHOW_PANEL_OPTION = "show_panel"
SHOW_ESTIMATED_SAVINGS_OPTION = "show_estimated_savings"
SAVINGS_KWH_OPTION = "savings_kwh_per_c_hour"

# Price-notification preferences (optional; legacy defaults stay unchanged).
NOTIFICATION_LEVEL_OPTION = "notification_level"
NOTIFICATION_COOLDOWN_OPTION = "notification_cooldown_minutes"
NOTIFICATION_LEVEL_ALL = "all"
NOTIFICATION_LEVEL_BRAKING_ONLY = "braking_only"
NOTIFICATION_LEVEL_OFF = "off"
NOTIFICATION_LEVELS = frozenset(
    {NOTIFICATION_LEVEL_ALL, NOTIFICATION_LEVEL_BRAKING_ONLY, NOTIFICATION_LEVEL_OFF}
)
NOTIFICATION_COOLDOWN_CHOICES = (0, 30, 60, 120)

# Optional complementary heat-source & telemetry entities (strictly observation-only).
CONF_EXTERNAL_HEAT_SOURCES = "external_heat_sources"
EXTERNAL_HEAT_KIND_FIREPLACE = "fireplace"
EXTERNAL_HEAT_KIND_AUX_HEATPUMP = "aux_heatpump"
EXTERNAL_HEAT_KIND_OTHER = "other"
EXTERNAL_HEAT_KINDS = (
    EXTERNAL_HEAT_KIND_FIREPLACE,
    EXTERNAL_HEAT_KIND_AUX_HEATPUMP,
    EXTERNAL_HEAT_KIND_OTHER,
)

# Legacy flat keys preserved for backwards-compatible migration.
AUX_TEMP_ENTITY_1 = "aux_temp_entity_1"
AUX_TEMP_ENTITY_2 = "aux_temp_entity_2"
AUX_HEAT_POWER_ENTITY = "aux_heat_power_entity"
AUX_HEAT_CLIMATE_ENTITY = "aux_heat_climate_entity"
AUX_HEAT_STATUS_ENTITY = "aux_heat_status_entity"
SOLAR_RADIATION_ENTITY = "solar_radiation_entity"
HEATPUMP_POWER_ENTITY = "heatpump_power_entity"
EXTERNAL_HEAT_KEYS = (
    AUX_TEMP_ENTITY_1,
    AUX_TEMP_ENTITY_2,
    AUX_HEAT_POWER_ENTITY,
    AUX_HEAT_CLIMATE_ENTITY,
    AUX_HEAT_STATUS_ENTITY,
    SOLAR_RADIATION_ENTITY,
    HEATPUMP_POWER_ENTITY,
)

# Display options belong to sensor slots and are excluded from control settings.
NAME_KEYS = {
    "indoor_temp_entity": "indoor_temp_name_1",
    "indoor_temp_entity_2": "indoor_temp_name_2",
    "indoor_temp_entity_3": "indoor_temp_name_3",
    "real_outdoor_entity": "outdoor_temp_name_1",
    "outdoor_temp_entity_2": "outdoor_temp_name_2",
    **{f"zone_{i}_entity": f"zone_{i}_name" for i in range(1, 5)},
}
NAME_OPTIONS = frozenset(NAME_KEYS.values())
