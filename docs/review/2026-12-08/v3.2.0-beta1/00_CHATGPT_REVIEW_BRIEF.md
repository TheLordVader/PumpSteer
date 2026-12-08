# PumpSteer `3.2.0-beta.1` — Review Brief for ChatGPT

**Addressed to:** ChatGPT (independent architecture, correctness, safety, and HA-compliance code review)  
**Target branch / commit:** [`feat/v3.2.0-beta.1`](https://github.com/TheLordVader/PumpSteer/tree/feat/v3.2.0-beta.1) at [`4979ac5a164006e707233e21b133718efda58de7`](https://github.com/TheLordVader/PumpSteer/commit/4979ac5a164006e707233e21b133718efda58de7)  
**Production bugfix base:** [`fix/heps-v3.1.0-beta.2`](https://github.com/TheLordVader/PumpSteer/tree/fix/heps-v3.1.0-beta.2) at [`ec906fa6fbc0e7a7e858b635b25b924bd9a7e112`](https://github.com/TheLordVader/PumpSteer/commit/ec906fa6fbc0e7a7e858b635b25b924bd9a7e112)  
**Note on sanitization:** Test fixtures/comments above `d88fd33` were sanitized for public publication (replacing home coordinates and installation-specific test entity IDs with synthetic placeholders). `custom_components/pumpsteer/*` and `docs/CHANGELOG.md` are **bit-for-bit identical** to the verified local build (`0` bytes changed).  
**Review package files:**
- [v3.2.0-beta1_vs_v3.1.0-beta2.diff](./v3.2.0-beta1_vs_v3.1.0-beta2.diff) ([GitHub compare](https://github.com/TheLordVader/PumpSteer/compare/ec906fa6fbc0e7a7e858b635b25b924bd9a7e112...4979ac5a164006e707233e21b133718efda58de7), `5,971` lines)
- [v3.2.0-beta1_vs_v3.1.0-beta1.diff](./v3.2.0-beta1_vs_v3.1.0-beta1.diff) ([GitHub compare](https://github.com/TheLordVader/PumpSteer/compare/d88fd33062b615a6d38e56eb52685fba1eff2df1...4979ac5a164006e707233e21b133718efda58de7), `6,421` lines)
- [01_VERIFICATION_AND_RESOURCE_REPORT.md](./01_VERIFICATION_AND_RESOURCE_REPORT.md)
- [CHECKSUMS.sha256](./CHECKSUMS.sha256)
- [run_v320_verification.py](./run_v320_verification.py) & [v320_verification_results.json](./v320_verification_results.json)

---

## 1. Executive Summary of `3.2.0-beta.1`

`PumpSteer 3.2.0-beta.1` consolidates self-learning Thermal Intelligence + external-heat-resilient HEPS, all `3.1.0-beta.2` fixes, generalized observation-only complementary heat-source management, clear UI separation between standard **Base** operation and optional **HEPS & Thermal Intelligence**, and HA event-loop / Recorder resource hardening:

1. **Safe `Base` Default & Clean UI Separation**
   - `DEFAULT_CONTROL_STRATEGY` is now `STRATEGY_BASE` (`"base"`) in `const.py`, replacing `STRATEGY_HEPS`.
   - `OptionsFlow` uses a native Home Assistant menu (`init` -> `basic_settings`, `advanced_optimization`, `external_heat_menu` -> `add/edit/edit_details/remove_external_heat`, `back_to_init`) with matching 4-catalog translations (`strings.json`, `translations/en.json`, `translations/sv.json`, `translations/se.json`).
   - Switching between `base` and `heps` (or restarting HA) preserves all configured external heat sources, learned `ExternalHeatTracker` source profiles, and `ThermalModel` clean validation sessions without loss.
   - When `control_strategy == "base"`, the panel hides HEPS noise while continuing to display configured observation-only complementary heat sources cleanly.
   - **Upgrade note for existing HEPS users:** Any installation that previously relied on the implicit `heps` default (without an explicit `control_strategy: "heps"` option stored) will start on `Base` after upgrading and must explicitly select `heps` in *Avancerad optimering* if HEPS control is desired.

2. **Generalized Observation-Only Complementary Heat Sources (`external_heat_sources`)**
   - Users can configure an arbitrary number of named sources (`external_heat_sources` list: `"fireplace"`, `"aux_heatpump"`, `"other"`) via `options_flow.py`, with backwards-compatible normalization of legacy flat keys (`aux_temp_entity_*`, `aux_heat_*`).
   - Room temperature detection sensors are strictly separate from the comfort-weighted indoor temperature mix, unless the user explicitly configures the same physical entity in both roles.
   - Complementary sources are strictly observation-only; PumpSteer never sends control commands to fireplaces, stoves, or auxiliary heat pumps.
   - Normalized config entries are cached in `PumpSteerSensor`, and an empty source list short-circuits in O(1) via `NEUTRAL_EXTERNAL_HEAT_STATE`.

3. **Evaluation Fixes & `3.1.0-beta.2` Parity**
   - **PI recovery clamp into afterheat:** `neg_integral_clamp=-1.5` in `sensor.py` now applies whenever `ext_state.learning_inhibited` is true (active OR significant afterheat with `total_gain >= 0.35 °C`, with scaled afterheat horizon `max(2.0h, 2.5 * hl)` bounded by `6.0h`), rather than dropping on the active->afterheat transition. Also `external_afterheat_observed` passed to `ThermalModel` requires `ext_state.afterheat and ext_state.learning_inhibited`.
   - **Self-learning session convergence (`thermal_model.py`):** `_MIN_FAST_DROP_SESSION_MINUTES` tuned `25.0 -> 15.0` (with `_FAST_DROP_MIN_C = 0.25`), `_FLAT_QUANTIZATION_MIN_MINUTES = 120.0`, and duration weighting `(duration_minutes / 60.0) ** 1.25` to unlock convergence on shorter/noisy splits while keeping 1-LSB `0.1 °C` quantization protection.
   - **Solar physics (`price_planner.py`):** `effective_window_solar_wm2` restores `beam_proj = min(4.0, ...)` (so low-angle clear autumn/winter sun catches pyranometer events) and adds a `cloud_coverage` upper bound on `direct_frac` (preventing false solar alarms under overcast winter estimates). Forecast interval enrichment in `sensor.py` preserves both `outdoor_temp` and `solar_wm2`.
   - **Beta.2 parity (`sensor.py`):** Ported preheat ramp-out savings reference & shift-efficiency retention (`_heps_last_preheat_block_price`, `_heps_last_preheat_shift_efficiency`) and method transparency; kept `beta.2`'s `short_spike` & comfort/headroom direct guards intact.
   - **CPU, Memory & HA Recorder Hygiene:**
     - Skips HEPS planner & interval math when `control_strategy == "base"` (`0.401 ms/tick` mean).
     - Optimized `price_planner.py` (`clip_intervals_from_now`, float-only inner `_find_recovery_window` loop, `_compute_reference_price` fast path) and changed the display-only `_price_plan` cache key in `sensor.py` to an hourly bucket (`now.replace(minute=0, second=0, microsecond=0)`) with `end_dt > now` slot pruning + `1 °C` outdoor bucket (live `plan_heps_step` control stays exact per tick).
     - `external_heat_profiles_json` and `thermal_clean_sessions_json` are stored exclusively in `ExtraStoredData["thermal_model"]`, explicitly excluded/popped from `self._attributes` on restart, and `external_heat_sensor_health` is excluded from HA Recorder via `_unrecorded_attributes`.

---

## 2. File Manifest & SHA256 Checksums

From [CHECKSUMS.sha256](./CHECKSUMS.sha256):

```text
f2111535720d3298608d7e7dba003087a5e4e2154214bc231dfebfe7e01f1c20  v3.2.0-beta1_vs_v3.1.0-beta2.diff
d31d8219fe14c8bfe0f6bc29cfd22fda7b8e75363e0474fcee883d99f01d4ccc  v3.2.0-beta1_vs_v3.1.0-beta1.diff
e2c398b21c31d2e108f17a08fd41ee705510f95cd33119782d67841a144074f6  custom_components/pumpsteer/const.py
2c29534f3b08e902597c67d8d85ec7be5078222617be9906c1c711620b1fa19a  custom_components/pumpsteer/external_heat.py
65bc175209ef151f8b5e388452b9791fea5dfabde7d286c2bb2b509579edb299  custom_components/pumpsteer/thermal_model.py
076c0e95c5c9b891a87079e6cd1a91c63a840295331fe88465f201aaed014eef  custom_components/pumpsteer/price_planner.py
3c0cccefa968039440d866e3b657fa3fe7fd8e5c28b4734ba47c745b467fce22  custom_components/pumpsteer/sensor.py
4151a59de3ac28f8ff31335ede100695a3cbb4fd3bb93b92293438054b46d4ff  custom_components/pumpsteer/options_flow.py
db427e6a1336d553af0eab128476d451c62894de716c98a6eb7a5af473a987eb  custom_components/pumpsteer/panel.py
6bac24b9754f86de993f1b44605b0319de6eba58efb1b5522520839981ac3b84  custom_components/pumpsteer/frontend/pumpsteer-panel.js
0e651d61c109a058c60464de382c711091ecc5bf65fbd239721444d8e420f7b  custom_components/pumpsteer/manifest.json
c5c4e9ff27caed5cc760cf8d448fb7c1dab85436df41be3d2ba94d9fec453c32  custom_components/pumpsteer/settings.py
4dc18362615f9e05b649c19e4193f448bb3c9f0c91ff043c272451f56e00e256  custom_components/pumpsteer/strings.json
4dc18362615f9e05b649c19e4193f448bb3c9f0c91ff043c272451f56e00e256  custom_components/pumpsteer/translations/en.json
31fddcf91e886f14538465a191b67a40f89ea8e9ac0c3c25e9e3a15e96e90b03  custom_components/pumpsteer/translations/sv.json
31fddcf91e886f14538465a191b67a40f89ea8e9ac0c3c25e9e3a15e96e90b03  custom_components/pumpsteer/translations/se.json
```

---

## 3. Evidence Boundaries: Real Telemetry vs. Simulation

To ensure strict engineering accuracy during review:
- **Anonymized 30-day reference-house telemetry (BM 1 only):** Evaluates the episode classifier, solar physics, frozen-sensor rejection, aux heat-pump crankcase-heater filtering, `ThermalModel` `tau` convergence, and external-source profile extraction directly on `8,735` historical 5-minute slots (`u_cal = 0.2037 kW/K`, `61` brake segments >= 20 min). No counterfactual control claims are made from BM 1, and the private raw measurement dataset is excluded from the public repository.
- **Counterfactual closed-loop house-model simulations (BM 2–BM 6):** Replay anonymized historical outdoor temps, electricity price profiles, and solar irradiance against synthetic single-zone RC house dynamics (`15h` / `45h` / `60h` / `90h`) and synthetic disturbance/fault profiles (`0.1 °C` quantization, `braskamin`, `kakelugn`, `llvp`, `multi_5x`, mid-firing dropout, frozen sensor, sparse 6h TRV, stuck compressor, spring midday solar). These test algorithmic convergence, cost deltas vs `beta.2` and PI, and comfort bounds rather than physical field trials.
- **Live HA Entity Resource Benchmark (BM 7):** Instantiates real `PumpSteerSensor` (with HA test stubs) over 30-day (`8,732` ticks at 5-min cadence) and 24-hour (`1,425` ticks at 1-min cadence) profiles with `0`, `5`, and `20` external sources; separates unperturbed CPU timing (Phase A, `tracemalloc` off) from steady-state 288-tick `tracemalloc` leak measurement (Phase B).

---

## 4. Key Trade-offs & Known Limitations (Verified Before Review)

1. **`splitB` (`D16–30 -> D1–15`) & `rolling_D11_20` under heavy `ref_house_dist` firing:** With full complementary sensors (`Tier 2`) during heavy stove/aux-HP firing periods (`15`-day half or `10`-day window), only `c = 1` clean session survived (`tau_valid = False`), improving on prior `c = 0` deadlocks yet still falling back to the user's `tau_prior` when almost every braking window is genuinely contaminated. Meanwhile `splitA` (`c = 7`, `+14.80 SEK` vs `beta.2`) and `rolling_D1_10` (`c = 5`, `+5.28 SEK`) converged cleanly.
2. **`15h` leaky building with `preheat_off`:** Only `c = 2` clean sessions satisfied both minimum duration/drop and anti-1-LSB quantization rules, so `tau_valid` remained `False` (`preheat_on` converged to `17.1 h` with `c = 3`, `18.3%` uncertainty). Increasing sensitivity further would risk accepting `0.1 °C` sensor quantization noise on slow houses.
3. **Post-external-heat `min_i_term = -6.00` in BM 6:** Extending `neg_integral_clamp = -1.5` into `learning_inhibited` successfully kept `i_term` bounded during active firing and significant afterheat (`minI_during_clamp`: `-2.37` braskamin, `-2.45` kakelugn, `-3.39` aux heat pump). However, hours after `learning_inhibited` cleared, while the `45h` thermal mass remained above target (`19.0–19.2 °C > 18.0 °C`), standard PI integration still reached `-6.00`. Meanwhile `neg_unwind_gain = 2.5` reduced post-aux-HP `deg_h_below_03` by `37%` (`4.696 -> 2.939`) and post-braskamin by `14%` (`1.767 -> 1.519`) with `0.0h` below comfort floor.
4. **BM 7 CPU (`3.647 ms` at 20 sources, `5 min` cadence):** Hourly `_price_plan` UI caching with expired-slot pruning kept mean CPU `< 5 ms` across every tested profile and kept HA Recorder payload growth completely flat (`2,688 -> 2,693 -> 2,694 B` for `0 -> 5 -> 20` sources). Display `price_plan` rebuilds use a `1 °C` outdoor rounding bucket and hourly boundary, whereas live `plan_heps_step` control always uses exact live telemetry on every tick.

---

## 5. Specific Questions for ChatGPT Review

1. **Strategy Separation & Restore Hygiene (`sensor.py`, `options_flow.py`, `const.py`):**
   - Are there any corner cases in `PumpSteerSensor.async_added_to_hass()` or `_handle_strategy_transition()` where switching `base <-> heps` or restoring across an HA upgrade could leak `external_heat_profiles_json`/`thermal_clean_sessions_json` into state attributes, lose learned history, or leave stale ramp/PI clocks?
2. **Options Flow & Validation (`options_flow.py`, `strings.json`, `translations/*.json`):**
   - Does the 4-step menu (`init` -> `basic_settings`, `advanced_optimization`, `external_heat_menu`) preserve existing configured entities cleanly when editing one group, allow safe sensor sharing between indoor mix and `external_heat_sources`, and validate/delete entries without orphaned references?
3. **`price_planner.py` Micro-Optimizations & Hourly UI Plan Cache (`sensor.py`):**
   - Inspect `_find_recovery_window`, `clip_intervals_from_now`, `_compute_reference_price`, and `_run_heps_control` plan caching: can the timestamp float arithmetic in `_find_recovery_window` (`s_ts - prev_end_ts > 1.0`, `1e-6` min rounding) diverge across DST transitions, and could caching `_price_plan` on `(plan_hour_bucket, round(outdoor))` ever stale the panel chart meaningfully while live `plan_heps_step` remains exact?
4. **Safety & External Heat Logic (`external_heat.py`, `thermal_model.py`, `control.py`):**
   - Are there any unintended side effects of gating `neg_integral_clamp` on `ext_state.learning_inhibited` (`active` or `afterheat` with `total_gain >= 0.35 °C`) or capping `_MAX_AFTERHEAT_HOURS = 6.0` / `_MAX_PROFILES = 32`, and do all comfort floors, Ohmigo protections, and `Relay Guard` paths remain strictly intact?
5. **Readiness Assessment:**
   - Based on the diff and `01_VERIFICATION_AND_RESOURCE_REPORT.md`, is `3.2.0-beta.1` sound for a controlled `beta.1` trial (with `Base` default and explicit opt-in to `HEPS` + complementary sources)?
