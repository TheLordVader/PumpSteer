import asyncio
import hashlib
import json
import logging
from datetime import datetime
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

from . import telemetry
from .extra_zones import ExtraZoneController
from .external_heat import (
    ExternalHeatState,
    ExternalHeatTracker,
    normalize_external_heat_sources,
)
from .temperature_inputs import (
    observation_reports,
    read_inputs,
    report_cutoff,
    room_readings,
)
from .response import ResponseHistory
from .thermal_model import SOLAR_DOWNWEIGHT_WM2, ThermalModel

from .const import (
    CONF_EXTERNAL_HEAT_SOURCES,
    CONTROL_STRATEGY_OPTION,
    DEFAULT_CONTROL_STRATEGY,
    EXTERNAL_HEAT_KEYS,
    HEATPUMP_POWER_ENTITY,
    CONF_MIN_BRAKE_PRICE,
    NAME_OPTIONS,
    NOTIFICATION_COOLDOWN_OPTION,
    NOTIFICATION_LEVEL_OPTION,
    SAVINGS_KWH_OPTION,
    SHOW_ESTIMATED_SAVINGS_OPTION,
    SHOW_PANEL_OPTION,
    STRATEGY_BASE,
    STRATEGY_HEPS,
    HEPS_SOLAR_PLANNING_OPTION,
)
from .control import PIController
from .control_memory import SAFE_MODE_STATE_HOLD_SECONDS, ControlMemory
from .strategy import (
    CycleContext,
    effective_factor,
    evaluate_control_step,
)
from .price_planner import (
    PriceInterval,
)
from .electricity_price import (
    PRICE_NORMAL,
    PriceThresholds,
    build_price_plan,
    compute_block_key,
    minutes_until_expensive,
    resolve_price_snapshot,
)
from .holiday import async_update_holiday
from .ohmigo import (
    output_receipts_valid,
    async_push_ohmigo,
    ohmigo_setpoint,
    current_receiver,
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
from .settings import (
    PUMPSTEER_VERSION,
    BRAKE_DELTA_C,
    BRAKE_HOLD_MINUTES,
    DEFAULT_AGGRESSIVENESS,
    DEFAULT_HOUSE_INERTIA,
    DEFAULT_SUMMER_THRESHOLD,
    DEFAULT_TARGET_TEMP,
    HOLIDAY_TEMP,
    MAX_FAKE_TEMP,
    signal_limit,
    MIN_FAKE_TEMP,
    PID_INTEGRAL_CLAMP,
    PID_KD,
    PID_KI,
    PID_KP,
    PID_OUTPUT_CLAMP,
    PRECOOL_LOOKAHEAD,
    PREHEAT_ON_MISSING_FORECAST,
    RAMP_OUT_FACTOR,
    RAMP_MAX_MINUTES,
    RAMP_MIN_MINUTES,
    RAMP_SCALE,
    resolve_comfort_band,
)
from .utils import safe_float, temperature_reading

_LOGGER = logging.getLogger(__name__)

DOMAIN = "pumpsteer"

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


def _load_json_str(primary: Any, legacy: Any = None) -> Any:
    raw = primary or legacy
    return json.loads(raw) if isinstance(raw, str) and raw else None


def room_identities(hass: Any, inputs: Any) -> tuple[Dict[str, str], Dict[str, float]]:
    """Map each indoor sensor onto a weight-independent physical room id."""
    readings = room_readings(hass, inputs)
    return (
        {r.entity_id: r.room_id for r in readings},
        {r.entity_id: r.weight for r in readings},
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
            "price_plan",
            "response_detail",
            "heps_comparison_price",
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
        self._input_temperature_signal = (
            f"{DOMAIN}_{config_entry.entry_id}_input_temperatures"
        )
        self._zone_controller = ExtraZoneController(
            self,
            track_state_change=lambda *args, **kwargs: async_track_state_change_event(
                *args, **kwargs
            ),
            call_later=lambda *args, **kwargs: async_call_later(*args, **kwargs),
        )
        self._state: Optional[float] = None
        self._attributes: Dict[str, Any] = {}
        self._confirmed_output_destinations = {}
        # Only live, qualified inputs; never populated from restored attributes.
        self._input_temperatures: Dict[str, Optional[float]] = {}
        self._input_temperature_attributes: Dict[str, Optional[Dict[str, Any]]] = {}
        self._ohmigo_last_push = None
        self._ohmigo_safe_sent = False
        self._ohmigo_provisional = None
        self._retry_interrupted = False
        self._sent_brake = None
        self._temperature_reported_after: Optional[datetime] = None
        self._remove_start_listener = None
        self._temperature_unloaded = False
        self._cold_limit = False
        self._comfort_sample = None
        self._temperature_cycle = None
        self._recovering_primary: Optional[str] = None
        self._update_in_progress = False
        self._options_update_pending = False

        self._pi = PIController()
        self._pi_precool_paused: bool = False
        # Keep the 3.5 rollback payload separate from current learning.
        self._legacy_thermal = {}
        self._legacy_shadow = None
        self._thermal_model = ThermalModel()
        self._response = ResponseHistory()
        self._run_stats = telemetry.RunStats()
        self._external_heat = ExternalHeatTracker()
        self._last_external_heat_state: Optional[ExternalHeatState] = None
        self._external_heat_sources_cache: Optional[
            Tuple[Tuple[Any, ...], List[Dict[str, Any]]]
        ] = None
        self._heps_plan_cache: Optional[
            Tuple[Any, List[Tuple[datetime, Dict[str, Any]]]]
        ] = None
        self._heps_plan_computed_at: Optional[datetime] = None
        self._heps_plan_cached: bool = False
        # Thermal Learning is observational and cannot change control output.
        self._thermal_learning_active: bool = False
        self._thermal_learning_reason: str = "not_evaluated"
        self._cycle_plant_state: Optional[Tuple[datetime, telemetry.PlantState]] = None
        from .forecast import WeatherCache

        self._weather_cache = WeatherCache()
        self._last_forecast_points: List[Any] = []
        self._last_pi_result = None
        self._memory = ControlMemory()
        self._heps_intervals: List[PriceInterval] = []
        self._control_strategy: str = self._control_strategy_mode(self._cfg())
        self._thresholds = PriceThresholds()
        self._current_price: Optional[float] = None
        self._response_price_slot = None
        self._current_price_unit: Optional[str] = None
        # Display/estimation only; never read by control decisions.
        self._price_reference: Optional[float] = None
        self._price_plan: List[Dict[str, Any]] = []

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
            sw_version=PUMPSTEER_VERSION,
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
        cfg = self._cfg()
        if entity := cfg.get("ohmigo_entity"):
            attrs["ohmigo_resolution"] = receiver_diagnostics(
                self.hass, self._config_entry, entity
            )
        if self._zone_controller.diagnostics:
            attrs["extra_temperature_zones"] = self._zone_controller.diagnostics
        if self._temperature_cycle is not None and self._input_temperatures:
            attrs["temperature_sources"] = self._temperature_cycle.coverage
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

    # Compatibility accessors delegating to ExtraZoneController and ControlMemory.
    @property
    def extra_restore_state_data(self):
        """Snapshot controller memory and independent restore payloads."""
        from homeassistant.helpers.restore_state import ExtraStoredData

        thermal = self._legacy_thermal.copy()
        thermal["external_heat_profiles_json"] = json.dumps(
            self._external_heat.export_profiles()
        )
        thermal["room_observations_v1"] = self._external_heat.export_observations()
        zones = self._zone_controller.export_restore()

        receiver = declared_receiver(self.hass, self._config_entry)
        snapshot = {
            **self._memory.export_restore(),
            "thermal_model": thermal,
            "cooling_v1": self._thermal_model.export_state(),
            "response_v1": self._response.export(),
        }
        if self._cold_limit:
            snapshot["cold_limit"] = True
        if self._legacy_shadow is not None:
            snapshot["thermal_shadow"] = self._legacy_shadow
        if receiver:
            snapshot["declared_receiver"] = receiver
        if zones:
            snapshot["extra_temperature_zones"] = zones

        class _BrakeData(ExtraStoredData):
            def as_dict(self):
                return snapshot.copy()

        return _BrakeData()

    async def async_added_to_hass(self) -> None:
        now = dt_util.now()
        self._temperature_reported_after = None if self.hass.is_running else now
        self._temperature_unloaded = False
        self._zone_controller.started_at = now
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
            self._zone_controller.restore = last.attributes.get(
                "extra_temperature_zones", {}
            )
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
                        "thermal_tau_ci_low_hours",
                        "thermal_tau_ci_high_hours",
                        "heps_adaptive_active",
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
            self._cold_limit = data.get("cold_limit") is True
            restore_receiver(
                self.hass, self._config_entry, data.get("declared_receiver")
            )
            self._memory.restore_from_extra(data, now, self._control_strategy)
            if "extra_temperature_zones" in data:
                self._zone_controller.restore = data["extra_temperature_zones"]
        self._zone_controller.restore_from(self._zone_controller.restore)
        _LOGGER.debug(
            "PumpSteer restored brake state: ramp=%.3f last_t=%s last_exp=%s",
            self._memory.brake_ramp,
            self._memory.brake_last_t,
            self._memory.brake_last_expensive_t,
        )

        self._restore_learning_state(data, now)

        # Wait until Home Assistant is fully started before the first real update.
        # If HA is already running (for example on reload), update immediately.
        if self.hass.is_running:
            await self.async_update()
            self.async_write_ha_state()
        else:
            self._remove_start_listener = self.hass.bus.async_listen_once(
                "homeassistant_started", self._handle_ha_started
            )

    def _restore_learning_state(self, data: Any, now: datetime) -> None:
        """Restore thermal model and external heat profiles from extra restore data."""
        thermal_data = (
            data.get("thermal_model")
            if isinstance(data, dict) and isinstance(data.get("thermal_model"), dict)
            else {}
        )
        try:
            restored_ext = _load_json_str(
                thermal_data.get("external_heat_profiles_json"),
                self._attributes.pop("external_heat_profiles_json", None),
            )
            if restored_ext is not None:
                self._external_heat.restore_profiles(restored_ext)
        except Exception:
            self._external_heat = ExternalHeatTracker()
            _LOGGER.warning(
                "Discarded unreadable external heat profiles", exc_info=True
            )
        self._external_heat.restore_observations(
            thermal_data.get("room_observations_v1"), now
        )
        try:
            current = data.get("cooling_v1") if isinstance(data, dict) else None
            if isinstance(data, dict):
                self._legacy_shadow = data.get("thermal_shadow")
            # Early 3.6 used the 3.5 key for incompatible five-field rows.
            # Only pass genuine legacy data back to the legacy reader.
            if (
                "thermal_k_samples" in thermal_data
                or "thermal_learning_sessions" in thermal_data
            ):
                self._legacy_thermal = dict(thermal_data)
            self._thermal_model.restore_state(
                current if isinstance(current, dict) else thermal_data, self._attributes
            )
        except Exception:
            self._thermal_model = ThermalModel()
            _LOGGER.warning("Discarded unreadable thermal history", exc_info=True)
        self._response.restore(
            data.get("response_v1") if isinstance(data, dict) else None, now.timestamp()
        )
        for _legacy_attr in (
            "thermal_clean_sessions_json",
            "thermal_k_restore",
            "thermal_k_valid",
            "thermal_external_heat_rejections",
            "thermal_last_session_status",
            "heps_replacement_offset_c",
            "heps_replacement_reason",
            "heps_thermal_coupling_enabled",
            "heps_solar_planning_enabled",
        ):
            self._attributes.pop(_legacy_attr, None)

    async def async_will_remove_from_hass(self) -> None:
        """Cancel options update listener on unload."""
        self._temperature_unloaded = True
        self._weather_cache.clear()
        await self._zone_controller.async_unload()
        self._temperature_cycle = None
        self._recovering_primary = None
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
        self._retry_interrupted = False
        # HA can run the sensor listener before the integration listener.
        # Bind the new receiver before this callback can dispatch a write.
        if previous.get("ohmigo_entity") != self._options_snapshot.get("ohmigo_entity"):
            watch_receiver(hass, entry)
        self._external_heat_sources_cache = None
        self._heps_plan_cache = None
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
        destinations = output_destinations(self._options_snapshot)
        self._confirmed_output_destinations = {
            path: target
            for path, target in self._confirmed_output_destinations.items()
            if destinations.get(path) == target
        }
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
            and fired.timestamp() <= now.timestamp()
            else now
        )
        self._zone_controller.started_at = self._temperature_reported_after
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
            and key != "heatpump_observations"
        }
        return control

    def _cfg(self) -> Dict[str, Any]:
        return self._control_options(self._entry_options())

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

    def _finish_brake(self):
        """Close a completed learning phase once. Resets never train."""
        if self._memory.was_braking_last_cycle:
            self._memory.was_braking_last_cycle = False

    def _handle_strategy_transition(self, strategy: str, now: datetime) -> None:
        """Reset ramp/slew state cleanly when switching between Base and HEPS."""
        if strategy == self._control_strategy:
            return
        self._control_strategy = strategy
        self._memory.on_strategy_change(now, self._pi)
        self._heps_plan_cache = None
        self._heps_plan_computed_at = None
        self._heps_plan_cached = False
        self._bridge_short_dip_active = False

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

        def fallback(issue: str, message: str) -> float:
            self._set_helper_issue(helper_key, issue, message)
            return default

        cfg_raw = cfg.get(helper_key)
        if cfg_raw is not None:
            parsed_cfg = safe_float(cfg_raw)
            if parsed_cfg is not None:
                self._clear_helper_issue(helper_key, None)
                return parsed_cfg
            return fallback(
                "invalid_option",
                f"PumpSteer helper '{helper_key}' has invalid configured value "
                f"'{cfg_raw}', falling back to default {default}",
            )

        entity_id = self._number_entity_id(helper_key)
        if not entity_id:
            return fallback(
                "missing_entity",
                f"PumpSteer helper '{helper_key}' has no number entity "
                f"(entry_id={self._config_entry.entry_id}), falling back to default {default}",
            )

        state_obj = self.hass.states.get(entity_id)
        if state_obj is None:
            return fallback(
                "entity_not_found",
                f"PumpSteer helper '{helper_key}' entity '{entity_id}' not found, "
                f"falling back to default {default}",
            )

        state_raw = state_obj.state
        if state_raw in ("unknown", "unavailable", None):
            return fallback(
                "temporarily_unavailable",
                f"PumpSteer helper '{helper_key}' entity '{entity_id}' is "
                f"temporarily unavailable (state={state_raw}), falling back to default {default}",
            )

        parsed = safe_float(state_raw)
        if parsed is None:
            return fallback(
                "invalid_state",
                f"PumpSteer helper '{helper_key}' entity '{entity_id}' has invalid "
                f"state '{state_raw}', falling back to default {default}",
            )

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

    _build_price_plan = staticmethod(build_price_plan)
    _minutes_until_expensive = staticmethod(minutes_until_expensive)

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

    def _log_event(self, *args, **kwargs) -> None:
        log_event(*args, **kwargs)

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
        model = self._thermal_model

        def rounded(value, digits=3):
            return round(value, digits) if value is not None else None

        return {
            "control_strategy": self._control_strategy,
            "heating_demand_c": round(heating_demand_c, 2),
            "indoor_temperature": indoor,
            "target_temperature": target,
            "outdoor_temperature": outdoor,
            "price_category": price_category,
            "current_price": rounded(self._current_price, 4),
            "current_price_unit": self._current_price_unit,
            "aggressiveness": aggressiveness,
            "p30": round(self._thresholds.p30, 3),
            "p80": round(self._thresholds.p80, 3),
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
            "thermal_k": round(model.k, 4),
            "thermal_tau_hours": round(model.tau_hours, 2),
            "thermal_tau_prior_hours": round(model.tau_prior_hours, 2),
            "thermal_tau_valid": model.tau_valid,
            "thermal_tau_source": model.tau_source,
            "thermal_clean_sessions": model.clean_session_count,
            "thermal_confidence_percent": round(model.confidence * 100, 1),
            "thermal_learning_active": self._thermal_learning_active,
            "thermal_learning_reason": self._thermal_learning_reason,
        }

    def _assess_plant(self, cfg: Dict[str, Any], now: datetime) -> telemetry.PlantState:
        """Assess plant state once per update cycle while keeping direct calls fresh."""
        cached = self._cycle_plant_state
        if cached is not None and cached[0] == now:
            return cached[1]
        try:
            plant = telemetry.assess_plant_state(self.hass, cfg, now)
        except Exception:  # noqa: BLE001 — passive observation must never break live control
            _LOGGER.debug("Plant assessment failed; failing closed", exc_info=True)
            plant = telemetry.PlantState(
                "unknown", True, None, False, True, "assessment_error"
            )
        if self._update_in_progress:
            self._cycle_plant_state = (now, plant)
        return plant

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
        external_heat_observed: bool = False,
        external_afterheat_observed: bool = False,
        idle_driven: bool = False,
        summer_threshold: Optional[float] = None,
    ) -> None:
        """Observe clean idle cooling using shared assess_plant_state()."""
        del target_temp, fake_temp
        cfg = self._entry_options()
        plant = self._assess_plant(cfg, now)
        if plant.disturbed:
            self._thermal_model.cancel_segment("heatpump_disturbance")
            self._thermal_learning_active = False
            self._thermal_learning_reason = plant.reason
            return
        if plant.has_telemetry:
            basis = "verified_idle"
            if plant.load == "unknown_meter":
                self._thermal_model.cancel_segment("heatpump_unknown")
                active, reason = False, "heatpump_unknown"
            elif plant.load == "starting":
                # Preserve already-verified idle cooling up to its last safe sample.
                active, reason = False, plant.reason
            elif idle_driven:
                cool_enough = (
                    summer_threshold is None or outdoor <= summer_threshold - 2.0
                )
                active = bool(plant.confirmed_idle and cool_enough)
                reason = (
                    "verified_idle"
                    if active
                    else ("outdoor_too_warm" if not cool_enough else plant.reason)
                )
        else:
            basis = "commanded_brake"
        cycle = self._temperature_cycle
        room_ids: Dict[str, str] = {}
        room_reports: Optional[Dict[str, Optional[float]]] = None
        if cycle is not None:
            room_ids, _ = room_identities(self.hass, cycle)
            self._thermal_model.set_active_rooms(room_ids)
            if active and not cycle.complete_indoor:
                self._thermal_model.cancel_segment("temperature_sources_changed")
                active, reason = False, "temperature_sources_changed"
            if sensor_temps is None:
                sensor_temps = {
                    eid: temp for eid, _, temp in cycle.rows if temp is not None
                }
            cutoff = report_cutoff(
                cfg,
                now,
                self._temperature_reported_after,
                outdoor=False,
                require_age=True,
            )
            room_reports = observation_reports(self.hass, cycle, cutoff, per_room=True)
        if active and self._control_strategy == STRATEGY_BASE:
            _, solar_wm2 = self._current_solar_wm2(cfg, now)
            if self._get_external_heat_sources(cfg):
                observed = self._read_external_heat_state(cfg, now, indoor)
                external_heat_observed = (
                    observed.learning_blocked
                    or self._external_heat.awaiting_observations
                )
                external_afterheat_observed = observed.afterheat
        self._thermal_model.observe(
            active=active,
            now=now,
            indoor=indoor,
            outdoor=outdoor,
            sensor_temps=sensor_temps,
            room_ids=room_ids or None,
            room_reports=room_reports or None,
            solar_wm2=solar_wm2,
            sh_power_kw=plant.power_kw,
            compressor_on=(
                True
                if plant.load == "high"
                else (False if plant.confirmed_idle else None)
            ),
            external_heat_observed=external_heat_observed,
            external_afterheat_observed=external_afterheat_observed,
            basis=basis,
        )

        self._thermal_learning_active = self._thermal_model.segment_active
        self._thermal_learning_reason = (
            self._thermal_model.last_session_status
            if active and not self._thermal_learning_active
            else reason
        )

    async def _enter_safe_mode(
        self,
        reason: str,
        outdoor: Optional[float],
        now: datetime,
        *,
        reason_code: str | None = None,
    ) -> None:
        self._comfort_sample = None
        self._response.interrupt()
        self._thermal_model.cancel_segment(reason_code or "safe_mode")
        self._thermal_learning_active = False
        self._external_heat.observe_composition(None)
        self._thermal_learning_reason = "safe_mode"
        self._memory.clear_heps_runtime(now=now)
        if not self._safe_mode_warned:
            _LOGGER.warning(
                "PumpSteer entered SAFE MODE: %s — optimization paused",
                reason,
            )
            self._safe_mode_warned = True
            log_event("SAFE_MODE_ENTER", reason=reason)
        else:
            _LOGGER.debug("PumpSteer safe mode still active: %s", reason)

        controller_state = self._memory.hold_or_reset(now, self._pi)
        self._last_pi_result = None

        if outdoor is not None:
            output = self._winter_output(outdoor, self._cfg())
            self._state = round(output, 1)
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
                output, self._cfg(), {"real_outdoor_entity": outdoor}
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

    def _control_basis(self, cfg, target, aggressiveness):
        # Store only a fingerprint, never receiver templates or private options.
        inputs = self._temperature_cycle
        if not inputs or not inputs.complete_indoor:
            return None
        basis = [
            {k: v for k, v in cfg.items() if k != CONF_MIN_BRAKE_PRICE},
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
        return compute_block_key(
            self._heps_intervals,
            self._current_price_unit,
            start,
            end,
            SAFE_MODE_STATE_HOLD_SECONDS,
        )

    def _resume_control(self, cfg, target, aggressiveness, now):
        """Consume once, after normal input validation and before any PI preview."""
        if self._memory.resume_from is None:
            return None

        def match_heps_block(end, proof):
            current = self._block_key(now.timestamp(), end)
            if not current:
                return False
            # Last insertion is the slot containing now.
            key = next(reversed(current[1]))
            return proof.get(key) == current[1][key]

        previous_snapshot = self._memory.snapshot
        basis = (
            self._control_basis(cfg, target, aggressiveness)
            if self._temperature_cycle.complete_indoor
            else None
        )
        if (
            basis
            and previous_snapshot.get("preheat_off_basis")
            and not self._preheat_enabled(cfg)
            and previous_snapshot["preheat_off_basis"]
            == self._control_basis(
                {k: v for k, v in cfg.items() if k != "max_preheat_rise_c"},
                target,
                aggressiveness,
            )
        ):
            previous_snapshot["control_basis"] = basis
        result = self._memory.try_resume(
            now,
            complete_indoor=self._temperature_cycle.complete_indoor,
            is_backup_outdoor=(
                self._temperature_cycle.outdoor_entity
                == cfg.get("outdoor_temp_entity_2")
            ),
            basis=basis,
            integral_clamp=float(cfg.get("pid_integral_clamp", PID_INTEGRAL_CLAMP)),
            strategy=self._control_strategy,
            pi=self._pi,
            match_heps_block=match_heps_block,
        )
        if (
            self._memory.resume_from is None
            and self._memory.snapshot is previous_snapshot
            and basis
            and basis == previous_snapshot.get("control_basis")
        ):
            self._prev_aggressiveness = aggressiveness
        return result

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
        if previous and inputs.source_identity != previous.source_identity:
            self._response.interrupt()
            self._thermal_model.cancel_segment("temperature_sources_changed")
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
        return all(
            value is not None
            and value
            == (current.outdoor if key == "real_outdoor_entity" else current.indoor)
            for key, value in expected.items()
        )

    def _clear_input_temperatures(self) -> None:
        self._input_temperatures = {}
        self._input_temperature_attributes = {}

    async def _temperature_interrupted(
        self, cfg, previous=None, *, source_fault=False
    ) -> None:
        # A newer valid sample invalidates the grant, not the physical history.
        # Don't run the controller twice. Publish the last completed result as
        # unconfirmed until the next regular calculation, not the pending one.
        cycle = self._temperature_cycle
        if (
            not source_fault
            and not self._temperature_unloaded
            and cycle
            and self._cfg() == cfg
        ):
            current = self._read_temperature_inputs(
                cfg,
                prefer_backup=cycle.outdoor_entity == cfg.get("outdoor_temp_entity_2"),
            )
            if (
                current.source_identity == cycle.source_identity
                and current.indoor_composition == cycle.indoor_composition
                and current.indoor is not None
                and current.outdoor is not None
                and self._attributes.get("mode") != MODE_SAFE
            ):
                if previous is not None:
                    self._state, self._attributes = previous
                self._attributes = {
                    **self._attributes,
                    "temperature_input_status": "interrupted",
                    "receiver_state": "unverified",
                }
                self._input_temperatures = {
                    "indoor_temperature": current.indoor,
                    "outdoor_temperature": current.outdoor,
                }
                self._input_temperature_attributes = {
                    "indoor_temperature": current.indoor_attributes
                }
                return
        self._comfort_sample = None
        self._clear_input_temperatures()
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

    async def _push_validated_temperature(
        self, fake_temp, cfg, expected, previous=None
    ) -> bool:
        if not cfg.get("ohmigo_entity") and not cfg.get("modbus_service"):
            return True
        interrupted = False

        source_fault = False

        def source_event(event):
            # Inspect the event itself. HA may already show the next reading.
            nonlocal source_fault
            if source_fault:
                return
            source_fault = True
            data = getattr(event, "data", {})
            old, new = data.get("old_state"), data.get("new_state")
            if old is None or new is None:
                return
            cycle = self._temperature_cycle
            outdoor = bool(cycle and data.get("entity_id") == cycle.outdoor_entity)
            _, issue = temperature_reading(
                new, self._temperature_cutoff(cfg, outdoor=outdoor)
            )
            if issue:
                return

            def channel(state):
                attrs = state.attributes
                return (
                    attrs.get("selected_source"),
                    attrs.get("source_weights"),
                    set(attrs.get("source_temperatures_used") or {}),
                )

            source_fault = channel(old) != channel(new)

        def interrupt():
            nonlocal interrupted
            interrupted = True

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
            provisional = safe or self._memory.resume_from is not None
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
            release = (
                not provisional
                and self._sent_brake is not None
                and (
                    self._attributes.get("brake_price_blocked")
                    or self._attributes.get("cold_limit")
                )
                and self._sent_brake
                != ohmigo_setpoint(
                    fake_temp, uses_tenths(self.hass, self._config_entry, cfg)
                )
            )
            # One expedited revalidation even for an identical command.
            # A second interruption must wait for the regular keepalive.
            retry = self._retry_interrupted and not safe
            if retry:
                self._retry_interrupted = False
            pushed = await async_push_ohmigo(
                self.hass,
                self._config_entry,
                fake_temp,
                last,
                safety_transition=(safe and not self._ohmigo_safe_sent)
                or recover
                or retry
                or bool(release),
                on_interrupted=interrupt,
                source_event=source_event,
                temperature_check=check,
                temperature_sources=(
                    self._temperature_cycle.guard_sources
                    if self._temperature_cycle
                    else None
                ),
            )
            if pushed is not None and pushed is not last:
                self._retry_interrupted = (
                    not check()
                    and not retry
                    and cfg == self._cfg()
                    and not self._temperature_unloaded
                )
                self._sent_brake = (
                    ohmigo_setpoint(
                        fake_temp, uses_tenths(self.hass, self._config_entry, cfg)
                    )
                    if not provisional
                    and self._attributes.get("price_offset_c", 0) > 0
                    and self._attributes.get("brake_factor", 0) > 0
                    else None
                )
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
            await self._temperature_interrupted(
                cfg, previous, source_fault=source_fault
            )
            return False
        return True

    def _update_brake_ramp(
        self,
        brake_requested: bool,
        now: datetime,
        ramp_in: float,
        ramp_out: float,
        hold_minutes: float = BRAKE_HOLD_MINUTES,
    ) -> float:
        """Update brake ramp factor with bounded per-cycle dt."""
        return self._memory.step_brake_ramp(
            brake_requested, now, ramp_in, ramp_out, hold_minutes
        )

    @staticmethod
    def _pi_arguments(target, indoor, outdoor, now, cfg):
        return dict(
            target_temp=target,
            indoor_temp=indoor,
            outdoor_temp=outdoor,
            update_time=now,
            aggressiveness=1.0,
            feedforward_bias=0.0,
            kp=float(cfg.get("pid_kp", PID_KP)),
            ki=float(cfg.get("pid_ki", PID_KI)),
            kd=float(cfg.get("pid_kd", PID_KD)),
            integral_clamp=float(cfg.get("pid_integral_clamp", PID_INTEGRAL_CLAMP)),
            output_clamp=float(cfg.get("pid_output_clamp", PID_OUTPUT_CLAMP)),
            min_fake_temp=MIN_FAKE_TEMP,
            max_fake_temp=signal_limit(cfg),
        )

    def _pi_preview(self, target, indoor, outdoor, now, cfg):
        """Read frozen-integral demand without advancing the controller."""
        return -self._pi.preview(
            **self._pi_arguments(target, indoor, outdoor, now, cfg)
        ).offset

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
        unwind_target: float = 0.0,
    ) -> float:
        """Compute heating demand from the PI controller."""
        result = self._pi.compute(
            **self._pi_arguments(target, indoor, outdoor, now, cfg),
            braking_active=freeze_integral or self._pi_precool_paused,
            brake_behavior="freeze",
            decay_per_minute_on_brake=0.98,
            neg_unwind_gain=neg_unwind_gain,
            neg_integral_clamp=neg_integral_clamp,
            unwind_target=unwind_target,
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
                self._options_update_pending = False
                self._cycle_plant_state = None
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
                except Exception as err:
                    error_now = dt_util.now()
                    self._clear_input_temperatures()
                    self._response.interrupt()
                    self._thermal_model.cancel_segment("update_error")
                    self._thermal_learning_active = False
                    self._thermal_learning_reason = "update_error"
                    self._memory.clear_heps_runtime(
                        clear_had_preheat=True, now=error_now
                    )
                    self._memory.hold_or_reset(error_now, self._pi)
                    _LOGGER.exception("PumpSteer update failed: %s", err)
                    self._last_pi_result = None
                    self._state = None
                    self._attributes = {
                        "status": "error",
                        "last_error": str(err),
                        "last_updated": error_now.isoformat(),
                    }
                # Passive zone observation after Base has completed its output path.
                self._observe_zones()
                if not self._options_update_pending:
                    break
        except asyncio.CancelledError:
            self._response.interrupt()
            self._memory.clear_heps_runtime()
            self._clear_input_temperatures()
            raise
        finally:
            self._cycle_plant_state = None
            self._update_in_progress = False
            async_dispatcher_send(self.hass, self._input_temperature_signal)

    def _observe_zones(self):
        """Update passive zone evidence after ordinary control has finished."""
        self._zone_controller.observe()

    async def _do_update(self) -> None:
        """Run the main control state machine."""
        now = dt_util.now()
        cfg = self._cfg()
        if self._memory.controller_held and self._memory.is_expired(now):
            self._memory.reset(now, self._pi)
            self._pi_precool_paused = False
        self._memory.validate_restored_base_ramp(now, self._pi)
        preheat_dt_seconds = self._memory.advance_preheat_clock(now)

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
        self._thermal_model.set_prior_tau_hours(
            max(15.0, min(100.0, 20.0 * float(house_inertia)))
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
            if self._memory.resume_from
            else None
        )
        current_cat = categories[current_slot] if categories else PRICE_NORMAL

        # ramp_in/out derived directly from house_inertia — independent of price jump.
        # Higher thermal mass = longer ramp, giving a heavier house more time to respond.
        ramp_in = self._compute_ramp_minutes(house_inertia)
        ramp_out = max(RAMP_MIN_MINUTES, ramp_in * RAMP_OUT_FACTOR)

        eco_floor, comfort_floor, _, headroom, custom_bounds = resolve_comfort_band(
            cfg, target, aggressiveness
        )

        # Single deduplicated forecast fetch per cycle via _forecast_temps().
        self._last_forecast_points = []
        forecast_temps = await self._forecast_temps()
        _outlook_points = self._last_forecast_points
        if strategy == STRATEGY_HEPS and _outlook_points and self._heps_intervals:
            ha_cfg = (
                getattr(self.hass, "config", None)
                if cfg.get(HEPS_SOLAR_PLANNING_OPTION) is True
                else None
            )
            self._heps_intervals = telemetry.enrich_heps_intervals_with_weather(
                self._heps_intervals,
                _outlook_points,
                safe_float(getattr(ha_cfg, "latitude", None)),
                safe_float(getattr(ha_cfg, "longitude", None)),
            )

        if not self._temperature_inputs_match(cfg, expected):
            await self._temperature_interrupted(cfg)
            return

        ctx = CycleContext(
            cfg=cfg,
            now=now,
            target=target,
            indoor=indoor,
            outdoor=outdoor,
            summer_threshold=summer_threshold,
            aggressiveness=aggressiveness,
            house_inertia=house_inertia,
            comfort_floor=comfort_floor,
            eco_floor=eco_floor,
            custom_comfort_bounds=custom_bounds,
            preheat_headroom=headroom,
            ramp_in=ramp_in,
            ramp_out=ramp_out,
            current_cat=current_cat,
            holiday=holiday,
            weather_available=bool(forecast_temps),
            signal_cap=signal_limit(cfg),
            forecast_temps=forecast_temps,
            outlook_points=_outlook_points,
            prices=prices,
            categories=categories,
            interval_minutes=interval_minutes,
            current_slot=current_slot,
            preheat_dt_seconds=preheat_dt_seconds,
        )
        if self._temperature_cycle is not None:
            rids, _ = room_identities(self.hass, self._temperature_cycle)
            self._thermal_model.set_active_rooms(rids)
        result = evaluate_control_step(self, ctx, strategy=strategy, resumed=resumed)
        await self._set_state(
            result.fake_temp,
            result.mode,
            result.extra,
            now,
            pi_reference=result.pi_reference,
            **({"block": result.block} if result.block is not None else {}),
        )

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
                self._memory.heps_savings_reference_price
                if is_heps and self._memory.heps_savings_reference_price is not None
                else self._price_reference
            )
            shift_eff = self._memory.heps_savings_shift_efficiency if is_heps else 1.0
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
                        self._memory.preheat_budget.window() if is_heps else None
                    ),
                ),
            )
        except Exception as err:
            _LOGGER.debug("Savings sample not sent: %s", err)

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
        cycle = self._temperature_cycle
        room_temps: Optional[Dict[str, float]] = None
        room_report_times: Optional[Dict[str, float]] = None
        if cycle is not None and cycle.rows:
            cutoff = report_cutoff(
                cfg,
                now,
                self._temperature_reported_after,
                outdoor=False,
                require_age=True,
            )
            readings = room_readings(self.hass, cycle, cutoff)
            room_temps = {
                r.room_id: r.temp_c for r in readings if r.reported_at is not None
            }
            room_report_times = {
                r.room_id: r.reported_at for r in readings if r.reported_at is not None
            }
        return telemetry.read_external_heat_state(
            self.hass,
            now,
            indoor,
            self._external_heat,
            sources=resolved,
            reported_after=self._temperature_reported_after,
            indoor_report=(
                cycle.indoor_report_time if cycle and cycle.complete_indoor else None
            ),
            room_temps=room_temps,
            room_report_times=room_report_times,
        )

    def _current_solar_wm2(
        self, cfg: Dict[str, Any], now: datetime
    ) -> Tuple[Optional[float], Optional[float]]:
        """Return displayed irradiance and conservative solar disturbance evidence."""
        return telemetry.current_solar_wm2(
            self.hass,
            cfg,
            now,
            self._last_forecast_points,
            self._temperature_reported_after,
        )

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

        # Sample each source once. Prices and unit belong to the same HA State.
        today = getattr(self.hass.states.get(today_entity_id), "attributes", None) or {}
        tomorrow = (
            today
            if today_entity_id == tomorrow_entity_id
            else (
                getattr(self.hass.states.get(tomorrow_entity_id), "attributes", None)
                or {}
            )
        )
        snap = resolve_price_snapshot(
            today,
            tomorrow,
            today_entity_id,
            tomorrow_entity_id,
            now,
            self._thresholds,
            build_intervals=self._control_strategy == STRATEGY_HEPS,
        )
        if snap.rollover_used:
            _LOGGER.debug(
                "Price sensor not rolled over yet; using its 'tomorrow' slots "
                "as today (today='%s')",
                today_entity_id,
            )
        if snap.issue:
            self._set_price_issue(snap.issue, snap.issue_message or snap.issue)
        else:
            self._clear_price_issue(today_entity_id, tomorrow_entity_id)
        if not snap.prices:
            return [], [], 60, 0

        if snap.thresholds_changed:
            self._thresholds = snap.thresholds
            log_event(
                "THRESHOLDS_SET",
                p30=round(snap.thresholds.p30, 4),
                p80=round(snap.thresholds.p80, 4),
                date=snap.thresholds.date,
            )
        self._price_reference = snap.price_reference
        self._heps_intervals = snap.heps_intervals
        self._current_price = snap.current_price
        self._response_price_slot = snap.response_price_slot
        self._current_price_unit = snap.current_price_unit
        return snap.prices, snap.categories, snap.interval_minutes, snap.current_slot

    def _winter_output(self, value, cfg):
        """Keep measured cold within an explicitly supported receiver range."""
        entity = cfg.get("ohmigo_entity")
        if value < MIN_FAKE_TEMP and entity:
            receiver = current_receiver(self.hass, self._config_entry, entity)
            if receiver.low is not None and receiver.low <= MIN_FAKE_TEMP:
                return max(value, receiver.low)
        return value

    def _limit_output(self, fake_temp, mode, extra, cfg, paths, reference):
        """Apply the final ceiling and account for receiver precision once."""
        if mode in (MODE_SUMMER, MODE_SAFE):
            return fake_temp
        if extra.get("cold_limit"):
            bounded = self._winter_output(fake_temp, cfg)
            if bounded != fake_temp:
                extra["receiver_min_c"] = bounded
                extra["heating_demand_c"] = round(
                    extra["outdoor_temperature"] - bounded, 2
                )
                fake_temp = bounded
        limit = signal_limit(cfg)
        # HEPS already limits both trajectories before heat replacement.
        pi = reference if self._control_strategy == STRATEGY_BASE else None
        extra["signal_limit_c"] = limit
        extra.setdefault("signal_limited", False)
        if fake_temp > limit or (pi is not None and pi > limit):
            extra["signal_limited"] = True
            baseline = (
                pi if pi is not None else extra.get("outdoor_temperature", fake_temp)
            )
            for key in ("brake_factor", "preheat_factor"):
                if key in extra:
                    extra[key] = round(
                        effective_factor(extra[key], fake_temp, baseline, limit),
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
            if pi is not None:
                reference = pi

        def _grid_diff(a: float, b: float) -> float:
            if "ohmigo" in paths:
                tenths = uses_tenths(self.hass, self._config_entry, cfg)
                return ohmigo_setpoint(a, tenths) - ohmigo_setpoint(b, tenths)
            return round(a, 1) - round(b, 1)

        # Compare braking on the receiver grid even without a price floor.
        # Preserve uncapped preheat requests for the existing budget logic.
        if (
            reference is not None
            and extra.get("price_offset_c")
            and (extra["price_offset_c"] > 0 or extra.get("signal_limited"))
        ):
            if "ohmigo" not in paths and paths:
                return fake_temp  # Arbitrary template, unknown resolution.
            diff = _grid_diff(fake_temp, reference)
            extra["price_offset_c"] = round(diff, 2)
            if extra.get("preheat_boost_c"):
                extra["preheat_boost_c"] = round(max(0.0, -diff), 2)
            if diff == 0:
                for key in ("brake_factor", "preheat_factor", "heps_applied_strength"):
                    if key in extra:
                        extra[key] = 0.0
        return fake_temp

    def _output_accounting(self, cfg, destinations, before):
        """Distinguish a valid route receipt from physical energy savings."""
        if self._options_update_pending or cfg != self._cfg():
            return False, "cycle_interrupted"
        if not destinations:
            return (
                (True, "sensor_only_estimate")
                if self._attributes.get("status") == "ok"
                else (False, "cycle_interrupted")
            )
        try:
            after = output_receipts(
                self._config_entry.entry_id, cfg, self._ohmigo_last_push
            )
            # Ignore a timestamp left by an earlier destination on the same path.
            self._confirmed_output_destinations = {
                path: target
                for path, target in destinations.items()
                if (after.get(path) is not None and after[path] != before.get(path))
                or self._confirmed_output_destinations.get(path) == target
            }
            confirmed = (
                self._confirmed_output_destinations == destinations
                and output_receipts_valid(
                    self.hass,
                    self._config_entry,
                    cfg,
                    self._ohmigo_last_push,
                    dt_util.now(),
                )
            )
        except Exception:
            confirmed = False
        if self._attributes.get("status") != "ok":
            return False, "cycle_interrupted"
        if not confirmed:
            return False, "unconfirmed_output"
        if "ohmigo" in destinations and "gos" not in destinations:
            return True, "confirmed_output_estimate"
        return True, "dispatched_output_estimate"

    def _observe_response(self, now, inputs, extra, block=None):
        """Use only the current cycle's observations. Never advance the detector here."""
        cfg = self._entry_options()
        if not inputs.complete_indoor:
            self._response.interrupt("incomplete_indoor")
            return
        if (
            self._get_external_heat_sources(cfg)
            or self._external_heat.awaiting_observations
        ):
            ext = self._last_external_heat_state
            if (
                "external_heat_active" not in extra
                or ext is None
                or ext.learning_blocked
                or self._external_heat.awaiting_observations
            ):
                pause_reason = (
                    "external_afterheat"
                    if ext is not None and ext.afterheat and not ext.active
                    else (
                        "external_heat"
                        if ext is not None and ext.learning_blocked
                        else "external_heat_pending"
                    )
                )
                self._response.interrupt(pause_reason)
                return
        _, solar = self._current_solar_wm2(cfg, now)
        if solar is not None and solar >= SOLAR_DOWNWEIGHT_WM2:
            self._response.interrupt("solar_gain")
            return
        plant = self._assess_plant(cfg, now)
        load, disturbed, power_kw = plant.load, plant.disturbed, plant.power_kw
        target = extra.get("target_temperature")
        heps = self._control_strategy == STRATEGY_HEPS
        # Weight-independent physical key: changing comfort weights (e.g.
        # 60/30/10 -> 60/25/15 -> 60/20/20) keeps the same physical key so
        # prior per-room trajectories are reweighted instead of partitioned!
        obs = cfg.get("heatpump_observations") or {}
        source = (
            inputs.physical_identity or inputs.source_identity,
            heps,
            cfg.get(HEATPUMP_POWER_ENTITY),
            telemetry.compressor_entity(cfg),
            tuple(
                obs.get(k)
                for k in ("valve", "valve_heat_state", "auxiliary", "run_prerequisite")
            ),
            sorted(
                json.dumps(
                    {k: v for k, v in row.items() if k not in ("name", "id")},
                    sort_keys=True,
                )
                for row in self._get_external_heat_sources(cfg)
            ),
        )
        key = hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()[
            :16
        ]
        cutoff = report_cutoff(
            cfg,
            now,
            self._temperature_reported_after,
            outdoor=False,
            require_age=True,
        )
        # A room keeps its own observations across changes of its share.
        # Composite sensors must still denote the same underlying sources.
        room_ids, room_weights = room_identities(self.hass, inputs)
        tariff = None
        if (
            self._current_price is not None
            and self._response_price_slot
            and self._current_price_unit
        ):
            tariff = (
                self._current_price,
                self._current_price_unit,
                *self._response_price_slot,
            )
        self._response.observe(
            plan=(block[0], self._heps_intervals, extra.get("heps_recovery_price"))
            if heps and block
            else None,
            tariff=tariff,
            power_kw=power_kw if load in ("low", "high") else None,
            room_ids=room_ids,
            room_weights=room_weights,
            reports=observation_reports(self.hass, inputs, cutoff),
            t=now.timestamp(),
            key=key,
            indoor=inputs.indoor,
            outdoor=inputs.outdoor,
            target=target,
            load=load,
            rooms={key: v for key, _, v in inputs.rows},
            braking=(extra.get("brake_factor") or 0) > 0
            and (extra.get("price_offset_c") or 0) > 0,
            floor=extra.get("eco_floor_c") if heps else None,
            requested=(extra.get("heps_desired_strength") or 0) > 0,
            clean=target is not None and not disturbed and not extra.get("cold_limit"),
        )

    async def _set_state(
        self,
        fake_temp: float,
        mode: str,
        extra: Dict[str, Any],
        now: datetime,
        *,
        pi_reference: float | None = None,
        block=None,
    ) -> None:
        cfg = self._cfg()
        destinations = output_destinations(cfg)
        fake_temp = self._limit_output(
            fake_temp, mode, extra, cfg, destinations, pi_reference
        )
        # Close an active bridge when another control branch takes over before
        # the normal-control bridge block is reached.
        if self._bridge_short_dip_active and mode != MODE_BRAKE_HOLD:
            log_event(
                "BRIDGE_SHORT_DIP_END",
                brake_factor=round(self._memory.brake_ramp, 3),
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
        previous = self._state, self._attributes
        self._state = round(fake_temp, 1)
        log_mode_change(
            old_mode=self._prev_mode,
            new_mode=mode,
            fake_temp=fake_temp,
            indoor=extra.get("indoor_temperature"),
            outdoor=extra.get("outdoor_temperature"),
            price_cat=extra.get("price_category"),
            p30=self._thresholds.p30,
            p80=self._thresholds.p80,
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
        validated = await self._push_validated_temperature(
            fake_temp,
            cfg,
            {
                "indoor_temp_entity": extra.get("indoor_temperature", inputs.indoor),
                "real_outdoor_entity": extra.get("outdoor_temperature", inputs.outdoor),
            },
            previous=previous,
        )

        # Only a validated cycle can renew live and restart memory.
        # An interval-limited output still counts as a valid control cycle.
        if (
            not validated
            and self._attributes.get("temperature_input_status") == "interrupted"
            and self._attributes.get("status") == "ok"
        ):
            self._send_savings_sample(
                now, 0, action_confirmed=False, accounting_basis="cycle_interrupted"
            )
            return
        if not validated or mode == MODE_SAFE:
            self._memory.steady_since = None
        if validated:
            basis = self._control_basis(
                cfg, extra.get("target_temperature"), extra.get("aggressiveness")
            )
            mem = self._memory
            if (
                basis
                and mem.resume_from is None
                and self._control_strategy == STRATEGY_HEPS
                and mode == MODE_PI
                and mem.heps_applied == 0
                and not extra.get("signal_limited")
                and not extra.get("cold_limit")
                and not (
                    self._last_external_heat_state
                    and self._last_external_heat_state.learning_inhibited
                )
                and extra.get("target_temperature") is not None
            ):
                mem.update_steady_baseline(
                    self._pi.integral, extra["target_temperature"] - inputs.indoor, now
                )
            else:
                mem.steady_since = None
            self._memory.record_cycle(
                now,
                complete_indoor=bool(
                    self._temperature_cycle and self._temperature_cycle.complete_indoor
                ),
                basis=basis,
                pi_integral=self._pi.integral,
                block=block,
            )
            if basis and mem.resume_from is None and not self._preheat_enabled(cfg):
                mem.snapshot["preheat_off_basis"] = self._control_basis(
                    {k: v for k, v in cfg.items() if k != "max_preheat_rise_c"},
                    extra.get("target_temperature"),
                    extra.get("aggressiveness"),
                )

        action_confirmed, accounting_basis = self._output_accounting(
            cfg, destinations, before
        )
        self._send_savings_sample(
            now,
            extra.get("price_offset_c", 0.0),
            action_confirmed=action_confirmed,
            accounting_basis=accounting_basis,
        )

        try:
            observation_cfg = self._entry_options()
            ordinary = (
                validated
                and self._attributes.get("status") == "ok"
                and mode != MODE_SAFE
            )
            self._run_stats.sample(
                now.timestamp(),
                self._state if ordinary else None,
                self._assess_plant(observation_cfg, now) if ordinary else None,
                compressor=bool(telemetry.compressor_entity(observation_cfg)),
            )
            if not ordinary or mode not in (
                MODE_PI,
                MODE_BRAKING,
                MODE_BRAKE_HOLD,
                MODE_PREBRAKE,
            ):
                self._response.interrupt(
                    "sensor_invalid"
                    if not validated or self._attributes.get("status") != "ok"
                    else "control_mode"
                )
            else:
                self._observe_response(now, inputs, extra, block)
            if validated and mode != MODE_SAFE:
                room_ids, _ = room_identities(self.hass, inputs)
                summary = self._response.summary(now.timestamp(), room_ids=room_ids)
                detail = {
                    k: summary.pop(k)
                    for k in (
                        "pi",
                        "pi_change",
                        "rooms",
                        "period",
                        "control_benefit",
                        "weighted_release_drop",
                        "cooling_diag",
                    )
                    if k in summary
                }
                detail["operation"] = self._run_stats.report(observation_cfg)
                if self._response.audit:
                    detail["review"] = self._response.audit.copy()
                room_inertia = self._thermal_model.room_summary(room_ids)
                if room_inertia:
                    rooms_detail = detail.setdefault("rooms", {})
                    for eid, info in room_inertia.items():
                        rooms_detail.setdefault(eid, {})["inertia"] = info
                spread_by_src = self._external_heat.room_spread_summary()
                if spread_by_src:
                    src_names = {
                        row["id"]: row.get("name") or row["id"]
                        for row in self._get_external_heat_sources(cfg)
                        if isinstance(row, dict) and row.get("id")
                    }
                    rev_room_ids = {rid: eid for eid, rid in room_ids.items()}
                    rooms_detail = detail.setdefault("rooms", {})
                    for sid, by_room in spread_by_src.items():
                        sname = src_names.get(sid, sid)
                        for rid, info in by_room.items():
                            eid = rev_room_ids.get(rid)
                            if eid is not None:
                                rooms_detail.setdefault(eid, {}).setdefault(
                                    "fire_spread", {}
                                )[sid] = {"source_name": sname, **info}
                bi = self._thermal_model.building_summary(room_ids)
                if bi["sessions"] > 0:
                    detail["building_inertia"] = bi
                self._attributes["response_detail"] = detail
                self._attributes["thermal_response"] = summary
        except Exception:
            self._response.interrupt("observer_error")
            _LOGGER.debug("Skipped passive response observation", exc_info=True)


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
            sw_version=PUMPSTEER_VERSION,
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
