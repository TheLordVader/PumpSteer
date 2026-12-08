# PumpSteer `3.2.0-beta.1` — Review Brief for ChatGPT & Codex

**Addressed to:** ChatGPT & Codex (post-fix verification & readiness review)  
**Target branch / commit:** [`feat/v3.2.0-beta.1`](https://github.com/TheLordVader/PumpSteer/tree/feat/v3.2.0-beta.1) at [`a1ab115bc551748f211f73d2fde67a430fef2871`](https://github.com/TheLordVader/PumpSteer/commit/a1ab115bc551748f211f73d2fde67a430fef2871)  
**Production bugfix base:** [`fix/heps-v3.1.0-beta.2`](https://github.com/TheLordVader/PumpSteer/tree/fix/heps-v3.1.0-beta.2) at [`6b77bdbe09af31603bc12695bc6bc92bbd4d1828`](https://github.com/TheLordVader/PumpSteer/commit/6b77bdbe09af31603bc12695bc6bc92bbd4d1828)  
**Review package files (relative to this folder):**
- [v3.2.0-beta1_vs_v3.1.0-beta2.diff](./v3.2.0-beta1_vs_v3.1.0-beta2.diff) ([GitHub compare](https://github.com/TheLordVader/PumpSteer/compare/6b77bdbe09af31603bc12695bc6bc92bbd4d1828...a1ab115bc551748f211f73d2fde67a430fef2871), `24 files`, `+5,163 / -365`, `6,900` lines)
- [v3.2.0-beta1_vs_v3.1.0-beta1.diff](./v3.2.0-beta1_vs_v3.1.0-beta1.diff) ([GitHub compare](https://github.com/TheLordVader/PumpSteer/compare/d88fd33062b615a6d38e56eb52685fba1eff2df1...a1ab115bc551748f211f73d2fde67a430fef2871), `26 files`, `+5,758 / -265`, `7,488` lines)
- [01_VERIFICATION_AND_RESOURCE_REPORT.md](./01_VERIFICATION_AND_RESOURCE_REPORT.md)
- [CHECKSUMS.sha256](./CHECKSUMS.sha256)
- [run_v320_verification.py](./run_v320_verification.py) & [v320_verification_results.json](./v320_verification_results.json)

---

## 1. Resolution of Independent Review Findings

1. **Zero Unintended Control Activation on Upgrade (P1):**
   - `DEFAULT_CONTROL_STRATEGY` remains `STRATEGY_BASE` for new installs, while existing `heps` configs see zero new model influence by default: `heps_thermal_coupling_enabled`, `heps_solar_planning_enabled`, and `heps_external_heat_control_enabled` all default to `False` (`const.py`, `options_flow.py`, `sensor.py`).
   - Forecast interval enrichment in `_do_update()` skips `outdoor_temp`/`solar_wm2` attachment when `heps_solar_planning_enabled=False`, `_compute_reference_price()` uses the `beta.2` horizon window when solar planning is off, and PI computation uses `neg_unwind_gain=1.0` when `heps_external_heat_control_enabled=False`.
   - Verified in **BM 0b** across all `8,735` historical 5-min ticks (`preheat_off` and `preheat_on`): **`0.0` `max_abs_fake_temp_diff`, `0.0` `max_abs_pi_i_diff`, `0` `mode_mismatches`, `0` `heps_reason_mismatches`** vs `3.1.0-beta.2`.

2. **Auxiliary Heat Classification & Per-Signal Freshness (P1):**
   - `AuxApplianceReading` now tracks independent `power_age_seconds`, `climate_age_seconds`, and `status_age_seconds` (`external_heat.py`).
   - Strict precedence ensures `hvac_action` in `("idle", "standby", "off", "cool", "cooling", "dry", "drying", "fan", "fan_only")` overrides high power readings, and `climate_state == "heat"` without `hvac_action in ("heating", "preheating")` never activates. Quiescent standby/off signals remain `"ok"`. Verified in **BM 0c** and `tests/test_external_heat.py`.

3. **Thermal Model HP Filtering, Bounds, Empirical Dispersion & Causal OOS Validation (P2):**
   - Removed the synthetic `target_temp - fake_temp` active-HP proxy (`thermal_model.py`); sessions with active compressor power (`sh_power_kw >= 0.25` for > 25% of samples) are rejected (`heatpump_active_during_brake`), while low `sh_power_kw` safely overrides a stuck binary compressor flag.
   - Bounds widened to `[12.0, 150.0]` h (`tau_at_bound` exposed), parametric CI replaced by empirical session quartiles (`tau_iqr_low_hours` / `tau_iqr_high_hours` plus backwards-compatible aliases), `tau_basis` distinguishes `"verified_passive_cooling"` vs `"observed_brake_cooling"`, and rolling causal OOS validation (`clean_oos_validated_sessions >= 2`, `clean_oos_mae_c <= 0.35`, `<= prior + 0.03`) gates `tau_valid`.

4. **Observed vs. Heuristic External Profiles & LLVP Afterheat Removal (P2):**
   - `ExternalHeatTracker` exposes `profile_basis` (`"heuristic_default" | "partial_learned" | "learned"`), and removed the hardcoded synthetic 15-min LLVP afterheat tail (`_LLVP_DEFAULT_TAIL_MINUTES = 0.0`).

5. **`3.1.0-beta.2` Parity: Late-Entry Price-Block Fix & Savings Double-Count Guard (P2):**
   - Ported `remaining_prof_min` vs `scheduled_prof_min`, `_heps_actively_braking` hysteresis guard, decaying 12h `preheat_energy_ledger` (`savings.py`), `estimated_price_shift_only` / `not_for_verified_cost_comparison` attributes (`savings_sensor.py`), and panel disclaimer (`pumpsteer-panel.js`).

6. **UI Clarity: Observation, Learning, Active Influence & Cached Plans (P3):**
   - Exposed `price_plan_computed_at`, `price_plan_cached`, `heps_thermal_stage` (`"observing" | "validating" | "learning" | "influencing"`), opt-in toggle status rows, and `external_heat_profile_basis` in `sensor.py` and `pumpsteer-panel.js`, while leaving `Base` clean.

---

## 2. File Manifest & SHA256 Checksums

From [CHECKSUMS.sha256](./CHECKSUMS.sha256):

```text
b8ba26086e906ce00d3718e8f6c2b1f6b97dad6ab946d761dc3482a8c45d412b  v3.2.0-beta1_vs_v3.1.0-beta2.diff
bea70e4c494a6c0da3558a670b88cafa3f7a683d9c4eccb753b47ebadf2b5f9a  v3.2.0-beta1_vs_v3.1.0-beta1.diff
17b99356269737d0ccffe4c72cabe5d0bd7f8b7624f33547d0234bd3baf54c59  v3.2.0-beta1_vs_b49960a.diff
df6b6afefbccabdd8de662633f147824ae4244daf9c673afe923ba84ecafd1b6  custom_components/pumpsteer/const.py
8e3f8af16f59fd27a333528c8e3e0555acf418aed20ae72f8f17b5cb7e709f4b  custom_components/pumpsteer/control.py
f9c7a505244c2029e3c04351cd38de000e3c2ae468edae7aa275656a4b6a4f7c  custom_components/pumpsteer/external_heat.py
dde5ea87c8b64961096ce68a9f12b13f6eec05248fa7e1b5bdf025e7ddfbfac1  custom_components/pumpsteer/thermal_model.py
575fd4a506564c9e140c43f09a594115959921328157e8c76b7216513810a785  custom_components/pumpsteer/price_planner.py
d7edafeab74b4686b38c51261465c2b701385b5ab9fdfd6eb503fa8d909a6650  custom_components/pumpsteer/savings.py
4789736a4c8461ed171bf1c50c8d511edb3fe8b8c14c5ec571169f254eeafdb7  custom_components/pumpsteer/savings_sensor.py
12b35cf24661d12425a9b5b4b26d79d543ed49e64ab10ec533fecfcf4764271e  custom_components/pumpsteer/sensor.py
61a5f645a2cbba5affedad6f06f35e80cc4c5ba37b07f8cf9da1cf6d1c5d7cee  custom_components/pumpsteer/options_flow.py
12c9af26e8961eb0025cc5562c8bda0f65b76a63533c529ec02d36c00294afdf  custom_components/pumpsteer/panel.py
5ad777f8791ea0c9c4c6d64091407aa331b66a9495081df362cf3e361ae412b9  custom_components/pumpsteer/frontend/pumpsteer-panel.js
0e651d61c109a058c60464de382c711091ecc5bf65fbd239721444d8e420f7b4  custom_components/pumpsteer/manifest.json
c5c4e9ff27caed5cc760cf8d448fb7c1dab85436df41be3d2ba94d9fec453c32  custom_components/pumpsteer/settings.py
003879b272c3405af07108c523193aa1132ab45f980100b789fc2db03736bde9  custom_components/pumpsteer/strings.json
003879b272c3405af07108c523193aa1132ab45f980100b789fc2db03736bde9  custom_components/pumpsteer/translations/en.json
f731457f381237ea64b9fb91bbbd8d14987ee26207a57102f03ac80f768fdf7e  custom_components/pumpsteer/translations/sv.json
f731457f381237ea64b9fb91bbbd8d14987ee26207a57102f03ac80f768fdf7e  custom_components/pumpsteer/translations/se.json
3d38ae8329efa23eec164100ceb059578ee51a43f7c17eaa505a2da98d39907c  docs/CHANGELOG.md
```

---

## 3. Evidence Boundaries & Key Honest Limitations

- **Anonymized 30-day reference-house telemetry (BM 1 only):** Evaluates classifier behavior, active-HP filtering (`35 / 61` brake segments had `hp_power_kw >= 0.25` > 25% of samples), solar catch/false-alarm rates, and passive `tau` estimation (`5` clean passive sessions under `Tier 2`: `tau_learned = 91.6 h`, IQR `[69.0, 125.9]`, `tau_unc_pct = 72.6%`, `tau_valid = False`). Because few clean passive cooling periods exceeded OOS + dispersion thresholds simultaneously, `ThermalModel` conservatively refused auto-activation (`tau_valid = False`) and retained the prior.
- **Counterfactual closed-loop simulations (BM 2–BM 6):** Evaluate `0.1 °C`-quantized splits, staged opt-in ablation (`BM 2b`), building inertia generalization, fault tolerance, solar spring savings, and PI recovery against synthetic RC dynamics driven by historical prices and outdoor weather. Under active `heps_external_heat_control_enabled` (`BM 2b`, `BM 6`), aggressive integral unwind/clamp improves post-disturbance recovery (`deg_h_below_03`: `3.312 -> 2.462` on `splitA`, `4.697 -> 2.902` on `llvp`) with `0.0h` floor violations, at a small counterfactual price-shift cost (`-7.41` to `-10.79 SEK` over 15d `splitA`).
- **Real `PumpSteerSensor` resource benchmark (BM 7):** Covers both default-opt-in (`2.223 ms/tick`) and opt-ins-enabled (`2.252–3.502 ms/tick`) HEPS configurations (`Base` = `0.410 ms/tick`), flat Recorder bytes (`3,177 -> 3,214 B` across `0 -> 20` sources), and low steady-state 24h RAM drift (`+10.2 to +86.1 KiB`).
