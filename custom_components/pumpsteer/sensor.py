import asyncio
import hashlib
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

import homeassistant.util.dt as dt_util
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.typing import StateType

from . import response_monitor
from .adaptive import RecoveryExperience, bounded_price_signal, cheaper_window
from .heatpump_advice import ROLES, PumpInputs, advice, read_observations
from .extra_zones import ExtraZones, zone_notification_message, zone_restore_data
from .preheat_experience import PreheatExperience
from .external_heat import (
    AuxApplianceReading,
    ExternalHeatState,
    ExternalHeatTracker,
    NEUTRAL_EXTERNAL_HEAT_STATE,
    RoomSourceReading,
    normalize_external_heat_sources,
)
from .temperature_inputs import (
    INDOOR_KEYS,
    INDOOR_WEIGHT_KEYS,
    OUTDOOR_KEYS,
    read_inputs,
    report_cutoff,
)
from .thermal_model import SOLAR_DOWNWEIGHT_WM2, ThermalModel, VALIDATION_BASIS

from .const import (
    CONF_EXTERNAL_HEAT_SOURCES,
    CONTROL_STRATEGY_OPTION,
    DEFAULT_CONTROL_STRATEGY,
    EXTERNAL_HEAT_KEYS,
    HEATPUMP_POWER_ENTITY,
    HEPS_EXTERNAL_HEAT_CONTROL_OPTION,
    HEPS_SOLAR_PLANNING_OPTION,
    HEPS_THERMAL_COUPLING_OPTION,
    NAME_OPTIONS,
    NOTIFICATION_COOLDOWN_OPTION,
    NOTIFICATION_LEVEL_OPTION,
    SAVINGS_KWH_OPTION,
    SHOW_ESTIMATED_SAVINGS_OPTION,
    SHOW_PANEL_OPTION,
    SOLAR_RADIATION_ENTITY,
    STRATEGY_BASE,
    STRATEGY_HEPS,
)
from .control import PIController
from .control_ramps import (
    BRAKE_RAMP_MAX_DT_SECONDS as _BRAKE_RAMP_MAX_DT_SECONDS,
    HEPS_SLEW_MAX_DT_SECONDS as _HEPS_SLEW_MAX_DT_SECONDS,
    PREHEAT_RAMP_MAX_DT_SECONDS as _PREHEAT_RAMP_MAX_DT_SECONDS,
    brake_ramp_step,
    preheat_ramp_step,
    slew_rate_step,
)
from .price_planner import (
    HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2,
    HEPS_ETA_COP,
    PriceInterval,
    blocks_overlap,
    build_heps_price_plan,
    effective_window_solar_wm2,
    estimate_solar_wm2,
    plan_heps_step,
)
from .electricity_price import (
    PRICE_EXPENSIVE,
    PRICE_NORMAL,
    async_get_price_thresholds,
    classify_price_list,
    filter_short_peaks,
    price_cache_refresh_due,
    price_cache_transition,
)
from .holiday import async_update_holiday
from .notify import notification_action
from .ohmigo import (
    _MODBUS_DEFAULT_INTERVAL_MINUTES,
    adaptive_output_ready,
    async_push_ohmigo,
    ohmigo_setpoint,
    declared_receiver,
    restore_receiver,
    uses_tenths,
    watch_receiver,
    receiver_diagnostics,
    output_destinations,
    output_receipts,
)
from .pump_log import log_event, log_mode_change
from .savings import (
    DEFAULT_KWH_PER_C_HOUR,
    SavingsSample,
    price_scale_to_currency,
    savings_signal,
)
from .source_names import source_labels
from .settings import (
    OHMIGO_DEFAULT_INTERVAL_MINUTES,
    BRAKE_DELTA_C,
    BRAKE_HOLD_MINUTES,
    COMFORT_FLOOR_BY_AGGRESSIVENESS,
    DEFAULT_AGGRESSIVENESS,
    DEFAULT_HOUSE_INERTIA,
    DEFAULT_SUMMER_THRESHOLD,
    DEFAULT_TARGET_TEMP,
    HOLIDAY_TEMP,
    MAX_FAKE_TEMP,
    signal_limit,
    MIN_FAKE_TEMP,
    PEAK_FILTER_MIN_DURATION_MINUTES,
    PID_INTEGRAL_CLAMP,
    PID_KD,
    PID_KI,
    PID_KP,
    PID_OUTPUT_CLAMP,
    PRECOOL_LOOKAHEAD,
    PRECOOL_MARGIN,
    PREHEAT_BOOST_C,
    PREHEAT_HEADROOM_BY_AGGRESSIVENESS,
    PREHEAT_ON_MISSING_FORECAST,
    PRICE_LOOKAHEAD_HOURS,
    RAMP_OUT_FACTOR,
    RAMP_MAX_MINUTES,
    RAMP_MIN_MINUTES,
    RAMP_SCALE,
)
from .utils import (
    temperature_report_time,
    TEMPERATURE_TIME,
    compute_price_slot_index,
    detect_price_interval_minutes,
    get_attr,
    get_state,
    get_version,
    safe_float,
)

_LOGGER = logging.getLogger(__name__)

DOMAIN = "pumpsteer"
SAFE_MODE_STATE_HOLD_SECONDS = 1800.0
SW_VERSION = get_version()

# Operating modes.
MODE_SUMMER = "summer_mode"
MODE_PRECOOL = "precool"
MODE_PREHEAT = "preheating"
MODE_PREBRAKE = "pre_braking"
MODE_BRAKING = "braking"
MODE_BRAKE_HOLD = "brake_hold"
MODE_PI = "normal"
MODE_HOLIDAY = "holiday"
MODE_ERROR = "error"
MODE_SAFE = "safe_mode"

_RESTORE_BRAKE_RAMP = "brake_ramp"
_RESTORE_BRAKE_LAST_T = "brake_last_t"
_RESTORE_BRAKE_LAST_EXPENSIVE_T = "brake_last_expensive_t"
_RESTORE_WAS_BRAKING = "was_braking_last_cycle"
_RESTORE_LAST_CONTROL_T = "last_control_t"
_RESTORE_ONLY_THERMAL_KEYS = frozenset(
    {
        "external_heat_profiles_json",
        "thermal_clean_sessions_json",
        "thermal_oos_errors_json",
    }
)


class PumpSteerSensor(RestoreEntity):
    """
    PumpSteer heat pump controller.

    State machine:
        safe_mode    -> required temperature/price input missing or invalid
        summer_mode  -> outdoor >= summer_threshold, passthrough
        precool      -> forecast shows warm period coming, raise fake temp
        preheating   -> expensive period coming, bounded forecast-driven boost
        pre_braking  -> expensive period imminent, price-only brake ramp
        braking      -> expensive period active, PI integral frozen
        brake_hold   -> short gap before another expensive period, factor held
        holiday      -> lower target, otherwise same PI/price logic
        normal       -> PI regulates fake temp toward target
    """

    _attr_has_entity_name = True
    _attr_translation_key = "control_temperature"
    # Display-only / per-source diagnostic blobs; keep out of the recorder database.
    _unrecorded_attributes = frozenset(
        {
            "thermal_shadow",
            "price_plan",
            "extra_temperature_zones",
            "external_heat_sensor_health",
            "external_heat_source_activity",
            "external_heat_source_basis",
            "external_heat_source_duration_minutes",
        }
    )

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry):
        self.hass = hass
        self._config_entry = config_entry
        self._options_snapshot = self._entry_options()
        self._zone_diagnostics = {}
        self._zone_restore = {}
        self._zone_started_at = None
        self._zone_entities = frozenset()
        self._zone_unsubscribe = None
        self._zone_alarm_cancel = None
        self._state: Optional[float] = None
        self._attributes: Dict[str, Any] = {}
        self._experience = PreheatExperience()
        self._recovery = RecoveryExperience()
        self._pending_recovery = None
        self._recovery_snapshot = None
        self._pending_experience = None
        self._experience_snapshot = None
        self._adaptive_inputs = None
        self._adaptive_transport_ok = False
        self._confirmed_output_destinations = {}
        self._advice_config = None
        self._advice_since = None
        # Only live, qualified inputs; never populated from restored attributes.
        self._input_temperatures: Dict[str, Optional[float]] = {}
        self._input_temperature_attributes: Dict[str, Optional[Dict[str, Any]]] = {}
        self._input_temperature_signal = (
            f"{DOMAIN}_{config_entry.entry_id}_input_temperatures"
        )
        self._ohmigo_last_push = None
        self._ohmigo_safe_sent = False
        self._ohmigo_provisional = None
        self._temperature_reported_after: Optional[datetime] = None
        self._remove_start_listener = None
        self._temperature_unloaded = False
        self._temperature_cycle = None
        self._recovering_primary: Optional[str] = None
        self._update_in_progress = False
        self._options_update_pending = False

        self._pi = PIController()
        self._pi_precool_paused: bool = False
        self._thermal_model = ThermalModel()
        self._external_heat = ExternalHeatTracker()
        self._last_external_heat_state: Optional[ExternalHeatState] = None
        self._external_heat_sources_cache: Optional[
            Tuple[Tuple[Any, ...], List[Dict[str, Any]]]
        ] = None
        self._heps_plan_cache_key: Optional[Any] = None
        self._heps_plan_cache_val: Optional[List[Tuple[datetime, Dict[str, Any]]]] = (
            None
        )
        self._heps_plan_computed_at: Optional[datetime] = None
        self._heps_plan_cached: bool = False
        # Thermal Learning is observational and cannot change control output.
        self._thermal_learning_active: bool = False
        self._thermal_learning_reason: str = "not_evaluated"
        self._last_outlook: Optional[Any] = None
        from .forecast import WeatherCache

        self._weather_cache = WeatherCache()
        self._last_forecast_points: List[Any] = []
        self._last_pi_result = None

        self._brake_ramp: float = 0.0
        self._preheat_ramp: float = 0.0
        self._preheat_last_t: Optional[datetime] = None
        self._brake_last_t: Optional[datetime] = None
        self._brake_last_expensive_t: Optional[datetime] = None
        self._heps_applied: float = 0.0
        self._heps_actively_braking: bool = False
        self._heps_last_t: Optional[datetime] = None
        self._heps_intervals: List[PriceInterval] = []
        self._heps_preheat_block_start: Optional[datetime] = None
        self._heps_preheat_block_end: Optional[datetime] = None
        self._heps_preheat_used_minutes: float = 0.0
        self._heps_preheat_budget_last_t: Optional[datetime] = None
        self._heps_had_preheat: bool = False
        self._heps_savings_reference_price: Optional[float] = None
        self._heps_savings_shift_efficiency: float = HEPS_ETA_COP
        self._heps_last_preheat_block_price: Optional[float] = None
        self._heps_last_preheat_shift_efficiency: float = HEPS_ETA_COP
        self._control_strategy: str = self._control_strategy_mode(self._cfg())

        # Track whether the previous control cycle had active braking.
        # Used to trigger a thermal-model fit only when a brake phase has ended.
        self._was_braking_last_cycle: bool = False
        self._last_control_t: Optional[datetime] = None
        self._control_memory = {}
        self._resume_from = None
        self._controller_held = False
        self._restored_ramp_pending = False
        self._ramp_in_minutes: float = 15.0
        self._ramp_out_minutes: float = 15.0

        self._last_price_categories: List[str] = []
        self._p30: float = 0.0
        self._p80: float = 0.0
        self._current_price: Optional[float] = None
        self._current_price_unit: Optional[str] = None
        # Display/estimation only; never read by control decisions.
        self._price_reference: Optional[float] = None
        self._price_plan: List[Dict[str, Any]] = []

        # Cache price thresholds once per calendar day per entity.
        # Recomputing every hour caused mid-slot reclassification: P80 could
        # shift just enough to flip an ongoing expensive slot to normal,
        # releasing the brake unexpectedly. Caching per day means thresholds
        # are stable throughout the day and only refresh when new price data
        # arrives at midnight.
        self._price_thresholds_cached_date: Optional[str] = None  # "YYYY-MM-DD"
        self._price_thresholds_entity_id: Optional[str] = None
        self._cached_p30: float = 0.0
        self._cached_p80: float = 0.0

        # Track previous aggressiveness to detect transition into aggressiveness=0.
        # The PI reset should happen once on entry, not on every cycle.
        self._prev_aggressiveness: Optional[int] = None
        self._prev_mode: Optional[str] = None
        self._bridge_short_dip_active: bool = False

        # Store the remove callback returned by add_update_listener so it can
        # be cleaned up on unload.
        self._remove_update_listener = None

        self._attr_unique_id = config_entry.entry_id
        # Keep the legacy default ID used by notifications before registration.
        # HA still resolves existing (including user-renamed) entities by unique_id.
        self.entity_id = "sensor.pumpsteer"
        self._forecast_available_last: Optional[bool] = None
        self._safe_mode_warned: bool = False
        self._helper_fallback_issues: Dict[str, Optional[str]] = {
            "target_temperature": None,
            "summer_threshold": None,
            "aggressiveness": None,
            "house_inertia": None,
        }
        self._price_issue: Optional[str] = None
        self._attr_unit_of_measurement = "°C"
        self._attr_device_class = "temperature"
        self._attr_state_class = "measurement"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, config_entry.entry_id)},
            name="PumpSteer",
            manufacturer="PumpSteer",
            model="Heat Pump Controller",
            sw_version=SW_VERSION,
        )

    @property
    def unique_id(self) -> str:
        return self._attr_unique_id

    @property
    def state(self) -> StateType:
        return self._state

    @property
    def extra_state_attributes(self) -> dict:
        attrs = dict(self._attributes)
        if report := getattr(self, "_response_summary", None):
            attrs["power_response"] = report
        if entity := self._cfg().get("ohmigo_entity"):
            attrs["ohmigo_resolution"] = receiver_diagnostics(
                self.hass, self._config_entry, entity
            )
        if self._zone_diagnostics:
            attrs["extra_temperature_zones"] = self._zone_diagnostics
        if self._temperature_cycle is not None and self._input_temperatures:
            attrs["temperature_sources"] = self._temperature_cycle.coverage
        if (
            self._experience.context is not None
            and self._cfg().get("adaptive_control_enabled") is True
        ):
            recoveries = self._recovery.history
            pi_hours = self._experience.hours
            attrs["adaptive_learning"] = {
                "pi_hours": len(pi_hours),
                "pi_change_c_per_hour": (
                    round(median(hour.change for hour in pi_hours), 3)
                    if pi_hours
                    else None
                ),
                "recoveries": len(recoveries),
                "recovery_shortfall_pct": (
                    round(100 * median(value for _, value in recoveries))
                    if recoveries
                    else None
                ),
            }
        return attrs

    @property
    def unit_of_measurement(self) -> str:
        return self._attr_unit_of_measurement

    @property
    def device_class(self) -> str:
        return self._attr_device_class

    @property
    def icon(self) -> str:
        return "mdi:thermostat-box"

    @property
    def available(self) -> bool:
        return self._state is not None

    @property
    def should_poll(self) -> bool:
        return True

    def _thermal_restore_attributes(self):
        model = self._thermal_model
        return {
            "thermal_k_restore": model.k,
            "thermal_k_valid": model.is_valid,
            "thermal_k_samples": model.sample_count,
            "thermal_fit_rmse_c_per_hour": model.fit_rmse,
            "thermal_learning_sessions": model.learning_sessions,
            "thermal_validated_sessions": model.validated_sessions,
            "thermal_validation_basis": VALIDATION_BASIS,
            "thermal_validation_drop_count": model.validation_drop_count,
            "thermal_validation_mean_drop_c": model.validation_mean_drop,
            "thermal_prediction_mae_c": model.prediction_mae,
            "thermal_clean_sessions_json": json.dumps(model.export_clean_sessions()),
            "thermal_oos_errors_json": json.dumps(model.export_oos_errors()),
            "thermal_external_heat_rejections": model.external_heat_rejections,
            "thermal_last_session_status": model.last_session_status,
            "thermal_last_prediction_error_c": model.last_prediction_error,
            "thermal_last_session_duration_minutes": model.last_session_duration_minutes,
            "thermal_last_session_actual_drop_c": model.last_session_actual_drop,
            "thermal_last_session_predicted_drop_c": model.last_session_predicted_drop,
            "external_heat_profiles_json": json.dumps(
                self._external_heat.export_profiles()
            ),
        }

    @property
    def extra_restore_state_data(self):
        """Persist brake ramp state across restarts."""
        from homeassistant.helpers.restore_state import ExtraStoredData

        # Immutable, size-limited JSON prepared after a completed output cycle.
        # HA may request its Base snapshot even while adaptation is disabled.
        experience = self._recovery_snapshot
        preheat_experience = self._experience_snapshot
        last_control = self._resume_from or self._last_control_t
        memory = self._control_memory.copy()
        thermal = self._thermal_restore_attributes()
        thermal["braking_samples"] = self._thermal_model.export_braking_samples()
        thermal["room_observations_v1"] = self._external_heat.export_observations()
        try:
            shadow = self._thermal_model.shadow_state()
        except Exception:
            _LOGGER.exception("Could not save thermal shadow diagnostics")
            shadow = None
        zones = zone_restore_data(self._zone_diagnostics or self._zone_restore)

        receiver = declared_receiver(self.hass, self._config_entry)
        budget = {}
        if (
            self._heps_preheat_used_minutes > 0
            and self._heps_preheat_block_start
            and self._heps_preheat_block_end
        ):
            budget = {
                "heps_peak_start": self._heps_preheat_block_start.isoformat(),
                "heps_peak_end": self._heps_preheat_block_end.isoformat(),
                "heps_used_minutes": self._heps_preheat_used_minutes,
            }

        class _BrakeData(ExtraStoredData):
            def __init__(
                self,
                brake_ramp,
                brake_last_t,
                brake_last_expensive_t,
                was_braking,
            ):
                self.brake_ramp = brake_ramp
                self.brake_last_t = brake_last_t
                self.brake_last_expensive_t = brake_last_expensive_t
                self.was_braking = was_braking

            def as_dict(self):
                return {
                    **(
                        {"adaptive_recovery_json": experience}
                        if experience is not None
                        else {}
                    ),
                    **(
                        {"adaptive_experience_json": preheat_experience}
                        if preheat_experience is not None
                        else {}
                    ),
                    **({"extra_temperature_zones": zones} if zones else {}),
                    _RESTORE_LAST_CONTROL_T: last_control.isoformat()
                    if last_control
                    else None,
                    **({"declared_receiver": receiver} if receiver else {}),
                    **budget,
                    **memory,
                    "thermal_shadow": shadow,
                    "thermal_model": thermal,
                    _RESTORE_WAS_BRAKING: self.was_braking,
                    _RESTORE_BRAKE_RAMP: self.brake_ramp,
                    _RESTORE_BRAKE_LAST_T: (
                        self.brake_last_t.isoformat() if self.brake_last_t else None
                    ),
                    _RESTORE_BRAKE_LAST_EXPENSIVE_T: (
                        self.brake_last_expensive_t.isoformat()
                        if self.brake_last_expensive_t
                        else None
                    ),
                }

        return _BrakeData(
            self._brake_ramp,
            self._brake_last_t,
            self._brake_last_expensive_t,
            self._was_braking_last_cycle,
        )

    async def async_added_to_hass(self) -> None:
        now = dt_util.now()
        self._temperature_reported_after = None if self.hass.is_running else now
        self._temperature_unloaded = False
        self._zone_started_at = now
        await super().async_added_to_hass()

        self._remove_update_listener = self._config_entry.add_update_listener(
            self.async_options_update_listener
        )

        # Restore basic state (fake temp + attributes).
        try:
            last = await self.async_get_last_state()
        except Exception:
            _LOGGER.warning("Unable to read previous entity state", exc_info=True)
            last = None
        if last is not None:
            # 3.1 and 3.2 used identical entry schemas with different defaults.
            # Only the controller's recorded strategy establishes implicit HEPS.
            if (
                CONTROL_STRATEGY_OPTION not in self._entry_options()
                and last.attributes.get(CONTROL_STRATEGY_OPTION) == STRATEGY_HEPS
            ):
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    options={
                        **self._config_entry.options,
                        CONTROL_STRATEGY_OPTION: STRATEGY_HEPS,
                    },
                )
                self._options_snapshot = self._entry_options()
                self._control_strategy = STRATEGY_HEPS
            self._zone_restore = last.attributes.get("extra_temperature_zones", {})
            restored = safe_float(last.state)
            if restored is not None and (
                last.attributes.get("mode") in (MODE_SUMMER, MODE_SAFE)
                or restored <= signal_limit(self._cfg())
            ):
                self._state = restored
                self._attributes = {
                    key: value
                    for key, value in last.attributes.items()
                    if key
                    not in (
                        "ohmigo_resolution",
                        "thermal_shadow",
                        "power_response",
                        "temperature_sources",
                        "friendly_name",
                        "heatpump_advice",
                        "extra_temperature_zones",
                    )
                    and not key.startswith(("experience_", "adaptive_"))
                }

        # Restore brake ramp state so braking survives HA restarts.
        try:
            extra = await self.async_get_last_extra_data()
            data = extra.as_dict() if extra is not None else {}
        except Exception:
            _LOGGER.warning("Base starting without saved ramp data", exc_info=True)
            data = {}
        if isinstance(data, dict) and data:
            restore_receiver(
                self.hass, self._config_entry, data.get("declared_receiver")
            )
            # Older timestamps also record pre-brake/precool requests, so they
            # cannot prove that an expensive braking phase actually occurred.
            self._was_braking_last_cycle = data.get(_RESTORE_WAS_BRAKING) is True
            self._brake_ramp = safe_float(data.get(_RESTORE_BRAKE_RAMP), 0, 1) or 0.0

            def saved_time(key):
                try:
                    value = datetime.fromisoformat(data[key])
                    return value if value.utcoffset() is not None else None
                except (KeyError, ValueError, TypeError, OverflowError):
                    return None

            self._brake_last_t = saved_time(_RESTORE_BRAKE_LAST_T)
            self._brake_last_expensive_t = saved_time(_RESTORE_BRAKE_LAST_EXPENSIVE_T)
            self._last_control_t = (
                saved_time(_RESTORE_LAST_CONTROL_T)
                if _RESTORE_LAST_CONTROL_T in data
                else self._brake_last_t
            )
            if (
                "control_basis" in data
                and _RESTORE_LAST_CONTROL_T in data
                and self._last_control_t
                and self._last_control_t.timestamp() <= now.timestamp()
            ):
                self._control_memory = {
                    key: data.get(key)
                    for key in (
                        "control_basis",
                        "pi_integral",
                        "preheat_ramp",
                        "heps_brake",
                        "heps_block",
                    )
                }
                self._resume_from = self._last_control_t
            # Restore only spent time. A fresh price plan must qualify any new
            # output. Never charge the downtime or resume a previous command.
            if self._control_strategy == STRATEGY_HEPS:
                start = saved_time("heps_peak_start")
                end = saved_time("heps_peak_end")
                used = safe_float(data.get("heps_used_minutes"), 0)
                if start and end and start < end and now < end and used:
                    self._heps_preheat_block_start = start
                    self._heps_preheat_block_end = end
                    self._heps_preheat_used_minutes = used
            self._controller_held = True
            self._restored_ramp_pending = self._control_strategy == STRATEGY_BASE and (
                self._brake_ramp > 0 or self._was_braking_last_cycle
            )
            thermal = data.get("thermal_model")
            if isinstance(thermal, dict):
                self._attributes.update(
                    {
                        key: thermal[key]
                        for key in self._thermal_restore_attributes()
                        if key in thermal and key not in _RESTORE_ONLY_THERMAL_KEYS
                    }
                )
            try:
                self._thermal_model.restore_shadow(data.get("thermal_shadow"))
            except Exception:
                _LOGGER.exception("Could not restore thermal shadow diagnostics")
            snapshot = data.get("adaptive_recovery_json")
            if type(snapshot) is str and len(snapshot) <= 1024:
                self._recovery_snapshot = snapshot
                self._pending_recovery = snapshot
            else:
                self._pending_recovery = data.get("adaptive_recovery_v1")
            exp_snapshot = data.get("adaptive_experience_json")
            if type(exp_snapshot) is str and len(exp_snapshot) <= 4096:
                self._experience_snapshot = exp_snapshot
                self._pending_experience = exp_snapshot

            if "extra_temperature_zones" in data:
                self._zone_restore = data["extra_temperature_zones"]
        self._zone_restore = zone_restore_data(self._zone_restore)
        _LOGGER.debug(
            "PumpSteer restored brake state: ramp=%.3f last_t=%s last_exp=%s",
            self._brake_ramp,
            self._brake_last_t,
            self._brake_last_expensive_t,
        )

        thermal_data = (
            data.get("thermal_model")
            if isinstance(data, dict) and isinstance(data.get("thermal_model"), dict)
            else {}
        )
        self._thermal_model.restore_braking_samples(thermal_data.get("braking_samples"))
        saved_k = safe_float(
            thermal_data.get(
                "thermal_k_restore",
                self._attributes.get(
                    "thermal_k_restore", self._attributes.get("thermal_k")
                ),
            )
        )
        try:
            legacy_ext = self._attributes.pop("external_heat_profiles_json", None)
            raw_ext = thermal_data.get("external_heat_profiles_json") or legacy_ext
            if isinstance(raw_ext, str) and raw_ext:
                self._external_heat.restore_profiles(json.loads(raw_ext))
        except Exception:
            self._external_heat = ExternalHeatTracker()
            _LOGGER.warning(
                "Discarded unreadable external heat profiles", exc_info=True
            )

        self._external_heat.restore_observations(
            thermal_data.get("room_observations_v1"), now
        )
        if not self._resume_from:
            self._external_heat.discard_pending_references()

        try:
            legacy_clean = self._attributes.pop("thermal_clean_sessions_json", None)
            raw_clean = thermal_data.get("thermal_clean_sessions_json") or legacy_clean
            clean_sessions = (
                json.loads(raw_clean)
                if isinstance(raw_clean, str) and raw_clean
                else None
            )
        except Exception:
            clean_sessions = None

        try:
            raw_oos = thermal_data.get("thermal_oos_errors_json")
            oos_errors = (
                json.loads(raw_oos) if isinstance(raw_oos, str) and raw_oos else None
            )
        except Exception:
            oos_errors = None

        has_k = saved_k is not None and self._attributes.get("thermal_k_valid") is True
        has_diag = bool(
            clean_sessions
            or oos_errors
            or self._attributes.get("thermal_external_heat_rejections")
            or self._attributes.get("thermal_learning_sessions")
            or self._attributes.get("thermal_last_session_status")
        )
        if has_k or has_diag:
            try:
                if has_k and saved_k is not None:
                    self._thermal_model.restore_k(saved_k)
                self._thermal_model.restore_diagnostics(
                    sample_count=self._attributes.get("thermal_k_samples", 0),
                    fit_rmse=self._attributes.get("thermal_fit_rmse_c_per_hour"),
                    learning_sessions=self._attributes.get(
                        "thermal_learning_sessions", 0
                    ),
                    validated_sessions=self._attributes.get(
                        "thermal_validated_sessions", 0
                    ),
                    prediction_mae=self._attributes.get("thermal_prediction_mae_c"),
                    validation_drop_count=self._attributes.get(
                        "thermal_validation_drop_count"
                    ),
                    validation_mean_drop=self._attributes.get(
                        "thermal_validation_mean_drop_c"
                    ),
                    validation_basis=self._attributes.get("thermal_validation_basis"),
                    last_prediction_error=self._attributes.get(
                        "thermal_last_prediction_error_c"
                    ),
                    last_session_duration_minutes=self._attributes.get(
                        "thermal_last_session_duration_minutes"
                    ),
                    last_session_actual_drop=self._attributes.get(
                        "thermal_last_session_actual_drop_c"
                    ),
                    last_session_predicted_drop=self._attributes.get(
                        "thermal_last_session_predicted_drop_c"
                    ),
                    clean_sessions=clean_sessions,
                    oos_errors=oos_errors,
                    external_heat_rejections=self._attributes.get(
                        "thermal_external_heat_rejections", 0
                    ),
                    last_session_status=self._attributes.get(
                        "thermal_last_session_status"
                    ),
                )
            except Exception:
                self._thermal_model = ThermalModel()
                _LOGGER.warning("Discarded unreadable thermal history", exc_info=True)

        # Wait until Home Assistant is fully started before the first real update.
        # If HA is already running (for example on reload), update immediately.
        if self.hass.is_running:
            await self.async_update()
            self.async_write_ha_state()
        else:
            self._remove_start_listener = self.hass.bus.async_listen_once(
                "homeassistant_started", self._handle_ha_started
            )

    async def async_will_remove_from_hass(self) -> None:
        """Cancel options update listener on unload."""
        self._temperature_unloaded = True
        self._weather_cache.clear()
        response_monitor.detach(self)
        self._watch_zone_entities(frozenset())
        self._schedule_zone_alarm(None, dt_util.now())
        self._temperature_cycle = None
        self._recovering_primary = None
        pending = list(getattr(self, "_zone_notify_tasks", {}).values())
        for _, task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*(task for _, task in pending), return_exceptions=True)
        self._experience = PreheatExperience()
        self._clear_input_temperatures()
        async_dispatcher_send(self.hass, self._input_temperature_signal)
        if self._remove_start_listener is not None:
            self._remove_start_listener()
            self._remove_start_listener = None
        if self._remove_update_listener is not None:
            self._remove_update_listener()
            self._remove_update_listener = None
        await super().async_will_remove_from_hass()

    async def async_options_update_listener(
        self, hass: HomeAssistant, entry: ConfigEntry
    ) -> None:
        """Handle updated options."""
        self._config_entry = entry
        previous, self._options_snapshot = self._options_snapshot, self._entry_options()
        if previous.get("weather_entity") != self._options_snapshot.get(
            "weather_entity"
        ):
            self._weather_cache.clear()
        if previous == self._options_snapshot:
            return
        # HA can run the sensor listener before the integration listener.
        # Bind the new receiver before this callback can dispatch a write.
        if previous.get("ohmigo_entity") != self._options_snapshot.get("ohmigo_entity"):
            watch_receiver(hass, entry)
        self._external_heat_sources_cache = None
        self._heps_plan_cache_key = None
        if bool(previous.get(HEPS_EXTERNAL_HEAT_CONTROL_OPTION)) != bool(
            self._options_snapshot.get(HEPS_EXTERNAL_HEAT_CONTROL_OPTION)
        ):
            self._external_heat.interrupt_replacement()
        if self._control_options(previous) == self._cfg():
            if not self._temperature_unloaded and getattr(
                self.hass, "is_running", True
            ):
                self._observe_zones()
                if getattr(self, "platform", None) is not None:
                    self.async_write_ha_state()
            return
        self._handle_strategy_transition(
            self._control_strategy_mode(self._options_snapshot), dt_util.now()
        )
        self._adaptive_transport_ok = False
        destinations = output_destinations(self._options_snapshot)
        self._confirmed_output_destinations = {
            path: target
            for path, target in self._confirmed_output_destinations.items()
            if destinations.get(path) == target
        }
        if self._learning_options(previous) != self._learning_options(
            self._options_snapshot
        ):
            self._pending_recovery = None
            self._recovery_snapshot = None
            self._recovery = RecoveryExperience()
            self._pending_experience = None
            self._experience_snapshot = None
            self._experience = PreheatExperience()
        else:
            self._recovery.interrupt()
            if self._water_telemetry_options(previous) != self._water_telemetry_options(
                self._options_snapshot
            ):
                self._pending_experience = None
                self._experience_snapshot = None
                self._experience = PreheatExperience()
            else:
                self._experience.start = None
        if self._update_in_progress:
            self._options_update_pending = True
            return
        await self.async_update()

    async def _handle_ha_started(self, event) -> None:
        """Run when HA is fully started and entities are ready."""
        self._remove_start_listener = None
        now = dt_util.now()
        fired = getattr(event, "time_fired", None)
        # Producers may report after the event but before this coroutine runs.
        self._temperature_reported_after = (
            fired
            if isinstance(fired, datetime)
            and fired.utcoffset() is not None
            and fired <= now
            else now
        )
        self._zone_started_at = self._temperature_reported_after
        await self.async_update()
        self.async_write_ha_state()

    def _temperature_cutoff(self, cfg=None, *, outdoor=False) -> Optional[datetime]:
        """Qualify source reports by their age and the current HA lifecycle."""
        cfg = self._cfg() if cfg is None else cfg
        return report_cutoff(
            cfg, dt_util.now(), self._temperature_reported_after, outdoor=outdoor
        )

    def _entry_options(self):
        return {**self._config_entry.data, **self._config_entry.options}

    @staticmethod
    def _control_options(options):
        # Display, notifications and accounting do not change a heating decision.
        passive = {
            SHOW_PANEL_OPTION,
            SHOW_ESTIMATED_SAVINGS_OPTION,
            SAVINGS_KWH_OPTION,
            NOTIFICATION_LEVEL_OPTION,
            NOTIFICATION_COOLDOWN_OPTION,
            "notify_service",
        }
        control = {
            key: value
            for key, value in options.items()
            if key not in passive
            and key not in NAME_OPTIONS
            and not key.startswith("zone_")
        }
        # A change to passive filtering must not interrupt active learning
        # or requalify control inputs. Leave the persisted mapping intact.
        roles = control.get("heatpump_observations")
        if isinstance(roles, dict):
            active = {k: v for k, v in roles.items() if k != "run_prerequisite"}
            if active:
                control["heatpump_observations"] = active
            else:
                control.pop("heatpump_observations")
        return control

    def _cfg(self) -> Dict[str, Any]:
        return self._control_options(self._entry_options())

    @staticmethod
    def _learning_options(options: Dict[str, Any]) -> Dict[str, Any]:
        keys = (
            *INDOOR_KEYS,
            *INDOOR_WEIGHT_KEYS,
            OUTDOOR_KEYS[0],
            "ohmigo_entity",
            "modbus_service",
            "modbus_payload_template",
            "target_temperature",
            "aggressiveness",
            "house_inertia",
            "brake_delta_c",
            "legacy_brake_delta_c",
            "pid_kp",
            "pid_ki",
            "pid_kd",
            "pid_integral_clamp",
            "pid_output_clamp",
        )
        return {key: options[key] for key in keys if key in options}

    @staticmethod
    def _water_telemetry_options(
        options: Dict[str, Any],
    ) -> tuple[Optional[str], Optional[str]]:
        roles = options.get("heatpump_observations")
        if not isinstance(roles, dict):
            return (None, None)
        return (roles.get("supply"), roles.get("return"))

    def _learning_contexts(
        self,
        cfg: Dict[str, Any],
        inertia: float,
        target: float,
        level: int,
        inputs: Any,
    ) -> tuple[str, str]:
        recovery_payload = [
            list(inputs.indoor_configured_weights),
            cfg.get("real_outdoor_entity"),
            output_destinations(cfg),
            round(float(target), 3),
            int(level),
            round(float(inertia), 3),
            round(
                float(
                    cfg.get(
                        "brake_delta_c",
                        cfg.get("legacy_brake_delta_c", BRAKE_DELTA_C),
                    )
                ),
                3,
            ),
            [
                float(cfg.get("pid_kp", PID_KP)),
                float(cfg.get("pid_ki", PID_KI)),
                float(cfg.get("pid_kd", PID_KD)),
                float(cfg.get("pid_integral_clamp", PID_INTEGRAL_CLAMP)),
                float(cfg.get("pid_output_clamp", PID_OUTPUT_CLAMP)),
            ],
        ]
        recovery_context = hashlib.sha256(
            json.dumps(recovery_payload, sort_keys=True).encode()
        ).hexdigest()
        experience_context = hashlib.sha256(
            json.dumps(
                [recovery_payload, list(self._water_telemetry_options(cfg))],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return recovery_context, experience_context

    def _read_entity(
        self,
        entity_id: str,
        default: Optional[float] = None,
    ) -> Optional[float]:
        return safe_float(get_state(self.hass, entity_id)) if entity_id else default

    def _number_entity_id(self, key: str) -> Optional[str]:
        """Look up entity_id for a PumpSteer NumberEntity by its unique_id."""
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(self.hass)
        return registry.async_get_entity_id(
            "number", DOMAIN, f"{self._config_entry.entry_id}_{key}"
        )

    def _preheat_enabled(self, cfg: Dict[str, Any]) -> bool:
        """Return True if preheat boost is enabled via UI switch or options fallback."""
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "switch", DOMAIN, f"{self._config_entry.entry_id}_preheat_enabled"
        )

        if entity_id:
            state = self.hass.states.get(entity_id)
            if state is not None:
                return state.state == "on"

        return bool(cfg.get("preheat_boost_enabled", True))

    def _control_strategy_mode(self, cfg: Dict[str, Any]) -> str:
        return (
            STRATEGY_HEPS
            if cfg.get(CONTROL_STRATEGY_OPTION, DEFAULT_CONTROL_STRATEGY)
            == STRATEGY_HEPS
            else STRATEGY_BASE
        )

    def _clear_heps_state(self, *, clear_budget: bool = False) -> None:
        self._heps_applied = 0.0
        self._heps_actively_braking = False
        self._heps_last_t = None
        self._heps_preheat_budget_last_t = None
        self._heps_savings_reference_price = None
        self._heps_savings_shift_efficiency = HEPS_ETA_COP
        self._heps_last_preheat_block_price = None
        self._heps_last_preheat_shift_efficiency = HEPS_ETA_COP
        if clear_budget:
            self._heps_preheat_block_start = None
            self._heps_preheat_block_end = None
            self._heps_preheat_used_minutes = 0.0
            self._heps_had_preheat = False

    def _handle_strategy_transition(self, strategy: str, now: datetime) -> None:
        """Reset ramp/slew state cleanly when switching between Base and HEPS."""
        if strategy == self._control_strategy:
            return
        self._external_heat.interrupt_replacement()
        self._control_strategy = strategy
        self._clear_heps_state(clear_budget=True)
        self._heps_plan_cache_key = None
        self._heps_plan_cache_val = None
        self._heps_plan_computed_at = None
        self._heps_plan_cached = False
        self._brake_ramp = 0.0
        self._preheat_ramp = 0.0
        self._preheat_last_t = None
        self._brake_last_t = None
        self._brake_last_expensive_t = None
        self._was_braking_last_cycle = False
        self._bridge_short_dip_active = False
        self._restored_ramp_pending = False
        self._pi.restart_clock(now)

    def _aggressiveness(self, cfg: Dict[str, Any]) -> int:
        value = self._helper_value_with_fallback(
            helper_key="aggressiveness",
            cfg=cfg,
            default=float(DEFAULT_AGGRESSIVENESS),
        )
        return max(0, min(5, int(round(float(value)))))

    def _house_inertia(self, cfg: Dict[str, Any]) -> float:
        value = self._helper_value_with_fallback(
            helper_key="house_inertia",
            cfg=cfg,
            default=float(DEFAULT_HOUSE_INERTIA),
        )
        return max(0.5, min(10.0, float(value)))

    def _set_helper_issue(self, helper_key: str, issue: str, message: str) -> None:
        """Warn once per helper issue and downgrade repeats to debug."""
        previous = self._helper_fallback_issues.get(helper_key)
        if previous != issue:
            _LOGGER.warning(message)
            self._helper_fallback_issues[helper_key] = issue
        else:
            _LOGGER.debug(message)

    def _clear_helper_issue(self, helper_key: str, entity_id: Optional[str]) -> None:
        """Log helper recovery once when a fallback issue clears."""
        previous = self._helper_fallback_issues.get(helper_key)
        if previous is not None:
            _LOGGER.info(
                "PumpSteer helper '%s' recovered and now uses %s",
                helper_key,
                entity_id or "configured option value",
            )
            self._helper_fallback_issues[helper_key] = None

    def _helper_value_with_fallback(
        self,
        helper_key: str,
        cfg: Dict[str, Any],
        default: float,
    ) -> float:
        """Read helper value with warn-once fallback logging."""
        cfg_raw = cfg.get(helper_key)
        if cfg_raw is not None:
            parsed_cfg = safe_float(cfg_raw)
            if parsed_cfg is not None:
                self._clear_helper_issue(helper_key, None)
                return parsed_cfg
            self._set_helper_issue(
                helper_key,
                "invalid_option",
                (
                    f"PumpSteer helper '{helper_key}' has invalid configured value "
                    f"'{cfg_raw}', falling back to default {default}"
                ),
            )
            return default

        entity_id = self._number_entity_id(helper_key)
        if not entity_id:
            self._set_helper_issue(
                helper_key,
                "missing_entity",
                (
                    f"PumpSteer helper '{helper_key}' has no number entity "
                    f"(entry_id={self._config_entry.entry_id}), falling back to default "
                    f"{default}"
                ),
            )
            return default

        state_obj = self.hass.states.get(entity_id)
        if state_obj is None:
            self._set_helper_issue(
                helper_key,
                "entity_not_found",
                (
                    f"PumpSteer helper '{helper_key}' entity '{entity_id}' not found, "
                    f"falling back to default {default}"
                ),
            )
            return default

        state_raw = state_obj.state
        if state_raw in ("unknown", "unavailable", None):
            self._set_helper_issue(
                helper_key,
                "temporarily_unavailable",
                (
                    f"PumpSteer helper '{helper_key}' entity '{entity_id}' is "
                    f"temporarily unavailable (state={state_raw}), falling back to "
                    f"default {default}"
                ),
            )
            return default

        parsed = safe_float(state_raw)
        if parsed is None:
            self._set_helper_issue(
                helper_key,
                "invalid_state",
                (
                    f"PumpSteer helper '{helper_key}' entity '{entity_id}' has invalid "
                    f"state '{state_raw}', falling back to default {default}"
                ),
            )
            return default

        self._clear_helper_issue(helper_key, entity_id)
        return parsed

    def _set_price_issue(self, issue: str, message: str) -> None:
        """Warn once per price issue and downgrade repeats to debug."""
        if self._price_issue != issue:
            _LOGGER.warning(message)
            self._price_issue = issue
        else:
            _LOGGER.debug(message)

    def _clear_price_issue(self, today_entity_id: str, tomorrow_entity_id: str) -> None:
        """Log price data recovery once when an issue clears."""
        if self._price_issue is not None:
            _LOGGER.info(
                "PumpSteer price data recovered for today='%s', tomorrow='%s'",
                today_entity_id,
                tomorrow_entity_id,
            )
            self._price_issue = None

    def _comfort_floor(self, target: float, aggressiveness: int) -> float:
        drop = COMFORT_FLOOR_BY_AGGRESSIVENESS[aggressiveness]
        return target - drop

    def _preheat_headroom(self, aggressiveness: int) -> float:
        """Return maximum indoor temperature headroom allowed for preheat."""
        return PREHEAT_HEADROOM_BY_AGGRESSIVENESS[aggressiveness]

    @staticmethod
    def _preheat_headroom_factor(
        indoor: float,
        target: float,
        headroom: float,
    ) -> float:
        """Return 0-1 preheat allowance based on remaining thermal headroom."""
        if headroom <= 0.0:
            return 0.0
        if indoor <= target:
            return 1.0

        ceiling = target + headroom
        if indoor >= ceiling:
            return 0.0

        return max(0.0, min(1.0, (ceiling - indoor) / headroom))

    def _brake_temp(self, outdoor: float, delta_c: Optional[float] = None) -> float:
        delta = (
            delta_c
            if delta_c is not None
            else self._cfg().get("legacy_brake_delta_c", BRAKE_DELTA_C)
        )
        return min(max(outdoor + delta, MIN_FAKE_TEMP), MAX_FAKE_TEMP)

    def _compute_ramp_minutes(self, house_inertia: float) -> float:
        ramp = house_inertia * RAMP_SCALE
        return max(RAMP_MIN_MINUTES, min(RAMP_MAX_MINUTES, ramp))

    def _next_period_category(
        self,
        categories: List[str],
        current_slot: int,
        interval_minutes: int,
    ) -> Optional[str]:
        del interval_minutes
        next_slot = current_slot + 1
        if next_slot < len(categories):
            return categories[next_slot]
        return None

    def _minutes_until_expensive(
        self,
        categories: List[str],
        current_slot: int,
        interval_minutes: int,
        now: datetime,
    ) -> Optional[float]:
        for index in range(1, len(categories) - current_slot):
            if categories[current_slot + index] == PRICE_EXPENSIVE:
                minutes_into_slot = now.minute % interval_minutes
                minutes_left_in_slot = interval_minutes - minutes_into_slot
                minutes_total = minutes_left_in_slot + (index - 1) * interval_minutes
                return float(minutes_total)
        return None

    def _upcoming_expensive(
        self,
        categories: List[str],
        current_slot: int,
        lookahead_slots: int,
    ) -> bool:
        for index in range(
            current_slot + 1,
            min(len(categories), current_slot + lookahead_slots + 1),
        ):
            if categories[index] == PRICE_EXPENSIVE:
                return True
        return False

    async def _forecast_temps(self) -> Optional[List[float]]:
        self._last_forecast_points = []
        cfg = self._cfg()
        weather_entity = cfg.get("weather_entity")
        price_entity = cfg.get("electricity_price_entity")

        if not weather_entity or not price_entity:
            if self._forecast_available_last is not False:
                _LOGGER.debug(
                    "PumpSteer forecast unavailable: %s",
                    (
                        "weather_entity not configured"
                        if not weather_entity
                        else "electricity_price_entity not configured"
                    ),
                )
                self._forecast_available_last = False
            return None

        from .forecast import async_build_forecast

        try:
            points = await async_build_forecast(
                self.hass,
                price_entity_id=price_entity,
                weather_entity_id=weather_entity,
                horizon_hours=PRECOOL_LOOKAHEAD,
                cache=self._weather_cache,
            )
        except Exception as err:
            if self._forecast_available_last is not False:
                _LOGGER.debug("PumpSteer forecast build failed: %s", err)
                self._forecast_available_last = False
            return None

        self._last_forecast_points = points
        temps = [p.outdoor_temp for p in points if p.outdoor_temp is not None]
        available_now = bool(temps)

        if available_now != self._forecast_available_last:
            if available_now:
                _LOGGER.debug(
                    "PumpSteer forecast available (weather=%s, %d points)",
                    weather_entity,
                    len(temps),
                )
            else:
                _LOGGER.debug(
                    "PumpSteer forecast returned no usable temperatures "
                    "(weather=%s, price=%s)",
                    weather_entity,
                    price_entity,
                )
            self._forecast_available_last = available_now

        return temps if temps else None

    def _should_precool(
        self, summer_threshold: float, temps: Optional[List[float]]
    ) -> bool:
        if not temps:
            return False
        return any(temp >= summer_threshold + PRECOOL_MARGIN for temp in temps)

    def _forecast_is_cold(
        self, summer_threshold: float, temps: Optional[List[float]], hours: int = 6
    ) -> bool:
        if not temps:
            if PREHEAT_ON_MISSING_FORECAST:
                _LOGGER.debug(
                    "_forecast_is_cold: no forecast, assuming cold "
                    "(PREHEAT_ON_MISSING_FORECAST=True)"
                )
            else:
                _LOGGER.debug(
                    "_forecast_is_cold: no forecast, assuming not cold "
                    "(PREHEAT_ON_MISSING_FORECAST=False)"
                )
            return PREHEAT_ON_MISSING_FORECAST

        window = temps[:hours]
        cold_hours = sum(1 for temp in window if temp < summer_threshold)
        return cold_hours >= max(1, len(window) // 2)

    def _base_attrs(
        self,
        indoor: float,
        target: float,
        outdoor: float,
        price_category: str,
        aggressiveness: int,
        heating_demand_c: float = 0.0,
    ) -> Dict[str, Any]:
        """Return standard attributes included in all modes."""
        expected_drop = self._thermal_model.expected_drop_rate(indoor, outdoor)
        return {
            "control_strategy": self._control_strategy,
            "heating_demand_c": round(heating_demand_c, 2),
            "indoor_temperature": indoor,
            "target_temperature": target,
            "outdoor_temperature": outdoor,
            "price_category": price_category,
            "current_price": (
                round(self._current_price, 4)
                if self._current_price is not None
                else None
            ),
            "current_price_unit": self._current_price_unit,
            "aggressiveness": aggressiveness,
            "p30": round(self._p30, 3),
            "p80": round(self._p80, 3),
            "pi_error_c": (
                round(self._last_pi_result.error, 3)
                if self._last_pi_result is not None
                else None
            ),
            "pi_p_term": (
                round(self._last_pi_result.p_term, 3)
                if self._last_pi_result is not None
                else None
            ),
            "pi_i_term": (
                round(self._last_pi_result.i_term, 3)
                if self._last_pi_result is not None
                else None
            ),
            "thermal_k": round(self._thermal_model.k, 4),
            "thermal_k_restore": self._thermal_model.k,
            "thermal_validation_basis": VALIDATION_BASIS,
            "thermal_k_valid": self._thermal_model.is_valid,
            "thermal_k_samples": self._thermal_model.sample_count,
            "thermal_pending_samples": self._thermal_model.pending_samples,
            "thermal_confidence": round(self._thermal_model.confidence, 3),
            "thermal_confidence_percent": round(
                self._thermal_model.confidence * 100, 1
            ),
            "thermal_fit_rmse_c_per_hour": (
                round(self._thermal_model.fit_rmse, 3)
                if self._thermal_model.fit_rmse is not None
                else None
            ),
            "thermal_learning_active": self._thermal_learning_active,
            "thermal_learning_reason": self._thermal_learning_reason,
            "thermal_learning_sessions": self._thermal_model.learning_sessions,
            "thermal_validated_sessions": self._thermal_model.validated_sessions,
            "thermal_prediction_mae_c": (
                round(self._thermal_model.prediction_mae, 3)
                if self._thermal_model.prediction_mae is not None
                else None
            ),
            "thermal_validation_drop_count": self._thermal_model.validation_drop_count,
            "thermal_validation_mean_drop_c": (
                round(self._thermal_model.validation_mean_drop, 3)
                if self._thermal_model.validation_mean_drop is not None
                else None
            ),
            "thermal_relative_prediction_error": (
                round(self._thermal_model.relative_prediction_error, 2)
                if self._thermal_model.relative_prediction_error is not None
                else None
            ),
            "thermal_expected_drop_c_per_hour": (
                round(expected_drop, 3) if expected_drop is not None else None
            ),
            "thermal_last_prediction_error_c": (
                round(self._thermal_model.last_prediction_error, 3)
                if self._thermal_model.last_prediction_error is not None
                else None
            ),
            "thermal_last_session_duration_minutes": (
                round(self._thermal_model.last_session_duration_minutes, 1)
                if self._thermal_model.last_session_duration_minutes is not None
                else None
            ),
            "thermal_last_session_actual_drop_c": (
                round(self._thermal_model.last_session_actual_drop, 3)
                if self._thermal_model.last_session_actual_drop is not None
                else None
            ),
            "thermal_last_session_predicted_drop_c": (
                round(self._thermal_model.last_session_predicted_drop, 3)
                if self._thermal_model.last_session_predicted_drop is not None
                else None
            ),
            "thermal_k_robust": (
                round(self._thermal_model.k_robust, 4)
                if self._thermal_model.k_robust is not None
                else None
            ),
            "thermal_tau_learned_hours": (
                round(self._thermal_model.tau_learned_hours, 2)
                if self._thermal_model.tau_learned_hours is not None
                else None
            ),
            "thermal_tau_ci_low_hours": (
                round(self._thermal_model.tau_ci_low_hours, 2)
                if self._thermal_model.tau_ci_low_hours is not None
                else None
            ),
            "thermal_tau_ci_high_hours": (
                round(self._thermal_model.tau_ci_high_hours, 2)
                if self._thermal_model.tau_ci_high_hours is not None
                else None
            ),
            "thermal_tau_iqr_low_hours": (
                round(self._thermal_model.tau_iqr_low_hours, 2)
                if self._thermal_model.tau_iqr_low_hours is not None
                else None
            ),
            "thermal_tau_iqr_high_hours": (
                round(self._thermal_model.tau_iqr_high_hours, 2)
                if self._thermal_model.tau_iqr_high_hours is not None
                else None
            ),
            "thermal_tau_uncertainty_pct": self._thermal_model.tau_uncertainty_pct,
            "thermal_tau_basis": self._thermal_model.tau_basis,
            "thermal_tau_at_bound": self._thermal_model.tau_at_bound,
            "thermal_oos_validated_sessions": self._thermal_model.clean_oos_validated_sessions,
            "thermal_oos_mae_c": self._thermal_model.clean_oos_mae_c,
            "thermal_oos_prior_mae_c": self._thermal_model.clean_oos_prior_mae_c,
            "thermal_tau_valid": self._thermal_model.tau_valid,
            "thermal_clean_sessions": self._thermal_model.clean_session_count,
            "thermal_external_heat_rejections": self._thermal_model.external_heat_rejections,
            "thermal_last_session_status": self._thermal_model.last_session_status,
        }

    def _report_shadow(self, reason, now=None):
        """Post-output diagnostics only. Never fetch weather or write a receiver."""
        model = self._thermal_model
        try:
            attrs = self._attributes
            if now is not None and reason == "comfort_floor":
                model.record_shadow_release(now, attrs["indoor_temperature"])
            if (
                now is not None
                and reason == "active"
                and attrs.get("mode") == MODE_BRAKING
            ):
                model.observe_shadow(
                    now,
                    attrs["indoor_temperature"],
                    attrs["outdoor_temperature"],
                    self._last_forecast_points,
                    attrs["brake_factor"],
                    attrs["price_offset_c"],
                    attrs["comfort_floor_c"],
                )
            elif self._was_braking_last_cycle:
                model.interrupt_shadow(reason)
            else:
                model.end_shadow_episode(reason)
            attrs["thermal_shadow"] = model.shadow_summary()
        except Exception:
            _LOGGER.exception("Thermal shadow diagnostics failed")
            self._attributes["thermal_shadow"] = {"status": "diagnostic_error"}

    def _update_thermal_learning(
        self,
        *,
        active: bool,
        reason: str,
        now: datetime,
        indoor: float,
        outdoor: float,
        sensor_temps: Optional[Dict[str, float]] = None,
        target_temp: Optional[float] = None,
        fake_temp: Optional[float] = None,
        solar_wm2: Optional[float] = None,
        sh_power_kw: Optional[float] = None,
        compressor_on: Optional[bool] = None,
        external_heat_observed: bool = False,
        external_afterheat_observed: bool = False,
    ) -> None:
        """Observe stable braking and feed external-heat-resilient ThermalModel."""
        was_active = self._thermal_learning_active
        self._thermal_learning_active = active
        self._thermal_learning_reason = reason

        if not active:
            if self._thermal_model.validation_session_active:
                self._thermal_model.end_validation_session(now, indoor)
            return

        if not was_active:
            # Never infer the stable brake cooling rate from earlier PI/ramp history.
            self._thermal_model.reset_temp_history(now, indoor)

        if not self._thermal_model.validation_session_active:
            self._thermal_model.start_validation_session(
                now,
                indoor,
                outdoor,
                sensor_temps=sensor_temps,
                target_temp=target_temp,
                fake_temp=fake_temp,
                solar_wm2=solar_wm2,
                sh_power_kw=sh_power_kw,
                compressor_on=compressor_on,
                external_heat_observed=external_heat_observed,
                external_afterheat_observed=external_afterheat_observed,
            )
        elif not self._thermal_model.update_validation_session(
            now,
            indoor,
            outdoor,
            sensor_temps=sensor_temps,
            target_temp=target_temp,
            fake_temp=fake_temp,
            solar_wm2=solar_wm2,
            sh_power_kw=sh_power_kw,
            compressor_on=compressor_on,
            external_heat_observed=external_heat_observed,
            external_afterheat_observed=external_afterheat_observed,
        ):
            # An interrupted session is discarded, then restarted next cycle.
            self._thermal_learning_reason = "observation_gap"

        self._thermal_model.collect_braking_sample(
            indoor,
            outdoor,
            target_temp=target_temp,
            fake_temp=fake_temp,
            sh_power_kw=sh_power_kw,
            compressor_on=compressor_on,
        )

    async def _enter_safe_mode(
        self,
        reason: str,
        outdoor: Optional[float],
        now: datetime,
        *,
        reason_code: str | None = None,
    ) -> None:
        self._thermal_model.cancel_validation_session()
        self._thermal_learning_active = False
        self._external_heat.interrupt_replacement(
            keep_pending=reason_code
            in ("starting", "missing_temperatures", "temperatures_changed")
        )
        self._external_heat.observe_composition(None)
        self._thermal_learning_reason = "safe_mode"
        self._clear_heps_state()
        if not self._safe_mode_warned:
            _LOGGER.warning(
                "PumpSteer entered SAFE MODE: %s — optimization paused",
                reason,
            )
            self._safe_mode_warned = True
            log_event("SAFE_MODE_ENTER", reason=reason)
        else:
            _LOGGER.debug("PumpSteer safe mode still active: %s", reason)

        if self._controller_state_expired(now):
            self._reset_controller_state(now)
            controller_state = "reset"
        else:
            # Short outage: freeze controller memory without integrating the
            # paused interval. Ramps keep their factor; their own dt caps keep
            # the first step after recovery small.
            self._pi.restart_clock(now)
            self._controller_held = True
            controller_state = "held"
        self._last_pi_result = None

        if outdoor is not None:
            self._state = round(outdoor, 1)
            self._attributes = {
                "mode": MODE_SAFE,
                "fake_outdoor_temperature": self._state,
                "status": f"safe_mode: {reason}",
                "safe_mode_reason": reason_code,
                "last_updated": now.isoformat(),
                "outdoor_temperature": outdoor,
                "controller_state": controller_state,
            }
            await self._push_validated_temperature(
                outdoor, self._cfg(), {"real_outdoor_entity": outdoor}
            )
        else:
            self._state = None
            self._attributes = {
                "mode": MODE_SAFE,
                "status": f"safe_mode (no data): {reason}",
                "safe_mode_reason": reason_code,
                "last_updated": now.isoformat(),
                "receiver_state": "unverified",
                "controller_state": controller_state,
            }

        self._report_shadow(
            "missing_sensor" if reason_code == "missing_temperatures" else "safe_mode"
        )

    def _control_basis(self, cfg, target, aggressiveness):
        # Store only a fingerprint, never receiver templates or private options.
        inputs = self._temperature_cycle
        if not inputs or not inputs.complete_indoor:
            return None
        basis = [
            cfg,
            self._control_strategy,
            target,
            aggressiveness,
            inputs.source_identity,
        ]
        try:
            encoded = json.dumps(basis, sort_keys=True, allow_nan=False)
        except (ValueError, TypeError):
            # An unsupported option may disable restore, never live control.
            return None
        return hashlib.sha256(encoded.encode()).hexdigest()

    def _block_key(self, start, end):
        """Bind active minutes to continuous absolute slots, prices and units."""
        slots = []
        cursor = start
        for iv in self._heps_intervals:
            left, right = iv.start.timestamp(), iv.end.timestamp()
            if right <= start:
                continue
            if left > cursor or (slots and left != cursor):
                return None
            slots.append((left, right, iv.price))
            cursor = right
            if cursor >= end:
                data = json.dumps([self._current_price_unit, slots]).encode()
                return [end, hashlib.sha256(data).hexdigest()]
        return None

    def _resume_control(self, cfg, target, aggressiveness, now):
        """Consume once, after normal input validation and before any PI preview."""
        # Partial coverage can run live PI, but cannot establish a changed
        # composition. Never refresh the original hold from those live cycles.
        since = self._resume_from.timestamp()
        elapsed = now.timestamp() - since
        if not 0 <= elapsed <= SAFE_MODE_STATE_HOLD_SECONDS:
            self._discard_memory()
            return
        if not self._temperature_cycle.complete_indoor:
            return
        saved = self._control_memory
        basis = self._control_basis(cfg, target, aggressiveness)
        # A temporary fallback (including the primary's two-cycle return)
        # cannot validate a primary snapshot. Run live, never import across
        # sources, and let the original deadline expire without renewal.
        if (
            basis != saved.get("control_basis")
            and self._temperature_cycle.outdoor_entity
            == cfg.get("outdoor_temp_entity_2")
            and saved.get("control_basis")
        ):
            return
        self._resume_from = None
        raw = saved.get("pi_integral")
        clamp = float(cfg.get("pid_integral_clamp", PID_INTEGRAL_CLAMP))
        integral = safe_float(raw, -clamp, clamp) if type(raw) in (float, int) else None
        if not basis or basis != saved.get("control_basis") or integral is None:
            self._discard_memory()
            self._brake_last_t = None
            self._brake_last_expensive_t = None
            self._brake_ramp = 0.0
            self._was_braking_last_cycle = False
            return
        self._pi.restore_integral(integral)
        self._prev_aggressiveness = aggressiveness
        if self._control_strategy == STRATEGY_HEPS:
            brake = saved.get("heps_brake")
            if type(brake) in (float, int) and 0 < brake <= 1:
                # Earlier versions only recorded ramp progress. It may follow
                # a new qualifying plan but can never waive the start test.
                block = saved.get("heps_block")
                if isinstance(block, list) and len(block) == 2:
                    end = block[0]
                    if (
                        type(end) in (float, int)
                        and now.timestamp() < end
                        and block == self._block_key(since, end)
                    ):
                        return brake, True
                return brake, False
        if self._control_strategy == STRATEGY_BASE:
            preheat = saved.get("preheat_ramp")
            if type(preheat) in (float, int):
                self._preheat_ramp = safe_float(preheat, 0, 1) or 0.0

    def _discard_memory(self):
        self._control_memory = {}
        self._resume_from = None
        self._external_heat.discard_pending_references()

    def _reset_controller_state(self, now: datetime) -> None:
        """Clear PI memory and brake/preheat ramps (clean controller start)."""
        self._discard_memory()
        self._restored_ramp_pending = False
        self._pi.reset(now)
        self._pi_precool_paused = False
        self._brake_ramp = 0.0
        self._preheat_ramp = 0.0
        self._preheat_last_t = None
        self._brake_last_t = None
        self._brake_last_expensive_t = None
        self._was_braking_last_cycle = False
        self._controller_held = False
        self._clear_heps_state(clear_budget=True)

    def _controller_state_expired(self, now: datetime) -> bool:
        """Return True when safe mode has lasted too long to keep controller memory."""
        if self._last_control_t is None:
            return True
        try:
            elapsed = now.timestamp() - self._last_control_t.timestamp()
        except (AttributeError, OverflowError, OSError, ValueError):
            return True
        # A large clock jump in either direction cannot prove a short outage.
        return abs(elapsed) > SAFE_MODE_STATE_HOLD_SECONDS

    def _read_temperature_inputs(self, cfg, *, prefer_backup):
        return read_inputs(
            self.hass,
            cfg,
            self._temperature_cutoff(cfg),
            self._temperature_cutoff(cfg, outdoor=True),
            prefer_backup,
            resume_observations=self._external_heat.awaiting_observations,
        )

    def _select_temperature_inputs(self, cfg, now):
        previous = self._temperature_cycle
        backup = cfg.get("outdoor_temp_entity_2")
        was_backup = bool(previous and backup and previous.outdoor_entity == backup)
        primary = cfg.get("real_outdoor_entity")
        inputs = self._read_temperature_inputs(
            cfg, prefer_backup=was_backup and self._recovering_primary != primary
        )
        # Only the same primary can complete its second valid cycle.
        self._recovering_primary = (
            primary
            if was_backup and inputs.outdoor_entity == backup and inputs.primary_good
            else None
        )
        if previous and (
            inputs.source_identity != previous.source_identity
            or inputs.indoor_composition != previous.indoor_composition
        ):
            self._report_shadow(
                "missing_sensor"
                if inputs.indoor is None or inputs.outdoor is None
                else "temperature_sources_changed"
            )
        if previous and inputs.source_identity != previous.source_identity:
            self._thermal_model.cancel_validation_session()
            self._thermal_model.record_temp(now, None)
            if cfg.get("adaptive_control_enabled") is True:
                self._recovery.interrupt()
                self._experience.start = None
                self._adaptive_transport_ok = False
        self._temperature_cycle = inputs
        return inputs

    def _temperature_inputs_match(self, cfg, expected) -> bool:
        if self._temperature_unloaded or self._cfg() != cfg:
            return False
        cycle = self._temperature_cycle
        current = self._read_temperature_inputs(
            cfg,
            prefer_backup=bool(
                cycle and cycle.outdoor_entity == cfg.get("outdoor_temp_entity_2")
            ),
        )
        if cycle and current.source_identity != cycle.source_identity:
            return False
        if (
            cycle
            and cfg.get("adaptive_control_enabled") is True
            and "indoor_temp_entity" in expected
            and current.rows != cycle.rows
        ):
            return False
        return all(
            value is not None
            and value
            == (current.outdoor if key == "real_outdoor_entity" else current.indoor)
            for key, value in expected.items()
        )

    def _adaptive_temperatures_valid(self, cfg):
        """Use the same selected, validated temperatures as this Base cycle."""
        cycle = self._temperature_cycle
        return cycle is not None and self._temperature_inputs_match(
            cfg,
            {"indoor_temp_entity": cycle.indoor, "real_outdoor_entity": cycle.outdoor},
        )

    def _clear_input_temperatures(self) -> None:
        self._input_temperatures = {}
        self._input_temperature_attributes = {}

    async def _temperature_interrupted(self, cfg) -> None:
        self._clear_input_temperatures()
        self._experience.start = None
        self._recovery.interrupt()
        # Options invalidation is retried; it must not reset PI/ramp history.
        if self._cfg() != cfg:
            return
        # No receiver reset/bypass is implied: its physical fallback is unknown.
        await self._enter_safe_mode(
            "Temperature inputs changed during update",
            None,
            dt_util.now(),
            reason_code="temperatures_changed",
        )
        self._attributes["temperature_input_status"] = "interrupted"

    async def _push_validated_temperature(self, fake_temp, cfg, expected) -> None:
        if not cfg.get("ohmigo_entity") and not cfg.get("modbus_service"):
            return
        interrupted = False

        def check():
            nonlocal interrupted
            interrupted = interrupted or not self._temperature_inputs_match(
                cfg, expected
            )
            return not interrupted

        if check():
            # Only a normal output can re-arm the immediate safety write.
            # A missing outdoor value or a guarded rejection is not a write.
            safe = self._attributes.get("mode") == MODE_SAFE
            last = self._ohmigo_last_push
            provisional = safe or self._resume_from is not None
            # Only correct a successful fallback write. Compare receiver units,
            # not raw PI values, and keep the normal interval for equal commands.
            recover = not provisional and self._ohmigo_provisional is not None
            if recover:
                setpoint = ohmigo_setpoint(
                    fake_temp, uses_tenths(self.hass, self._config_entry, cfg)
                )
                if setpoint == self._ohmigo_provisional:
                    self._ohmigo_provisional = None
                    recover = False
            pushed = await async_push_ohmigo(
                self.hass,
                self._config_entry,
                fake_temp,
                last,
                safety_transition=(safe and not self._ohmigo_safe_sent) or recover,
                temperature_check=check,
                temperature_sources=(
                    self._temperature_cycle.guard_sources
                    if self._temperature_cycle
                    else None
                ),
            )
            if pushed is not None and pushed is not last:
                self._ohmigo_safe_sent = safe
                self._ohmigo_provisional = (
                    ohmigo_setpoint(
                        fake_temp, uses_tenths(self.hass, self._config_entry, cfg)
                    )
                    if provisional
                    else None
                )
            self._ohmigo_last_push = pushed
        if not check():
            await self._temperature_interrupted(cfg)

    def _update_brake_ramp(
        self,
        brake_requested: bool,
        now: datetime,
        ramp_in: float,
        ramp_out: float,
        hold_minutes: float = BRAKE_HOLD_MINUTES,
    ) -> float:
        """Update brake ramp factor with optional hold time.

        dt_seconds is capped to _BRAKE_RAMP_MAX_DT_SECONDS (60 s) so that a
        long gap between polling cycles — e.g. at a mode transition or after an
        HA restart — never causes a large jump in brake_ramp in a single step.
        This applies equally to ramp-in and ramp-out.
        """
        self._brake_ramp, self._brake_last_t, self._brake_last_expensive_t = (
            brake_ramp_step(
                self._brake_ramp,
                self._brake_last_t,
                self._brake_last_expensive_t,
                brake_requested,
                now,
                ramp_in,
                ramp_out,
                hold_minutes,
                max_dt_seconds=_BRAKE_RAMP_MAX_DT_SECONDS,
            )
        )
        return self._brake_ramp

    def _update_preheat_ramp(
        self,
        preheat_requested: bool,
        ramp_in: float,
        ramp_out: float,
        dt_seconds: float = 60.0,
    ) -> float:
        """Update preheat ramp factor for smooth preheat entry and exit."""
        self._preheat_ramp = preheat_ramp_step(
            self._preheat_ramp,
            preheat_requested,
            ramp_in,
            ramp_out,
            dt_seconds,
            max_dt_seconds=_PREHEAT_RAMP_MAX_DT_SECONDS,
        )
        return self._preheat_ramp

    def _pi_preview(
        self,
        target: float,
        indoor: float,
        outdoor: float,
        now: datetime,
        cfg: Dict[str, Any],
    ) -> float:
        """Side-effect-free preview of frozen-integral PI heating demand."""
        kp = float(cfg.get("pid_kp", PID_KP))
        ki = float(cfg.get("pid_ki", PID_KI))
        kd = float(cfg.get("pid_kd", PID_KD))
        integral_clamp = float(cfg.get("pid_integral_clamp", PID_INTEGRAL_CLAMP))
        output_clamp = float(cfg.get("pid_output_clamp", PID_OUTPUT_CLAMP))
        result = self._pi.preview(
            target_temp=target,
            indoor_temp=indoor,
            outdoor_temp=outdoor,
            aggressiveness=1.0,
            update_time=now,
            kp=kp,
            ki=ki,
            kd=kd,
            feedforward_bias=0.0,
            integral_clamp=integral_clamp,
            output_clamp=output_clamp,
            min_fake_temp=MIN_FAKE_TEMP,
            max_fake_temp=MAX_FAKE_TEMP,
        )
        return -result.offset

    @staticmethod
    def _effective_factor(factor, signal, baseline, limit):
        """Share of the requested overlay left after limiting both commands."""
        if max(signal, baseline) <= limit:
            return factor
        if signal == baseline:
            return 0.0
        return (
            factor * (min(signal, limit) - min(baseline, limit)) / (signal - baseline)
        )

    @staticmethod
    def _apply_heps_overlay(
        applied: float,
        pi_demand: float,
        pi_fake: float,
        outdoor: float,
        brake_temp: float,
    ) -> tuple[float, float]:
        """Apply signed HEPS strength on top of PI demand and clamp to fake bounds."""
        preheat_boost_c = 0.0
        if applied > 0.0 and brake_temp > pi_fake:
            fake_temp = pi_fake + (brake_temp - pi_fake) * applied
        elif applied < 0.0:
            raw_boost = PREHEAT_BOOST_C * (-applied)
            preheat_boost_c = max(0.0, raw_boost - 0.5 * max(0.0, pi_demand))
            fake_temp = outdoor - (pi_demand + preheat_boost_c)
        else:
            fake_temp = pi_fake
        fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, fake_temp))
        return fake_temp, preheat_boost_c

    def _pi_output(
        self,
        target: float,
        indoor: float,
        outdoor: float,
        now: datetime,
        cfg: Dict[str, Any],
        freeze_integral: bool = False,
        neg_integral_clamp: Optional[float] = None,
        neg_unwind_gain: float = 1.0,
    ) -> float:
        """Compute heating demand from the PI controller."""
        kp = float(cfg.get("pid_kp", PID_KP))
        ki = float(cfg.get("pid_ki", PID_KI))
        kd = float(cfg.get("pid_kd", PID_KD))
        integral_clamp = float(cfg.get("pid_integral_clamp", PID_INTEGRAL_CLAMP))
        output_clamp = float(cfg.get("pid_output_clamp", PID_OUTPUT_CLAMP))

        result = self._pi.compute(
            target_temp=target,
            indoor_temp=indoor,
            outdoor_temp=outdoor,
            aggressiveness=1.0,
            update_time=now,
            braking_active=freeze_integral or self._pi_precool_paused,
            kp=kp,
            ki=ki,
            kd=kd,
            feedforward_bias=0.0,
            integral_clamp=integral_clamp,
            output_clamp=output_clamp,
            min_fake_temp=MIN_FAKE_TEMP,
            max_fake_temp=MAX_FAKE_TEMP,
            brake_behavior="freeze",
            decay_per_minute_on_brake=0.98,
            neg_unwind_gain=neg_unwind_gain,
            neg_integral_clamp=neg_integral_clamp,
        )

        self._pi_precool_paused = False
        self._last_pi_result = result
        return -result.offset

    async def async_update(self) -> None:
        """Update sensor state."""
        # Options/startup invoke this directly, outside HA's polling update guard.
        if self._update_in_progress:
            return
        self._update_in_progress = True
        try:
            while True:
                self._adaptive_inputs = None
                self._options_update_pending = False
                self._clear_input_temperatures()
                try:
                    if self._temperature_unloaded or not getattr(
                        self.hass, "is_running", True
                    ):
                        await self._enter_safe_mode(
                            "Waiting for Home Assistant startup",
                            None,
                            dt_util.now(),
                            reason_code="starting",
                        )
                        return
                    await self._do_update()
                    if (
                        self._attributes.get("mode") != MODE_PI
                        or self._brake_ramp
                        or self._attributes.get("price_category") == PRICE_EXPENSIVE
                        or not self._attributes.get("aggressiveness")
                    ):
                        self._experience.start = None
                except Exception as err:
                    self._clear_input_temperatures()
                    self._thermal_model.cancel_validation_session()
                    self._thermal_learning_active = False
                    self._thermal_learning_reason = "update_error"
                    self._clear_heps_state(clear_budget=True)
                    _LOGGER.exception("PumpSteer update failed: %s", err)
                    self._last_pi_result = None
                    self._state = None
                    self._attributes = {
                        "status": "error",
                        "last_error": str(err),
                        "last_updated": dt_util.now().isoformat(),
                    }
                    self._report_shadow("update_error")
                # Passive annotation after Base has completed its output path.
                self._observe_zones()
                try:
                    self._annotate_heatpump()
                except Exception:
                    self._attributes.pop("heatpump_advice", None)
                    _LOGGER.debug(
                        "Optional heat-pump observations unavailable", exc_info=True
                    )
                if not self._options_update_pending:
                    response_monitor.update(self, dt_util.now().timestamp())
                    break
        except asyncio.CancelledError:
            self._clear_heps_state()
            self._recovery.interrupt()
            self._experience.start = None
            self._clear_input_temperatures()
            raise
        finally:
            if self._attributes.get("status") != "ok":
                self._recovery.interrupt()
                self._experience.start = None
            self._update_in_progress = False
            async_dispatcher_send(self.hass, self._input_temperature_signal)

    @callback
    def _refresh_zones(self, _event_or_time):
        """Observe zone changes and alarm deadlines without running Base."""
        self._observe_zones()
        if not self._update_in_progress and getattr(self, "platform", None) is not None:
            self.async_write_ha_state()

    def _watch_zone_entities(self, entities):
        if entities == self._zone_entities:
            return
        if self._zone_unsubscribe is not None:
            self._zone_unsubscribe()
        self._zone_entities = entities
        self._zone_unsubscribe = (
            async_track_state_change_event(self.hass, entities, self._refresh_zones)
            if entities
            else None
        )

    def _schedule_zone_alarm(self, deadline, now):
        if self._zone_alarm_cancel is not None:
            self._zone_alarm_cancel()
        self._zone_alarm_cancel = (
            async_call_later(
                self.hass, (deadline - now).total_seconds(), self._refresh_zones
            )
            if deadline is not None
            else None
        )

    def _observe_zones(self):
        """Update passive zone evidence after ordinary control has finished."""
        if self._temperature_unloaded:
            return
        now = dt_util.now()
        cfg = self._entry_options()
        entities = frozenset(
            entity for i in range(1, 5) if (entity := cfg.get(f"zone_{i}_entity"))
        )
        self._watch_zone_entities(entities)
        deadline = None
        if entities:
            try:
                if not hasattr(self, "_extra_zones"):
                    self._extra_zones = ExtraZones(
                        self._zone_restore,
                        started_at=self._zone_started_at,
                    )
                    self._zone_restore = {}
                    self._attributes.pop("extra_temperature_zones", None)
                zones = [
                    {
                        field: cfg.get(f"zone_{i}_{field}")
                        for field in (
                            "name",
                            "entity",
                            "threshold",
                            "enabled",
                            "climate",
                            "profile",
                            "comfort_threshold",
                            "minimum_temperature",
                            "notify_service",
                            "alarm_delay_minutes",
                        )
                    }
                    for i in range(1, 5)
                ]
                outdoor_id = getattr(
                    getattr(self, "_temperature_cycle", None), "outdoor_entity", None
                )
                cutoff = (
                    self._temperature_cutoff(cfg, outdoor=True) if outdoor_id else None
                )
                self._zone_diagnostics, alerts = self._extra_zones.observe(
                    now,
                    zones,
                    self.hass.states,
                    outdoor=self.hass.states.get(outdoor_id) if outdoor_id else None,
                    outdoor_max_age_minutes=max(0, (now - cutoff).total_seconds() / 60)
                    if cutoff is not None
                    else 5,
                    climate_temperature_unit=getattr(
                        getattr(getattr(self.hass, "config", None), "units", None),
                        "temperature_unit",
                        None,
                    ),
                )
                deadline = self._extra_zones.alarm_deadline()
                for alert in alerts:
                    event = alert["event"]
                    if event in ("forecast", "heat_shortage") and not cfg.get(
                        "zone_trend_notifications"
                    ):
                        continue
                    if event == "sensor_fault" and not cfg.get(
                        "zone_fault_notifications"
                    ):
                        continue
                    slot = alert["slot"]
                    service = zones[slot - 1].get("notify_service") or cfg.get(
                        "zone_notify_service", ""
                    )
                    if isinstance(service, str) and service.startswith(
                        ("notify.", "entity:notify.")
                    ):
                        self._queue_zone_notification(self._extra_zones, alert, service)
            except Exception:
                self._zone_diagnostics = {}
                _LOGGER.exception("Passive extra zone monitoring failed")
        else:
            for _, task in list(getattr(self, "_zone_notify_tasks", {}).values()):
                task.cancel()
            self._zone_diagnostics = {}
            self._zone_restore = {}
            self._attributes.pop("extra_temperature_zones", None)
            if hasattr(self, "_extra_zones"):
                del self._extra_zones
        self._schedule_zone_alarm(deadline, now)

    def _queue_zone_notification(self, monitor, alert, service):
        """Deliver outside the control task; acknowledge only a current event."""
        if not hasattr(self, "_zone_notify_tasks"):
            self._zone_notify_tasks = {}
        key = (alert["slot"], alert["event"])
        pending = self._zone_notify_tasks.get(key)
        if pending is not None:
            if pending[0]["generation"] is alert["generation"]:
                return
            pending[1].cancel()
        create_task = getattr(self.hass, "async_create_task", asyncio.create_task)
        task = create_task(self._send_zone_notification(monitor, alert, service))
        self._zone_notify_tasks[key] = (alert, task)

        def done(finished):
            if self._zone_notify_tasks.get(key, (None, None))[1] is finished:
                self._zone_notify_tasks.pop(key, None)

        task.add_done_callback(done)

    async def _send_zone_notification(self, monitor, alert, service):
        try:
            if self._temperature_unloaded or not monitor.notification_current(alert):
                return
            slot = alert["slot"]

            payload = monitor.notification_payload(
                alert, dt_util.now(), self.hass.states
            )
            if payload is None:
                return
            cfg = self._entry_options()
            source = f"zone_{slot}_entity"
            if cfg.get(source) != payload["entity"]:
                return
            payload["name"] = source_labels(self.hass, cfg)[source]
            language = getattr(getattr(self.hass, "config", None), "language", "sv")
            message = zone_notification_message(payload, language)
            async with asyncio.timeout(30):
                await self.hass.services.async_call(
                    *notification_action(service, {"message": message}),
                    blocking=True,
                )
            if getattr(self, "_extra_zones", None) is not monitor:
                return
            acknowledged = monitor.mark_delivered(alert)
            if acknowledged is None:
                return
            diagnostic = self._zone_diagnostics[str(slot)]
            for related in payload.get("related_events", ()):
                if monitor.notification_current({**alert, "event": related}):
                    monitor.mark_sent(slot, related)
                    acknowledged["notifications_sent"][related] = True
            diagnostic.update(acknowledged)
            diagnostic["notification_sent"] = acknowledged["notifications_sent"].get(
                "temperature", False
            )
            async_dispatcher_send(self.hass, self._input_temperature_signal)
            if getattr(self, "platform", None) is not None:
                self.async_write_ha_state()
        except Exception:
            _LOGGER.warning(
                "Zone notification failed for slot %s", alert["slot"], exc_info=True
            )

    def _adaptive_pump_inputs(self, cfg, now):
        """Qualify optional observations against the same exclusive space-heat report."""
        roles = cfg.get("heatpump_observations") or {}
        if (
            not isinstance(roles, dict)
            or roles != self._advice_config
            or self._advice_since is None
        ):
            return PumpInputs()
        states = {
            role: self.hass.states.get(roles[role])
            for role in ROLES
            if isinstance(roles.get(role), str) and roles[role]
        }
        _, inputs = read_observations(now, self._advice_since, roles, states)
        return inputs

    def _adaptive_decision(self, now, mode, base, pi, extra):
        cfg, inertia, prices, categories, slot, minutes = self._adaptive_inputs
        current = dt_util.now()
        # Awaited inputs may cross a tariff boundary while Base is calculating.
        if (
            self._options_update_pending
            or current.timestamp() < now.timestamp()
            or current.date() != now.date()
            or compute_price_slot_index(current, minutes, len(prices))
            != compute_price_slot_index(now, minutes, len(prices))
        ):
            fallback = "cycle_changed"
        elif (
            not self._adaptive_transport_ok
            or self._confirmed_output_destinations != output_destinations(cfg)
            or not adaptive_output_ready(
                self.hass, self._config_entry, cfg, self._ohmigo_last_push, current, 300
            )
        ):
            fallback = "output_unconfirmed"
        elif not self._adaptive_temperatures_valid(cfg):
            fallback = "temperatures_changed"
        else:
            fallback = None
        if fallback:
            return (
                base,
                {
                    **extra,
                    "adaptive_reason": "fallback",
                    "adaptive_fallback_reason": fallback,
                },
                None,
            )
        target, level = extra["target_temperature"], extra["aggressiveness"]
        margin = extra["indoor_temperature"] - target
        outdoor = extra["outdoor_temperature"]
        band = target - self._comfort_floor(target, level)
        if band <= 0:
            return base, extra, None
        shortfall = min(1.0, max(0.0, -margin / band))
        recovery_context, experience_context = self._learning_contexts(
            cfg, inertia, target, level, self._temperature_cycle
        )
        if self._pending_recovery is not None:
            pending, self._pending_recovery = self._pending_recovery, None
            self._recovery_snapshot = None
            self._recovery.restore(
                json.loads(pending) if isinstance(pending, str) else pending,
                current.timestamp(),
            )
        if self._pending_experience is not None:
            pending_exp, self._pending_experience = self._pending_experience, None
            self._experience_snapshot = None
            self._experience.restore(
                json.loads(pending_exp)
                if isinstance(pending_exp, str)
                else pending_exp,
                current.timestamp(),
            )
        self._recovery.begin(current.timestamp(), recovery_context)
        self._experience.begin(current.timestamp(), experience_context)
        water, aux, debt = self._adaptive_pump_inputs(cfg, current)
        learned = 1.0
        cheaper = False
        if mode == MODE_PREHEAT:
            learned, _, _ = self._experience.boost_factor(
                margin, outdoor, water, self._preheat_headroom(level)
            )
            cheaper = cheaper_window(
                prices, categories, slot, minutes, self._compute_ramp_minutes(inertia)
            )
        fraction, reason = self._recovery.fraction(
            mode, shortfall, cheaper, aux, debt, learned
        )
        offset = base - pi
        # Reduce only an existing overlay with the expected sign. Never cross PI.
        valid = offset < 0 if mode == MODE_PREHEAT else offset > 0
        applied = (
            bounded_price_signal(
                base,
                pi,
                fraction,
                ohmigo=bool(cfg.get("ohmigo_entity")),
                tenths=uses_tenths(self.hass, self._config_entry, cfg),
            )
            if valid
            else base
        )
        delta = applied - base
        attrs = {
            **extra,
            "adaptive_reason": reason if delta else "base",
            "adaptive_base_signal_c": round(base, 3),
            "adaptive_delta_c": round(delta, 3),
            "adaptive_completed_recoveries": len(self._recovery.history),
        }
        if not delta:
            if not valid:
                detail = "no_price_offset"
            elif fraction > 0:
                detail = "signal_limit"
            elif mode == MODE_PREHEAT and shortfall > 0:
                detail = "below_target"
            elif mode == MODE_BRAKING and shortfall == 0:
                detail = "at_target"
            else:
                detail = "no_trigger"
            attrs["adaptive_base_reason"] = detail
        if delta:
            attrs["price_offset_c"] = round(applied - pi, 2)
            if mode == MODE_PREHEAT:
                attrs["preheat_boost_c"] = round(abs(applied - pi), 2)
        return applied, attrs, (margin, outdoor, water, shortfall, current.timestamp())

    def _annotate_heatpump(self):
        self._attributes.pop("heatpump_advice", None)
        cfg = self._cfg().get("heatpump_observations") or {}
        if not cfg and not self._advice_config:
            return
        now = dt_util.now()
        if cfg != self._advice_config:
            self._advice_config = dict(cfg)
            self._advice_since = now
        if not cfg or self._attributes.get("status") != "ok":
            self._advice_since = now
            return
        # Output may have awaited I/O. Only reports known at the Base decision qualify.
        decision_time = datetime.fromisoformat(self._attributes["last_updated"])
        if decision_time.utcoffset() is None or not timedelta(
            0
        ) <= now - decision_time <= timedelta(minutes=5):
            return
        states = {
            role: self.hass.states.get(cfg[role]) for role in ROLES if cfg.get(role)
        }
        self._attributes["heatpump_advice"] = advice(
            decision_time, self._advice_since, self._attributes, cfg, states
        )

    async def _do_update(self) -> None:
        """Run the main control state machine."""
        now = dt_util.now()
        cfg = self._cfg()
        if self._controller_held and self._controller_state_expired(now):
            self._reset_controller_state(now)
        if self._restored_ramp_pending:
            self._restored_ramp_pending = False
            # Base resumes a dated brake ramp by one capped step.
            current_time = now.timestamp()
            clocks = (
                self._last_control_t,
                self._brake_last_t,
                self._brake_last_expensive_t,
            )
            invalid_clock = any(
                stamp is None or stamp.timestamp() > current_time for stamp in clocks
            )
            if invalid_clock or self._brake_ramp <= 0:
                self._brake_ramp = 0.0
                self._brake_last_t = None
                self._brake_last_expensive_t = None
                self._was_braking_last_cycle = False
                self._pi.reset(now)
        # Advance the clock on every control cycle, including branches that
        # pause the preheat ramp. Never count a backwards clock interval twice.
        preheat_dt_seconds = 60.0
        if self._preheat_last_t is not None:
            preheat_dt_seconds = max(
                0.0, now.timestamp() - self._preheat_last_t.timestamp()
            )
        if self._preheat_last_t is None or preheat_dt_seconds > 0.0:
            self._preheat_last_t = now

        inputs = self._select_temperature_inputs(cfg, now)
        indoor, outdoor = inputs.indoor, inputs.outdoor
        self._input_temperatures = {
            "indoor_temperature": indoor,
            "outdoor_temperature": outdoor,
        }
        self._input_temperature_attributes = {
            "indoor_temperature": inputs.indoor_attributes,
        }
        target = self._helper_value_with_fallback(
            helper_key="target_temperature",
            cfg=cfg,
            default=float(DEFAULT_TARGET_TEMP),
        )
        summer_threshold = self._helper_value_with_fallback(
            helper_key="summer_threshold",
            cfg=cfg,
            default=float(DEFAULT_SUMMER_THRESHOLD),
        )
        aggressiveness = self._aggressiveness(cfg)
        house_inertia = self._house_inertia(cfg)

        self._thermal_model.record_temp(now, indoor)
        self._thermal_model.set_prior_tau_hours(
            max(12.0, min(150.0, 20.0 * float(house_inertia)))
        )

        if indoor is None or outdoor is None:
            missing = []
            if indoor is None:
                missing.append(
                    f"indoor sensor '{cfg.get('indoor_temp_entity') or 'not configured'}'"
                )
            if outdoor is None:
                missing.append(
                    f"outdoor sensor '{cfg.get('real_outdoor_entity') or 'not configured'}'"
                )
            await self._enter_safe_mode(
                "Missing sensors: " + ", ".join(missing),
                outdoor,
                now,
                reason_code="missing_temperatures",
            )
            return

        holiday = await async_update_holiday(
            self.hass, self._config_entry.entry_id, self._config_entry
        )
        if holiday:
            target = HOLIDAY_TEMP

        strategy = self._control_strategy_mode(cfg)
        self._handle_strategy_transition(strategy, now)

        prices, categories, interval_minutes, current_slot = await self._get_prices(
            cfg,
            now,
        )
        if strategy == STRATEGY_BASE:
            self._price_plan = self._build_price_plan(
                prices, categories, interval_minutes, current_slot, now
            )
            self._heps_plan_computed_at = now
            self._heps_plan_cached = False
        else:
            self._price_plan = []

        expected = {"indoor_temp_entity": indoor, "real_outdoor_entity": outdoor}
        if not self._temperature_inputs_match(cfg, expected):
            await self._temperature_interrupted(cfg)
            return

        if not prices:
            today_entity_id = cfg.get("electricity_price_entity") or "not configured"
            tomorrow_entity_id = cfg.get("price_tomorrow_entity") or today_entity_id
            await self._enter_safe_mode(
                f"No price data from today='{today_entity_id}', "
                f"tomorrow='{tomorrow_entity_id}'",
                outdoor,
                now,
                reason_code="missing_prices",
            )
            return

        resumed = (
            self._resume_control(cfg, target, aggressiveness, now)
            if self._resume_from
            else None
        )
        adaptive = cfg.get("adaptive_control_enabled") is True
        if strategy == STRATEGY_BASE and not adaptive:
            self._experience.start = None
            self._recovery.interrupt()
        current_cat = categories[current_slot] if categories else PRICE_NORMAL

        lookahead_slots = max(
            1,
            math.ceil((PRICE_LOOKAHEAD_HOURS * 60) / max(interval_minutes, 1)),
        )

        # ramp_in/out derived directly from house_inertia — independent of price jump.
        # Higher thermal mass = longer ramp, giving a heavier house more time to respond.
        upcoming = self._upcoming_expensive(categories, current_slot, lookahead_slots)
        ramp_in = self._compute_ramp_minutes(house_inertia)
        ramp_out = max(RAMP_MIN_MINUTES, ramp_in * RAMP_OUT_FACTOR)

        comfort_floor = self._comfort_floor(target, aggressiveness)
        comfort_floor_reached = indoor < comfort_floor

        # Single deduplicated forecast fetch per cycle via _forecast_temps().
        self._last_forecast_points = []
        forecast_temps = await self._forecast_temps()
        self._last_outlook = None
        _outlook_points = self._last_forecast_points
        if _outlook_points:
            try:
                from .forecast import analyze_thermal_outlook

                self._last_outlook = analyze_thermal_outlook(
                    _outlook_points,
                    summer_threshold=summer_threshold,
                )
            except Exception as _err:
                _LOGGER.debug("ThermalOutlook computation failed: %s", _err)

        solar_planning_enabled = bool(cfg.get(HEPS_SOLAR_PLANNING_OPTION, False))
        if (
            strategy == STRATEGY_HEPS
            and solar_planning_enabled
            and _outlook_points
            and self._heps_intervals
        ):
            ha_cfg = getattr(self.hass, "config", None) if self.hass else None
            lat = safe_float(getattr(ha_cfg, "latitude", None))
            lon = safe_float(getattr(ha_cfg, "longitude", None))
            hourly_weather: Dict[datetime, Tuple[Optional[float], Optional[float]]] = {}
            for p in _outlook_points:
                ts_hr = (
                    p.timestamp.astimezone(timezone.utc).replace(
                        minute=0, second=0, microsecond=0
                    )
                    if p.timestamp.utcoffset() is not None
                    else p.timestamp.replace(
                        minute=0, second=0, microsecond=0, tzinfo=timezone.utc
                    )
                )
                out_t = getattr(p, "outdoor_temp", None)
                cld = getattr(p, "cloud_coverage", None)
                if out_t is not None or cld is not None:
                    hourly_weather[ts_hr] = (out_t, cld)
            if hourly_weather:
                enriched_ivs: List[PriceInterval] = []
                for iv in self._heps_intervals:
                    hr = iv.start.astimezone(timezone.utc).replace(
                        minute=0, second=0, microsecond=0
                    )
                    out_t, cld = hourly_weather.get(hr, (iv.outdoor_temp, None))
                    sol = iv.solar_wm2
                    if lat is not None and lon is not None:
                        mid = iv.start + (iv.end - iv.start) / 2
                        ghi = estimate_solar_wm2(mid, lat, lon, cld)
                        sol = effective_window_solar_wm2(
                            ghi,
                            mid,
                            lat,
                            lon,
                            cloud_coverage=(cld if cld is not None else 80.0),
                        )
                    enriched_ivs.append(
                        PriceInterval(
                            start=iv.start,
                            end=iv.end,
                            price=iv.price,
                            outdoor_temp=out_t
                            if out_t is not None
                            else iv.outdoor_temp,
                            solar_wm2=sol,
                        )
                    )
                self._heps_intervals = enriched_ivs

        if not self._temperature_inputs_match(cfg, expected):
            await self._temperature_interrupted(cfg)
            return

        if (
            strategy == STRATEGY_BASE
            and adaptive
            and not holiday
            and aggressiveness > 0
        ):
            self._adaptive_inputs = (
                cfg,
                house_inertia,
                prices,
                categories,
                current_slot,
                interval_minutes,
            )
        # 1. Summer mode.
        if outdoor >= summer_threshold:
            if not self._price_plan:
                self._price_plan = self._build_price_plan(
                    prices, categories, interval_minutes, current_slot, now
                )
                self._heps_plan_computed_at = now
                self._heps_plan_cached = False
            self._update_thermal_learning(
                active=False,
                reason="summer_mode",
                now=now,
                indoor=indoor,
                outdoor=outdoor,
            )
            self._pi.reset(now)
            self._pi_precool_paused = False
            self._last_pi_result = None
            self._brake_ramp = 0.0
            self._preheat_ramp = 0.0
            self._preheat_last_t = None
            self._brake_last_t = None
            self._brake_last_expensive_t = None
            self._was_braking_last_cycle = False
            self._clear_heps_state(clear_budget=True)

            fake_temp = outdoor
            await self._set_state(
                fake_temp,
                MODE_SUMMER,
                {
                    **self._base_attrs(
                        indoor,
                        target,
                        outdoor,
                        current_cat,
                        aggressiveness,
                    ),
                    "summer_threshold": summer_threshold,
                },
                now,
            )
            return

        # 2. Precool.
        if self._should_precool(summer_threshold, forecast_temps):
            if not self._price_plan:
                self._price_plan = self._build_price_plan(
                    prices, categories, interval_minutes, current_slot, now
                )
            self._update_thermal_learning(
                active=False,
                reason="precool",
                now=now,
                indoor=indoor,
                outdoor=outdoor,
            )
            # Keep PI memory and its clock current, but do not use its output.
            self._pi_output(target, indoor, outdoor, now, cfg, freeze_integral=True)
            # The interval until the first resume also belongs to precool.
            self._pi_precool_paused = True
            brake_temp = self._brake_temp(outdoor)
            factor = self._update_brake_ramp(
                True,
                now,
                ramp_in=10.0,
                ramp_out=20.0,
            )
            fake_temp = outdoor + (brake_temp - outdoor) * factor
            fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, fake_temp))
            self._last_pi_result = None
            self._clear_heps_state()

            await self._set_state(
                fake_temp,
                MODE_PRECOOL,
                {
                    **self._base_attrs(
                        indoor,
                        target,
                        outdoor,
                        current_cat,
                        aggressiveness,
                    ),
                    "brake_factor": round(factor, 3),
                },
                now,
            )
            return

        # 3. Aggressiveness 0 -> pure PI, no price logic.
        if aggressiveness == 0:
            if not self._price_plan:
                self._price_plan = self._build_price_plan(
                    prices, categories, interval_minutes, current_slot, now
                )
            self._update_thermal_learning(
                active=False,
                reason="price_control_disabled",
                now=now,
                indoor=indoor,
                outdoor=outdoor,
            )
            if self._prev_aggressiveness != 0:
                _LOGGER.debug(
                    "Aggressiveness changed to 0 (was %s): resetting PI integral once",
                    self._prev_aggressiveness,
                )
                self._pi.reset(now)
                self._pi_precool_paused = False
                self._last_pi_result = None
                self._brake_ramp = 0.0
                self._preheat_ramp = 0.0
                self._preheat_last_t = None
                self._brake_last_t = None
                self._brake_last_expensive_t = None
                self._was_braking_last_cycle = False
            self._clear_heps_state(clear_budget=True)

            self._prev_aggressiveness = 0

            demand = self._pi_output(target, indoor, outdoor, now, cfg)
            fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - demand))

            await self._set_state(
                fake_temp,
                MODE_PI,
                {
                    **self._base_attrs(indoor, target, outdoor, current_cat, 0, demand),
                    "note": "Price control disabled (aggressiveness=0)",
                },
                now,
            )
            return

        self._prev_aggressiveness = aggressiveness

        if strategy == STRATEGY_HEPS:
            await self._run_heps_control(
                cfg=cfg,
                now=now,
                target=target,
                indoor=indoor,
                outdoor=outdoor,
                summer_threshold=summer_threshold,
                aggressiveness=aggressiveness,
                house_inertia=house_inertia,
                comfort_floor=comfort_floor,
                ramp_in=ramp_in,
                ramp_out=ramp_out,
                current_cat=current_cat,
                holiday=holiday,
                weather_available=bool(forecast_temps),
                resumed=resumed,
            )
            return

        # 4. Braking during expensive period.
        if current_cat == PRICE_EXPENSIVE:
            brake_delta = float(
                cfg.get("brake_delta_c", cfg.get("legacy_brake_delta_c", BRAKE_DELTA_C))
            )
            brake_hold = float(cfg.get("brake_hold_minutes", BRAKE_HOLD_MINUTES))

            if comfort_floor_reached:
                _LOGGER.info(
                    "Comfort floor reached (%.1f < %.1f), releasing brake",
                    indoor,
                    comfort_floor,
                )
                log_event(
                    "COMFORT_FLOOR_RELEASE",
                    indoor=round(indoor, 1),
                    floor=round(comfort_floor, 1),
                )
                brake_requested = False
                brake_hold = 0.0
            else:
                brake_requested = True

            factor = self._update_brake_ramp(
                brake_requested,
                now,
                ramp_in,
                ramp_out,
                hold_minutes=brake_hold,
            )

            if factor > 0.0:
                pi_demand = self._pi_output(
                    target,
                    indoor,
                    outdoor,
                    now,
                    cfg,
                    freeze_integral=True,
                )

                pi_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))
                brake_temp = self._brake_temp(outdoor, delta_c=brake_delta)
                fake_temp = pi_fake + (brake_temp - pi_fake) * factor
                effective = self._effective_factor(
                    factor, fake_temp, pi_fake, signal_limit(cfg)
                )
                # Learn only from actual, stable heating-season price braking.
                # Ramp-in, comfort-floor release and precooling are not training.
                learning_active = (
                    brake_requested
                    and effective >= 0.75
                    and outdoor <= summer_threshold - 2.0
                    and indoor - outdoor >= 2.0
                )
                if learning_active:
                    learning_reason = "active"
                elif not brake_requested:
                    learning_reason = "comfort_floor"
                elif effective < 0.75:
                    learning_reason = "brake_ramp_not_stable"
                elif outdoor > summer_threshold - 2.0:
                    learning_reason = "outdoor_too_warm"
                else:
                    learning_reason = "small_indoor_outdoor_difference"
                self._update_thermal_learning(
                    active=learning_active,
                    reason=learning_reason,
                    now=now,
                    indoor=indoor,
                    outdoor=outdoor,
                )

                # Mark that this cycle had active braking so we can fit the thermal
                # model once the brake phase has fully ended.
                self._was_braking_last_cycle = True
                mode = MODE_BRAKING
            else:
                self._update_thermal_learning(
                    active=False,
                    reason="brake_inactive",
                    now=now,
                    indoor=indoor,
                    outdoor=outdoor,
                )
                # Brake phase has ended before this branch. Fit the thermal model only
                # once, using the samples collected during the completed brake phase.
                if self._was_braking_last_cycle:
                    if self._thermal_model.should_refit():
                        self._thermal_model.fit()
                    self._was_braking_last_cycle = False

                pi_demand = self._pi_output(target, indoor, outdoor, now, cfg)
                fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))
                mode = MODE_PI

            fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, fake_temp))
            price_offset_c = fake_temp - pi_fake if mode == MODE_BRAKING else 0.0

            await self._set_state(
                fake_temp,
                mode,
                {
                    **self._base_attrs(
                        indoor,
                        target,
                        outdoor,
                        current_cat,
                        aggressiveness,
                    ),
                    "_adaptive_pi": pi_fake if mode == MODE_BRAKING else None,
                    "price_offset_c": round(price_offset_c, 2),
                    "brake_factor": round(factor, 3),
                    "comfort_floor_c": round(comfort_floor, 2),
                    "ramp_in_minutes": round(ramp_in, 1),
                    "ramp_out_minutes": round(ramp_out, 1),
                },
                now,
            )
            return

        # The price brake is over; close the last stable learning session.
        # This runs before any pre-brake, preheat or normal-mode early return.
        self._update_thermal_learning(
            active=False,
            reason="price_not_expensive",
            now=now,
            indoor=indoor,
            outdoor=outdoor,
        )

        # 5. Pre-brake / preheating before expensive period.
        #
        # These are two distinct behaviours with different trigger conditions:
        #
        # 5a. Pre-brake — pure price signal.
        #     Ramp the brake in during the window before the expensive slot so
        #     the brake is already engaged the moment the slot starts.
        #     Weather data is irrelevant here: if the price is going expensive,
        #     we brake regardless of outdoor temperature.
        #
        # 5b. Preheat-boost — forecast signal.
        #     While prices are still normal and an expensive period is coming,
        #     heat extra so the house has thermal mass to draw on.
        #     Only makes sense when it is actually cold outside — boosting in
        #     warm weather wastes energy without benefit.

        # Bridge window scales with house inertia: if the next expensive period
        # starts before a full ramp-out + ramp-in could complete, releasing the
        # brake only causes oscillation. brake_hold_minutes acts as the floor.
        brake_hold = max(
            float(cfg.get("brake_hold_minutes", BRAKE_HOLD_MINUTES)),
            ramp_in + ramp_out,
        )
        minutes_until_expensive = (
            self._minutes_until_expensive(
                categories,
                current_slot,
                interval_minutes,
                now,
            )
            if upcoming
            else None
        )

        # Bridge only a genuinely short price dip between brake periods.
        # The bridge is price-only and must never override the comfort floor.
        bridge_short_dip = (
            upcoming
            and self._was_braking_last_cycle
            and minutes_until_expensive is not None
            and minutes_until_expensive <= brake_hold
            and self._brake_ramp > 0.0
            and not comfort_floor_reached
        )

        if upcoming:
            # 5a. Pre-brake: engage ramp when expensive is within ramp_in window.
            if (
                minutes_until_expensive is not None
                and minutes_until_expensive <= ramp_in
                and not comfort_floor_reached
                and not bridge_short_dip
            ):
                factor = self._update_brake_ramp(True, now, ramp_in, ramp_out)
                pi_demand = self._pi_output(
                    target,
                    indoor,
                    outdoor,
                    now,
                    cfg,
                    freeze_integral=True,
                )
                pi_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))
                brake_temp = self._brake_temp(outdoor)
                fake_temp = pi_fake + (brake_temp - pi_fake) * factor
                fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, fake_temp))

                await self._set_state(
                    fake_temp,
                    MODE_PREBRAKE,
                    {
                        **self._base_attrs(
                            indoor,
                            target,
                            outdoor,
                            current_cat,
                            aggressiveness,
                        ),
                        "_adaptive_pi": pi_fake,
                        "price_offset_c": round(fake_temp - pi_fake, 2),
                        "brake_factor": round(factor, 3),
                        "ramp_in_minutes": round(ramp_in, 1),
                        "minutes_until_expensive": round(minutes_until_expensive, 0),
                        "upcoming_expensive": True,
                    },
                    now,
                )
                return

            # 5b. Preheat-boost: heat extra while still cheap, only when cold.
            # Uses ThermalOutlook.preheat_worthwhile to gate the decision, and
            # preheat_strength to scale the boost — colder night = stronger boost.
            # Falls back to _forecast_is_cold if ThermalOutlook is unavailable.
            outlook_worthwhile = (
                self._last_outlook is not None and self._last_outlook.preheat_worthwhile
            )
            forecast_cold_fallback = (
                self._last_outlook is None
                and self._forecast_is_cold(
                    summer_threshold,
                    forecast_temps,
                    hours=PRICE_LOOKAHEAD_HOURS,
                )
            )
            preheat_headroom = self._preheat_headroom(aggressiveness)
            preheat_ceiling = target + preheat_headroom
            headroom_factor = self._preheat_headroom_factor(
                indoor,
                target,
                preheat_headroom,
            )

            if (
                not bridge_short_dip
                and (outlook_worthwhile or forecast_cold_fallback)
                and self._preheat_enabled(cfg)
                and headroom_factor > 0.0
            ):
                # Preheat replaces the brake output, so the old phase is over.
                # Do not let its hidden ramp revive as a later short-dip hold.
                self._brake_ramp = 0.0
                self._brake_last_t = None
                self._brake_last_expensive_t = None
                if self._was_braking_last_cycle:
                    if self._thermal_model.should_refit():
                        self._thermal_model.fit()
                    self._was_braking_last_cycle = False

                preheat_factor = self._update_preheat_ramp(
                    True,
                    ramp_in=max(ramp_in, 10.0),
                    ramp_out=max(ramp_out, 10.0),
                    dt_seconds=preheat_dt_seconds,
                )

                base_demand = self._pi_output(target, indoor, outdoor, now, cfg)
                strength = (
                    self._last_outlook.preheat_strength
                    if self._last_outlook is not None
                    else 1.0
                )
                boost = PREHEAT_BOOST_C * preheat_factor * strength * headroom_factor
                boosted_demand = base_demand + boost
                fake_temp = max(
                    MIN_FAKE_TEMP,
                    min(MAX_FAKE_TEMP, outdoor - boosted_demand),
                )
                base_fake = max(
                    MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - base_demand)
                )

                await self._set_state(
                    fake_temp,
                    MODE_PREHEAT,
                    {
                        **self._base_attrs(
                            indoor,
                            target,
                            outdoor,
                            current_cat,
                            aggressiveness,
                            boosted_demand,
                        ),
                        "_adaptive_pi": base_fake,
                        "price_offset_c": round(fake_temp - base_fake, 2),
                        "preheat_enabled": self._preheat_enabled(cfg),
                        "preheat_boost_c": round(boost, 2),
                        "preheat_factor": round(preheat_factor, 3),
                        "preheat_strength": round(strength, 2),
                        "preheat_headroom_c": round(preheat_headroom, 2),
                        "preheat_ceiling_c": round(preheat_ceiling, 2),
                        "preheat_headroom_factor": round(headroom_factor, 3),
                        "brake_factor": 0.0,
                        "minutes_until_expensive": (
                            round(minutes_until_expensive, 0)
                            if minutes_until_expensive is not None
                            else None
                        ),
                        "upcoming_expensive": True,
                    },
                    now,
                )
                return

        if bridge_short_dip and not self._bridge_short_dip_active:
            log_event(
                "BRIDGE_SHORT_DIP_START",
                brake_factor=round(self._brake_ramp, 3),
                minutes_until_expensive=round(minutes_until_expensive, 1),
                bridge_limit_minutes=round(brake_hold, 1),
            )
        elif not bridge_short_dip and self._bridge_short_dip_active:
            log_event(
                "BRIDGE_SHORT_DIP_END",
                brake_factor=round(self._brake_ramp, 3),
            )
        self._bridge_short_dip_active = bridge_short_dip

        # 6. Normal PI control.
        # A genuine short dip holds the current brake factor unchanged. Longer
        # gaps ramp out immediately so a distant expensive period cannot keep
        # the heat pump unnecessarily braked for hours.

        self._update_preheat_ramp(
            False,
            ramp_in=max(ramp_in, 10.0),
            ramp_out=max(ramp_out, 10.0),
            dt_seconds=preheat_dt_seconds,
        )

        preheat_headroom = self._preheat_headroom(aggressiveness)
        preheat_ceiling = target + preheat_headroom
        headroom_factor = self._preheat_headroom_factor(
            indoor,
            target,
            preheat_headroom,
        )

        brake_should_hold = bridge_short_dip

        if brake_should_hold:
            # Keep the current factor flat during the short dip. Treating this
            # as a new brake request would incorrectly continue ramping upward.
            self._brake_last_t = now
            factor = self._brake_ramp
        else:
            factor = self._update_brake_ramp(
                False,
                now,
                ramp_in,
                ramp_out,
                hold_minutes=0.0,
            )

        # Hold and ramp-out still limit heating through the brake overlay.
        # Resume integration only once that overlay has fully released.
        pi_demand = self._pi_output(
            target, indoor, outdoor, now, cfg, freeze_integral=factor > 0.0
        )
        pi_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))

        # Fit the thermal model once after a completed brake phase has fully ramped out.
        if self._was_braking_last_cycle and factor <= 0.0:
            if self._thermal_model.should_refit():
                self._thermal_model.fit()
            self._was_braking_last_cycle = False

        if factor > 0.0:
            brake_temp = self._brake_temp(outdoor)
            fake_temp = pi_fake + (brake_temp - pi_fake) * factor
            fake_temp = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, fake_temp))
        else:
            fake_temp = pi_fake

        if holiday:
            mode = MODE_HOLIDAY
        elif brake_should_hold:
            mode = MODE_BRAKE_HOLD
        else:
            mode = MODE_PI
        await self._set_state(
            fake_temp,
            mode,
            {
                **self._base_attrs(
                    indoor,
                    target,
                    outdoor,
                    current_cat,
                    aggressiveness,
                    pi_demand,
                ),
                "_adaptive_pi": pi_fake,
                "price_offset_c": round(fake_temp - pi_fake, 2),
                "preheat_enabled": self._preheat_enabled(cfg),
                "brake_factor": round(factor, 3),
                "ramp_in_minutes": round(ramp_in, 1),
                "ramp_out_minutes": round(ramp_out, 1),
                "bridge_short_dip": bridge_short_dip,
                "brake_should_hold": brake_should_hold,
                "minutes_until_expensive": (
                    round(minutes_until_expensive, 0)
                    if minutes_until_expensive is not None
                    else None
                ),
                "bridge_limit_minutes": round(brake_hold, 1),
                "preheat_headroom_c": round(preheat_headroom, 2),
                "preheat_ceiling_c": round(preheat_ceiling, 2),
                "preheat_headroom_factor": round(headroom_factor, 3),
            },
            now,
        )

    async def _run_heps_control(
        self,
        *,
        cfg: Dict[str, Any],
        now: datetime,
        target: float,
        indoor: float,
        outdoor: float,
        summer_threshold: float,
        aggressiveness: int,
        house_inertia: float,
        comfort_floor: float,
        ramp_in: float,
        ramp_out: float,
        current_cat: str,
        holiday: bool,
        weather_available: bool,
        resumed=None,
    ) -> None:
        """Run HEPS-v4 economic braking, price-aware recovery, and gated preheating."""
        price_scale = price_scale_to_currency(self._current_price_unit)
        preheat_enabled = self._preheat_enabled(cfg)

        if (
            self._heps_preheat_block_end is not None
            and now >= self._heps_preheat_block_end
        ):
            self._heps_preheat_block_start = None
            self._heps_preheat_block_end = None
            self._heps_preheat_used_minutes = 0.0
            self._heps_preheat_budget_last_t = None
        elif (
            self._heps_preheat_budget_last_t is not None
            and self._heps_preheat_block_start is not None
        ):
            dt_min = min(
                max(
                    0.0,
                    (now - self._heps_preheat_budget_last_t).total_seconds() / 60.0,
                ),
                15.0,
            )
            self._heps_preheat_used_minutes += dt_min

        preheat_used = (
            (
                self._heps_preheat_block_start,
                self._heps_preheat_block_end,
                self._heps_preheat_used_minutes,
            )
            if self._heps_preheat_block_start is not None
            and self._heps_preheat_block_end is not None
            else None
        )

        tau_prior = max(15.0, min(100.0, 20.0 * float(house_inertia)))
        model = self._thermal_model
        coupling_enabled = bool(cfg.get(HEPS_THERMAL_COUPLING_OPTION, False))
        solar_planning_enabled = bool(cfg.get(HEPS_SOLAR_PLANNING_OPTION, False))
        ext_heat_control_enabled = bool(
            cfg.get(HEPS_EXTERNAL_HEAT_CONTROL_OPTION, False)
        )
        tau_learned = model.tau_learned_hours
        heps_thermal_active = bool(
            coupling_enabled and model.tau_valid and tau_learned is not None
        )
        if heps_thermal_active and tau_learned is not None:
            unc = model.tau_uncertainty_pct or 0.0
            sess_frac = min(1.0, model.clean_session_count / 6.0)
            w = min(0.85, max(0.20, sess_frac * max(0.25, 1.0 - unc / 120.0)))
            tau_active = (1.0 - w) * tau_prior + w * tau_learned
            ramp_in = max(
                RAMP_MIN_MINUTES,
                min(RAMP_MAX_MINUTES, (tau_active / 20.0) * RAMP_SCALE),
            )
            ramp_out = max(RAMP_MIN_MINUTES, ramp_in * RAMP_OUT_FACTOR)
        else:
            tau_active = tau_prior

        if solar_planning_enabled:
            solar_gain_coeff = safe_float(
                cfg.get(
                    "heps_solar_gain_c_per_100wm2",
                    HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2,
                )
            )
            if solar_gain_coeff is None:
                solar_gain_coeff = HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2
        else:
            solar_gain_coeff = 0.0

        ext_sources = self._get_external_heat_sources(cfg)
        has_ext_sources = bool(ext_sources)
        if has_ext_sources and self._temperature_cycle is not None:
            self._external_heat.observe_composition(
                self._temperature_cycle.indoor_composition
            )
        ext_state = (
            self._read_external_heat_state(cfg, now, indoor, sources=ext_sources)
            if has_ext_sources or self._external_heat.awaiting_observations
            else NEUTRAL_EXTERNAL_HEAT_STATE
        )
        self._last_external_heat_state = ext_state

        eff_ext_active = ext_state.active if ext_heat_control_enabled else False
        eff_ext_gain = ext_state.estimated_gain_c if ext_heat_control_enabled else 0.0
        eff_ext_rem = (
            ext_state.estimated_remaining_hours if ext_heat_control_enabled else 0.0
        )

        preheat_headroom = self._preheat_headroom(aggressiveness)
        curves = ext_state.heat_curves if ext_heat_control_enabled else ()
        # With comfort met, leave room for a tail covering the full allowance
        # even if the PI still carries earlier heating demand. Otherwise let the
        # PI shed excess heat without competing with a new boost.
        supplied = eff_ext_active or (
            preheat_enabled
            and eff_ext_gain > 0
            and indoor >= target
            and (
                eff_ext_gain >= preheat_headroom
                or self._pi_preview(target, indoor, outdoor, now, cfg) <= 0
            )
        )
        progress, continuing = resumed or (0.0, self._heps_actively_braking)
        decision = plan_heps_step(
            self._heps_intervals,
            now,
            target_temp=target,
            outdoor_now=outdoor,
            summer_threshold=summer_threshold,
            house_inertia=house_inertia,
            aggressiveness=aggressiveness,
            price_scale=price_scale,
            preheat_enabled=preheat_enabled,
            weather_available=weather_available,
            preheat_on_missing_forecast=PREHEAT_ON_MISSING_FORECAST,
            preheat_used=preheat_used,
            currently_braking=continuing,
            tau_hours_override=(tau_active if heps_thermal_active else None),
            solar_gain_c_per_100wm2=solar_gain_coeff,
            external_heat_active=supplied,
            external_heat_gain_c=eff_ext_gain,
            external_heat_remaining_hours=eff_ext_rem,
            heat_curves=curves,
            preheat_headroom_c=preheat_headroom,
        )
        self._price_reference = decision.reference_price

        plan_hour_bucket = now.replace(minute=0, second=0, microsecond=0).isoformat()
        preheat_used_bucket = (
            (
                preheat_used[0].isoformat(),
                preheat_used[1].isoformat(),
                int(preheat_used[2] // 5),
            )
            if preheat_used is not None
            else None
        )
        plan_cache_key = (
            plan_hour_bucket,
            tuple(self._heps_intervals),
            target,
            round(outdoor),
            summer_threshold,
            house_inertia,
            aggressiveness,
            round(price_scale, 4),
            preheat_enabled,
            weather_available,
            preheat_used_bucket,
            continuing,
            coupling_enabled,
            solar_planning_enabled,
            ext_heat_control_enabled,
            round(tau_active, 2) if heps_thermal_active else None,
            round(solar_gain_coeff, 2),
            eff_ext_active,
            supplied,
            round(eff_ext_gain, 1),
            round(eff_ext_rem, 1),
            tuple((round(g, 1), round(h, 1)) for g, h in curves),
        )
        if (
            self._heps_plan_cache_key == plan_cache_key
            and self._heps_plan_cache_val is not None
        ):
            self._price_plan = [
                row for end_dt, row in self._heps_plan_cache_val if end_dt > now
            ]
            self._heps_plan_cached = True
        else:
            built_plan = build_heps_price_plan(
                self._heps_intervals,
                now,
                target_temp=target,
                outdoor_now=outdoor,
                summer_threshold=summer_threshold,
                house_inertia=house_inertia,
                aggressiveness=aggressiveness,
                price_scale=price_scale,
                preheat_enabled=preheat_enabled,
                weather_available=weather_available,
                preheat_on_missing_forecast=PREHEAT_ON_MISSING_FORECAST,
                preheat_used=preheat_used,
                tau_hours_override=(tau_active if heps_thermal_active else None),
                currently_braking=continuing,
                solar_gain_c_per_100wm2=solar_gain_coeff,
                external_heat_active=eff_ext_active,
                supplied_now=supplied,
                external_heat_gain_c=eff_ext_gain,
                external_heat_remaining_hours=eff_ext_rem,
                heat_curves=curves,
                preheat_headroom_c=preheat_headroom,
            )
            self._price_plan = built_plan
            self._heps_plan_cache_key = plan_cache_key
            self._heps_plan_cache_val = [
                (datetime.fromisoformat(row["end"]), row) for row in built_plan
            ]
            self._heps_plan_computed_at = now
            self._heps_plan_cached = False

        band = max(0.1, target - comfort_floor)
        comfort_factor = max(0.0, min(1.0, (indoor - comfort_floor) / band))
        preheat_ceiling = target + preheat_headroom
        headroom_factor = self._preheat_headroom_factor(
            indoor, target, preheat_headroom
        )

        # Only a newly confirmed brake may inherit progress. No saved boost.
        if decision.desired_strength > 0 and progress:
            self._heps_applied = min(
                decision.desired_strength * comfort_factor,
                progress,
            )
        # Comfort guards still take precedence across a change of direction.
        prev_applied = self._heps_applied
        brake_blocked = indoor <= comfort_floor
        # Reserve one complete output interval to deliver the neutral signal.
        # Follow revised prices even when the new peak overlaps the old one.
        # Only a fading boost without a new plan needs the last known start.
        deadline = decision.preheat_block_start or self._heps_preheat_block_start
        ramp_limit = 1.0
        if deadline is not None and (
            self._heps_applied < 0 or decision.desired_strength < 0
        ):
            lead = max(
                float(
                    cfg.get("ohmigo_interval_minutes", OHMIGO_DEFAULT_INTERVAL_MINUTES)
                )
                if cfg.get("ohmigo_entity")
                else 0,
                float(
                    cfg.get("modbus_interval_minutes", _MODBUS_DEFAULT_INTERVAL_MINUTES)
                )
                if cfg.get("modbus_service")
                else 0,
            )
            remaining = (deadline - now).total_seconds() / 60 - lead
            ramp_limit = min(1.0, max(0.0, remaining / ramp_out))
        if decision.desired_strength > 0:
            ramp_limit = 0.0
        preheat_blocked = (
            (not preheat_enabled) or headroom_factor <= 0 or supplied or not ramp_limit
        )
        preheat_block_reason = (
            "preheat_disabled"
            if not preheat_enabled
            else "preheat_ceiling"
            if headroom_factor <= 0
            else "external_heat_active"
            if supplied
            else "preheat_complete"
        )

        if self._heps_applied > 0.0 and brake_blocked:
            self._heps_applied = 0.0
        elif self._heps_applied < 0.0 and preheat_blocked:
            self._heps_applied = 0.0

        direct_clear = False
        heps_reason = decision.reason
        target_strength = 0.0

        if decision.desired_strength > 0.0:
            if brake_blocked:
                direct_clear = True
                heps_reason = "comfort_floor"
            else:
                target_strength = decision.desired_strength * comfort_factor
                if prev_applied < 0.0 and (headroom_factor <= 0 or not preheat_enabled):
                    heps_reason = preheat_block_reason
        elif decision.desired_strength < 0.0:
            if preheat_blocked:
                # A price deadline stops the boost without restarting the
                # ramp clock, including when no boost was ever applied.
                direct_clear = prev_applied <= 0 and bool(ramp_limit)
                heps_reason = preheat_block_reason
            else:
                # The sensed surplus may be the very heat forecast by
                # the stove profile. Use the tighter cap, not their product.
                target_strength = max(
                    decision.desired_strength, -headroom_factor, -ramp_limit
                )
                if prev_applied > 0.0 and brake_blocked:
                    heps_reason = "comfort_floor"
        else:
            if prev_applied > 0.0 and brake_blocked:
                direct_clear = True
                heps_reason = "comfort_floor"
            elif prev_applied < 0.0 and preheat_blocked:
                direct_clear = True
                heps_reason = preheat_block_reason

        if direct_clear:
            self._clear_heps_state()
        else:
            self._heps_applied, self._heps_last_t = slew_rate_step(
                self._heps_applied,
                target_strength,
                self._heps_last_t,
                now,
                ramp_in,
                ramp_out,
                max_dt_seconds=_HEPS_SLEW_MAX_DT_SECONDS,
            )
            # A delayed poll may outlast the slew limiter's capped dt.
            self._heps_applied = max(self._heps_applied, -ramp_limit)
            if self._heps_applied > 0.0 and brake_blocked:
                self._clear_heps_state()
                heps_reason = "comfort_floor"
            elif self._heps_applied < 0.0 and preheat_blocked:
                self._clear_heps_state()
                heps_reason = preheat_block_reason

        # Clear stale negative integral only when transitioning from prior HEPS
        # preheating into braking below target (never wipe ordinary PI braking).
        if self._heps_had_preheat and self._heps_applied > 0.0 and indoor < target:
            self._pi.clear_negative_integral()
            self._heps_had_preheat = False

        # Determine unambiguously whether an economic offset will actually apply
        # to the output using the exact same clamped PI calculation as _pi_output().
        brake_delta = float(
            cfg.get("brake_delta_c", cfg.get("legacy_brake_delta_c", BRAKE_DELTA_C))
        )
        brake_temp = self._brake_temp(outdoor, delta_c=brake_delta)
        preview_demand = self._pi_preview(target, indoor, outdoor, now, cfg)
        preview_pi_fake = max(
            MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - preview_demand)
        )
        preview_fake, _ = self._apply_heps_overlay(
            self._heps_applied, preview_demand, preview_pi_fake, outdoor, brake_temp
        )
        will_offset = abs(preview_fake - preview_pi_fake) > 1e-4

        # Keep PI anti-windup strictly bound to attributed heat, never passive uncertainty.
        pi_ext_heat_guard = ext_heat_control_enabled and ext_state.control_guard
        pi_demand = self._pi_output(
            target,
            indoor,
            outdoor,
            now,
            cfg,
            freeze_integral=will_offset,
            neg_integral_clamp=-1.5 if pi_ext_heat_guard else None,
            neg_unwind_gain=2.5 if pi_ext_heat_guard else 1.0,
        )
        pi_fake = max(MIN_FAKE_TEMP, min(MAX_FAKE_TEMP, outdoor - pi_demand))
        fake_temp, preheat_boost_c = self._apply_heps_overlay(
            self._heps_applied, pi_demand, pi_fake, outdoor, brake_temp
        )
        # Keep the planner and ramp intact. Attribute only the difference
        # between two feasible outputs, before any fireplace contribution.
        limit = signal_limit(cfg)
        limited = max(fake_temp, pi_fake) > limit
        effective = self._effective_factor(
            self._heps_applied, fake_temp, pi_fake, limit
        )
        fake_temp, pi_fake = min(fake_temp, limit), min(pi_fake, limit)
        price_offset_c = fake_temp - pi_fake
        if limited:
            preheat_boost_c = max(0.0, -price_offset_c)
            pi_demand = outdoor - pi_fake
        replacement = 0.0
        if ext_heat_control_enabled and self._temperature_cycle is not None:
            rooms = [temp for _, _, temp in self._temperature_cycle.rows]
            eligible = (
                not holiday
                and self._heps_applied == 0
                and not decision.desired_strength
                and self._current_price is not None
                and self._current_price > 0
                and self._temperature_cycle.complete_indoor
            )
            if holiday or not rooms:
                self._external_heat.interrupt_replacement()
            replacement = self._external_heat.replacement_offset(
                ext_state,
                now,
                indoor,
                target,
                float(cfg.get("pid_kp", PID_KP)),
                pi_demand,
                min(rooms) - comfort_floor if eligible else 0.0,
                min(limit, brake_temp) - fake_temp if eligible else 0.0,
            )
            fake_temp += replacement
            if (
                limit < brake_temp
                and fake_temp >= limit
                and (replacement or self._external_heat.replacement_reason == "limit")
            ):
                limited = True
            if replacement > 0:
                heps_reason = "fireplace_replacement"
        else:
            self._external_heat.interrupt_replacement()

        if holiday:
            mode = MODE_HOLIDAY
        elif self._heps_applied > 0.0 and price_offset_c > 1e-4:
            mode = MODE_BRAKING
        elif self._heps_applied < 0.0 and price_offset_c < -1e-4:
            mode = MODE_PREHEAT
        else:
            mode = MODE_PI

        self._heps_actively_braking = (
            decision.action == "braking"
            and mode == MODE_BRAKING
            and self._heps_applied > 0.0
        )

        if mode == MODE_PREHEAT:
            self._heps_had_preheat = True
            if (
                decision.preheat_block_start is not None
                and decision.preheat_block_end is not None
            ):
                if preheat_used is None or not blocks_overlap(
                    preheat_used[0],
                    preheat_used[1],
                    decision.preheat_block_start,
                    decision.preheat_block_end,
                ):
                    self._heps_preheat_used_minutes = 0.0
                # Preserve elapsed minutes, not obsolete price boundaries.
                self._heps_preheat_block_start = decision.preheat_block_start
                self._heps_preheat_block_end = decision.preheat_block_end
            self._heps_preheat_budget_last_t = now
        else:
            self._heps_preheat_budget_last_t = None
            if (
                self._heps_had_preheat
                and mode == MODE_PI
                and indoor < target
                and self._last_pi_result is not None
                and self._last_pi_result.i_term >= 0.0
            ):
                self._heps_had_preheat = False

        # ThermalModel observation continues cleanly when stable braking applies.
        learning_active = (
            mode == MODE_BRAKING
            and effective >= 0.55
            and outdoor <= summer_threshold - 2.0
            and indoor - outdoor >= 2.0
        )
        learning_reason = (
            "active"
            if learning_active
            else ("comfort_floor" if indoor <= comfort_floor else "heps_inactive")
        )
        sensor_temps = (
            {
                eid: float(temp)
                for eid, _, temp in self._temperature_cycle.rows
                if temp is not None
            }
            if self._temperature_cycle is not None
            else None
        )
        solar_now_wm2, solar_learning_guard = self._current_solar_wm2(cfg, now)
        solar_gain_now_c = (
            round(min(8.0, max(0.0, solar_gain_coeff) * (solar_now_wm2 / 100.0)), 2)
            if solar_now_wm2 is not None
            else 0.0
        )
        sh_power_kw, compressor_on = self._read_heatpump_power_and_compressor(cfg)
        self._update_thermal_learning(
            active=learning_active,
            reason=learning_reason,
            now=now,
            indoor=indoor,
            outdoor=outdoor,
            sensor_temps=sensor_temps,
            target_temp=target,
            fake_temp=fake_temp,
            solar_wm2=solar_learning_guard,
            sh_power_kw=sh_power_kw,
            compressor_on=compressor_on,
            external_heat_observed=(
                ext_state.active
                or ext_state.uncertain_heat
                or self._external_heat.awaiting_observations
            ),
            external_afterheat_observed=(
                ext_state.afterheat and ext_state.control_guard
            ),
        )
        if mode == MODE_BRAKING:
            self._was_braking_last_cycle = True
        elif self._was_braking_last_cycle and self._heps_applied <= 0.0:
            if self._thermal_model.should_refit():
                self._thermal_model.fit()
            self._was_braking_last_cycle = False

        rec = decision.recovery_window
        if self._heps_applied >= 0.0:
            self._heps_last_preheat_block_price = None
            self._heps_last_preheat_shift_efficiency = HEPS_ETA_COP
        if mode == MODE_BRAKING and rec is not None:
            self._heps_savings_reference_price = rec.effective_price
            self._heps_savings_shift_efficiency = HEPS_ETA_COP
        elif mode == MODE_PREHEAT:
            if decision.preheat_block_price is not None:
                shift_eff = (
                    decision.preheat_shift_efficiency
                    if decision.preheat_shift_efficiency is not None
                    else HEPS_ETA_COP
                )
                self._heps_last_preheat_block_price = decision.preheat_block_price
                self._heps_last_preheat_shift_efficiency = shift_eff
                self._heps_savings_reference_price = decision.preheat_block_price
                self._heps_savings_shift_efficiency = shift_eff
            elif self._heps_last_preheat_block_price is not None:
                self._heps_savings_reference_price = self._heps_last_preheat_block_price
                self._heps_savings_shift_efficiency = (
                    self._heps_last_preheat_shift_efficiency
                )
            else:
                self._heps_savings_reference_price = self._price_reference
                self._heps_savings_shift_efficiency = HEPS_ETA_COP
        else:
            self._heps_savings_reference_price = self._price_reference
            self._heps_savings_shift_efficiency = HEPS_ETA_COP

        if heps_thermal_active:
            heps_thermal_stage = "influencing"
        elif model.tau_valid:
            heps_thermal_stage = "learning"
        elif model.clean_session_count >= 1:
            heps_thermal_stage = "validating"
        else:
            heps_thermal_stage = "observing"

        extra: Dict[str, Any] = {
            **self._base_attrs(
                indoor,
                target,
                outdoor,
                current_cat,
                aggressiveness,
                pi_demand + preheat_boost_c,
            ),
            "_heps_pi": pi_fake,
            "signal_limited": limited,
            "heps_replacement_offset_c": round(replacement, 3),
            "heps_replacement_reason": (
                "price"
                if self._heps_applied or decision.desired_strength
                else self._external_heat.replacement_reason
            )
            if ext_heat_control_enabled and not holiday
            else None,
            "price_offset_c": round(price_offset_c, 2),
            "brake_factor": round(max(0.0, effective), 3),
            "comfort_floor_c": round(comfort_floor, 2),
            "ramp_in_minutes": round(ramp_in, 1),
            "ramp_out_minutes": round(ramp_out, 1),
            "preheat_enabled": preheat_enabled,
            "preheat_boost_c": round(preheat_boost_c, 2),
            "preheat_factor": round(max(0.0, -effective), 3),
            "preheat_headroom_c": round(preheat_headroom, 2),
            "preheat_ceiling_c": round(preheat_ceiling, 2),
            "preheat_headroom_factor": round(headroom_factor, 3),
            "heps_reason": heps_reason,
            "heps_desired_strength": round(decision.desired_strength, 3),
            "heps_comfort_factor": round(comfort_factor, 3),
            "heps_applied_strength": round(effective, 3),
            "heps_recovery_price": (
                round(rec.mean_price, 4) if rec is not None else None
            ),
            "heps_recovery_start": rec.start.isoformat() if rec is not None else None,
            "heps_recovery_end": rec.end.isoformat() if rec is not None else None,
            "heps_preheat_enabled": preheat_enabled,
            "heps_preheat_active": mode == MODE_PREHEAT,
            "heps_adaptive_active": heps_thermal_active,
            "heps_thermal_active": heps_thermal_active,
            "heps_thermal_stage": heps_thermal_stage,
            "heps_thermal_coupling_enabled": coupling_enabled,
            "heps_solar_planning_enabled": solar_planning_enabled,
            "heps_external_heat_control_enabled": ext_heat_control_enabled,
            "heps_tau_active_hours": round(tau_active, 2),
            "heps_tau_prior_hours": round(tau_prior, 2),
            "heps_solar_wm2_now": solar_now_wm2,
            "heps_solar_gain_c_now": solar_gain_now_c,
            "external_heat_active": ext_state.active,
            "external_heat_afterheat": ext_state.afterheat,
            "external_heat_reason": ext_state.reason,
            "external_heat_gain_c": ext_state.estimated_gain_c,
            "external_heat_remaining_hours": ext_state.estimated_remaining_hours,
            "external_heat_afterheat_half_life_hours": ext_state.afterheat_half_life_hours,
            "external_heat_source": ext_state.primary_source,
            "external_heat_sources_count": len(ext_sources),
            **(
                {
                    "external_heat_source_name": ext_state.primary_source_name,
                    "external_heat_sensor_health": ext_state.sensor_health,
                    "external_heat_source_activity": ext_state.source_activity,
                    "external_heat_source_basis": ext_state.source_profile_basis,
                    "external_heat_source_duration_minutes": {
                        key: round(profile.typical_duration_min)
                        for key, profile in self._external_heat.profiles.items()
                        if key in ext_state.source_activity and profile.episodes
                    },
                    "external_heat_profile_basis": ext_state.primary_profile_basis,
                }
                if has_ext_sources
                else {}
            ),
        }
        if self._heps_actively_braking:
            # Scheduled minutes start at the actual slot boundary. Avoid
            # rounding remaining minutes across the end of a price block.
            start = now.timestamp()
            slot = next(
                (
                    iv
                    for iv in self._heps_intervals
                    if iv.start.timestamp() <= start < iv.end.timestamp()
                ),
                None,
            )
            if slot:
                end = slot.start.timestamp() + decision.scheduled_block_minutes * 60
                extra["_block"] = self._block_key(start, end)
        await self._set_state(fake_temp, mode, extra, now)

    def _send_savings_sample(
        self,
        now: datetime,
        offset_c: Any,
        *,
        action_confirmed: bool = True,
        accounting_basis: str = "confirmed_output_estimate",
    ) -> None:
        """Feed the observational savings estimate. Never affects control."""
        try:
            scale = price_scale_to_currency(self._current_price_unit)
            price = self._current_price
            is_heps = self._control_strategy == STRATEGY_HEPS
            reference = (
                self._heps_savings_reference_price
                if is_heps and self._heps_savings_reference_price is not None
                else self._price_reference
            )
            shift_eff = self._heps_savings_shift_efficiency if is_heps else 1.0
            method = (
                "heps_shifted_kwh_x_counterfactual"
                if is_heps
                else "shifted_kwh_x_price_minus_daily_mean"
            )
            k = safe_float(self._entry_options().get(SAVINGS_KWH_OPTION))
            async_dispatcher_send(
                self.hass,
                savings_signal(self._config_entry.entry_id),
                SavingsSample(
                    now=now,
                    offset_c=safe_float(offset_c) or 0.0,
                    price=price * scale if price is not None else None,
                    reference_price=(
                        reference * scale if reference is not None else None
                    ),
                    kwh_per_c_hour=k if k is not None else DEFAULT_KWH_PER_C_HOUR,
                    action_confirmed=action_confirmed,
                    accounting_basis=accounting_basis,
                    shift_efficiency=shift_eff,
                    method=method,
                    preheat_window=(
                        (
                            self._heps_preheat_block_start.timestamp(),
                            self._heps_preheat_block_end.timestamp(),
                        )
                        if is_heps
                        and self._heps_preheat_block_start
                        and self._heps_preheat_block_end
                        else None
                    ),
                ),
            )
        except Exception as err:
            _LOGGER.debug("Savings sample not sent: %s", err)

    def _read_state_timing(
        self, entity_id: Optional[str], now: datetime
    ) -> Tuple[Optional[Any], float, float, bool]:
        """Return (state_obj, age_seconds, unchanged_seconds, is_valid)."""
        if not entity_id or not self.hass or not self.hass.states:
            return None, 0.0, 0.0, False
        st = self.hass.states.get(entity_id)
        if st is None:
            return None, 0.0, 0.0, False
        raw = getattr(st, "state", None)
        attrs = getattr(st, "attributes", None) or {}
        valid = raw not in (None, "", "unknown", "unavailable") and not bool(
            attrs.get("restored")
        )
        last_rep = (
            getattr(st, "last_reported", None)
            or getattr(st, "last_updated", None)
            or getattr(st, "last_changed", None)
        )
        if (
            not isinstance(last_rep, datetime)
            or last_rep.utcoffset() is None
            or last_rep > now
            or (
                self._temperature_reported_after is not None
                and last_rep <= self._temperature_reported_after
            )
        ):
            return st, 0.0, 0.0, False
        age_s = (now - last_rep).total_seconds()
        last_chg = getattr(st, "last_changed", None)
        unch_s = (
            max(0.0, (now - last_chg).total_seconds())
            if isinstance(last_chg, datetime) and last_chg.utcoffset() is not None
            else 0.0
        )
        return st, age_s, unch_s, valid

    def _read_heatpump_power_and_compressor(
        self, cfg: Dict[str, Any]
    ) -> Tuple[Optional[float], Optional[bool]]:
        """Read optional primary heat pump power (kW) and binary compressor status."""
        pwr_eid = cfg.get(HEATPUMP_POWER_ENTITY)
        sh_power_kw: Optional[float] = None
        if pwr_eid and self.hass and self.hass.states:
            st = self.hass.states.get(pwr_eid)
            if st is not None and not (getattr(st, "attributes", None) or {}).get(
                "restored"
            ):
                val = safe_float(getattr(st, "state", None))
                if val is not None and math.isfinite(val):
                    unit = (
                        str(
                            (getattr(st, "attributes", None) or {}).get(
                                "unit_of_measurement", ""
                            )
                        )
                        .strip()
                        .lower()
                    )
                    if unit in ("w", "kw") and val >= 0:
                        sh_power_kw = val / 1000.0 if unit == "w" else val

        comp_eid = cfg.get("heatpump_compressor_entity") or (
            (cfg.get("heatpump_observations") or {}).get("compressor")
        )
        comp_state = (
            self.hass.states.get(comp_eid)
            if comp_eid and self.hass and self.hass.states
            else None
        )
        compressor_on = (
            (comp_state.state == "on")
            if comp_state is not None
            and getattr(comp_state, "state", None) in ("on", "off")
            else None
        )
        return sh_power_kw, compressor_on

    def _get_external_heat_sources(self, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Return normalized complementary heat sources with fast caching."""
        raw_list = cfg.get(CONF_EXTERNAL_HEAT_SOURCES)
        legacy_vals = tuple(cfg.get(k) for k in EXTERNAL_HEAT_KEYS)
        if raw_list is None and not any(legacy_vals):
            self._external_heat_sources_cache = None
            return []
        raw_sig = (
            json.dumps(raw_list, sort_keys=True, default=str)
            if raw_list is not None
            else None,
            legacy_vals,
        )
        if (
            self._external_heat_sources_cache is not None
            and self._external_heat_sources_cache[0] == raw_sig
        ):
            return self._external_heat_sources_cache[1]
        sources = normalize_external_heat_sources(cfg)
        self._external_heat_sources_cache = (raw_sig, sources)
        return sources

    def _read_external_heat_state(
        self,
        cfg: Dict[str, Any],
        now: datetime,
        indoor: float,
        *,
        sources: Optional[List[Dict[str, Any]]] = None,
    ) -> ExternalHeatState:
        """Read configured complementary heat sources passively (never fails control)."""
        resolved = (
            sources if sources is not None else self._get_external_heat_sources(cfg)
        )
        if not resolved:
            return self._external_heat.update(now, indoor)

        room_readings: List[RoomSourceReading] = []
        aux_readings: List[AuxApplianceReading] = []

        for src in resolved:
            src_id = src["id"]
            src_name = src["name"]
            src_kind = src["kind"]
            temp_eid = src.get("temp_entity")
            pwr_eid = src.get("power_entity")
            cli_eid = src.get("climate_entity")
            stat_eid = src.get("status_entity")
            has_aux = bool(pwr_eid or cli_eid or stat_eid)

            room_channel = self._external_heat.room_channel(src_id, has_aux)
            if temp_eid:
                st, age_s, unch_s, valid = self._read_state_timing(temp_eid, now)
                temp_c = (
                    safe_float(getattr(st, "state", None)) if st is not None else None
                )
                stamp = temperature_report_time(st)
                if TEMPERATURE_TIME in (getattr(st, "attributes", {}) or {}):
                    if stamp is None or stamp.timestamp() > now.timestamp():
                        valid = False
                    else:
                        age_s = now.timestamp() - stamp.timestamp()
                        if (
                            self._temperature_reported_after is not None
                            and stamp.timestamp()
                            <= self._temperature_reported_after.timestamp()
                        ):
                            valid = False
                room_readings.append(
                    RoomSourceReading(
                        entity_id=temp_eid,
                        reported_at=(
                            stamp.timestamp()
                            if isinstance(stamp, datetime)
                            and stamp.utcoffset() is not None
                            else None
                        ),
                        physical_source_id=src_id,
                        source_id=room_channel,
                        temp_c=temp_c,
                        age_seconds=age_s,
                        unchanged_seconds=unch_s,
                        valid=valid and temp_c is not None,
                        source_kind=src_kind,
                        source_name=src_name,
                    )
                )

            if has_aux:
                power_w: Optional[float] = None
                climate_state: Optional[str] = None
                hvac_action: Optional[str] = None
                active_bin: Optional[bool] = None
                p_age_val: Optional[float] = None
                c_age_val: Optional[float] = None
                s_age_val: Optional[float] = None
                ages: List[float] = []
                valid_any = False

                if pwr_eid:
                    pst, p_age, _, p_valid = self._read_state_timing(pwr_eid, now)
                    if p_valid and pst is not None:
                        pv = safe_float(getattr(pst, "state", None))
                        if pv is not None and math.isfinite(pv) and pv >= 0:
                            unit = (
                                str(
                                    (getattr(pst, "attributes", None) or {}).get(
                                        "unit_of_measurement", ""
                                    )
                                )
                                .strip()
                                .lower()
                            )
                            if unit in ("w", "kw"):
                                power_w = pv * 1000.0 if unit == "kw" else pv
                                p_age_val = p_age
                                ages.append(p_age)
                                valid_any = True

                if cli_eid:
                    cst, c_age, _, c_valid = self._read_state_timing(cli_eid, now)
                    if c_valid and cst is not None:
                        climate_state = str(getattr(cst, "state", ""))
                        ha_act = (getattr(cst, "attributes", None) or {}).get(
                            "hvac_action"
                        )
                        hvac_action = str(ha_act) if ha_act is not None else None
                        c_age_val = c_age
                        ages.append(c_age)
                        valid_any = True

                if stat_eid:
                    sst, s_age, _, s_valid = self._read_state_timing(stat_eid, now)
                    if s_valid and sst is not None:
                        s_raw = str(getattr(sst, "state", "")).strip().lower()
                        if s_raw in ("on", "off", "heat", "heating", "true", "false"):
                            active_bin = s_raw in ("on", "heat", "heating", "true")
                        else:
                            sv = safe_float(s_raw)
                            active_bin = (sv > 0.0) if sv is not None else None
                        if active_bin is not None:
                            s_age_val = s_age
                            ages.append(s_age)
                            valid_any = True

                aux_readings.append(
                    AuxApplianceReading(
                        source_id=src_id,
                        power_w=power_w,
                        climate_state=climate_state,
                        hvac_action=hvac_action,
                        active_binary=active_bin,
                        age_seconds=max(ages) if ages else 0.0,
                        power_age_seconds=p_age_val,
                        climate_age_seconds=c_age_val,
                        status_age_seconds=s_age_val,
                        valid=valid_any,
                        source_kind=src_kind,
                        source_name=src_name,
                    )
                )

        return self._external_heat.update(
            now,
            indoor,
            indoor_report=self._temperature_cycle.indoor_report_time
            if self._temperature_cycle and self._temperature_cycle.complete_indoor
            else None,
            room_sources=room_readings,
            aux_sources=aux_readings,
        )

    def _current_solar_wm2(
        self, cfg: Dict[str, Any], now: datetime
    ) -> Tuple[Optional[float], Optional[float]]:
        """Return displayed irradiance and conservative solar disturbance evidence."""
        ha_cfg = getattr(self.hass, "config", None) if self.hass else None
        lat = safe_float(getattr(ha_cfg, "latitude", None))
        lon = safe_float(getattr(ha_cfg, "longitude", None))
        measured = None
        sol_entity = cfg.get(SOLAR_RADIATION_ENTITY)
        if sol_entity:
            st, _, _, valid = self._read_state_timing(sol_entity, now)
            obs = safe_float(st.state) if valid else None
            stamp = getattr(st, "last_reported", None) or getattr(
                st, "last_updated", None
            )
            # Compare irradiance for the same one-hour horizon as the weather input.
            if (
                isinstance(stamp, datetime)
                and stamp.utcoffset() is not None
                and 0 <= now.timestamp() - stamp.timestamp() <= 3600
                and obs is not None
                and math.isfinite(obs)
                and obs >= 0
                and st.attributes.get("unit_of_measurement") in ("W/m²", "W/m2")
            ):
                measured = (
                    effective_window_solar_wm2(obs, now, lat, lon)
                    if lat is not None and lon is not None
                    else obs
                )
        if lat is None or lon is None:
            return (
                measured,
                measured
                if measured is not None and measured >= SOLAR_DOWNWEIGHT_WM2
                else None,
            )
        cloud = None
        if self._last_forecast_points:
            cur_hr = now.astimezone(timezone.utc).replace(
                minute=0, second=0, microsecond=0
            )
            for fp in self._last_forecast_points:
                fp_ts = getattr(fp, "timestamp", None)
                if (
                    fp_ts is not None
                    and fp_ts.astimezone(timezone.utc).replace(
                        minute=0, second=0, microsecond=0
                    )
                    == cur_hr
                ):
                    cloud = safe_float(getattr(fp, "cloud_coverage", None), 0, 100)
                    break
        ghi = estimate_solar_wm2(now, lat, lon, cloud)
        eff = effective_window_solar_wm2(
            ghi,
            now,
            lat,
            lon,
            cloud_coverage=(cloud if cloud is not None else 80.0),
        )
        if cloud is None and measured is not None and measured < SOLAR_DOWNWEIGHT_WM2:
            # A low reading alone can mean a covered sensor. Keep the existing
            # time-of-day weighting instead of certifying negligible sunlight.
            return measured, None
        evidence = [
            value
            for value in (measured, eff if cloud is not None else None)
            if value is not None
        ]
        return measured if measured is not None else eff, max(evidence, default=None)

    @staticmethod
    def _build_heps_intervals(
        raw_today: List[Any],
        today_prices: List[float],
        raw_tomorrow: List[Any],
        tomorrow_prices: List[float],
        now: datetime,
        interval_minutes: int,
        *,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        forecast_points: Optional[List[Any]] = None,
        include_solar: bool = False,
    ) -> List[PriceInterval]:
        """Build qualified UTC PriceInterval objects for today + tomorrow."""
        intervals: List[PriceInterval] = []
        step = timedelta(minutes=max(1, interval_minutes))
        fp_by_hour: Dict[datetime, Any] = {}
        if include_solar and forecast_points:
            for fp in forecast_points:
                ts = getattr(fp, "timestamp", None)
                if isinstance(ts, datetime):
                    hr = ts.astimezone(timezone.utc).replace(
                        minute=0, second=0, microsecond=0
                    )
                    fp_by_hour[hr] = fp

        def _make_iv(s_utc: datetime, e_utc: datetime, price: float) -> PriceInterval:
            hr = s_utc.replace(minute=0, second=0, microsecond=0)
            fp = fp_by_hour.get(hr)
            out_t = getattr(fp, "outdoor_temp", None) if fp is not None else None
            cloud = getattr(fp, "cloud_coverage", None) if fp is not None else None
            sol = None
            if include_solar and latitude is not None and longitude is not None:
                mid = s_utc + (e_utc - s_utc) / 2
                ghi = estimate_solar_wm2(mid, latitude, longitude, cloud)
                sol = effective_window_solar_wm2(
                    ghi,
                    mid,
                    latitude,
                    longitude,
                    cloud_coverage=(cloud if cloud is not None else 80.0),
                )
            return PriceInterval(
                start=s_utc, end=e_utc, price=price, outdoor_temp=out_t, solar_wm2=sol
            )

        def _append_day(
            raw_items: List[Any], parsed_prices: List[float], day_ref: datetime
        ) -> None:
            if not parsed_prices:
                return
            has_ts = PumpSteerSensor._has_slot_timestamps(raw_items)
            day_start = day_ref.replace(hour=0, minute=0, second=0, microsecond=0)
            if day_start.utcoffset() is not None:
                day_start_utc = day_start.astimezone(timezone.utc)
            else:
                day_start_utc = day_start.replace(tzinfo=timezone.utc)
            for idx, price in enumerate(parsed_prices):
                if has_ts and idx < len(raw_items) and isinstance(raw_items[idx], dict):
                    item = raw_items[idx]
                    try:
                        s_dt = datetime.fromisoformat(str(item["start"]))
                        e_dt = datetime.fromisoformat(str(item["end"]))
                        if (
                            s_dt.utcoffset() is not None
                            and e_dt.utcoffset() is not None
                        ):
                            intervals.append(
                                _make_iv(
                                    s_dt.astimezone(timezone.utc),
                                    e_dt.astimezone(timezone.utc),
                                    price,
                                )
                            )
                            continue
                    except (KeyError, TypeError, ValueError):
                        pass
                s_dt = day_start_utc + step * idx
                intervals.append(_make_iv(s_dt, s_dt + step, price))

        _append_day(raw_today, today_prices, now)
        _append_day(raw_tomorrow, tomorrow_prices, now + timedelta(days=1))
        return intervals

    @staticmethod
    def _build_price_plan(
        prices: List[float],
        categories: List[str],
        interval_minutes: int,
        current_slot: int,
        now: datetime,
        hours: int = 24,
    ) -> List[Dict[str, Any]]:
        """Upcoming price slots for display. Not used by control logic."""
        if not prices or len(categories) != len(prices):
            return []
        interval = max(1, interval_minutes)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = min(len(prices), current_slot + math.ceil(hours * 60 / interval))
        plan = []
        for i in range(max(0, current_slot), end):
            start = datetime.fromtimestamp(
                midnight.timestamp() + i * interval * 60, tz=timezone.utc
            )
            plan.append(
                {
                    "start": start.isoformat(),
                    "price": round(prices[i], 4),
                    "category": categories[i],
                }
            )
        return plan

    async def _get_prices(
        self,
        cfg: Dict[str, Any],
        now: datetime,
    ) -> Tuple[List[float], List[str], int, int]:
        self._current_price = None
        self._response_price_slot = None
        self._current_price_unit = None
        self._price_reference = None
        self._heps_intervals = []

        today_entity_id = cfg.get("electricity_price_entity")
        tomorrow_entity_id = cfg.get("price_tomorrow_entity") or today_entity_id

        if not today_entity_id:
            self._set_price_issue(
                "missing_today_entity",
                "PumpSteer price fetch failed: electricity_price_entity is not configured",
            )
            return [], [], 60, 0

        today_attr = get_attr(self.hass, today_entity_id, "today")
        today_raw_attr = get_attr(self.hass, today_entity_id, "raw_today")
        # Prefer a timestamped source when both numeric and detailed data exist.
        # A shortened numeric list can otherwise mimic a different valid interval.
        raw_today = self._prefer_timestamped_prices(today_attr, today_raw_attr)

        tomorrow_attr = get_attr(self.hass, tomorrow_entity_id, "tomorrow")
        tomorrow_raw_attr = get_attr(self.hass, tomorrow_entity_id, "raw_tomorrow")
        fallback_tomorrow_attr = get_attr(self.hass, today_entity_id, "tomorrow")
        fallback_tomorrow_raw_attr = get_attr(
            self.hass, today_entity_id, "raw_tomorrow"
        )
        if isinstance(tomorrow_attr, list) or isinstance(tomorrow_raw_attr, list):
            raw_tomorrow = self._prefer_timestamped_prices(
                tomorrow_attr, tomorrow_raw_attr
            )
        else:
            raw_tomorrow = self._prefer_timestamped_prices(
                fallback_tomorrow_attr, fallback_tomorrow_raw_attr
            )

        # Nord Pool sorts the repeated DST hour by local wall-clock time, which
        # interleaves +02:00 and +01:00 slots. Order by real (UTC) start so a
        # correct 25-hour day validates; gaps and duplicates are still rejected.
        raw_today = self._sort_by_utc_start(raw_today)
        raw_tomorrow = self._sort_by_utc_start(raw_tomorrow)

        prices_raw = [*raw_today, *raw_tomorrow]

        if not prices_raw:
            if (
                today_attr is None
                and today_raw_attr is None
                and tomorrow_attr is None
                and tomorrow_raw_attr is None
                and fallback_tomorrow_attr is None
                and fallback_tomorrow_raw_attr is None
            ):
                self._set_price_issue(
                    "missing_price_attributes",
                    (
                        "PumpSteer price fetch failed: no price list attributes found "
                        f"(today='{today_entity_id}', tomorrow='{tomorrow_entity_id}', "
                        "checked today/raw_today/tomorrow/raw_tomorrow)"
                    ),
                )
            else:
                unsupported_types = []
                for label, value in (
                    ("today", today_attr),
                    ("raw_today", today_raw_attr),
                    ("tomorrow", tomorrow_attr),
                    ("raw_tomorrow", tomorrow_raw_attr),
                    ("fallback_tomorrow", fallback_tomorrow_attr),
                    ("fallback_raw_tomorrow", fallback_tomorrow_raw_attr),
                ):
                    if value is not None and not isinstance(value, list):
                        unsupported_types.append(f"{label}={type(value).__name__}")
                self._set_price_issue(
                    "unsupported_price_format",
                    (
                        "PumpSteer price fetch failed: unsupported price sensor format "
                        f"(today='{today_entity_id}', tomorrow='{tomorrow_entity_id}', "
                        f"details={unsupported_types or ['no list entries']})"
                    ),
                )
            return [], [], 60, 0

        # A list position is a time slot. Dropping a malformed entry would
        # silently move every later price to an earlier time (or even day).
        interval_minutes = detect_price_interval_minutes(raw_today)
        today_prices = self._parse_price_day(raw_today)
        if (
            today_prices
            and self._has_slot_timestamps(raw_today)
            and self._has_slot_timestamps(raw_tomorrow)
            and not self._price_day_matches_slots(raw_today, now, interval_minutes)
        ):
            # Just after midnight the price sensor may still expose yesterday as
            # "today" while "tomorrow" already holds today's timestamped slots.
            # Use those slots instead of entering safe mode until it rolls over.
            rollover_interval = detect_price_interval_minutes(raw_tomorrow)
            rollover_prices = self._parse_price_day(raw_tomorrow)
            if rollover_prices and self._price_day_matches_slots(
                raw_tomorrow, now, rollover_interval
            ):
                _LOGGER.debug(
                    "Price sensor not rolled over yet; using its 'tomorrow' slots "
                    "as today (today='%s')",
                    today_entity_id,
                )
                raw_today, raw_tomorrow = raw_tomorrow, []
                interval_minutes = rollover_interval
                today_prices = rollover_prices
        if not today_prices or not self._price_day_matches_slots(
            raw_today, now, interval_minutes
        ):
            self._set_price_issue(
                "invalid_today_prices",
                (
                    "PumpSteer price parsing failed: today's price list has missing, "
                    f"invalid or misaligned slots (today='{today_entity_id}'); "
                    "cannot safely map prices to time slots"
                ),
            )
            return [], [], 60, 0

        tomorrow_prices = self._parse_price_day(raw_tomorrow)
        if tomorrow_prices and not self._price_day_matches_slots(
            raw_tomorrow, now + timedelta(days=1), interval_minutes
        ):
            tomorrow_prices = None
        if tomorrow_prices is None:
            self._set_price_issue(
                "invalid_tomorrow_prices",
                (
                    "PumpSteer ignoring tomorrow's price list because it has missing, "
                    f"invalid or misaligned slots (tomorrow='{tomorrow_entity_id}'); "
                    "using today's prices only"
                ),
            )
        else:
            self._clear_price_issue(today_entity_id, tomorrow_entity_id)

        prices = today_prices + (tomorrow_prices or [])
        self._price_reference = sum(today_prices) / len(today_prices)
        if self._control_strategy == STRATEGY_HEPS:
            self._heps_intervals = self._build_heps_intervals(
                raw_today,
                today_prices,
                raw_tomorrow if tomorrow_prices is not None else [],
                tomorrow_prices or [],
                now,
                interval_minutes,
                include_solar=bool(cfg.get(HEPS_SOLAR_PLANNING_OPTION, False)),
            )

        # Cache price thresholds once per calendar day per entity.
        # Recomputing hourly caused mid-slot reclassification: P80 could shift
        # just enough to flip an ongoing expensive slot to normal, releasing the
        # brake unexpectedly. Daily caching keeps thresholds stable throughout
        # the day; they refresh at midnight when new price data arrives.
        today_date = now.strftime("%Y-%m-%d")
        recalc_thresholds = (
            self._price_thresholds_cached_date is None
            or self._price_thresholds_entity_id != today_entity_id
            or self._price_thresholds_cached_date != today_date
        )

        due = price_cache_refresh_due(
            now=now,
            entity_id=today_entity_id,
            today_prices=today_prices,
            cached_date=self._price_thresholds_cached_date,
            cached_entity_id=self._price_thresholds_entity_id,
        )
        thresholds = await async_get_price_thresholds(today_prices) if due else None
        transition = price_cache_transition(
            now=now,
            entity_id=today_entity_id,
            today_prices=today_prices,
            cached_date=self._price_thresholds_cached_date,
            cached_entity_id=self._price_thresholds_entity_id,
            cached_p30=self._cached_p30,
            cached_p80=self._cached_p80,
            thresholds=thresholds,
        )
        self._cached_p30, self._cached_p80 = transition.p30, transition.p80
        self._price_thresholds_cached_date = transition.date
        self._price_thresholds_entity_id = transition.entity_id
        if recalc_thresholds:
            midnight_grace = now.hour == 0 and now.minute < 15
            if transition.refreshed:
                _LOGGER.debug(
                    "Recomputed price thresholds: p30=%.3f p80=%.3f for entity %s (date=%s)",
                    self._cached_p30,
                    self._cached_p80,
                    today_entity_id,
                    today_date,
                )
                log_event(
                    "THRESHOLDS_SET",
                    p30=round(self._cached_p30, 4),
                    p80=round(self._cached_p80, 4),
                    date=today_date,
                )
            else:
                _LOGGER.debug(
                    "Price thresholds not cached yet (today_prices=%s, midnight_grace=%s), "
                    "keeping previous cached values: p30=%.3f p80=%.3f",
                    bool(today_prices),
                    midnight_grace,
                    self._cached_p30,
                    self._cached_p80,
                )
        self._p30 = self._cached_p30
        self._p80 = self._cached_p80

        if not math.isfinite(self._p30):
            self._p30 = 0.0
        if not math.isfinite(self._p80):
            self._p80 = 0.0

        categories = classify_price_list(prices, self._p30, self._p80)
        categories = filter_short_peaks(
            categories,
            interval_minutes,
            PEAK_FILTER_MIN_DURATION_MINUTES,
        )
        current_slot = compute_price_slot_index(now, interval_minutes, len(prices))

        # Capture the exact price value from the same parsed price snapshot and
        # slot index used for this control cycle's price classification. This
        # lets notifications and diagnostics report the price that actually
        # drove the mode decision, without re-reading a separate entity later.
        if 0 <= current_slot < len(prices):
            self._current_price = prices[current_slot]
            # Use elapsed time from local midnight, including repeated DST hours.
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            start = midnight.timestamp() + current_slot * interval_minutes * 60
            self._response_price_slot = (start, start + interval_minutes * 60)

        unit = get_attr(self.hass, today_entity_id, "unit_of_measurement")
        if isinstance(unit, str) and unit.strip():
            self._current_price_unit = unit.strip()

        return prices, categories, interval_minutes, current_slot

    @staticmethod
    def _sort_by_utc_start(items: List[Any]) -> List[Any]:
        """Sort fully timestamped, timezone-aware slots by their UTC start.

        Anything else is returned unchanged so the slot validator can reject it.
        Each price keeps its own timestamp, so sorting never moves a price
        to another slot.
        """
        keyed = []
        for item in items:
            if not isinstance(item, dict) or "start" not in item:
                return items
            try:
                start = datetime.fromisoformat(str(item["start"]))
            except (TypeError, ValueError):
                return items
            if start.utcoffset() is None:
                return items
            keyed.append((start.astimezone(timezone.utc), item))
        keyed.sort(key=lambda pair: pair[0])
        return [item for _, item in keyed]

    @staticmethod
    def _has_slot_timestamps(items: Any) -> bool:
        """True when every entry carries an explicit slot start time."""
        return (
            isinstance(items, list)
            and bool(items)
            and all(isinstance(item, dict) and "start" in item for item in items)
        )

    @staticmethod
    def _prefer_timestamped_prices(values: Any, detailed: Any) -> List[Any]:
        """Prefer explicit slot identity without rejecting numeric-only sensors."""
        if isinstance(detailed, list) and any(
            isinstance(item, dict) and ("start" in item or "end" in item)
            for item in detailed
        ):
            return detailed
        if isinstance(values, list):
            return values
        return detailed if isinstance(detailed, list) else []

    @staticmethod
    def _price_day_matches_slots(
        items: List[Any], day: datetime, interval_minutes: int
    ) -> bool:
        """Require a complete day and check explicit timestamps when supplied."""
        start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        if start.utcoffset() is not None:
            # Count elapsed slots, including 23/25-hour DST days.
            start = start.astimezone(timezone.utc)
            end = end.astimezone(timezone.utc)
        interval = timedelta(minutes=interval_minutes)
        if interval * len(items) != end - start:
            return False
        # Mixed timestamped and timestamp-free entries cannot be verified safely.
        has_timestamps = any(
            isinstance(item, dict) and ("start" in item or "end" in item)
            for item in items
        )
        for index, item in enumerate(items):
            if not has_timestamps:
                continue
            if not isinstance(item, dict) or "start" not in item or "end" not in item:
                return False
            try:
                slot_start = datetime.fromisoformat(str(item.get("start")))
                slot_end = datetime.fromisoformat(str(item.get("end")))
            except (TypeError, ValueError):
                return False
            if (
                slot_start != start + interval * index
                or slot_end != start + interval * (index + 1)
            ):
                return False
        return True

    @staticmethod
    def _parse_price_day(items: List[Any]) -> Optional[List[float]]:
        """Parse a day atomically so invalid slots cannot shift later prices."""
        prices: List[float] = []
        for item in items:
            value = PumpSteerSensor._extract_price(item)
            if value is None or not math.isfinite(value):
                return None
            prices.append(value)
        return prices

    @staticmethod
    def _extract_price(item: Any) -> Optional[float]:
        # bool is an int subclass, but never a valid electricity price.
        if item is None or isinstance(item, bool):
            return None

        if isinstance(item, dict):
            for key in ("value", "price"):
                if key in item:
                    return PumpSteerSensor._extract_price(item[key])
            return None

        if isinstance(item, (float, int)):
            return float(item)

        if isinstance(item, str):
            stripped = item.strip()
            if not stripped or stripped.lower() in ("unknown", "unavailable"):
                return None
            try:
                return float(stripped)
            except ValueError:
                return None

        return None

    async def _set_state(
        self,
        fake_temp: float,
        mode: str,
        extra: Dict[str, Any],
        now: datetime,
    ) -> None:
        cfg = self._cfg()
        limit = signal_limit(cfg)
        pi = extra.pop("_adaptive_pi", None)
        heps_pi = extra.pop("_heps_pi", None)
        block = extra.pop("_block", None)
        if mode not in (MODE_SUMMER, MODE_SAFE):
            extra["signal_limit_c"] = limit
            extra.setdefault("signal_limited", False)
            if fake_temp > limit or (pi is not None and pi > limit):
                extra["signal_limited"] = True
                baseline = (
                    pi
                    if pi is not None
                    else extra.get("outdoor_temperature", fake_temp)
                )
                for key in ("brake_factor", "preheat_factor"):
                    if key in extra:
                        extra[key] = round(
                            self._effective_factor(
                                extra[key], fake_temp, baseline, limit
                            ),
                            3,
                        )
                fake_temp = min(fake_temp, limit)
                if pi is not None:
                    pi = min(pi, limit)
                    extra["price_offset_c"] = round(fake_temp - pi, 2)
                    if "preheat_boost_c" in extra:
                        extra["preheat_boost_c"] = round(max(0.0, pi - fake_temp), 2)
                if mode != MODE_PRECOOL:
                    extra["heating_demand_c"] = round(
                        extra["outdoor_temperature"]
                        - (pi if pi is not None else fake_temp)
                        - extra.get("preheat_boost_c", 0.0),
                        2,
                    )
        sample = None
        if (
            self._adaptive_inputs is not None
            and pi is not None
            and mode in (MODE_PI, MODE_PREHEAT, MODE_BRAKING)
        ):
            try:
                fake_temp, extra, sample = self._adaptive_decision(
                    now, mode, fake_temp, pi, extra
                )
            except Exception:
                # This cycle still goes through Base validation and its single output path.
                self._recovery.interrupt()
                self._experience.start = None
                extra = {
                    **extra,
                    "adaptive_reason": "fallback",
                    "adaptive_fallback_reason": "error",
                }
                _LOGGER.debug("Adaptive decision unavailable", exc_info=True)
        else:
            self._recovery.interrupt()
        # Close an active bridge when another control branch takes over before
        # the normal-control bridge block is reached.
        if self._bridge_short_dip_active and mode != MODE_BRAKE_HOLD:
            log_event(
                "BRIDGE_SHORT_DIP_END",
                brake_factor=round(self._brake_ramp, 3),
                new_mode=mode,
            )
            self._bridge_short_dip_active = False

        if self._safe_mode_warned and mode != MODE_SAFE:
            _LOGGER.info(
                "PumpSteer exited SAFE MODE and returned to normal control (mode=%s)",
                mode,
            )
            log_event("SAFE_MODE_EXIT", new_mode=mode)
            self._safe_mode_warned = False
        # Live control can run with fewer rooms. The persisted PI tuple
        # belongs to the last complete observation, including its timestamp.
        if (
            not self._resume_from
            and self._temperature_cycle
            and self._temperature_cycle.complete_indoor
        ):
            self._control_memory = {
                _RESTORE_LAST_CONTROL_T: now.isoformat(),
                "control_basis": self._control_basis(
                    cfg,
                    extra.get("target_temperature"),
                    extra.get("aggressiveness"),
                ),
                "pi_integral": self._pi.integral,
                "preheat_ramp": self._preheat_ramp,
                "heps_brake": max(0.0, self._heps_applied),
                **({"heps_block": block} if block else {}),
            }
        elif not block:
            self._control_memory.pop("heps_block", None)
        self._last_control_t = now
        self._controller_held = False
        if mode not in (MODE_SUMMER, MODE_SAFE):
            fake_temp = min(fake_temp, limit)
            # Do not credit a price shift smaller than receiver resolution.
            reference = heps_pi if heps_pi is not None else pi
            if (
                extra.get("signal_limited")
                and reference is not None
                and extra.get("price_offset_c")
            ):
                paths = output_destinations(cfg)
                if "ohmigo" in paths:
                    tenths = uses_tenths(self.hass, self._config_entry, cfg)
                    diff = ohmigo_setpoint(fake_temp, tenths) - ohmigo_setpoint(
                        reference, tenths
                    )
                    extra["price_offset_c"] = round(diff, 2)
                elif not paths:
                    extra["price_offset_c"] = round(
                        round(fake_temp, 1) - round(reference, 1), 2
                    )
        self._state = round(fake_temp, 1)
        log_mode_change(
            old_mode=self._prev_mode,
            new_mode=mode,
            fake_temp=fake_temp,
            indoor=extra.get("indoor_temperature"),
            outdoor=extra.get("outdoor_temperature"),
            price_cat=extra.get("price_category"),
            p30=getattr(self, "_p30", None),
            p80=getattr(self, "_p80", None),
            brake_factor=extra.get("brake_factor"),
            ramp_in=extra.get("ramp_in_minutes"),
            comfort_floor=extra.get("comfort_floor_c"),
        )
        self._prev_mode = mode
        self._attributes = {
            "mode": mode,
            "fake_outdoor_temperature": self._state,
            "status": "ok",
            "last_updated": now.isoformat(),
            **extra,
            "price_reference": (
                round(self._price_reference, 4)
                if self._price_reference is not None
                else None
            ),
            "price_plan": self._price_plan,
            "price_plan_computed_at": (
                self._heps_plan_computed_at.isoformat()
                if self._heps_plan_computed_at is not None
                else None
            ),
            "price_plan_cached": self._heps_plan_cached,
        }

        inputs = self._temperature_cycle or self._read_temperature_inputs(
            cfg, prefer_backup=False
        )
        before = output_receipts(
            self._config_entry.entry_id, cfg, self._ohmigo_last_push
        )
        destinations = output_destinations(cfg)
        await self._push_validated_temperature(
            fake_temp,
            cfg,
            {
                "indoor_temp_entity": extra.get("indoor_temperature", inputs.indoor),
                "real_outdoor_entity": extra.get("outdoor_temperature", inputs.outdoor),
            },
        )

        after = {}
        written = set()
        output_confirmed = False
        try:
            after = output_receipts(
                self._config_entry.entry_id, cfg, self._ohmigo_last_push
            )
            written = {
                path
                for path, stamp in after.items()
                if stamp is not None and stamp != before.get(path)
            }
            if not self._options_update_pending and cfg == self._cfg():
                # A timestamp retained for Base scheduling belongs to its old
                # receiver until an actual dispatch advances it on this route.
                self._confirmed_output_destinations = {
                    path: target
                    for path, target in destinations.items()
                    if path in written
                    or self._confirmed_output_destinations.get(path) == target
                }
            output_confirmed = (
                self._confirmed_output_destinations == destinations
                and adaptive_output_ready(
                    self.hass,
                    self._config_entry,
                    cfg,
                    self._ohmigo_last_push,
                    dt_util.now(),
                )
            )
        except Exception:
            output_confirmed = False
            if self._adaptive_inputs is not None:
                _LOGGER.debug("Unable to confirm adaptive output path", exc_info=True)
        if self._adaptive_inputs is not None:
            self._adaptive_transport_ok = output_confirmed

        if (
            self._attributes.get("status") != "ok"
            or self._options_update_pending
            or cfg != self._cfg()
        ):
            action_confirmed = False
            accounting_basis = "cycle_interrupted"
        elif not destinations:
            action_confirmed = True
            accounting_basis = "sensor_only_estimate"
        elif output_confirmed:
            action_confirmed = True
            accounting_basis = (
                "confirmed_output_estimate"
                if "ohmigo" in destinations and "gos" not in destinations
                else "dispatched_output_estimate"
            )
        else:
            action_confirmed = False
            accounting_basis = "unconfirmed_output"
        self._send_savings_sample(
            now,
            extra.get("price_offset_c", 0.0),
            action_confirmed=action_confirmed,
            accounting_basis=accounting_basis,
        )

        nominal_sources = (
            inputs.configured > 0
            and len(inputs.rows) == inputs.configured
            and inputs.outdoor_entity == cfg.get("real_outdoor_entity")
        )
        if (
            sample is not None
            and self._adaptive_temperatures_valid(cfg)
            and self._adaptive_transport_ok
            and self._attributes.get("status") == "ok"
            and not self._options_update_pending
            and nominal_sources
        ):
            try:
                margin, outdoor, water, shortfall, decided_at = sample
                reported_at = (
                    inputs.indoor_latest_report_time or inputs.indoor_report_time
                )
                oldest_reported_at = inputs.indoor_report_time
                sent = {}
                tenths = uses_tenths(self.hass, self._config_entry, cfg)
                for path in written:
                    sent[path] = (
                        (
                            ohmigo_setpoint(fake_temp, tenths),
                            ohmigo_setpoint(pi, tenths),
                        )
                        if path == "ohmigo"
                        else (fake_temp, pi)
                    )
                if not after:
                    sent["sensor"] = (self._state, round(pi, 1))
                self._recovery.observe(
                    decided_at,
                    mode,
                    shortfall,
                    reported_at,
                    sent,
                    oldest_reported_at=oldest_reported_at,
                    margin=margin,
                )
                # Freeze only bounded primitives. The HA save callback never runs a learner.
                if self._recovery.history:
                    encoded = json.dumps(
                        self._recovery.dump(), separators=(",", ":"), allow_nan=False
                    )
                    self._recovery_snapshot = encoded if len(encoded) <= 1024 else None
                else:
                    self._recovery_snapshot = None
                advice = self._attributes.get("heatpump_advice") or {}
                reported_hp = (
                    advice.get("reported") if isinstance(advice, dict) else None
                )
                heating_off = (
                    isinstance(reported_hp, dict)
                    and reported_hp.get("space_heating") is False
                )
                self._experience.observe(
                    decided_at,
                    margin,
                    outdoor,
                    water,
                    mode == MODE_PI and self._brake_ramp == 0,
                    reported_at,
                    paths=after,
                    sent=sent,
                    oldest_reported_at=oldest_reported_at,
                    headroom=self._preheat_headroom(self._aggressiveness(cfg)),
                    heating_off=heating_off,
                )
                if self._experience.hours:
                    exp_payload = self._experience.dump()
                    exp_encoded = json.dumps(
                        exp_payload, separators=(",", ":"), allow_nan=False
                    )
                    while len(exp_encoded) > 4096 and len(exp_payload["hours"]) > 1:
                        exp_payload["hours"].pop(0)
                        exp_encoded = json.dumps(
                            exp_payload, separators=(",", ":"), allow_nan=False
                        )
                    self._experience_snapshot = (
                        exp_encoded if len(exp_encoded) <= 4096 else None
                    )
                else:
                    self._experience_snapshot = None
            except Exception:
                self._recovery_snapshot = None
                self._experience_snapshot = None
                self._experience = PreheatExperience()
                self._recovery = RecoveryExperience()
                _LOGGER.debug(
                    "Discarded incomplete adaptive observation", exc_info=True
                )
        elif self._adaptive_inputs is not None:
            self._recovery.interrupt()
            self._experience.start = None

        if self._attributes.get("status") == "ok":
            reason = self._thermal_learning_reason
            if self._options_update_pending or cfg != self._cfg():
                reason = "settings_changed"
            elif not action_confirmed:
                reason = "unconfirmed_output"
            elif extra.get("external_heat_active") or extra.get(
                "external_heat_afterheat"
            ):
                reason = "external_heat"
            self._report_shadow(reason, now)


class PumpSteerInputTemperatureSensor(SensorEntity):
    """Expose one qualified control input without reading its source again."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_native_unit_of_measurement = "°C"
    _attr_device_class = "temperature"
    _attr_state_class = "measurement"
    _attr_native_value = None
    _attr_extra_state_attributes: Optional[Dict[str, Any]] = None

    def __init__(self, controller: PumpSteerSensor, key: str) -> None:
        self._controller = controller
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{controller.unique_id}_{key}"
        self._attr_device_info = controller._attr_device_info

    @property
    def available(self) -> bool:
        return self._attr_native_value is not None

    @property
    def extra_state_attributes(self) -> Optional[Dict[str, Any]]:
        return self._attr_extra_state_attributes

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                self._controller._input_temperature_signal,
                self._async_update_from_controller,
            )
        )
        if not self._controller._update_in_progress:
            self._async_update_from_controller()

    @callback
    def _async_update_from_controller(self) -> None:
        value = self._controller._input_temperatures.get(self._key)
        attrs = self._controller._input_temperature_attributes.get(self._key)
        if (
            value != self._attr_native_value
            or attrs != self._attr_extra_state_attributes
        ):
            self._attr_native_value = value
            self._attr_extra_state_attributes = attrs
            self.async_write_ha_state()


class ThermalOutlookSensor(SensorEntity):
    """Exposes ThermalOutlook as a HA sensor for visualization and debugging."""

    _attr_has_entity_name = True
    _attr_translation_key = "thermal_outlook"
    _attr_icon = "mdi:weather-partly-cloudy"
    _attr_should_poll = True

    def __init__(
        self, hass: HomeAssistant, config_entry: ConfigEntry, weather_cache=None
    ) -> None:
        self._weather_cache = weather_cache
        self.hass = hass
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_thermal_outlook"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, config_entry.entry_id)},
            name="PumpSteer",
            manufacturer="PumpSteer",
            model="Heat Pump Controller",
            sw_version=SW_VERSION,
        )
        from .forecast import ThermalOutlook

        self._outlook: Optional[ThermalOutlook] = ThermalOutlook(
            night_min_temp=None,
            day_max_temp=None,
            hours_below_threshold=0,
            effective_temp_now=None,
            warming_trend=False,
            cooling_trend=False,
            precool_risk=False,
            preheat_worthwhile=False,
            preheat_strength=0.0,
        )

    @property
    def state(self) -> str:
        if self._outlook is None:
            return "unavailable"
        if self._outlook.preheat_worthwhile:
            return "preheat"
        if self._outlook.precool_risk:
            return "precool"
        return "idle"

    @property
    def extra_state_attributes(self) -> dict:
        if self._outlook is None:
            return {}
        o = self._outlook
        return {
            "night_min_temp": o.night_min_temp,
            "day_max_temp": o.day_max_temp,
            "hours_below_threshold": o.hours_below_threshold,
            "effective_temp_now": (
                round(o.effective_temp_now, 1)
                if o.effective_temp_now is not None
                else None
            ),
            "warming_trend": o.warming_trend,
            "cooling_trend": o.cooling_trend,
            "precool_risk": o.precool_risk,
            "preheat_worthwhile": o.preheat_worthwhile,
            "preheat_strength": round(o.preheat_strength, 2),
            "expected_drop_c": o.expected_drop_c,
        }

    async def async_update(self) -> None:
        """Fetch forecast and compute ThermalOutlook."""
        from .forecast import async_build_forecast, analyze_thermal_outlook

        cfg = {**self._config_entry.data, **self._config_entry.options}
        weather_entity = cfg.get("weather_entity")
        price_entity = cfg.get("electricity_price_entity")
        summer_threshold = float(cfg.get("summer_threshold", DEFAULT_SUMMER_THRESHOLD))

        if not weather_entity or not price_entity:
            return
        try:
            points = await async_build_forecast(
                self.hass,
                price_entity_id=price_entity,
                weather_entity_id=weather_entity,
                horizon_hours=24,
                cache=self._weather_cache,
                diagnostic=True,
            )
            self._outlook = analyze_thermal_outlook(
                points,
                summer_threshold=summer_threshold,
                now_hour=dt_util.now().hour,
            )
        except Exception as err:
            _LOGGER.debug("ThermalOutlookSensor update failed: %s", err)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    from .pump_log import setup_pump_log

    await hass.async_add_executor_job(setup_pump_log)
    from .savings_sensor import PumpSteerSavingsSensor

    sensor = PumpSteerSensor(hass, config_entry)
    outlook_sensor = ThermalOutlookSensor(hass, config_entry, sensor._weather_cache)
    async_add_entities(
        [
            sensor,
            outlook_sensor,
            PumpSteerInputTemperatureSensor(sensor, "indoor_temperature"),
            PumpSteerInputTemperatureSensor(sensor, "outdoor_temperature"),
            # Created before the first control cycle can emit a sample.
            PumpSteerSavingsSensor(
                hass, config_entry.entry_id, sensor._attr_device_info
            ),
        ],
        update_before_add=False,
    )
