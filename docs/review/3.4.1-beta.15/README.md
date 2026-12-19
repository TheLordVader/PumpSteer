# 3.4.1-beta.15 · Strict control/uncertainty separation and residual spread guard

Targeted stabilization release built on `3.4.1-beta.14` (`bb912390f60e71b1e940af6962f0d53513843903`) and deployed `3.4.1-beta.11` (`4feff140812255a15c50cf4e09cf8a2344f817eb`). Fixes both blocking defects reproduced in ChatGPT's independent review of `beta.14` and simplifies the state contract so uncertain heat spread, active control guard, and source-specific profile learning are truly independent.

No new options, dependencies, or changes to `Base`/PI control logic, HEPS, comfort guards, Ohmigo drivers, Relay Guard, or stored profile formats.

## Root-cause fixes

1. **Strict separation of `control_guard`, `uncertain_heat`, and `learning_inhibited` (`external_heat.py`, `sensor.py`):**
   - Previously, `sensor.py` inferred PI anti-windup from `ext_state.learning_inhibited and (ext_state.active or ext_state.afterheat)`. When a confirmed source had weak afterheat (`gain < 0.35 °C`) at the same time another room became `source_uncertain`, `learning_inhibited` turned `True` via `uncertain_heat` and incorrectly activated PI anti-windup (`neg_integral_clamp = -1.5`, `neg_unwind_gain = 2.5`).
   - `ExternalHeatState` now exposes explicit `control_guard` (`any_active or (any_afterheat and total_gain >= 0.35)`) and `uncertain_heat` booleans (defaulting to `False`). `learning_inhibited` remains `uncertain_heat or control_guard` for compatibility.
   - `sensor.py` drives PI anti-windup strictly from `ext_state.control_guard`, and feeds `ThermalModel` `external_heat_observed = active or uncertain_heat or awaiting_observations` and `external_afterheat_observed = afterheat and control_guard`.

2. **Separate bounded `source_uncertain` window from residual-warmth attribution barrier (`external_heat.py`):**
   - Previously, expiring `competing_until_ts` after 2 h cleared `competing_peak` even while the secondary room remained hot from residual spread (`21.9 °C`). A single `+0.1 °C` bounce then started a fake `active` episode and trained a false profile for the secondary room.
   - `competing_until_ts` now governs **only** the bounded 2 h `source_uncertain` observation and baseline-freeze window (`competing_uncertain` and `uncertain` checks).
   - `competing_peak` remains as the residual-warmth attribution barrier until the room cools below `_AFTERHEAT_MIN_EXCESS_C` (`0.55 °C`) or achieves a clear new local breakout (`_TAIL_NEW_FIRE_RISE_C = 0.80 °C` above `tail_min_local`). The redundant post-competing `excess > st.competing_peak` branch is removed.
   - Restoring an expired `competing_until` across restart preserves the residual-warmth barrier without re-enabling `source_uncertain`.

3. **Flat-plateau bounce protection (`external_heat.py`):**
   - Starting a new episode purely via `excess >= _ACTIVE_EXCESS_STRONG_C` on a flat or falling slope (including after a room's own afterheat `max_ah_h` timeout) now requires a meaningful recent local rise (`>= 0.35 °C`, `abs_tol=1e-9`) in addition to `local_rise > 0.0`. Solo cold-boot / composition-reset starts (`len(history) < 2`) remain preserved and marked `interrupted = True`.

## Verification summary

- ChatGPT's two independent regression probes (`test_residual_spread_does_not_train_after_competing_tail_expiry` and `test_uncertainty_does_not_change_pi_with_weak_confirmed_afterheat`) included verbatim in `tests/test_external_heat.py`, plus restart, own-timeout plateau bounce, and post-cooldown clean-learning counter-tests.
- Full `pytest`, `node --test tests/test_panel.mjs`, `ruff`, `check_version.py`, 5-mode A/B parity vs `beta.11`, and `beta.11 <-> beta.15` / `beta.14 -> beta.15 -> beta.11` storage roundtrip verified.

## Remaining methodological limitations

- Temperature sensors alone cannot prove combustion when a secondary room warms slowly from spread or when a genuine weak second fire stays below the `+0.80 °C` breakout threshold while residual warmth remains.
- Sensor placement bias still affects which room warms faster or higher.
- Already-stored profiles learned by earlier versions cannot be retroactively reclassified.
