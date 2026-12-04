# PumpSteer 3.0.1-beta.1 review

`3.0.1-beta.1` transitions PumpSteer fork releases to semantic versioning (`3.0.1-beta.1` following `3.0.0-beta.13`) and addresses two operational gaps identified in the `beta.13` technical review while preserving Base parity with official `v2.3.0`.

## 1. Robust adaptive learning and memory management

- **Narrow structural context vs. disturbance gate:**
  - `RecoveryExperience` and `PreheatExperience` now key their context on configured indoor sensors/weights, configured primary outdoor sensor, output destinations, `target_temperature`, `aggressiveness`, `house_inertia`, `brake_delta_c`, and PI constants (plus `supply`/`return` water telemetry for `PreheatExperience`).
  - Transient indoor sensor dropouts, temporary backup outdoor switching, and irrelevant control options (such as `ohmigo_interval_minutes`, `temperature_report_max_age_minutes`, `weather_entity`, or `electricity_price_entity`) no longer wipe valid 7-day history.
  - Ongoing observations are still interrupted (`RecoveryExperience.interrupt()`, `PreheatExperience.start = None`) whenever sources are reduced or on backup, preventing disturbed cycles from polluting learned history.
- **Conservative regime reset:** Changes to `target_temperature`, `aggressiveness`, `house_inertia`, `brake_delta_c`, PID gains, configured indoor weights, or output destinations still reset learned history.
- **Bounded `PreheatExperience` persistence:** `PreheatExperience` now implements `dump()` / `restore()` with the same strict schema, monotonicity, finiteness, and 7-day TTL checks as `RecoveryExperience`, stored as deferred `adaptive_experience_json` (`<= 4096` bytes) in `extra_restore_state_data`.

## 2. Reliable savings accounting

- **Post-output accounting:** `PumpSteerSensor._set_state()` now evaluates output confirmation *after* `await _push_validated_temperature()`, so failed Ohmigo writes, disabled Ohmigo push switches, unhealthy Relay Guard states, or interrupted cycles emit `action_confirmed=False` and credit `0.0`.
- **No retroactive credit for failed intervals:** `SavingsEstimator.update()` advances `last_t` and accumulates `unconfirmed_minutes` when `action_confirmed=False`, preventing a later recovery from absorbing an unconfirmed outage.
- **Explicit accounting attributes on `estimated_savings`:**
  - `estimate_only: True`
  - `verified_economic_benefit: False`
  - `action_confirmed`: boolean indicating whether the last control action was confirmed/dispatched
  - `accounting_basis`: `"confirmed_output_estimate"`, `"dispatched_output_estimate"`, `"sensor_only_estimate"`, `"unconfirmed_output"`, or `"cycle_interrupted"`
  - `unconfirmed_minutes`: cumulative unconfirmed duration in minutes
- **Clean GOS unload:** `clear_output_state(entry_id)` clears `_modbus_last_push_by_entry` in `async_unload_entry()`.

## Trade-offs and remaining risks

- GOS (`async_push_modbus`) retains `blocking=False` to preserve Base parity with official `v2.3.0`; its accounting basis is therefore explicitly `"dispatched_output_estimate"` rather than `"confirmed_output_estimate"`.
- `SavingsEstimator` remains a load-shifting estimate (`kwh_per_c_hour * offset_c * dt * (price - daily_mean)`); actual economic benefit still requires external meter-based evaluation (`verified_economic_benefit: False`).
- `PreheatExperience` persistence is capped at 48 hours / 4096 bytes; under normal operation this is sufficient for 7 days of qualified PI hours.
