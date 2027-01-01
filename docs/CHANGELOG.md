---
layout: default
title: Changelog
nav_order: 9
---

# 📋 Changelog

All notable changes are documented here.
Versions follow [Semantic Versioning](https://semver.org/).

---

## [Unreleased]

---

## [3.8.0-beta.2] — Passive recovery price and operating evidence

- Separate the scheduled time-average price check from actual energy weighting. Keep recovery measurements across incomplete braking data. Confirm power pulses and exclude prerequisite-only time from run duration.
- Freeze an alternative recovery price at the first applied HEPS brake. Compare it and the planned window with subsequent energy-weighted prices where supported.
- Show observed cycles, short runs and total command steps since startup. Distinguish compressor telemetry from power indications and exclude known water-heating interruptions.
- Relate observed post-release minima to each room’s normal offset, with explicit return counts. Keep individual histories across weight changes.
- No active control, price calculation, device settings or storage schema changes.

---

## [3.8.0-beta.1] — One HEPS price comparison and independent room evidence

- Share the current HEPS decision with the price schedule even on cache hits. Explain the estimated recovery price separately from the tariff and actual cost.
- Reject missing current prices and prevent overlapping intervals from counting twice towards a recovery window. Retain the validated economic policy for regular price series.
- Share validated report times across learning paths. Exclude multi-hour changes attributed to a single hour. Require endpoint evidence from each room without losing other rooms' observations. Keep room evidence visible while sampling is paused after a restart.
- Keep direct fireplace relief retired. PI, independent safety checks and passive learning retain their roles. No new settings or storage migration.

---

## [3.7.0-beta.11] — Unified room readings with actual report timestamps, gap-safe fireplace spread, and zero-approved-rooms guard

- Carry each validated indoor room's physical ID, temperature, weight, and actual report timestamp together in `TemperatureInputs.room_observations` via `room_readings()` in `temperature_inputs.py`, eliminating repeated `hass.states.get()` and SHA256 passes in `sensor.py` (`room_identities()`, `_read_external_heat_state()`) and `observation_reports()`. Keep PI freshness limits (`temperature_report_max_age_minutes`) unchanged.
- Track actual report timestamps (`room_last_ts`) instead of cycle wall clock in `ExternalHeatTracker._record_room_spread_step()`, treating fresh unchanged reports (new `last_reported`, unchanged `last_updated`) as valid evidence while rejecting duplicate or backward timestamps. Separate the 30 min amplitude continuity bound (`_ROOM_AMPLITUDE_GAP_MAX_SECONDS`) from the 15 min timing precision bound (`_ROOM_TIMING_GAP_MAX_SECONDS`) so sparse sensors keep valid amplitude without fabricating `onset_lag_min` or `afterheat_half_life_min`, and wide silence gaps never pollute `room_spread` or shared `spread_ratio`.
- Fix `_finalize_room_episode()` when per-room tracking was active yet zero rooms passed quality gates (`clean_rids == []`): never fall back to dirty `peak_indoor - start_indoor`, preserving the prior trusted `spread_ratio` untouched (and tracking `spread_samples` when needed so fresh profiles initialize cleanly on the next valid fire). Preserve legacy scalar-only callers when `room_temps` and `room_report_times` are both `None`.
- Track `onset_samples` alongside `afterheat_samples` in `RoomSpreadProfile` and update the sidebar panel (SV & EN) to label insufficient timing data honestly for both onset lag and afterheat half-life, showing `(samples/episodes)` when timing coverage is partial. Keep all new learning strictly passive and compatible with `3.7.0-beta.9` rollback.

---

## [3.7.0-beta.10] — Simplified fireplace control, per-physical-sensor learning, passive room heat spread, and clearer panel status

- Remove extra direct fireplace relief (`external_heat_relief_c` / `ext_relief_cap`), the legacy `1.4` multiplier, redundant price-planner decay math (`HeatCurves`, `_gain_at`, `_decaying_external_gain`), and dead/write-only symbols (`observe_recovery`, `recovery_shortfall_c`, `typical_peak_kw`, `_replacement_recovery`) while preserving fireplace detection, profile learning, afterheat tracking, preheat-suppression guard, `neg_integral_clamp=-1.5` during external heat guard, and dynamic PI recovery.
- Move external-heat baseline, detection, and observation-composition tracking to physical sensor identity and per-room temperatures (median for ≥ 3 rooms, mean for 2, single for 1), completely independent of comfort weights across weight changes, mid-fire reweighting, dropout, restart, and 1-sensor minimal installations.
- Add passive per-room fire heat-spread tracking (`RoomSpreadProfile`: `episodes`, `typical_rise_c`, `spread_ratio`, `onset_lag_min`, `afterheat_half_life_min`) exposed in unrecorded `response_detail` (zero Recorder bloat). Unify learning pause gates (`learning_blocked or awaiting_observations`) across `ThermalModel`, `ResponseHistory`, and HEPS learning, while separating `sampling_paused` + `pause_reason` from previously verified `qualified`/`forecast_reliable` state.
- Expose compact `thermal_tau_source` (`verified` / `preliminary` / `legacy` / `prior`) and update the sidebar panel (SV & EN) with simplified fireplace copy, per-room heat-spread details, visible pause reasons that keep verified status visible, and honest labeling of default/inherited thermal inertia priors (`0` validated sessions never look verified). Keep all new learning strictly passive and compatible with `3.7.0-beta.9` rollback.

---

## [3.7.0-beta.9] — Order-independent qualification, fresh idle start guard, single-owner recovery, and pre-start pulse boundary

- Make `ThermalModel` qualification (`_active_scores_valid`, `_score_group_beats`) strictly independent of room-ID sort order by evaluating both all active scores and each active room's recent validation window with `math.fsum` aggregation across active rooms, while keeping retired sensors excluded and `forward_errors` invalidation intact. Also use `math.fsum` in building inertia, confidence, and episode score averaging for permutation-invariant rounding.
- Guard idle-cooling start points with `MAX_START_REPORT_AGE_SECONDS` (15 min), separate from the active-control sensor max-age setting. Stale pre-idle readings never anchor fake cooling; deferred rooms can re-anchor on their first fresh report while peer rooms proceed unaffected. Measure intra-segment report gaps strictly from `seg.last_report_ts` without masking via `max(seg.start_ts, ...)`.
- Prevent double-counted target recoveries in `ResponseHistory` when a superseded `"release"` or `"high"` event confirms late: track pending watch eligibility (`allow_watch`), cancel pending watch ownership on new braking, suppress duplicate target ownership in `_start()` when an earlier pending event still owns recovery, and prevent late `_confirm()` from stealing recovery from a newer active event.
- Align the unconfirmed-pulse boundary in `ResponseHistory._transition()` to `<= _MAX_PRESTART_SECONDS` (300 s) on both `"low"` and `"starting"` exits so a brief `250 W` pulse after a 300 s brine-pump pre-start followed by a post-run tail never registers a fake restart, while genuine bounces within 300 s and established heating follow-ups remain intact. Keep active regulation, comfort weights, safety guards, settings, and `beta.10` rollback compatibility unchanged.

---

## [3.7.0-beta.8] — Preserve prior idle duration, KB post-run follow-ups, pulse rejection, and fault separation

- Preserve verified preceding low-load duration (`restart_long_idle`, `>= 45 min` strictly before pre-start) across `run_prerequisite` pre-starts and brief startup bounces in `ResponseHistory`, so natural restarts retain `long_idle` and feed later economic-release comparisons (`prior_pairs`). Uncertain pre-start time is never counted toward idle duration.
- Preserve established `"high"` follow-ups across brief brine-pump post-run tails (`"starting"` after heating checkpoints exist), matching direct `high → low` while keeping DHW, auxiliary heat, and meter-outage interruptions strict.
- Discard brief unconfirmed threshold pulses (`< 300 s`, no checkpoints) when returning to `"low"` so an aborted `250 W` spike never records a fake restart or displaces a later real start.
- Return `PlantState("unknown", True, None, False, True, "assessment_error")` from `sensor._assess_plant()` on unexpected exceptions, cleanly separating assessment faults from normal silent meters (`meter_silent_steps` stays `0`, passive learning pauses cleanly, active PI/HEPS control unaffected).
- Fix five additional edge cases surfaced in independent follow-up testing: scope `ThermalModel` to active rooms before `evaluate_control_step()` on first boot after restore, and isolate validation scores, legacy seeding, and `basis` updates per active/accepted room; compare rounded house and room drops consistently in `_advance()` and `_follow_return()` so equal troughs keep their first timestamp; drop pending `"low"` confirmations before `_confirm()` on any exit from `"low"`, and register `room_watches` when a terminal room confirms late; pass per-room report timestamps to `ThermalModel` (`per_room=True`) so a lagging composite peer never disables freshness checks for other rooms (and skip starting an unverified room at cycle 0); add float tolerance (`1e-9`) in `_BrakePeriod.add()` so equal prices report zero fake cheap minutes. Keep active regulation, comfort weights, safety guards, settings, and `beta.10` rollback unchanged.

---

## [3.7.0-beta.7] — Preserve idle cooling and natural restarts across brine-pump pre-starts

- Add a bounded transitional `"starting"` state (`run_prerequisite_prestart`) in `telemetry.assess_plant_state()` when `run_prerequisite` (e.g., brine pump) turns on with a healthy reporting power meter (including live single-phase pre-start pulses alongside quiet-zero phases), strictly without certifying idle or attributing electrical energy during the transition. Keep invalid `run_prerequisite`, missing/stale power, DHW valve, and auxiliary heat strictly blocked as `unknown_meter` / `unknown`.
- Evaluate `assess_plant_state()` once per `async_update()` cycle via `_assess_plant()` while keeping direct calls outside `async_update()` fresh. On `"starting"`, `sensor._update_thermal_learning()` closes `ThermalModel` normally instead of calling `cancel_segment()`, preserving verified idle cooling up to its last safe sample.
- Track bounded pre-start continuity (`_MAX_PRESTART_SECONDS = 300`) in `ResponseHistory._transition()` so both `low → starting → high` and brief pulse bounces (`low → starting → high (250 W) → starting (240 W) → high (1 400 W)`) record exactly one natural restart without double-counting, while stuck pre-starts, KB post-runs, false alarms, DHW, auxiliary heat, and power outages never create false restarts. Keep active PI, HEPS, safety guards, settings, and `beta.10` rollback unchanged.

---

## [3.7.0-beta.6] — Unified plant assessment, weight-independent selection, 30-min cooling observations, and recovery fixes

- Add unified `PlantState` / `assess_plant_state()` in `telemetry.py` shared by `ThermalModel` and `ResponseHistory`. Accept exact numeric `0.0` (with valid auxiliary units such as `%`, `W`, `kW`, `A`) as inactive while rejecting any positive, negative, non-finite, or invalid auxiliary value. Support optional `run_prerequisite` (e.g., brine pump) strictly for idle corroboration and conflict detection alongside a power meter — never as a standalone compressor clock.
- Eliminate the remaining selection-bias coupling in `ThermalModel`: when load telemetry is configured, idle cooling observation follows physical `PlantState.confirmed_idle` independently of comfort weights, braking strength, or `MODE_BRAKING`. Scope building aggregation strictly to currently active room sensors, mark legacy weighted imports `weight_independent: False` / `basis: "legacy_weighted"`, expose `rooms_covered / rooms_total` and `full_coverage`, and require fresh room reports inside each cooling segment (`MAX_ROOM_SILENCE_SECONDS = 90 min`).
- Fix `ResponseHistory` below-target recovery timing even without a prior decline (including first post-horizon dips) and clear all pending `"low"` confirmations on exit from low load or braking. Surface preliminary per-room 30-minute low-load observations (`low_30_count`, `cooling_30m`) strictly separated from 60-minute stats and physical inertia.
- Streamline `thermal_model.py` and `sensor.py` (removing duplicated telemetry checks) while keeping active PI, HEPS, comfort limits, safety guards, settings, and `beta.10` rollback compatibility unchanged.

---

## [3.7.0-beta.5] — Weight-independent per-room thermal inertia, recovery fixes E–H, and cooling diagnostics

- Make `ThermalModel` learn physical cooling rate (`k_r`, `tau_r`) and forward scores strictly per physical room sensor, aggregated with equal weight across rooms. Identical physical room traces now yield identical building inertia across any comfort weights (`60/30/10`, `60/25/15`, `60/20/20`), with optional on-demand comfort-weighted projection and preserved `beta.10` / `3.5` rollback sessions.
- Fix all four independent review counterexamples (E–H) in `ResponseHistory`: follow deeper post-horizon room minima for recovery timing while keeping scored 2-hour drops frozen; track room return watches per room so one return to setpoint is counted at most once; preserve pending Pareto minimum paths for late unchanged confirmation and re-projection; and keep fresh peers' boundary cooling outcomes intact when another room waits across a `low → high` transition.
- Surface compact, honest `cooling_diag` reasons, weight-independent per-room and building thermal inertia (`tau_r` / `tau`), and clear passive status inside the expandable Swedish/English Learning view without bloating Recorder state attributes. No change to active PI, HEPS, comfort limits, safety guards, settings, or tariff policy.

---

## [3.7.0-beta.4] — Room observations and forward validation

- Track low-load temperature changes and late room recovery independently of comfort weights. Restart low-load observation at the first trustworthy reading after a gap.
- Reuse simultaneous room histories for new forecasts after weight changes. Keep prior predictions on their original basis and compare errors with simple alternatives.
- Simplify the passive Learning view, meter classification and control memory access. No change to active control, settings or tariff policy.

---

## [3.7.0-beta.3] — Continuous cold taper, verified per-room reweighting, and architectural cleanup

- Replace the discontinuous `sat_demand >= 0.50` step in `_capacity_headroom_factor` with a continuous, dimensionless saturation and heat-loss jump taper (zero abrupt jumps across PI demand or outdoor floor boundaries).
- Separate physical sensor identity (`TemperatureInputs.physical_identity`) from comfort weights so weight changes (`60/25/15` → `60/20/20` → `60/25/15`) preserve the same physical key and project prior aligned room trajectories onto active weights without mixing incompatible averages or reusing old-weight qualification.
- Store each room's own starting temperature (`"s"`), zero-drop release outcomes (`"d": 0.0`), and separate recovery times to room start (`"r"`) and target setpoint (`"rt"`), including late recovery tracking past 120 minutes; evaluate every room using its own `T_room - T_out` gradient across `pi`, `low`, `high`, and `release`.
- Fix `StatisticsError` in `_eval_room_forecast` when no prior `ΔT >= MIN_DELTA_T_C` history exists yet; confirm verified unchanged sparse rooms across all four event types without fabricating curves on value changes; reset `forecast_reliable=False` when interrupted/paused.
- Require numerical consistency between channel-backed aggregate power sensors and their live member channels in `recent_witness` so stale aggregates cannot contaminate diagnostic brake costs.
- Update the Learning panel to display the actual forecast method (`gradient`/`median`/`trend`/`flat`), neutral `ready_simple` copy, separate passive control-benefit status, and explicit room-start vs setpoint recovery labels.
- Unify `EconomicIntent` and `HEPSDecision` into one dataclass in `price_planner.py`, consolidate duplicated overlay/signal-cap helpers in `strategy.py` and receiver-grid diff logic in `sensor.py`, and remove dead methods (`_thermal_restore_attributes`, `expected_drop_rate`).

---

## [3.7.0-beta.2] — Weight-independent per-room learning, decoupled telemetry, and unified planning contract

- Track time-aligned per-room trajectories across all four passive event types (`pi`, `low`, `high`, `release`), including per-room cooling, restart, overshoot, minimum time, recovery time, and simple out-of-sample evaluation.
- Remove comfort weights from the physical observation key so weight changes (for example `60/30/10` → `60/25/15` → `60/20/20`) retain all learned room history and support simultaneous weighted reconstruction without summing independent room worst-case drops.
- Keep valid temperature observations (`pi`, `release`, recovery) running uninterrupted when a configured power meter is silent or stale (`classify_load` returns `unknown_meter` instead of `clean = False`), while never fabricating `0 W` or fake load transitions.
- Separate qualification into observed coverage, forecast reliability (`ready` vs `ready_simple` — eliminating the self-disqualification catch-22 when a reliable median/trend wins), and passive shadow control benefit.
- Add `EconomicIntent` and `plan_economic_step` in `price_planner.py` as a single economic contract across Base and HEPS, preserving existing HEPS core behavior.
- Share `integrate_tariff_interval` in `savings.py` between cost accounting helpers while keeping observed cost and counterfactual savings strictly separate.
- Add dimensionless, physics-based capacity-headroom braking taper in `strategy.py` (no arbitrary universal outdoor temperature cutoffs) and fix the hardcoded `2.4` Kp preheat deficit term to use configured `pid_kp`.
- Expand the Learning panel with per-room cooling/restart/release summaries and clear `ready_simple` labeling in Swedish and English.

---

## [3.7.0-beta.1] — Passive room and recovery observations

- Follow ordinary one-hour temperature changes, including homes with one indoor sensor and no pump telemetry. Keep comparable room observations across weight changes.
- Compare frozen forecasts with simple estimates, track recent misses and separate incomplete brake periods from hypothetical decisions.
- Keep the two-hour forecast outcome separate from later cooling and the full return to target. Show actual price opportunities and estimated input cost only where coverage permits.
- Share the PI entry point between Base and HEPS. The new evidence cannot set a target, change a brake or dispatch a command.
- Summarise learning and expand individual rooms and episodes in English and Swedish.

---

## [3.6.0-beta.12] — Independent observation checks and safe dispatch

- Keep controller history when valid sensor readings change and return during a write. Revoke the write receipt even when the final reading is identical. A transient fault still interrupts the cycle.
- Score low load, natural restart and price release separately. Track late recoveries and include the actual release ramp in passive comparisons.
- Preserve cold-weather evidence within the existing row limits. Compare a separate long-idle estimate against actual price releases.
- Show coverage, forecast errors, missing evidence and hypothetical decisions under Learning in English and Swedish.

---

## [3.6.0-beta.11] — Control continuity and passive temperature response

- Preserve ongoing observations and ramps when a valid replacement reading arrives during dispatch. A superseded command loses verification. A fresh control cycle is still required.
- Keep routine watchdog renewal quiet when both the receipt and active relay are verified. Preserve bypass and recovery checks.
- Prevent further integral windup at the configured outdoor ceiling. Keep compatible controller memory across edits to an inactive preheat ceiling.
- Summarize observed temperature changes and forecast checks under Learning. A qualified observer can record a hypothetical earlier HEPS release. These observations never request heat or contribute to savings.

---

## [3.6.0-beta.10] — Passive low-load observations

- Track one subsequent hour of room temperature response after the first half hour of sustained low power or a reported compressor stop. A price peak is unnecessary.
- Retain the last 30 completed observations and their prior median forecasts for offline evaluation. Interrupted windows are discarded. The outcome includes residual heat and does not qualify the building model or change heating, fireplace control or price decisions.
- No new settings. Without suitable telemetry this observation remains inactive.

---

## [3.6.0-beta.9] — Fireplace observation and learning quality

- Check isolated room-temperature jumps and track cooling from the latest load within a fire.
- Exclude mixed heat episodes from room profile updates. Protect learning when appliance readings are ambiguous.
- Clarify passive source diagnostics and residual heat. Existing settings and stored profiles carry over.

## [3.6.0-beta.8] — Electrical heat observation

- Keep electrical heaters visible and protect learning without adding estimated heat to PI or HEPS. Preserve existing profiles for rollback.

## [3.6.0-beta.7] — Winter stability and comfort during braking

- Pause economic overlays at −20 °C and resume eligibility at −19.5 °C. Remember the cold state across restarts.
- Reduce HEPS braking earlier when the same indoor sensors show cooling. Keep PI, the hard comfort limit and preheat independent of the estimate.
- Verify direct W/kW power measurements alongside existing aggregate safeguards. No new configuration.

## [3.6.0-beta.6] — Winter output and receiver validation

- Preserve the real outdoor baseline below the simulated heating limit. Keep economic overlays paused and continue passive heat observation.
- Ease an inherited PI reduction during severe cold as the configured comfort margin runs out, without erasing curve compensation.
- Carry interrupted temperature validation through relay checks and retry once even on the same receiver step.
- Account for receiver precision during braking without a price floor. Check live power channels independently of aggregate timestamps.

## [3.6.0-beta.5] — Check thermal skill and protect recovery

- Compare forecasts with both the configured inertia and persistence before coupling. Retain historical cooling observations across upgrades.
- Accept silent zero channels only with a fresh idle compressor witness and live consistent metering.
- Suspend economic overlays at the minimum output temperature. Correct taper diagnostics and promptly revalidate an interrupted receiver write.

## [3.6.0-beta.4] — Qualify cooling estimates and stabilize price transitions

- Require forward cooling checks before model activation. Check power channels, including unchanged sums, independently of compressor status.
- Learn the PI baseline on elapsed stable operation. Keep external relief available on biased curves and taper braking earlier when a comfort reserve is configured.
- Preserve PI when editing the price floor. Filter future peaks, taper planned releases and correct a held Ohmigo brake on release.

## [3.6.0-beta.3] — Safe upgrades and independent heating decisions

- Add an optional minimum braking price in the price list unit. Below it, release Base and HEPS price braking without disabling preheat or external heat observation.

- Keep the 3.5 rollback snapshot separate from versioned cooling sessions. Preserve real duration and solar weight across restarts.
- Restore opt-in control of thermal, solar and observed heat inputs. Reject contradictory compressor evidence. Train the PI baseline only after validated, complete cycles.
- Reserve the margin below the economic floor for thermal lag. Show external heat relief separately from estimated price shifting.

## [3.6.0-beta.2] — Curve-bias PI recovery, strict comfort buffer, and thermal hygiene

- Reinstated spatial sensor divergence (`localized_heat`), intra-segment warming (`disturbed_warming`), non-finite/duplicate timestamp, minimum resolution drop, solar 150–250 W/m² downweighting vs >= 250 W/m² rejection, and uncertainty/bound-saturation `tau_valid` gating inside unified `ThermalModel`, plus passive `heatpump_observations.compressor` telemetry fallback.
- Prevented fresh low-power LLVP meter readings (standby/fan draw) from false-triggering `external_heat_active` via held `hvac_action="heating"`, classified `external_heat_cost_kind` (`free` vs `purchased` vs `mixed`), and added bounded neutral-price thermal relief (`external_heat_relief_c`) without the legacy `replacement_offset` machinery.
- Replaced blind PI negative unwind with a learned steady-state integral baseline (`steady_i`) and error-gated acceleration (paused while external heat is active) so buildings with naturally negative heat-curve bias avoid overshoot while post-fireplace/post-brake recovery stays brisk.
- Reserved the lower emergency comfort buffer (`eco_floor -> comfort_floor`) strictly for thermal inertia, forecast error, and extreme price spikes (`>= 2.0x` ref, `>= 1.50`/scale savings), paired with inertia-scaled preheat budgets (`HEPS_ETA_COP = 0.88` retained for full HEPS-v4 parity).

## [3.6.0-beta.1] — Comfort bands, economic preheat and cleanup

- Added optional, user-configurable relative comfort bounds (`eco_setback_c`, `max_comfort_drop_c`, `max_preheat_rise_c`) with two-tier HEPS braking: ordinary expensive periods protect the economic setback floor, while extreme price spikes may use the emergency buffer down to the hard comfort floor.
- Rebuilt HEPS economic preheating with a 6–12 h horizon, best-block arbitrage selection, realistic storage/COP and forecast-uncertainty discounting, currency-scaled minimum arbitrage margin, and target-based driving that is no longer blocked by a stale negative PI integral.
- Simplified PI recovery in HEPS so deeply negative integrals unwind faster even after fireplace afterheat ends (without resetting mild steady-state integrals; Base strategy unchanged).
- Unified `ThermalModel` around uninterrupted idle cooling segments that restart cleanly after brief heat-pump pulses during braking, reducing `thermal_*` state attributes from 36 to 8 while retaining `3.5.0-beta.6` restore compatibility.
- Removed unused passive diagnostic modules (`response_monitor.py`, `power_response.py`, `heatpump_advice.py`), `thermal_shadow`, and the `replacement_offset` fireplace overlay along with redundant `observations`/`calibration` and opt-in coupling/solar toggles.

---

## [3.5.0-beta.6] — Control memory validity

- Base and HEPS now renew PI memory only after final temperature validation. An interrupted cycle cannot extend the hold period, including during partial sensor recovery or across another restart.
- Valid cycles still count when the output interval suppresses a write. No settings or storage migration required.

---

## [3.5.0-beta.5] — Extra zone event safety

- Run temperature and timer callbacks on the Home Assistant event loop. Verify alarm delivery, recovery and unloading in real Core.
- Correct passive startup age across clock changes and compare restored budget deadlines by instant.
- Check the integration directory for duplicate manifests before installation and rollback. See the [review](review/3.5.0-beta.5/README.md).

## [3.5.0-beta.4] — Elapsed time across clock transitions

- Correct Base and HEPS ramps, holds, preheat accounting and planning windows across both clock changes.
- Measure sample age, startup grace and savings intervals in elapsed time.
- Use installation hours for forecast windows and fallback thermal weights. See the [review](review/3.5.0-beta.4/README.md).

## [3.5.0-beta.3] — Budget restart continuity, memory resets, and CycleContext architecture

### Intentional control fixes
- **F4 (HEPS preheat budget across Base restarts):** `ControlMemory.restore_from_extra()` now restores a valid future `PreheatBudget` regardless of active strategy (`base` or `heps`), preventing `HEPS → Base → restart → HEPS` from buying a second preheat window for the same peak. `record_cycle()` and `hold_or_reset()` prune expired budgets in RAM while running Base, `summer_mode`, `aggressiveness=0`, or `safe_mode`.
- **F5 (stale pending resume across resets):** `ControlMemory.on_strategy_change()`, `summer_mode`, and entering `aggressiveness=0` (`_prev_aggressiveness != 0`) now discard pending `resume_from`/`snapshot` state while preserving any valid future `PreheatBudget`. Steady-state `aggressiveness=0` restarts with complete indoor coverage still preserve PI continuity.
- **F6 (update-error hold/expiry alignment):** Internal `async_update()` exceptions now invoke `ControlMemory.hold_or_reset()` using the same 30-minute `SAFE_MODE_STATE_HOLD_SECONDS` boundary as `safe_mode` (pausing the PI clock for short errors and resetting PI/ramps past 30 minutes while keeping `PreheatBudget`). In the parity `"fault"` scenario (cycle 393, `forecast_error` at m=5 → recovery at m=10), `pi_i` shifts from `-0.207` to `-0.104` (`state` `3.5 → 3.4`) because the 5-minute error gap is no longer integrated; `test_precool_pi_clock.py` keeps the error within the 30-minute hold window (`t=29 / 30 / 31`).
- **`heps_had_preheat` restart continuity:** Persisted in control-memory snapshots only when `True` so a short restart immediately after preheating still clears a negative PI integral if braking begins below target.

### Behavior-preserving architecture simplification
- Unify all six control branches behind `evaluate_control_step(host, ctx, ...)` using frozen `CycleContext` / `_HepsContext` dataclasses in `strategy.py`, eliminating the 39-parameter `evaluate_heps_step`, 34-parameter `evaluate_base_step`, 21–24-parameter `_base_*` helpers, and `_run_heps_control` trampoline. Every function in `strategy.py` now has `<= 7` parameters and `<= 94` lines (`evaluate_heps_step`: 468 lines / 39 args → 80 lines / 3 args).
- Move brake/preheat ramp stepping onto `ControlMemory`, replace 17 compatibility `@property` blocks with a compact `_delegate` helper (dropping 2 unused aliases), remove 12 redundant/dead internal wrappers, extract `_restore_learning_state`, simplify `ExtraZoneController.__init__` from 12 parameters to 3, and deduplicate W/kW power parsing, UTC-hour alignment, and solar estimation in `telemetry.py`.
- `sensor.py` drops from 2 848 → 2 351 lines (`_do_update`: 329 → 166 lines; writer pairs: 150 → 147), integration-wide total Python drops 16 965 → 16 575 lines (−390 vs `beta.2`, −865 vs `beta.18`, +561 vs `beta.1`), and functions with `> 10` parameters drop 18 → 10 (below `beta.1`'s 11).
- Zero differences across all 2 364 parity cycles between Commit 1 → Commit 2 → Commit 3.
- See the [upgrade, verification, and rollback guide](review/3.5.0-beta.3/README.md).

## [3.5.0-beta.2] — Control reliability fixes and modular architecture

### Intentional control fixes
- **F1:** Preserve a pending `heps_block` during deferred restarts while waiting for full indoor coverage or backup-to-primary outdoor recovery (`_remember_control` / `ControlMemory.record_cycle`). Previously, one partial or backup cycle after restart erased the proof permanently and reverted the peak to `short_spike`.
- **F2:** Extract `PreheatBudget` as an independent economic block-budget tracker decoupled from PI 30-minute holds, runtime resets, internal update errors, temporary `summer_mode`, `aggressiveness=0`, and live strategy roundtrips (`HEPS → Base → HEPS`). Expired or orphaned budgets are still pruned cleanly.
- **F3:** Keep one consistent temperature weighting basis across the full price horizon in `_compute_reference_price()` even when `has_ext=False` and weather or solar forecasts cover only part of the horizon.

### Behavior-preserving architecture simplification
- Extract `control_memory.py` (`ControlMemory`, `PreheatBudget`), `strategy.py` (Base and HEPS step evaluation helpers), `telemetry.py` (passive state timing, heat-pump telemetry, external-heat sampling, solar irradiance, weather interval enrichment), `ExtraZoneController` in `extra_zones.py`, and price parsing/validation/interval/block-key logic into `electricity_price.py`.
- Reduce `sensor.py` to a thin HA entity coordinator (4 599 → 2 848 lines; `_do_update` 743 → ~170 lines; `_run_heps_control` 628 → ~85 lines) while keeping restore keys, learning data, safety guards, and test compatibility intact.
- See the [upgrade, verification, and rollback guide](review/3.5.0-beta.2/README.md).

## [3.5.0-beta.1] — Two strategies and a smaller control loop

- Retire Adaptive Base, its separate learning and tuning controls. Existing Base installations with that experiment enabled will now use plain Base. HEPS retains its budget and thermal learning.
- Reuse one price snapshot per source and cycle. Share PI inputs and keep thresholds and HEPS plan cache entries together.
- Compute cooling statistics when samples change. Retire duplicate thermal and HEPS attributes. See the [upgrade and rollback notes](review/3.5.0-beta.1/README.md).
- Include the four beta.19 fixes for PI restoration, continuing brakes and reference prices.

## [3.4.1-beta.19] — Restart continuity and simpler planning

- Preserve the last complete PI snapshot while rooms are missing or a backup is temporarily selected. Keep the original 30 minute deadline.
- Continue an eligible HEPS brake only with matching price evidence and fresh checks. Apply the same fallback outdoor temperature throughout reference weighting during external heat.
- Share planning inputs, ramp resets and forecast price reads. Keep the passive power response report live and omit it from new Recorder attributes. Skip identical savings publications.
- Offer simple Base and HEPS for new setups. Retain saved adaptive options, profiles and rollback support. Clarify that savings are estimates.

## [3.4.1-beta.18] — Optional active output ceiling

- Advanced options can limit simulated outdoor temperature independently of summer mode. The default remains 25 °C. Safety and summer passthrough retain real temperatures.
- Show a binding ceiling and account for the available price shift and fireplace headroom. No storage migration. Older versions ignore the ceiling.

## [3.4.1-beta.17] — Staggered room recovery

- Keep a dated restart snapshot pending while only some rooms report. Continue live control with available rooms, without extending the original hold or crediting incomplete fireplace evidence.
- Correct a changed Ohmigo setpoint once on recovery from a safety write or provisional restart output. Keep normal keepalives, receiver checks and the independent generic output interval.

## [3.4.1-beta.16] — Short restart continuity

- Keep bounded PI memory and qualified ramp progress in existing HA restore data. Adapt the integral and derivative restart handling from JohanAlvedal/PumpSteer #322 and #323. Require a matching control context and fresh inputs. Older snapshots without this context start PI cold.
- Retain the fireplace replacement baseline only for a requalified episode. Explain net suppression and additional compensation in the panel. No change to detection thresholds, gains or receiver safety.

## [3.4.1-beta.15] — Strict control/uncertainty separation and residual spread guard

- Add explicit `control_guard` and `uncertain_heat` fields on `ExternalHeatState` so passive `source_uncertain` never activates PI anti-windup alongside weak attributed afterheat (`gain < 0.35 °C`) while continuing to pause passive `ThermalModel` fitting.
- Separate the bounded 2 h `source_uncertain` observation window (`competing_until_ts`) from the residual-warmth attribution barrier (`competing_peak`), clearing the barrier only on cooldown (`excess < 0.55 °C`) or a clear local breakout (`+0.80 °C`), and simplify post-competing start rules.
- Require meaningful local rise (`>= 0.35 °C`) before starting a new episode purely from elevated excess on a flat or falling slope (preventing `+0.1 °C` plateau bounces after a room's own afterheat timeout) and preserve residual barrier state across restarts without re-enabling an expired `source_uncertain` window.

## [3.4.1-beta.14] — Decoupled external heat attribution and zone fault ordering

- Rebuilt from `3.4.1-beta.11` with order-independent attribution, bounded competing-heat context (2 h tail TTL), short-outage episode continuity and separate handling of uncertain heat spread.
- Keep PI anti-windup strictly bound to attributed active or afterheat states so uncertain spread never clamps PI control; pause only passive `ThermalModel` fitting during uncertain spread.
- Use a time-bounded slope window targeting ~40 minutes (fallback 65 minutes), cumulative local rise (`0.35 °C`) for relights and `0.80 °C` breakout rise during a warm tail, with floating-point tolerance (`1e-9`).
- Preserve solo-fireplace detection across empty-history restarts and composition changes, clear stale history after long outages, and keep the overview card calm when an uncertain sensor has `health="ok"`.
- Fix `B11-01` in extra zones by sharing timestamp ordering and contradiction validation between `observe()` and `notification_payload()`.

## [3.4.1-beta.11] — Temperature ordering and timestamp validation

- Prevent out-of-order zone readings from clearing a newer low temperature alarm.
- Validate optional report times before conversion and clarify the receipt-time fallback.

## [3.4.1-beta.10] — Temperature provenance

- Honor optional timestamped temperature reports, explain missing coverage and show when passive tracking pauses.

## [3.4.1-beta.9] — Weather refresh

- Reuse hourly weather for up to five minutes or until the next UTC hour.
- Retry an internal hourly gap once on the next control poll. Short contiguous forecasts retain normal reuse.

## [3.4.1-beta.8] — Weather forecast reuse

- Share parsed hourly weather within one entry for up to ten minutes, refreshing at UTC hour boundaries. Prices and decisions remain live.
- Keep diagnostic fallback independent of control. No persistent cache or new options.

---

## [3.4.1-beta.7] — Passive monitoring of sustained operation

- Keep electrical observations across unchanged operating states without treating them as fresh telemetry. Exclude known disturbances and missing configured signals.
- Optionally exclude standby and start transitions using a binary prerequisite separate from compressor feedback. No changes to control or the forecast algorithm.

---

## [3.4.1-beta.6] — Passive observation history

- Record unity explicitly when connecting a balance sensor, including reconnection after a source correction. Keep unchanged legacy mappings intact.
- Take the median over disjoint matches after ranking, including five minutes of input history. The peer count now reports only contributing windows.

---

## [3.4.1-beta.5] — Safety output and passive response quality

- Send the validated outdoor temperature immediately on transition to safe output. Preserve receiver limits, relay supervision and normal keepalive timing thereafter.
- Interrupt passive observations on known stops and missing mapped mode reports. Require separate completed examples before forecasting. Preserve unpaired recovery measurements.
- Optional positive heat balance scale (default 1) before display, calibration and observation. Separate response stores by scale.

## [3.4.1-beta.4] — Aggregate power provenance

- Require recent phase reports within the existing power median window, including reports of unchanged values. Separate learning stores by the registered channels behind each sum. Preserve earlier stores. No control changes.

## [3.4.1-beta.3] — Physical meter channels and recovery quality

- Resolve matching cumulative channels for direct power sensors and explicit HA min/max sums. Bound cost on tariff validity and individual register times. Exclude known disturbances from ongoing learning and validation. No changes to control or stored learning.

## [3.4.1-beta.2] — Recovery observation timing

- Retain prices spanning delayed meter reports and exclude later observations from closed 30/45-minute windows. No controller, pairing or storage schema changes.

## [3.4.1-beta.1] — Passive pump response

- Observe measured power steps and validate frozen 30/45 minute forecasts at recovery. Show paired errors, measured energy where available, price bounds and comfort in Diagnostics.
- Use isolated storage, discard interrupted windows and leave thermal learning, outputs and safety limits unchanged. No new settings.

## [3.4.0-rc.7] — Overview and restart handling

- Move the electricity plan ahead of optional insights. Keep Ohmigo details and technical data in Diagnostics, show the selected step beside the signal and flag blocked writes on the overview. Collapse idle supplementary heat to one line.
- Preserve spent HEPS preheat minutes for an overlapping peak across a short restart. Discard invalid or expired windows. All output decisions still require live inputs.
- Both changes were originally developed for 3.4.1. No new settings or activation.

---

## [3.4.0-rc.6] — Revised peak prices and fireplace recovery

- Follow the latest peak deadline and retain elapsed preheat time for overlapping price revisions. Preserve prepaid energy when the intended block expands.
- Compare visible recovery tariffs even with short forecasts. Use the same heat observation time in the live plan and future slots.
- Distinguish strong renewed fireplace heating from weak rebounds and ongoing cooling. Clarify estimated HEPS savings when no brake follows.

## [3.4.0-rc.5] — HEPS preheat and stored warmth

- Limit preheat by the available room for warmth, individual source decay, PI response and the cost of later recovery. Allow time for ramp-down and receiver updates before peak prices.
- Apply the fireplace evidence check to renewed heating during afterheat.
- Debit estimated HEPS preheat purchases immediately. Match usable heat only against braking during the intended price block. Unpaired braking still includes estimated recovery cost. Historical totals are retained.

## [3.4.0-rc.4] — Fireplace attribution

- Require a local temperature surplus for weak slope-only fireplace detection. Retain independent stronger evidence, concurrent sources and learned profiles.

## [3.4.0-rc.3] — Receiver recovery and live controls

- Allow an ordinary scheduled write to initialize an unknown Ohmigo number on a fully declared, valid 0.1 or 0.5 °C grid. Require a matching live value before confirming that write or authorizing Relay Guard. Unavailable and restored receivers stay blocked.
- Watch a replacement receiver before the options listener dispatches, preserving a new receipt regardless of listener order.
- Adapt JohanAlvedal/PumpSteer #309 for the admin panel. Price notifications, Ohmigo output and Relay Guard now show actual switch states, pending commands, timeouts and errors. Enabling Relay Guard requires confirmation.

---

## [3.4.0-rc.2] — Automatic Ohmigo resolution and review fixes

- Exclude disturbed passive forecasts using the existing thermal learning guards. Keep completed horizons and stored learning.
- Warn once per blocked Ohmigo episode while continuing to validate every due attempt.
- Replace the resolution switch with automatic 0.1 or 0.5 °C selection. A receiver declaring valid tenths now gets tenths even if RC.1 had the switch off. Legacy numeric receivers without a declared step retain half degrees. Missing live values, lost declarations and incompatible ranges block writes. Changed capabilities require a new receipt.
- Show HA declarations, the selected step and limitations in the sidebar and diagnostics. Physical response remains unverified.

---

## [3.4.0-rc.1] — Combined release candidate

- Combine the sensor contracts, optional Ohmigo tenths and sidebar settings branches based on 3.3.0-beta.3.
- Scale confidence to the measured cooling signal and preserve older validation history with its own sample count.
- Show passive indoor temperature forecasts at 60, 120 and 180 minutes in diagnostics. Store only bounded summaries and interrupt unfinished comparisons on restart.
- Preserve half-degree dispatch by default, entity identifiers and stored learning records.

## [3.3.0-beta.6] — Sidebar settings and diagnostics

- Edit six settings groups through Home Assistant's existing administrator options flow. Preserve native validation, translations and conflict checks.
- View PI contributions and thermal validation counts. Download selected diagnostic values locally.

## [3.3.0-beta.5] — Optional Ohmigo tenths

- Keep legacy half-degree output by default. Allow upstream decimal rounding for explicitly selected compatible Celsius receivers.
- Apply the same quantization to adaptive limits and recovery samples. Recheck receiver capabilities before accepting a write.

## [3.3.0-beta.4] — Sensor contracts and configuration validation

- Share temperature source keys and indoor weight assignments across setup, control, the panel and safety checks.
- Check newly selected entities for the expected domain, temperature metadata and usable readings. Reject incompatible price metadata while allowing pending price lists and legacy templates.
- Keep existing settings and learning keys. A fresh backup can still cover an unavailable primary outdoor sensor.

## [3.3.0-beta.3] — Outdoor sensor recovery and Relay Guard

- Preserve a guarded output receipt when only the temperature sensor’s `source_report_clock` changes during an otherwise valid write. Changes to values, sources or other attributes still interrupt confirmation.
- Require two valid control cycles from the same primary outdoor sensor before leaving a working backup. If the backup fails, a valid primary still takes over immediately.
- Accept a reporting backup when selecting an unavailable primary or enabling adaptation. Existing temperature and report age checks still apply.

## [3.3.0-beta.2] — Complementary heat steering and visibility

- Let overlapping fireplace episodes and residual heat share a single heat replacement adjustment during neutral price control. Use the strongest valid local estimate as a cap, credit the existing PI reduction and keep following comfort across source transitions.
- Show detected heat sources, residual heat and the HEPS fireplace adjustment in the indoor temperature card. The adjustment is the change in the control temperature before receiver rounding.

## [3.3.0-beta.1] — Experimental HEPS fireplace heat substitution

- The existing complementary heat switch permits a bounded reduction of primary heating when a fireplace is detected, weighted indoor temperature rises and the normal price plan is neutral. Electric auxiliary sources remain observation and planning inputs. External equipment is never commanded.
- Account for the remaining PI correction, measured room comfort, the source profile and observed comfort shortfall during recovery. The adjustment has a separate diagnostic and receives no savings credit.
- Limit accelerated integral recovery to observed heat disturbance. Settings and source profiles from beta.3 remain compatible.

## [3.2.0-beta.3] — Stabilization

- Recover an implicit HEPS choice from the controller’s restored strategy. Explicit settings take precedence. When neither exists, check the previous installation before upgrading; an entry alone cannot distinguish the former HEPS and Base defaults.
- Count a multi-sensor heat source once. Show signal activity and profile basis separately. New sources cannot accidentally inherit the identity of a deleted source.
- Cross-check measured sunlight against available hourly forecast sunlight when screening cooling sessions. A low meter reading alone cannot rule out solar heat. Unknown power units are ignored.
- Clarify shared settings, optional observations, comfort weights, weather advice, thermal inertia and estimated savings in Swedish and English.

## [3.2.0-beta.2] — Freshness of complementary heat signals

- Expired climate status no longer overrides fresh power or changes the threshold used to detect heating. Fresh idle and off status retain precedence.

## [3.2.0-beta.1] — Self-learning HEPS, generalized external heat sources, and Base/HEPS separation

- Separate PumpSteer options and UI clearly into proven Basic control (`Base`, default strategy for new entries) and optional Advanced optimization (`HEPS` + `Thermal Intelligence`), preserving all settings and learned history across strategy transitions.
- Preserve exact `3.1.0-beta.2` HEPS/PI behavior on upgrade by gating all new control influences behind explicit opt-in booleans defaulting to `False`: `heps_thermal_coupling_enabled`, `heps_solar_planning_enabled`, and `heps_external_heat_control_enabled`.
- Generalize optional observation-only complementary heat sources in `external_heat.py` and `options_flow.py` to support unlimited user-named room sensors, fireplaces/stoves, air-to-air heat pumps, and solar/primary power sensors, with per-signal freshness evaluation, strict `hvac_action` classification precedence, explicit `profile_basis` (`heuristic_default` / `partial_learned` / `learned`), and removal of synthetic afterheat tails for air-to-air heat pumps.
- Overhaul `ThermalModel` diagnostics (`thermal_model.py`): remove the invalid `target_temp - fake_temp` residual-heat proxy, reject braking sessions with active heat pump power (`heatpump_active_during_brake`, overriding stuck compressor states when electrical power is low), distinguish `tau_basis` (`verified_passive_cooling` vs `observed_brake_cooling`), widen bounds to `[12, 150]` h with explicit `tau_at_bound` saturation guard, report empirical quartiles (`tau_iqr_low_hours` / `tau_iqr_high_hours`), and gate `tau_valid` on causal out-of-sample drop prediction validation (`thermal_oos_mae_c` vs prior MAE).
- Distinguish observation, learning, active control influence, and cached plan timestamps (`price_plan_computed_at`, `price_plan_cached`, `heps_thermal_stage`) in attributes and the sidebar panel (`pumpsteer-panel.js`), and keep large state blobs out of Home Assistant's Recorder database.
- Port all `3.1.0-beta.2` fixes (`short_spike` remaining-vs-scheduled block duration, `_heps_actively_braking`, and preheat+brake savings energy-ledger pairing).

---

## [3.1.0-beta.2] — HEPS short_spike fix and counterfactual savings accounting

- Fix `short_spike` duration evaluation in `price_planner.py` and `sensor.py` to separate scheduled contiguous block length (`>= 30 min`), future remaining profitable minutes (`>= 25 min` for late-poll start tolerance), and uninterrupted active-brake continuation (`_heps_actively_braking`), reporting actual remaining `profitable_minutes` and `scheduled_block_minutes`.
- Fix HEPS savings accounting in `sensor.py`, `savings.py`, `savings_sensor.py`, and `frontend/pumpsteer-panel.js` with counterfactual comparison, decaying preheat+brake energy-ledger pairing (`paired_preheat_brake_kwh`), and explicit price-shift indicator labels (`metric_role: "estimated_price_shift_only"`, `not_for_verified_cost_comparison: true`).

---

## [3.1.0-beta.1] — HEPS-v4 economic horizon control

- Add `price_planner.py` implementing HEPS-v4: future-only weather-weighted reference cost, conservative 2-hour reachable contiguous recovery window strictly within 8 hours, sign-safe `shifted_cost`, proportional economic braking, price-aware recovery hold, and time-budgeted economic preheating gated by the existing `Preheat boost` switch.
- Add `slew_rate_step` in `control_ramps.py` and immediate comfort/safety overrides (`comfort_floor`, `preheat_ceiling`, `preheat_disabled`, `safe_mode`) with unambiguous PI integral freeze/resume and preheat/brake interaction safeguards (clearing stale negative PI integral on braking below target; non-stacking preheat boost).
- Preserve `Base` (`control_strategy: base`) as a verifiable fallback/reference alongside default `heps`; keep `Adaptive` passive and its stored snapshots preserved during HEPS `3.1.0-beta.1`.
- Update `savings.py` with optional `shift_efficiency` (`0.88` in HEPS mode, `1.0` in Base mode) and clarify Saving level 0–5 descriptions in `number.py` and the sidebar panel.
- Update the sidebar panel (`pumpsteer-panel.js`) to render the 24h heat plan from `planned_action`/`planned_strength`, display HEPS decision reasons, desired vs. applied strength, reachable recovery window, horizon reference, and applied strength/offset in history.

## [3.0.1-beta.2] — Sparse-sensor adaptive learning and conservative disturbance guard

- Allow `PreheatExperience` and `RecoveryExperience` to learn from sparse, change-only, and multi-sensor weighted indoor setups using `indoor_latest_report_time` while still rejecting stale/frozen sensors (`MAX_REPORT_AGE_SECONDS = 6h`), dropouts, and context changes.
- Support recording one stable `0.0 °C/h` hour when a live single sensor holds an unchanged reading across > 2 hours without fabricating repeated hours on frozen sensors.
- Add conservative disturbance guards: exclude `RecoveryExperience` samples where indoor temperature rises during braking, and exclude `PreheatExperience` hours where indoor temperature rises above target while measured heat-pump telemetry confirms no space heating (`space_heating is False` or `water_delta <= 0`) or when already at/above `preheat_headroom`.

## [3.0.1-beta.1] — Robust adaptive memory and confirmed-action savings accounting

- Preserve valid `RecoveryExperience` and `PreheatExperience` history across normal restarts, transient indoor dropouts, backup outdoor switching, and irrelevant configuration edits while interrupting polluted ongoing observations.
- Persist `PreheatExperience` (`adaptive_experience_json`) via `RestoreEntity` with strict schema validation and a 7-day rolling window, while conservatively resetting learned history on structural control/target/aggressiveness/inertia/output changes.
- Move estimated savings sampling until after output dispatch/confirmation so failed, blocked, or interrupted cycles are not credited (`action_confirmed`, `accounting_basis`, `estimate_only`, `verified_economic_benefit`, `unconfirmed_minutes`), and clear GOS per-entry state on unload.

## [3.0.0-beta.13] — Indoor sensor weight attributes

- Expose `configured_sensors`, `active_sensors`, `configured_weights`, `effective_weights`, and `sensors` as state attributes on the existing `indoor_temperature` entity for Home Assistant Jinja templates and dynamic weight bars.
- Reuses the controller's existing weighted input calculation without changing regulation logic or adding entities.

## [3.0.0-beta.12] — Weighted indoor temperature in the sidebar

- The overview labels the weighted indoor temperature and lists each sensor with its current reading, configured weight and whether the controller uses it.

## [3.0.0-beta.11] — Preserve upstream brake defaults

- Direct upgrades from official v2.3.0 retain the 15 °C brake default. Entries identifiable as older fork betas retain 10 °C. Explicit overrides and already migrated values are retained.

## [3.0.0-beta.10] — Base parity with upstream v2.3.0

- Preserve PI memory and ramps through short sensor outages. Long outages and old restored ramps start clean.
- Use the forecast temperature drop to qualify and scale weather-based preheating.
- Use a 15 °C brake delta by default for new entries. Upgraded entries retain the prior implicit 10 °C default and any explicit override.

## [3.0.0-beta.9] — Settings and optional heat pump signals

- Edit existing settings in one expandable HA form. Room labels prefer the HA area, and duplicate labels use more specific names or entity IDs.
- Choose installed notification recipients and configure one minimum temperature per monitored room. Existing room profiles retain their effective minimum.
- Adaptive price control can use ordinary HA reports, including repeated values. Where a pump documents exclusive heating, a running compressor and a mapped diverter valve can establish heating together. Balance calibration uses the entity’s reported unit. [Beta.9 review and screenshots](review/3.0.0-beta.9/README.md)

## [3.0.0-beta.8] — Simpler notifications

- Monitored rooms alert after a valid reading stays below the limit for the configured delay. Recovery or invalid input cancels a pending alert.
- Sparse reports no longer trigger sensor alerts. Trend and sensor notifications are optional, with details available in the sidebar.
- Notifications use concise Swedish and English copy. An existing price mode at startup no longer triggers a new notice.

## [3.0.0-beta.7] — Sensor recovery and temperature alarms

- Resume control from valid live sensors after reload and retain the original startup grace. Confirm low-temperature alarms from fresh sparse reports independently of trend estimation.

## [3.0.0-beta.6] — Temperature sensor display names

- Set an optional name next to each indoor, outdoor or monitored zone sensor and its applicable weight. Settings and the sidebar share Home Assistant area and device fallbacks and distinguish duplicate names with entity IDs.
- Names are presentation settings. Renaming a sensor preserves its identity, control settings and adaptive learning history.

## [3.0.0-beta.5] — Setup, settings and sidebar

- Set up the first three inputs in one step. Task menus group additional sensors, weights, telemetry, monitored rooms, outputs and preferences. Existing entries retain their sensors, helpers and adaptive settings.
- The bilingual sidebar explains the current price decision, shows which sources contributed, and reports adaptive learning and fallback. Comfort and savings history remain available in the same panel.

## [3.0.0-beta.4] — Adaptive control with ordinary sensor reporting

- Use Base's selected temperature sources and freshness settings for adaptive decisions. Learn recovery and preheat outcomes from new indoor reports, including unchanged temperatures.
- Qualify recovery against the brake and release commands accepted on the same output. Preserve experience across panel and notification edits.
- Keep the Base ramp on restart, validate optional pump observations at decision time and require a confirmed Base write after changing receivers.

## [3.0.0-beta.3] — Base compatibility

- Restore the default 10 °C brake offset used by 3.0.0-beta.1. An explicitly configured brake offset still takes precedence.
- Match Base forecast decisions, PI and ramp timing, price rollover, receiver intervals across clock changes, and recovery following input loss or restart.

## [3.0.0-beta.2] — Local migration candidate

- Retain configured temperature sources, weights, fallback, freshness limits and passive zone monitoring across migration and option edits.
- Apply adaptive bounds at the Ohmigo half-degree output. Base continues from its own ramp state if learning history is unavailable.
- Adaptive control defaults to off. Previously saved experimental switches do not enable it.

## [2.3.1-adaptive.1] — Local experimental candidate

Optional bounded price-control adjustments and recovery learning in the existing panel.

## [2.3.0] — Built-in sidebar panel

### Added
- Optional sidebar panel (`show_panel` option, off by default): live status,
  24 h price plan with expected action per slot, plain-language mode
  explanation, comfort history chart, settings with help texts, and a savings
  chart. Turning on holiday mode from the panel asks for confirmation and can
  schedule a start/end period.
- `sensor.pumpsteer_estimated_savings` (**beta**): observational estimate of
  the value of shifting heat between price periods (`savings_kwh_per_c_hour`
  option). Never affects control; carries `beta: true` and can be disabled
  like any entity.
- `price_offset_c`, `price_reference` and `price_plan` attributes on
  `sensor.pumpsteer` (`price_plan` is excluded from the recorder).

### Changed
- `manifest.json` now depends on `frontend`, `http`, `panel_custom` and
  `websocket_api` (needed to serve the panel). These are core Home Assistant
  components and load regardless of whether the panel is enabled.

---

## [2.2.9] — Brake survives restarts and short sensor dropouts

### Fixed
- A restart, integration reload or brief sensor dropout no longer wipes the brake. Short safe-mode outages (up to 30 minutes since the last regular output) now keep the PI integral and brake/preheat ramps instead of resetting them, so a restart during an expensive period continues the restored brake instead of ramping in from zero (the fake outdoor temperature previously dropped from full brake to the plain PI value). The PI clock restarts so the outage is not integrated. Longer outages and large clock jumps reset as before. The safe-mode `controller_state` attribute shows `held` or `reset`.

### Compatibility
- No configuration or entity changes. Restart Home Assistant after updating. The first restart after updating uses the brake timestamp from 2.2.8 as a fallback; from then on the time of the last regular output is stored.

---

## [2.2.8] — Fewer false preheats and inertia-aware short-dip bridge

### Changed
- `sensor.pumpsteer_thermal_outlook` no longer reports `preheat` through most of the heating season. `preheat_worthwhile` now also requires the forecast to drop at least 2 °C below the current temperature within 12 hours; steady cold alone gives `idle`. `preheat_strength` scales with the size of that drop (full strength at 6 °C) instead of the distance to the summer threshold, which saturated at 1.0 on every winter night.
- New attribute `expected_drop_c` on `sensor.pumpsteer_thermal_outlook`.
- The short-dip bridge window now scales with Brake Ramp Time (house inertia): `max(BRAKE_HOLD_MINUTES, ramp_in + ramp_out)`. Heavy houses no longer drop the brake (or let preheat take over) during a cheap gap shorter than one full ramp-out + ramp-in. No change at the default value 2.0 (window stays 30 min). The `bridge_limit_minutes` attribute shows the effective window.

### Compatibility
- Affects preheat-boost (block 5b) only when `switch.pumpsteer_preheat_boost` is on: boost now fires only before expensive periods with a coming temperature drop. This part does not change braking or pre-brake.
- Bridge window: no change at Brake Ramp Time ≤ 2.5. Higher values hold the brake across longer cheap gaps (e.g. 54 min at 6.0). No configuration or entity changes. Restart Home Assistant after updating, as for any PumpSteer update.

---

## [2.2.7] — Change-only temperature sensors no longer stuck in safe mode

### Fixed
- Safe mode with "Missing sensors" although both temperature sensors had valid values ([#290](https://github.com/JohanAlvedal/PumpSteer/issues/290)). Since 2.2.4 (#279) a temperature was only accepted if it was reported after PumpSteer started. Sensors that only report when the value changes (many BLE and some Zigbee thermometers) could keep PumpSteer in safe mode for hours after every restart or reload.
  - Reloading the integration while Home Assistant is running now uses the current sensor values directly.
  - After a Home Assistant restart, the requirement for a new report is released after 5 minutes (`STARTUP_REPORT_GRACE_MINUTES`). Sensors that report earlier are accepted immediately, as before.
  - Values marked `restored`, invalid values and reports dated in the future (clock moved backwards) are still rejected.

### Compatibility
- No configuration or entity changes. Restart Home Assistant after updating, as for any PumpSteer update. If you patched `sensor.py` locally for this problem, the update replaces that patch.

---

## [2.2.6] — Correct version metadata and Marketplace readiness

### Fixed
- The 2.2.5 release was tagged before its version bump, so it reported itself as 2.2.4 (device software version and manifest), its changelog entry was missing and no release ZIP was attached. 2.2.6 contains the same code as 2.2.5 with correct version metadata. If you run 2.2.5, update to get the correct version shown.

### Added / improved
- Installation and dashboard docs cover the Home Assistant Marketplace, which replaces HACS from Home Assistant 2026.11. Existing installations move over automatically; no action is needed.
- Release validation now also checks the changelog, the version format and `hacs.json`, and a release that fails validation is reverted to draft automatically.

### Compatibility
- No control-logic, configuration or entity changes. Restart Home Assistant after updating, as for any PumpSteer update.

---

## [2.2.5] — Thermal-learning accuracy, price-data robustness and input sensors

### Fixed
- Thermal Learning no longer biases k upwards: flat and slightly rising rate samples are kept, since rejecting them with a 0.1 °C sensor retained only downward noise. The lower plausible k bound is reduced to 0.001 because braking throttles rather than stops the heat pump.
- A fitted k is now validated before it is replaced: refitting happens only after 3 validated sessions with a mean absolute error above 0.3 °C. Previously every brake phase refitted and discarded the validation it had just made, so validated sessions could never accumulate.
- A flat session counts as validation when the model predicted at least 0.3 °C drop.
- Thermal confidence is capped at 50 % until at least one prediction has been validated.
- The last prediction error and last-session diagnostics are restored after a restart.
- On the October DST change, Nord Pool sorts the repeated hour by local wall-clock time. Timestamped prices are now ordered by UTC start before validation, so the 25-hour day no longer forces safe mode all day. Gaps, duplicates and naive timestamps are still rejected.
- Just after midnight, if the price sensor has not rolled over yet but its timestamped "tomorrow" list already covers today, those slots are used instead of entering safe mode.

### Added / improved
- Expose the qualified indoor and outdoor control inputs as read-only temperature sensors on the PumpSteer device, with English and Swedish translations. The main sensor is labelled Control temperature; its unique ID and entity ID are unchanged.

### Compatibility
- Thermal Learning remains diagnostic only; PI, pricing and relay decisions are unchanged.
- Thermal confidence drops to at most 50 % after upgrading until a session has been validated.
- Thermal model constants changed: a full Home Assistant restart is required, not just a reload.

---

## [2.2.4] — Thermal-learning reliability and control safety

### Fixed
- Reject invalid or stale temperature inputs at startup, during control updates and before sending outputs.
- Renew Ohmigo ACTIVE only following a validated temperature write, preserving hardware safety behavior.
- Preserve electricity-price slot identity across malformed data and daylight-saving transitions.
- End stale brake state when preheat takes over and use elapsed time for preheat ramp progression.
- Reset old prediction errors, validation counts and last-session diagnostics after a successful thermal-model refit; retain historical learning-session counts.

### Added
- Stable-braking Thermal Learning confidence, validation sessions, model-quality diagnostics and restart restoration.
- Regression tests for successful refits, unsuccessful fits and restored validation metrics.

### Compatibility
- Thermal Learning remains diagnostic only; PI, pricing and relay decisions are unchanged.
- Source version 2.2.4 is prepared here; publishing a matching release tag is a separate step.

---

## [2.2.3] — Controller reliability and notification settings

### Added / improved
- Include the actual current-slot electricity price in preheating notifications too, using the same PumpSteer state snapshot introduced in 2.2.2.
- Correct the preheating message so it does not claim the current price is always cheap.
- Add opt-in price-notification levels (all, braking only, none) and independent per-mode repeat cooldowns (0, 30, 60 or 120 minutes). The existing Notifications switch remains the master control.
- Keep legacy defaults (all alerts, no cooldown), leave heat control and Relay Guard untouched, and keep holiday notifications separate.

---

## [2.2.2] — Price-aware braking notifications

### Added
- Braking notifications include the exact current-slot electricity price from the same parsed price snapshot and slot index used by PumpSteer's control decision.
- The main PumpSteer sensor exposes `current_price` and `current_price_unit` for diagnostics.

### Safety / compatibility
- Missing, invalid or non-finite price values keep the existing braking notification unchanged.
- Preheating notifications are unchanged.
- PI, price classification, braking and thermal-control behavior are unchanged.

---

## [2.2.1] — Brake-hold observability & Ohmigo Relay Guard

### Added
- Explicit `brake_hold` mode while bridging a short non-expensive gap between expensive price periods.
- `BRIDGE_SHORT_DIP_START` and `BRIDGE_SHORT_DIP_END` transition logging without repeated start events.
- Optional **Ohmigo Relay Guard** for installations with a physical Active/Bypass relay.
- Separate restorable Relay Guard switch with diagnostics for relay state, Push state, attempts and last recovery/failure timestamps.

### Relay Guard behavior
- Existing behavior is unchanged when no relay is configured.
- Recovery requires Relay Guard armed, Ohmigo Push explicitly on, and the configured relay explicitly off.
- `unknown`, `unavailable` or missing relay state never causes a relay command.
- Ohmigo Push off inhibits recovery without changing the relay.
- `safe_mode` does not by itself disable Relay Guard.
- Recovery uses a stabilization delay, at most three attempts and actual relay-state verification.
- State changes, Home Assistant startup and a five-minute safety check can trigger evaluation.
- Overlapping recovery sequences are suppressed.

---

## [2.2.0] — Comfort-aware thermal & price control

### Added / changed
- Pre-brake respects the same comfort floor as active price braking.
- PumpSteer does not start pre-brake below the comfort floor and releases an existing pre-brake ramp when the floor is crossed.
- Short price dips are bridged only when the next expensive period starts within the configured `brake_hold_minutes` window.
- Weather forecast no longer decides short-dip bridging; bridging is a price-gap decision.
- The brake factor is held constant during a bridged dip instead of continuing to ramp upward.
- Longer non-expensive gaps start ramping the brake out immediately.
- ThermalOutlook now gates preheat when available; the simpler cold-forecast check is used only as fallback.
- `preheat_strength` scales the preheat boost.
- Saving-level-based preheat headroom: 0.3 / 0.5 / 0.7 / 1.0 / 1.5 °C for levels 1–5.
- Preheat boost tapers above target and reaches zero at `target + headroom`.
- Added `preheat_headroom_c`, `preheat_ceiling_c` and `preheat_headroom_factor` diagnostics.
- ThermalModel fitting is performed after a completed braking phase when at least 20 valid samples have accumulated; the fitted model remains diagnostic and does not directly control brake depth.
- Electricity price slot indexing correctly handles DST transitions, including the repeated autumn hour and shortened spring day.

### Control philosophy
- PI remains the primary comfort loop.
- Price and forecast logic remain overlays.
- ThermalModel does not override the comfort floor or directly control the state machine.

---

## [2.1.4] — Ohmigo watchdog keepalive

### Fixed
- Ohmigo now receives a keepalive resend when the configured push interval is due even if the requested setpoint remains within the 0.2 °C hysteresis.
- Prevents the Ohmigo watchdog from entering Bypass while PumpSteer's normal output path is healthy and Ohmigo Push is enabled.
- Keepalive resends are DEBUG-only and do not create extra Logbook entries.
- Fixed Home Assistant translation parsing errors caused by literal Jinja braces in Generic Output help text.

### Maintenance
- Synchronized manifest, internal version constant, and version regression test to 2.1.4.
- Updated English and Swedish Ohmigo help text for keepalive behavior.

---

## [2.1.1] — Release hardening & beta output support

### Fixed
- Corrected HACS repository structure.
- Removed misplaced integration-level `hacs.json`.
- Updated manifest version to `2.1.1`.
- Improved CI validation with HACS, HASSFest, Ruff and Pytest.

### Improved
- Improved PumpSteer logging and telemetry.
- Improved notification handling.
- Improved Ohmigo push handling.
- Expanded documentation, installation guide, dashboard examples, tuning and troubleshooting.
- Improved internal architecture cleanup and maintainability.

### Added
- Experimental generic Modbus output support.
- PumpSteer can now push fake outdoor temperature directly via Home Assistant services.
- Adds groundwork for native non-Ohmigo output targets.
- Initial testing performed with Thermia Genesis / Calibra heat pumps.

---

## Beta feature: Thermia Genesis / Modbus output

PumpSteer 2.1.1 introduces experimental support for direct Modbus-based fake outdoor temperature control.

This allows compatible heat pumps to receive PumpSteer's calculated fake outdoor temperature without requiring Ohmigo hardware.

---

## [2.1.0] — Observability & Architecture

### Added
- **`sensor.pumpsteer_thermal_outlook`** — new sensor exposing PumpSteer's internal
  forecast analysis: preheat worthwhile, preheat strength, warming/cooling trends,
  night min / day max temperature, precool risk, and effective wind-chill temperature.
  Primarily diagnostic in 2.1.0 — does not yet replace core preheat logic.
- **`switch.pumpsteer_preheat_boost`** — preheat boost is now a proper dashboard switch.
  Previously only configurable via the options flow. Existing state is preserved across
  upgrades via RestoreEntity.
- **`ThermalModel`** in `thermal_model.py` — passively collects indoor cooling rate
  samples during braking periods. Foundation for future brake safety prediction.
  `fit()` is not yet called; this is passive collection only.

### Changed
- `forecast.py` refactored — cleaner weather analysis, better separation between
  forecast retrieval and thermal analysis. `ThermalOutlook` dataclass introduced.
- `thermal_model.py` introduced as a separate module for thermal regression logic.
- `ThermalOutlookSensor` suppresses `preheat_worthwhile` when
  `indoor_temp >= target_temperature` to avoid unnecessary preheat signals.
- Internal cleanup for maintainability and future extensibility.

### Notes
- No migration required. Fully backward compatible with 2.0.x.
- All new features are additive — existing behavior is unchanged.
- `ThermalModel.fit()` is identified as a future improvement; not called in 2.1.0.

---

## [2.0.x] — Stability & Hardening

### Fixed (across 2.0.x patch releases)
- Brake ramp `dt` now capped at 60 seconds per step — prevents large ramp jumps
  after HA restarts or long gaps between polling cycles.
- Midnight grace window (00:00–00:15) prevents stale price threshold caching before
  Nordpool delivers fresh data.
- P80 guard: if P80 for the day is below `ABSOLUTE_CHEAP_LIMIT`, all slots are
  classified as cheap — no braking on days when electricity is universally cheap.
- `_forecast_is_cold()` result correctly isolated from `bridge_short_dip` path.
- `ramp_in` computed against `PRICE_EXPENSIVE` when `upcoming=True` to ensure correct
  ramp duration regardless of intermediate price categories.

---

## [2.0.0] — The Big Rewrite

### Added
- **PI controller** as the primary control loop with integral windup protection
  (`PID_INTEGRAL_CLAMP`). Integral is frozen (not decayed or reset) during braking.
- **Smooth brake ramping** — `brake_factor` ramps in and out over configurable minutes.
  No hard steps.
- **P30/P80 price classification** with per-day caching. Prevents mid-slot
  reclassification from releasing the brake unexpectedly.
- **Pre-brake (block 5a)** — pure price signal, starts ramp before the expensive slot.
  Independent of forecast availability.
- **Preheat-boost (block 5b)** — forecast-gated, boosts heating before expensive
  periods when weather is cold.
- **`pre_braking` mode** — separate from `preheating` for unambiguous logging and
  dashboard state.
- **Comfort floor** per aggressiveness level — brake releases automatically when
  indoor temperature drops too far.
- **Brake hold time** — prevents oscillation during short cheap dips within a longer
  expensive block.
- **Summer mode** — passes through real outdoor temperature when outdoor temp exceeds
  threshold. Highest-priority check.
- **Safe mode** — passes through real outdoor temperature when any required sensor is
  missing or invalid.
- **Holiday mode** — lower target (16 °C default), same PI/braking logic. Scheduled
  via datetime helpers.
- **Ohmigo integration** — pushes fake temp to Ohmigo WiFi controller with hysteresis
  and rate limiting.
- **Notification system** — push alerts on mode transitions (braking / preheating).
- **HA 2026.2+ compatibility** — uses `weather.get_forecasts` service call instead of
  deprecated `state_attr(..., 'forecast')`.
- **Peak filter** — ignores expensive price spikes shorter than
  `PEAK_FILTER_MIN_DURATION_MINUTES` (default 30 min).

### Removed
- Machine learning features from v1.x
- `very_cheap`, `extreme` price categories — replaced with `cheap`, `normal`, `expensive`
- All cloud dependencies

### Breaking changes from 1.x
- All entity IDs renamed
- Price categories changed
- Options flow rebuilt
- Automations referencing old entities must be updated

---

## [1.x] — Legacy

Version 1.x used heuristic control with ML features and cloud-optional components.
No longer supported. See the [Installation Guide](INSTALLATION#upgrade-from-1x--2x)
for migration instructions.
