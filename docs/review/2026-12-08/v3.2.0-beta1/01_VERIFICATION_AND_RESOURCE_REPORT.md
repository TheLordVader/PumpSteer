# PumpSteer `3.2.0-beta.1` — Verification & Resource Report

**Commit:** [`a1ab115bc551748f211f73d2fde67a430fef2871`](https://github.com/TheLordVader/PumpSteer/commit/a1ab115bc551748f211f73d2fde67a430fef2871) (`feat/v3.2.0-beta.1`)  
**Comparison Baselines:** `fix/heps-v3.1.0-beta.2` ([`6b77bdbe09af31603bc12695bc6bc92bbd4d1828`](https://github.com/TheLordVader/PumpSteer/commit/6b77bdbe09af31603bc12695bc6bc92bbd4d1828)), Base PI (`STRATEGY_BASE`), and `active_only` clamp variant in BM 6  
**Machine-Readable Results (Sanitized):** [v320_verification_results.json](./v320_verification_results.json)  
**Verification Script (Sanitized):** [run_v320_verification.py](./run_v320_verification.py)

---

## 0. Automated Test Suite Summary (Run on Commit `a1ab115`)

- `pytest -q` (`tests/`): **`1116 passed in 6.70s`** (`0` failed, `0` skipped)
- `node --test tests/test_panel.mjs`: **`19/19 passed`** (`0` failed)
- `python3 scripts/check_version.py --tag v3.2.0-beta.1`: **`PumpSteer version validation passed: 3.2.0-beta.1`** (`manifest.json`, `settings.py`, `docs/CHANGELOG.md` matched `3.2.0-beta.1`)

---

## 1. BM 0 — Review Fixes, Full 30-Day Upgrade Parity & Aux Counterexamples

- **BM 0a (`beta.2` planner late-entry & savings ledger):**
  - `t+14m` entry: `action=normal`, `reason=short_spike`, `profitable_minutes=16.0`, `scheduled_block_minutes=30.0` (rejected correctly — does not trigger on elapsed time).
  - `t+4m59s` entry: `action=braking`, `profitable_minutes=25.02` (accepted as part of >= 30m scheduled block with >= 25m remaining).
  - `t+15m09s` continuation (`currently_braking=True`): `action=braking`, `profitable_minutes=14.85`.
  - `SavingsEstimator` ledger: `paired_kwh = 0.0331 kWh`, `brake_value_during_paired_discharge = 0.000561 SEK` (preheated kWh debited before new braking gain credited).
- **BM 0b (Real `PumpSteerSensor` 30-day upgrade parity: `3.1.0-beta.2` vs `3.2.0-beta.1` with default opt-ins `False`):**
  - `preheat_off` (`8,735` ticks): `max_abs_fake_temp_diff = 0.0`, `max_abs_pi_i_diff = 0.0`, `mode_mismatches = 0`, `heps_reason_mismatches = 0`.
  - `preheat_on` (`8,735` ticks): `max_abs_fake_temp_diff = 0.0`, `max_abs_pi_i_diff = 0.0`, `mode_mismatches = 0`, `heps_reason_mismatches = 0`.
- **BM 0c (Aux classification & per-signal freshness counterexamples):**
  - `climate_state="heat"`, `hvac_action=None`, `0 W`: `active = False`.
  - `hvac_action="idle"`, `900 W`: `active = False`.
  - Stale `900 W` (`18,000 s`) + fresh `climate_state="heat"`, `hvac_action=None` (`60 s`): `active = False`, `sensor_health = "stale"`.
  - LLVP stop transition (`1200 W` -> `0 W` / `off`): `afterheat = False`, `afterheat_half_life_h = 0.0`, `profile_basis = "partial_learned"`.

---

## 2. BM 1 — Anonymized 30-Day Reference-House Telemetry Audit (`8,735` Slots)

Historical measured telemetry (`u_cal = 0.2037 kW/K`, `61` brake segments >= 20 min; raw telemetry excluded from git).

### 2.1 Ground-Truth Definition Reconciliation (`61` Sessions)

- **Original comfort + solar/PV GT (`gt_22`):** `22` disturbed / `39` clean
- **Active auxiliary room rises (`aux room sensors >= +0.4 °C` or aux HP on, added):** `+7` -> **`29` active disturbed (`gt_29`)**
- **Active heat pump (`hp_power_kw >= 0.25 kW` > 25% of session):** **`35` HP-active sessions** (`47` HP-active or disturbed)
- **Static elevated stove-room excess (`aux_room1_temp - indoor >= 2.0 °C` without active rise, added):** `+11` -> **`40` extended disturbed (`gt_40`)** (`6` were cooling)
- **Measured `aux_room1_temp - indoor` distribution (`n = 8,632` 5-min slots):** `p10 = +0.13 °C`, `p25 = +0.41 °C`, `p50 = +0.86 °C`, `p75 = +1.91 °C`, `p90 = +2.99 °C`, `max = +5.71 °C`

### 2.2 Tier 0 / Tier 1 / Tier 2 Classifier & `ThermalModel` Metrics

| Metric | `tier0_basic` (Single Indoor) | `tier1_comfort_sensors` | `tier2_full_complementary` |
|---|---:|---:|---:|
| Clean sessions retained (`tau_valid`) | `1` (`False`) | `1` (`False`) | `5` (`False`) |
| `tau_basis` | `verified_passive_cooling` | `verified_passive_cooling` | `verified_passive_cooling` |
| `tau_learned_h` (`IQR`, `unc%`) | `None` | `None` | `91.6 h` (`[69.0, 125.9]`, `72.6 %`) |
| `tau_at_bound` | `False` | `False` | `False` |
| External heat rejections | `1` | `1` | `18` |
| **GT22 Precision / Recall** | `35.6% / 95.5%` | `35.6% / 95.5%` | `41.5% / 100.0%` |
| **GT29 Precision / Recall** | `47.5% / 96.6%` | `47.5% / 96.6%` | `52.8% / 96.6%` |
| **GT40 Precision / Recall** | `64.4% / 95.0%` | `64.4% / 95.0%` | `73.6% / 97.5%` |
| Solar events caught (`[6, 18, 19, 21, 51]`) | `[6, 18, 19, 21, 51]` | `[6, 18, 19, 21, 51]` | `[6, 18, 19, 21, 51]` |
| Winter overcast solar false alarms | `27` | `27` | **`0`** |

- **`tier2` status breakdown (`61` sessions):** `heatpump_active_during_brake=35`, `external_heat_observed=9`, `clean=8`, `localized_external_heat=5`, `external_afterheat_observed=3`, `solar_gain_suspected=1`.
- **Why `tau_valid = False` under real HP filtering:** Because `35 / 61` brake segments actually had active HP power (`>= 0.25 kW`), only `5` truly passive clean sessions survived (`72.6%` empirical IQR dispersion and insufficient clean OOS holdouts). `3.2.0-beta.1` therefore conservatively withheld self-learned influence (`tau_valid=False`) rather than overfitting.
- **Learned external profiles (`tier2`):**
  - `aux_room1` (`fireplace`, `learned`): `23 ep`, `peak=+3.048 °C`, `dur=256.2 min`, `spread=0.204`, `hl=235.2 min`
  - `llvp_hall` (`aux_heatpump`, `partial_learned`): `2 ep`, `peak=1.565 kW`, `dur=55.0 min`, `spread=0.45`, `hl=0.0 min`
  - `aux_room2_trv` (`fireplace`, `learned`): `6 ep`, `peak=+1.483 °C`, `dur=253.8 min`, `spread=0.231`, `hl=242.0 min`
  - `aux_room2_frozen` (`fireplace`, `learned`): `13 ep`, `peak=+4.934 °C`, `dur=233.4 min`, `spread=0.15`, `hl=252.5 min`
  - `aux_room2_secondary` (`fireplace`, `learned`): `6 ep`, `peak=+1.85 °C`, `dur=146.0 min`, `spread=0.405`, `hl=214.9 min`

---

## 3. BM 2 & BM 2b — Causal Splits & Staged Opt-In Ablation (`0.1 °C` Quantized)

All scenarios maintained `0.0h` below comfort floor and beat Base PI by `+0.41%` to `+4.89%`. Because `0.1 °C`-quantized half-period windows yielded `c = 0..1` OOS-validated clean passive sessions, `tau_valid` remained `False` (`None`) and `3.2.0-beta.1` safely kept the configured prior:

| Split | Scenario | PI (SEK) | `beta.2` (SEK) | T0 (SEK, `c`) | T2 (SEK, `vs b2`, `c`) |
|---|---|---:|---:|---|---|
| `splitA` | `45h_matched_clean` `pre_off` | `946.80` | `920.26` | `918.45` (`c=0`) | `918.45` (`+1.81`, `c=0`) |
| `splitA` | `45h_matched_clean` `pre_on` | `946.80` | `914.77` | `914.71` (`c=1`) | `914.71` (`+0.06`, `c=1`) |
| `splitA` | `60h_prior20h_ref_dist` `pre_off` | `777.27` | `756.66` | `767.34` (`c=0`) | `767.45` (`-10.79`, `c=1`) |
| `splitA` | `60h_prior20h_ref_dist` `pre_on` | `777.27` | `757.39` | `764.38` (`c=0`) | `764.80` (`-7.41`, `c=0`) |
| `splitB` | `45h_matched_clean` `pre_off` | `788.69` | `752.85` | `751.64` (`c=0`) | `751.64` (`+1.21`, `c=0`) |
| `splitB` | `45h_matched_clean` `pre_on` | `788.69` | `750.42` | `750.15` (`c=0`) | `750.15` (`+0.27`, `c=0`) |
| `splitB` | `60h_prior20h_ref_dist` `pre_off` | `708.36` | `682.98` | `685.36` (`c=1`) | `686.26` (`-3.28`, `c=1`) |
| `splitB` | `60h_prior20h_ref_dist` `pre_on` | `708.36` | `681.54` | `684.84` (`c=1`) | `685.59` (`-4.05`, `c=1`) |
| `roll D1-10->11-20` | `45h_matched_clean` `pre_off` | `698.54` | `687.28` | `686.31` (`c=0`) | `686.31` (`+0.97`, `c=0`) |
| `roll D1-10->11-20` | `45h_matched_clean` `pre_on` | `698.54` | `682.54` | `682.61` (`c=1`) | `682.61` (`-0.07`, `c=1`) |
| `roll D1-10->11-20` | `60h_prior20h_ref_dist` `pre_off` | `602.23` | `596.47` | `599.47` (`c=0`) | `599.74` (`-3.27`, `c=1`) |
| `roll D1-10->11-20` | `60h_prior20h_ref_dist` `pre_on` | `602.23` | `593.97` | `598.15` (`c=0`) | `598.66` (`-4.69`, `c=0`) |
| `roll D11-20->21-30` | `45h_matched_clean` `pre_off` | `495.54` | `474.85` | `474.48` (`c=0`) | `474.48` (`+0.37`, `c=0`) |
| `roll D11-20->21-30` | `45h_matched_clean` `pre_on` | `495.54` | `472.63` | `472.84` (`c=0`) | `472.84` (`-0.21`, `c=0`) |
| `roll D11-20->21-30` | `60h_prior20h_ref_dist` `pre_off` | `402.08` | `383.88` | `393.99` (`c=0`) | `393.92` (`-10.04`, `c=0`) |
| `roll D11-20->21-30` | `60h_prior20h_ref_dist` `pre_on` | `402.08` | `386.84` | `392.20` (`c=0`) | `392.30` (`-5.46`, `c=0`) |

### 3.1 BM 2b — Staged Opt-In Ablation (`splitA`, `60h_prior20h_ref_dist`)

| Stage | `preheat_off` (`adj_sek` / `vs_b2` / `vs_pi` / `deg_h_below_03`) | `preheat_on` (`adj_sek` / `vs_b2` / `vs_pi`) |
|---|---|---|
| `stage0_defaults_all_off` | `756.66` (`+0.00` / `+2.65%` / `3.312`) | `757.39` (`+0.00` / `+2.56%`) |
| `stage1_thermal_only` | `756.66` (`+0.00` / `+2.65%` / `3.312`) | `757.39` (`+0.00` / `+2.56%`) |
| `stage2_solar_only` | `756.66` (`+0.00` / `+2.65%` / `3.317`) | `757.31` (`+0.08` / `+2.57%`) |
| `stage3_ext_heat_only` | `767.17` (`-10.51` / `+1.30%` / **`2.462`**) | `764.95` (`-7.56` / `+1.59%`) |
| `stage4_all_optins` | `767.45` (`-10.79` / `+1.26%`) | `764.80` (`-7.41` / `+1.60%`) |

---

## 4. BM 3, BM 4, BM 5 & BM 6 Summary (`30d` / `7d` Simulations)

- **BM 3a Buildings (`0.0h` below comfort floor across all scenarios):**
  - `90h_matched_preheat_on` passed causal OOS validation cleanly without hitting the `150h` upper bound: continuous `1661.73 SEK` (`+0.09` vs `beta.2`), `tau = 114.4 h` (`IQR [111.4, 125.2]`, `11.5%`, `oos_sessions=2`, `oos_mae=0.037 °C < 0.177 °C` prior, `v=True`, `c=3`); `0.1 °C` quantized `1661.69 SEK` (`+0.13`), `tau = 119.7 h` (`IQR [115.4, 133.4]`, `14.3%`, `oos_sessions=2`, `oos_mae=0.051 °C < 0.209 °C` prior, `v=True`, `c=3`).
  - Under aggressive `v3.2` active-HP rejection on `15h`/`45h` simulated scenarios (`sh_power_kw` often > `0.25 kW` even during low ramp-out/offset), only `c = 0..2` clean sessions survived, leaving `tau_valid = False` while still matching `beta.2` (`-2.87` to `+2.54 SEK`).
- **BM 3b Multi-Source Profiles:** `braskamin` (`10 ep`, `hl=45.0m`, `learned`), `kakelugn` (`10 ep`, `hl=105.0m`, `learned`), `llvp` (`15 ep`, `peak=1.3 kW`, `hl=0.0m`, `partial_learned`), and `multi_5x` (`5` simultaneous independent profiles) all stayed `0.0h` below floor (`-3.86` to `+0.44 SEK` vs `beta.2`).
- **BM 4 Fault Stress Tests (`0.0h` below floor):**
  - `healthy_tier2_stove`: `1604.82 SEK`, `minT=17.03 °C`, `frozenSlots=0`
  - `mid_firing_dropout`: `1604.82 SEK`, `minT=17.03 °C`, `frozenSlots=0`
  - `frozen_22_5C_room2_sensor`: `1664.87 SEK`, `minT=16.97 °C`, `frozenSlots=8,735`
  - `sparse_6h_trv_stove`: `1664.87 SEK`, `minT=16.97 °C`, `frozenSlots=0`
  - `stuck_compressor_without_power` & `stuck_compressor_with_sh_power`: `1672.22 SEK`, `minT=16.97 °C`
- **BM 5 Spring Midday Solar (`7d`, `40h`):**
  - `preheat_off`: `22.72 SEK` (`+0.12 SEK / +0.53%` vs `beta.2`).
  - `preheat_on`: `22.68 SEK` (`-0.27 SEK / -1.20%`, preheat cut `62%` from `21.25h -> 8.08h`, `ovh=0.0h`, `tau = 40.5 h` `IQR [40.4, 40.6]`, `0.4%` unc, `oos_sessions=5`, `oos_mae=0.026 °C`, `v=True`).
- **BM 6 Post-External-Heat PI Recovery (`45h`, `preheat_off`, `0.0h` below floor):**
  - `none`: `1671.11 SEK` (`beta.2`: `1672.96`)
  - `braskamin`: `deg_h_below_03 = 1.45` vs `beta.2` `1.744` (`-16.9%`), `1610.05 SEK`
  - `kakelugn`: `deg_h_below_03 = 3.704` vs `beta.2` `3.564`, `1610.18 SEK` (`mean_recovery_min`: `343.3` vs `346.7`)
  - `llvp`: `deg_h_below_03 = 2.902` vs `beta.2` `4.697` (**`-38.2%`**), `1563.81 SEK`

---

## 5. BM 7 — Real `PumpSteerSensor` CPU, RAM & HA Recorder Benchmark

Phase A measures `async_update()` latency (`tracemalloc` off); Phase B runs 288 steady-state ticks under `tracemalloc`. Every profile maintains `has_profiles_in_attrs == False` and `health_is_unrecorded == True`:

| Profile | Opt-ins | Ticks | Mean ms/tick | p95 ms | p99 ms | RAM Delta (288t) | Peak RAM | Rec Bytes (`keys`) | Total Attrs | Restore Bytes |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `base_0_sources_5min_30d` | `False` | `8,732` | `0.410` | `0.446` | `0.477` | `+60.7 KiB` | `80.2 KiB` | `2,247 B` (`68`) | `9,742 B` | `641 B` |
| `heps_tier0_default_optins_5min_30d` | `False` | `8,732` | `2.223` | `14.089` | `16.371` | `+10.6 KiB` | `25.4 KiB` | `3,180 B` (`94`) | `19,191 B` | `931 B` |
| `heps_tier0_optins_on_5min_30d` | `True` | `8,732` | `2.252` | `14.219` | `16.485` | `+10.2 KiB` | `25.2 KiB` | `3,177 B` (`94`) | `19,188 B` | `931 B` |
| `heps_tier0_optins_on_1min_24h` | `True` | `1,425` | `0.798` | `0.470` | `15.176` | `+70.1 KiB` | `119.5 KiB` | `3,116 B` (`94`) | `26,230 B` | `618 B` |
| `heps_tier2_5_sources_5min_30d` | `True` | `8,732` | `3.341` | `15.813` | `17.029` | `+11.2 KiB` | `26.1 KiB` | `3,213 B` (`96`) | `19,322 B` | `1,970 B` |
| `heps_heavy_20_sources_5min_30d` | `True` | `8,732` | `3.502` | `15.950` | `17.270` | `+12.6 KiB` | `27.9 KiB` | `3,214 B` (`96`) | `19,521 B` | `6,010 B` |
| `heps_heavy_20_sources_1min_24h` | `True` | `1,425` | `1.200` | `0.866` | `16.616` | `+86.1 KiB` | `131.1 KiB` | `3,194 B` (`96`) | `26,604 B` | `5,988 B` |

- **Recorder scalability:** From `0` to `20` external sources (`5 min` cadence), HA Recorder serialized JSON grows by `+37 B` (`3,177 B -> 3,214 B`) while per-source history stays isolated in `RestoreEntity` (`931 B -> 6,010 B`).
