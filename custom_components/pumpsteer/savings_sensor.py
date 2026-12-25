"""Sensor exposing PumpSteer's estimated load-shifting value.

Observational only: it receives samples from the controller via the
dispatcher and never feeds anything back into control decisions.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoreEntity

from .savings import SavingsEstimator, SavingsSample, savings_signal
from .utils import safe_float

_LOGGER = logging.getLogger(__name__)


class PumpSteerSavingsSensor(SensorEntity, RestoreEntity):
    """Accumulated estimated value of shifted heating energy."""

    _attr_has_entity_name = True
    _attr_translation_key = "estimated_savings"
    _attr_icon = "mdi:piggy-bank-outline"
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, entry_id: str, device_info) -> None:
        self.hass = hass
        self._entry_id = entry_id
        self._estimator = SavingsEstimator()
        self._last_publication = None
        self._last_kwh_per_c_hour: float | None = None
        self._method: str = "shifted_kwh_x_price_minus_daily_mean"
        self._previous_method: str | None = None
        self._method_changed_at: str | None = None
        self._total_at_method_change: float | None = None
        self._attr_unique_id = f"{entry_id}_estimated_savings"
        self._attr_device_info = device_info
        # Signed running total: TOTAL (not TOTAL_INCREASING) so a negative
        # hour is not mistaken for a meter reset by long-term statistics.
        self._attr_state_class = "total"
        currency = getattr(getattr(hass, "config", None), "currency", None)
        if isinstance(currency, str) and len(currency) == 3:
            self._attr_device_class = "monetary"
            self._attr_native_unit_of_measurement = currency
        else:
            self._attr_native_unit_of_measurement = None

    @property
    def native_value(self) -> float:
        return round(self._estimator.total, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "reduced_kwh": round(self._estimator.reduced_kwh, 3),
            "added_kwh": round(self._estimator.added_kwh, 3),
            "paired_preheat_brake_kwh": round(self._estimator.paired_kwh, 3),
            "pending_preheat_credit_kwh": round(self._estimator.preheat_credit_kwh, 3),
            "preheat_window": self._estimator.pending_window,
            "double_count_guard": "preheat_energy_ledger",
            "metric_role": "estimated_price_shift_only",
            "not_for_verified_cost_comparison": True,
            "kwh_per_c_hour": self._last_kwh_per_c_hour,
            "method": self._method,
            "previous_method": self._previous_method,
            "method_changed_at": self._method_changed_at,
            "total_at_method_change": self._total_at_method_change,
            "total_since_method_change": (
                round(self._estimator.total - self._total_at_method_change, 3)
                if self._total_at_method_change is not None
                else None
            ),
            "estimate_only": True,
            "verified_economic_benefit": False,
            "action_confirmed": self._estimator.last_action_confirmed,
            "accounting_basis": self._estimator.last_accounting_basis,
            "unconfirmed_minutes": round(self._estimator.unconfirmed_seconds / 60.0, 1),
            "beta": True,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            restored = safe_float(last.state)
            if restored is not None:
                self._estimator.total = restored
            self._estimator.reduced_kwh = (
                safe_float(last.attributes.get("reduced_kwh")) or 0.0
            )
            self._estimator.added_kwh = (
                safe_float(last.attributes.get("added_kwh")) or 0.0
            )
            self._estimator.paired_kwh = (
                safe_float(last.attributes.get("paired_preheat_brake_kwh")) or 0.0
            )
            self._estimator.preheat_credit_kwh = (
                safe_float(last.attributes.get("pending_preheat_credit_kwh")) or 0.0
            )
            window = last.attributes.get("preheat_window")
            if isinstance(window, (tuple, list)) and len(window) == 2:
                start, end = map(safe_float, window)
                if start is not None and end is not None and start < end:
                    self._estimator.pending_window = (start, end)
            restored_method = last.attributes.get("method")
            if isinstance(restored_method, str) and restored_method:
                self._method = restored_method
            prev_method = last.attributes.get("previous_method")
            if isinstance(prev_method, str) and prev_method:
                self._previous_method = prev_method
            changed_at = last.attributes.get("method_changed_at")
            if isinstance(changed_at, str) and changed_at:
                self._method_changed_at = changed_at
            total_at_change = safe_float(last.attributes.get("total_at_method_change"))
            if total_at_change is not None:
                self._total_at_method_change = total_at_change
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, savings_signal(self._entry_id), self._handle_sample
            )
        )

    @callback
    def _handle_sample(self, sample: SavingsSample) -> None:
        try:
            self._last_kwh_per_c_hour = sample.kwh_per_c_hour
            if sample.method != self._method:
                has_prior_history = (
                    self._estimator.last_t is not None
                    or self._estimator.total != 0.0
                    or self._estimator.reduced_kwh > 0.0
                    or self._estimator.added_kwh > 0.0
                    or self._method_changed_at is not None
                )
                if has_prior_history:
                    self._previous_method = self._method
                    self._method_changed_at = sample.now.isoformat()
                    self._total_at_method_change = round(self._estimator.total, 3)
                self._method = sample.method
            self._estimator.update(sample)
        except Exception as err:  # never let diagnostics disturb anything
            _LOGGER.debug("Savings sample ignored: %s", err)
            return
        # Always advance the ledger, including idle and unconfirmed minutes.
        # Compare only the public precision. Retry after a failed HA write.
        publication = (self.native_value, self.extra_state_attributes)
        if publication != self._last_publication:
            self.async_write_ha_state()
            self._last_publication = publication
