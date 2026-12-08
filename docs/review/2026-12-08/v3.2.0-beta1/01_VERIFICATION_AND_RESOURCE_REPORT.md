# PumpSteer `3.2.0-beta.1` — Verification & Resource Report

**Commit:** [`4979ac5a164006e707233e21b133718efda58de7`](https://github.com/TheLordVader/PumpSteer/commit/4979ac5a164006e707233e21b133718efda58de7) (`feat/v3.2.0-beta.1`, identical `custom_components/pumpsteer/*` & `docs/CHANGELOG.md` to verified pre-sanitization commit)  
**Comparison Baselines:** `fix/heps-v3.1.0-beta.2` ([`ec906fa6fbc0e7a7e858b635b25b924bd9a7e112`](https://github.com/TheLordVader/PumpSteer/commit/ec906fa6fbc0e7a7e858b635b25b924bd9a7e112)), Base PI (`STRATEGY_BASE`), and `active_only` clamp variant in BM 6  
**Machine-Readable Results (Sanitized):** [v320_verification_results.json](./v320_verification_results.json)  
**Verification Script (Sanitized):** [run_v320_verification.py](./run_v320_verification.py)

---

## 0. Automated Test Suite Summary (Run on Sanitized `4979ac5`)

- `pytest -q` (`tests/`): **`1111 passed in 6.83s`** (`0` failed, `0` skipped)
- `node --test tests/test_panel.mjs`: **`18/18 passed`** (`0` failed)
- `python3 scripts/check_version.py --tag v3.2.0-beta.1`: **`PumpSteer version validation passed: 3.2.0-beta.1`** (`manifest.json`, `settings.py`, `docs/CHANGELOG.md` matched `3.2.0-beta.1`)

---

## 1. BM 1 — Anonymized 30-Day Reference-House Telemetry Audit & `22 -> 29 -> 40` GT Reconciliation

Anonymized historical telemetry (`u_cal = 0.2037 kW/K`, `61` brake segments >= 20 min; raw source telemetry excluded from public git).

### 1.1 Ground-Truth Definition Reconciliation (`61` Sessions)

- **Original comfort + solar/PV GT (`gt_22`):** `22` disturbed / `39` clean
- **Active auxiliary room rises (`aux room sensors >= +0.4 °C`, added):** `+7` -> **`29` active disturbed (`gt_29`)**
- **Static elevated stove-room excess (`stove_room - indoor >= 2.0 °C` without active rise, added):** `+11` -> **`40` extended disturbed (`gt_40`)**
  - Note: **`6` of those `11` sessions were cooling** (`delta_stove_room <= 0`) rather than active firing.
- **Measured `stove_room - indoor` distribution (`n = 8,632` 5-min slots):**
  - `p10 = +0.13 °C`, `p25 = +0.41 °C`, `p50 = +0.86 °C`, `p75 = +1.91 °C`, `p90 = +2.99 °C`, `max = +5.71 °C`

### 1.2 Tier 0 / Tier 1 / Tier 2 Classifier & `ThermalModel` Metrics

| Metric | `tier0_basic` (Single Indoor) | `tier1_comfort_sensors` | `tier2_full_complementary` |
|---|---:|---:|---:|
| Clean sessions retained (`tau_valid`) | `24` (`True`) | `19` (`True`) | `8` (`True`) |
| External heat rejections | `11` | `19` | `46` |
| `tau_learned_h` (`CI`) | `94.8 h` (`[81.3, 100.0]`) | `83.1 h` (`[71.8, 100.0]`) | `100.0 h` (`[87.8, 100.0]`) |
| `tau_unc_pct` | `41.6 %` | `42.4 %` | `42.4 %` |
| **GT22 Precision / Recall** | `63.6% / 31.8%` | `73.7% / 63.6%` | `45.7% / 95.5%` (`tp=21, fp=25, tn=14, fn=1`) |
| **GT29 Precision / Recall** | `72.7% / 27.6%` | `78.9% / 51.7%` | `58.7% / 93.1%` (`tp=27, fp=19, tn=13, fn=2`) |
| **GT40 Precision / Recall** | `100.0% / 27.5%` | `94.7% / 45.0%` | `82.6% / 95.0%` (`tp=38, fp=8, tn=13, fn=2`) |
| Solar events caught (`[6, 18, 19, 21, 51]`) | `[51]` (missed `6, 18, 19, 21`) | `[51]` (missed `6, 18, 19, 21`) | `[6, 19, 21, 51]` (missed early `18`) |
| Winter overcast solar false alarms | `27` | `27` | **`0`** |
| Frozen living-room sensor slots flagged | `0` | `0` | **`1,574`** |
| Aux HP crankcase-heater false alarms | `0` | `0` | **`0`** |

- **`tier2_full_complementary` status breakdown (`61` sessions):** `external_heat_observed=18`, `clean=15`, `external_afterheat_observed=13`, `localized_external_heat=13`, `solar_gain_suspected=2`.
- **`tier2` learned anonymized external profiles (`ext_profiles`):**
  - `kitchen_stove` (`fireplace`): `23` episodes, `peak=+3.048 °C`, `dur=256.2 min`, `spread=0.204`, `half_life=235.2 min`
  - `aux_hp_hall` (`aux_heatpump`): `6` episodes, `peak=1.655 kW`, `dur=55.3 min`, `spread=0.45`, `half_life=15.0 min`
  - `salon_aux` (`fireplace`): `6` episodes, `peak=+1.85 °C`, `dur=146.0 min`, `spread=0.405`, `half_life=214.9 min`
  - `salon_trv` (`fireplace`): `6` episodes, `peak=+1.483 °C`, `dur=253.8 min`, `spread=0.231`, `half_life=242.0 min`
  - `salon_frozen` (`fireplace`): `13` episodes, `peak=+4.934 °C`, `dur=233.4 min`, `spread=0.15`, `half_life=252.5 min`

---

## 2. BM 2 — Causal Out-of-Sample Splits (`0.1 °C` Quantized, Closed-Loop Simulation)

Train phase learns `ThermalModel` / `ExternalHeatTracker` from scratch; test phase freezes thermal model & evaluates out-of-sample against `PI` and `3.1.0-beta.2` (`0.0h` below comfort floor across all scenarios/variants).

| Split | Scenario | PI (SEK) | `beta.2` (SEK) | T0 (SEK / `vs b2` / `tau`, `c`) | T2 (SEK / `vs PI` / `vs b2` / `tau`, `c`) |
|---|---|---:|---:|---|---|
| `splitA` (D1-15->D16-30) | `45h_clean` `pre_off` | `946.80` | `920.27` | `917.87` (`+2.40`, `50.2h`, `c=7`) | `917.70` (`+3.07%`, `+2.57`, `51.1h`, `c=7`, `v=True`) |
| `splitA` (D1-15->D16-30) | `45h_clean` `pre_on` | `946.80` | `914.76` | `914.11` (`+0.65`, `51.2h`, `c=7`) | `914.11` (`+3.45%`, `+0.65`, `51.1h`, `c=7`, `v=True`) |
| `splitA` (D1-15->D16-30) | `60h_p20h_dist` `pre_off` | `777.27` | `756.66` | `746.05` (`+10.61`, `74.7h`, `c=7`) | `745.41` (`+4.10%`, `+11.25`, `74.2h`, `c=7`, `v=True`) |
| `splitA` (D1-15->D16-30) | `60h_p20h_dist` `pre_on` | `777.27` | `757.39` | `743.66` (`+13.73`, `72.6h`, `c=7`) | `742.59` (`+4.46%`, `+14.80`, `72.1h`, `c=7`, `v=True`) |
| `splitB` (D16-30->D1-15) | `45h_clean` `pre_off` | `788.69` | `752.97` | `751.20` (`+1.77`, `54.1h`, `c=5`) | `751.20` (`+4.75%`, `+1.77`, `54.1h`, `c=5`, `v=True`) |
| `splitB` (D16-30->D1-15) | `45h_clean` `pre_on` | `788.69` | `750.48` | `749.90` (`+0.58`, `49.5h`, `c=4`) | `749.90` (`+4.92%`, `+0.58`, `49.5h`, `c=4`, `v=True`) |
| `splitB` (D16-30->D1-15) | `60h_p20h_dist` `pre_off` | `708.36` | `682.95` | `685.34` (`-2.39`, `None`, `c=2`) | `686.21` (`+3.13%`, `-3.26`, `None`, `c=1`, `v=False`) |
| `splitB` (D16-30->D1-15) | `60h_p20h_dist` `pre_on` | `708.36` | `681.52` | `684.88` (`-3.36`, `None`, `c=2`) | `685.62` (`+3.21%`, `-4.10`, `None`, `c=1`, `v=False`) |
| `roll` (D1-10->D11-20) | `45h_clean` `pre_off` | `698.54` | `687.45` | `685.67` (`+1.78`, `49.7h`, `c=6`) | `685.48` (`+1.87%`, `+1.97`, `50.7h`, `c=6`, `v=True`) |
| `roll` (D1-10->D11-20) | `45h_clean` `pre_on` | `698.54` | `682.57` | `681.98` (`+0.59`, `51.1h`, `c=6`) | `681.98` (`+2.37%`, `+0.59`, `51.1h`, `c=6`, `v=True`) |
| `roll` (D1-10->D11-20) | `60h_p20h_dist` `pre_off` | `602.23` | `596.46` | `592.40` (`+4.06`, `72.4h`, `c=5`) | `592.27` (`+1.65%`, `+4.19`, `74.3h`, `c=5`, `v=True`) |
| `roll` (D1-10->D11-20) | `60h_p20h_dist` `pre_on` | `602.23` | `593.96` | `588.84` (`+5.12`, `71.1h`, `c=5`) | `588.68` (`+2.25%`, `+5.28`, `72.2h`, `c=5`, `v=True`) |
| `roll` (D11-20->D21-30) | `45h_clean` `pre_off` | `495.54` | `474.85` | `474.49` (`+0.36`, `None`, `c=2`) | `474.49` (`+4.25%`, `+0.36`, `None`, `c=2`, `v=False`) |
| `roll` (D11-20->D21-30) | `45h_clean` `pre_on` | `495.54` | `472.63` | `472.84` (`-0.21`, `None`, `c=2`) | `472.84` (`+4.58%`, `-0.21`, `None`, `c=2`, `v=False`) |
| `roll` (D11-20->D21-30) | `60h_p20h_dist` `pre_off` | `402.08` | `383.88` | `393.99` (`-10.11`, `None`, `c=1`) | `393.92` (`+2.03%`, `-10.04`, `None`, `c=1`, `v=False`) |
| `roll` (D11-20->D21-30) | `60h_p20h_dist` `pre_on` | `402.08` | `386.84` | `392.20` (`-5.36`, `None`, `c=1`) | `392.30` (`+2.43%`, `-5.46`, `None`, `c=1`, `v=False`) |

*Finding:* In D16–30 (`splitB`) under `ref_house_dist`, `9` brake sessions occurred and `7` were genuinely disturbed by active cooking/aux-HP heat or localized spread (`c=1` clean retained vs `c=0` deadlock previously), leaving `tau_valid=False` so control safely retained the user's prior (`20h`). All scenarios still beat Base PI by `+1.65%` to `+4.92%` with `0.0h` below comfort floor.

---

## 3. BM 3 — Buildings (`15h`/`45h`/`90h`, Continuous vs `0.1 °C`) & Multi-Source Profiles (30d)

### 3.1 BM 3a: Generalizability Across Building Thermal Inertia (`below_floor_h = 0.0h` in all rows)

| Scenario | `beta.2` (SEK) | `v3.2` Cont. (SEK / `vs b2` / `tau`, `c`) | `v3.2` `0.1 °C` (SEK / `vs b2` / `tau`, `CI`, `unc%`, `c`) |
|---|---:|---|---|
| `15h_matched_preheat_off` | `1707.24` | `1709.89` (`-2.65`, `None`, `c=2`, `v=False`) | `1709.52` (`-2.28`, `None`, `v=False`, `c=2`) |
| `15h_prior_80h_preheat_off` | `1671.80` | `1674.30` (`-2.50`, `None`, `c=2`, `v=False`) | `1674.67` (`-2.87`, `None`, `v=False`, `c=2`) |
| `15h_prior_80h_preheat_on` | `1676.56` | `1677.77` (`-1.21`, `16.4h`, `c=3`, `v=True`) | `1677.60` (`-1.04`, `17.1h`, `[16.1, 19.3]`, `18.3%`, `c=3`, `v=True`) |
| `45h_prior_15h_preheat_on` | `1694.14` | `1670.56` (`+23.58`, `45.1h`, `c=12`, `v=True`) | `1670.35` (`+23.79`, `49.0h`, `[45.9, 57.0]`, `21.6%`, `c=12`, `v=True`) |
| `45h_matched_preheat_off` | `1673.10` | `1670.63` (`+2.47`, `48.7h`, `c=11`, `v=True`) | `1669.68` (`+3.42`, `51.2h`, `[50.0, 55.0]`, `9.7%`, `c=11`, `v=True`) |
| `45h_prior_90h_preheat_off` | `1667.57` | `1668.40` (`-0.83`, `48.4h`, `c=13`, `v=True`) | `1667.65` (`-0.08`, `49.5h`, `[47.6, 54.2]`, `12.9%`, `c=13`, `v=True`) |
| `90h_prior_20h_preheat_on` | `1691.11` | `1665.73` (`+25.38`, `93.3h`, `c=18`, `v=True`) | `1665.88` (`+25.23`, `100.0h`, `[98.8, 100.0]`, `15.0%`, `c=18`, `v=True`) |
| `90h_matched_preheat_on` | `1661.82` | `1661.66` (`+0.16`, `90.6h`, `c=18`, `v=True`) | `1661.60` (`+0.22`, `100.0h`, `[94.7, 100.0]`, `15.3%`, `c=18`, `v=True`) |

### 3.2 BM 3b: Complementary Heat Sources & 5x Simultaneous Multi-Source (30d, `tau_actual = 45h`)

| Scenario | `beta.2` (SEK / `minT` / `ovh`) | `v3.2` (SEK / `vs b2` / `minT` / `ovh` / `tau` (`CI`)) | Profiles |
|---|---|---|---|
| `braskamin_preheat_off` | `1608.62` (`16.96 °C`, `8.17h`) | `1609.50` (`-0.88`, `17.02 °C`, `8.17h`, `45.8h`) | `1` |
| `braskamin_preheat_on` | `1603.49` (`16.99 °C`, `5.58h`) | `1604.07` (`-0.58`, `17.03 °C`, `6.83h`, `46.2h`, `[44.7, 49.7]`) | `1` (`10 ep`, `peak +6.806 °C`, `hl=45.0m`) |
| `kakelugn_preheat_off` | `1610.71` (`16.93 °C`, `3.08h`) | `1609.14` (`+1.57`, `17.00 °C`, `3.08h`, `47.0h`) | `1` |
| `kakelugn_preheat_on` | `1606.08` (`16.96 °C`, `3.08h`) | `1605.11` (`+0.97`, `17.00 °C`, `3.08h`, `45.5h`, `[45.1, 50.7]`) | `1` (`10 ep`, `peak +4.932 °C`, `hl=105.0m`) |
| `llvp_preheat_off` | `1561.14` (`17.04 °C`, `12.25h`) | `1563.64` (`-2.50`, `17.05 °C`, `10.08h`, `46.7h`) | `1` |
| `llvp_preheat_on` | `1554.61` (`17.04 °C`, `10.08h`) | `1557.84` (`-3.23`, `17.05 °C`, `9.67h`, `45.9h`, `[44.8, 48.9]`) | `1` (`15 ep`, `peak 1.3 kW`, `hl=15.0m`) |
| `multi_5x_preheat_off` | `1549.13` (`16.97 °C`, `3.67h`) | `1553.01` (`-3.88`, `17.05 °C`, `5.08h`, `44.8h`) | `5` |
| `multi_5x_preheat_on` | `1544.33` (`17.06 °C`, `2.67h`) | `1547.86` (`-3.53`, `17.06 °C`, `2.83h`, `45.6h`, `[45.1, 48.5]`) | `5` |

- **`multi_5x_preheat_on` learned independent profiles:**
  - `src_braskamin`: `8 ep`, `peak=+5.774 °C`, `dur=175.0 min`, `hl=45.0 min`
  - `src_kakelugn`: `7 ep`, `peak=+4.465 °C`, `dur=125.0 min`, `hl=115.0 min`
  - `src_solrum`: `20 ep`, `peak=+1.316 °C`, `dur=101.9 min`, `hl=74.4 min`
  - `src_llvp_1`: `6 ep`, `peak=1.25 kW`, `dur=120.0 min`, `hl=15.0 min`
  - `src_llvp_2`: `5 ep`, `peak=0.95 kW`, `dur=120.0 min`, `hl=15.0 min`

---

## 4. BM 4 — Sensor & Telemetry Fault Stress Tests (`30d`)

| Fault Scenario | `adj_sek` | `below_floor_h` | `min_t` | `overheat_h` | `tau_learned` (`CI`, `valid`, `c`) | `frozen_flagged_slots` |
|---|---:|---:|---:|---:|---|---:|
| `healthy_tier2_stove` | `1604.07` | `0.0 h` | `17.03 °C` | `6.83 h` | `46.2 h` (`[44.7, 49.7]`, `True`, `8`) | `0` |
| `mid_firing_dropout` | `1604.07` | `0.0 h` | `17.03 °C` | `6.83 h` | `46.2 h` (`[44.7, 49.7]`, `True`, `8`) | `0` |
| `frozen_22_5C_living_room_sensor` | `1664.84` | `0.0 h` | `16.97 °C` | `3.17 h` | `47.2 h` (`[45.1, 51.5]`, `True`, `11`) | `8,735` |
| `sparse_6h_trv_stove` | `1664.84` | `0.0 h` | `16.97 °C` | `3.17 h` | `47.2 h` (`[45.1, 51.5]`, `True`, `11`) | `0` |
| `stuck_compressor_without_power` | `1672.11` | `0.0 h` | `16.97 °C` | `3.08 h` | `44.7 h` (`[44.5, 44.8]`, `True`, `11`) | `0` |
| `stuck_compressor_with_sh_power` | `1671.80` | `0.0 h` | `16.96 °C` | `3.08 h` | `48.0 h` (`[44.8, 51.1]`, `True`, `11`) | `0` |

---

## 5. BM 5 — Sunny Spring Midday Peak (`7d` Closed-Loop, `tau_actual = 40h`)

| Mode | `beta.2` (SEK / `ph` / `min_t` / `mean_t` / `minI`) | `v3.2` (SEK / `vs b2` / `ph` / `min_t` / `tau` (`CI`) / `minI`) | `below_floor_h` / `overheat_h` |
|---|---|---|---|
| `preheat_off` | `22.84` (`0.0h`, `17.36 °C`, `18.07 °C`, `-1.45`) | `22.72` (`+0.12 SEK / +0.53%`, `0.0h`, `17.21 °C`, `40.5h [40.3, 40.6]`, `-1.45`) | `0.0h / 0.0h` |
| `preheat_on` | `22.41` (`21.25h`, `17.34 °C`, `18.11 °C`, `-2.81`) | `22.68` (`-0.27 SEK / -1.20%`, **`8.08h`**, `17.20 °C`, `40.5h [40.4, 40.6]`, `-1.59`) | `0.0h / 0.0h` |

*Solar awareness cut morning preheat hours by `62%` (`21.25h -> 8.08h`) on sunny spring days with zero overheating (`0.0h`) and `tau` converged to `40.5h` (`0.4–0.7%` uncertainty).*

---

## 6. BM 6 — Post-External-Heat PI Recovery (`45h`, `preheat_off`, `30d`)

Diagnostic instrument (`PIController.compute`) confirmed `neg_integral_clamp=-1.5` actively held `i_term` bounded during `learning_inhibited` ticks:
- `braskamin`: `533` clamped ticks, `minI_during_clamp = -2.37` (`minI_when_unclamped = -6.0`)
- `kakelugn`: `707` clamped ticks, `minI_during_clamp = -2.45` (`minI_when_unclamped = -6.0`)
- `llvp`: `585` clamped ticks, `minI_during_clamp = -3.39` (`minI_when_unclamped = -6.0`)

Note: Values between `-2.37` and `-3.39` during clamped ticks occur when `prev_integral` was already negative when an episode began (`lower_bound = min(prev_integral, target_floor)` avoids jarring jumps). `-6.00` occurs hours after `learning_inhibited` expires if house mass remains above setpoint.

| Source | Variant | SEK | `ovh` | `fl` | `mean_unwind_min` | `mean_recovery_min` | `min_t_after` | `deg_h_below_03` |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `none` | `beta2_u1_noclamp` | `1673.10` | `3.08h` | `0.0h` | `–` | `–` | `–` | `–` |
| `none` | `v320_u2_5_learning_inhibited` | `1670.63` | `3.08h` | `0.0h` | `–` | `–` | `–` | `–` |
| `braskamin` | `beta2_u1_noclamp` | `1608.62` | `8.17h` | `0.0h` | `183.0` | `317.5` | `17.72 °C` | `1.767` |
| `braskamin` | `active_only_u2_5` | `1609.62` | `7.25h` | `0.0h` | `197.5` | `402.5` | `17.72 °C` | `1.569` |
| `braskamin` | `v320_u2_5_learning_inhibited` | `1609.50` | `8.17h` | `0.0h` | `197.5` | `395.0` | `17.72 °C` | **`1.519`** |
| `kakelugn` | `beta2_u1_noclamp` | `1610.71` | `3.08h` | `0.0h` | `92.5` | `346.7` | `17.47 °C` | `3.568` |
| `kakelugn` | `active_only_u2_5` | `1609.91` | `3.08h` | `0.0h` | `225.0` | `351.7` | `17.42 °C` | `3.881` |
| `kakelugn` | `v320_u2_5_learning_inhibited` | `1609.14` | `3.08h` | `0.0h` | `225.0` | `351.7` | `17.42 °C` | `3.902` |
| `llvp` | `beta2_u1_noclamp` | `1561.14` | `12.25h` | `0.0h` | `175.0` | `473.3` | `17.54 °C` | `4.696` |
| `llvp` | `active_only_u2_5` | `1563.65` | `10.00h` | `0.0h` | `143.6` | `461.7` | `17.63 °C` | `2.941` |
| `llvp` | `v320_u2_5_learning_inhibited` | `1563.64` | `10.08h` | `0.0h` | `143.6` | `461.7` | `17.63 °C` | **`2.939`** |

---

## 7. BM 7 — Real `PumpSteerSensor` CPU, RAM & HA Recorder Benchmark (`0 / 5 / 20` Sources)

Measured directly on `PumpSteerSensor.async_update()` with Phase A (`tracemalloc` off for true tick latency) and Phase B (`288`-tick steady-state `tracemalloc` RAM pass). Every profile satisfies `has_profiles_in_attrs == False` and `health_is_unrecorded == True`.

| Profile | Ticks | Mean ms/tick | p95 ms | p99 ms | RAM Delta (288t) | Peak RAM | Rec Bytes (`keys`) | Total Attrs | Restore Bytes |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `base_0_sources_5min_30d` | `8,732` | `0.401` | `0.436` | `0.463` | `+57.8 KiB` | `77.2 KiB` | `1,923 B` (`59`) | `9,418 B` | `608 B` |
| `heps_tier0_0_sources_5min_30d` | `8,732` | `2.140` | `13.702` | `15.877` | `+11.1 KiB` | `22.7 KiB` | `2,688 B` (`81`) | `18,699 B` | `851 B` |
| `heps_tier0_0_sources_1min_24h` | `1,425` | `0.774` | `0.461` | `14.710` | `+66.8 KiB` | `114.3 KiB` | `2,638 B` (`81`) | `25,752 B` | `585 B` |
| `heps_tier2_5_sources_5min_30d` | `8,732` | `3.504` | `15.282` | `16.393` | `+10.7 KiB` | `22.1 KiB` | `2,693 B` (`82`) | `18,802 B` | `1,740 B` |
| `heps_heavy_20_sources_5min_30d` | `8,732` | `3.647` | `15.366` | `16.541` | `+11.5 KiB` | `23.0 KiB` | `2,694 B` (`82`) | `19,001 B` | `5,157 B` |
| `heps_heavy_20_sources_1min_24h` | `1,425` | `1.445` | `8.450` | `15.797` | `+86.9 KiB` | `130.5 KiB` | `2,674 B` (`82`) | `26,084 B` | `5,135 B` |

- **Recorder scalability:** From `0` to `20` external sources on 5-min cadence, HA Recorder JSON bytes grow by only **`+6 B`** (`2,688 B -> 2,694 B`) because per-source profiles live in `RestoreEntity` (`851 B -> 5,157 B`) and `external_heat_sensor_health` is in `_unrecorded_attributes`.
- **Event-loop safety:** Base mode averages `0.401 ms/tick` (`p99 = 0.463 ms`); worst-case 20-source HEPS averages `3.647 ms/tick` (`5 min`) and `1.445 ms/tick` (`1 min`), with steady-state 30d-loaded RAM drift `< 12 KiB / 24h`.
