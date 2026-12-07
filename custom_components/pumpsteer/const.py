"""Constants for PumpSteer."""

DOMAIN = "pumpsteer"
OHMIGO_RELAY_ENTITY = "ohmigo_relay_entity"

# Control strategy selection (HEPS-v4 default vs legacy Base reference).
CONTROL_STRATEGY_OPTION = "control_strategy"
STRATEGY_HEPS = "heps"
STRATEGY_BASE = "base"
DEFAULT_CONTROL_STRATEGY = STRATEGY_HEPS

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
