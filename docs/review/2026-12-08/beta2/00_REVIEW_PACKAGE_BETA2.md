# Granskningspaket — PumpSteer `3.1.0-beta.2` (förberedd för oberoende kodgranskning)

**Datum:** 2026-12-08  
**Repository & gren:** `TheLordVader/PumpSteer`, gren [`fix/heps-v3.1.0-beta.2`](https://github.com/TheLordVader/PumpSteer/tree/fix/heps-v3.1.0-beta.2)  
**Commit:** `ec906fa6fbc0e7a7e858b635b25b924bd9a7e112` (ovanpå [`d88fd33062b615a6d38e56eb52685fba1eff2df1`](https://github.com/TheLordVader/PumpSteer/commit/d88fd33062b615a6d38e56eb52685fba1eff2df1) / `3.1.0-beta.1`; testkommentar i historiken sanerad för publik granskning utan ändring i `custom_components/pumpsteer/*` eller `docs/*`)  
**Diff:** [beta2_vs_beta1.diff](./beta2_vs_beta1.diff) ([GitHub compare `3.1.0-beta.1...3.1.0-beta.2`](https://github.com/TheLordVader/PumpSteer/compare/d88fd33062b615a6d38e56eb52685fba1eff2df1...ec906fa6fbc0e7a7e858b635b25b924bd9a7e112); `10` ändrade filer, `+349 / -14` rader, varav 6 kod-/metadatafiler i integrationen + 1 changelog + 3 testfiler)  
**Paketintegritet (`custom_components/pumpsteer`, 37 filer):**  
- Samlad SHA256: `5f5ccb4bf6691fd4396c48c2012be864c4f9fbc47b0d6e58887726cace5203ec`  
- Sidopanel (`frontend/pumpsteer-panel.js`): `10704de8a9a08256d544a92d4cf9fd28451330373296d68ca71b0f08934cafc6` (oförändrad mot `d88fd33`)

> **Status:** Ingen produktionsdriftsättning, ingen Git-taggning (`v3.1.0-beta.2` är inte skapad), ingen merge till `main` och ingen GitHub Release har utförts. Avgränsat helt från utvecklingsgrenen `feat/v3.2.0-beta.1`.

---

## 1. Ändringsöversikt (`d88fd33..ec906fa`)

| Fil | Ändring |
| --- | --- |
| `custom_components/pumpsteer/price_planner.py` | Lägger till `currently_braking` med utgångshysteres i `plan_heps_step()` och `build_heps_price_plan()`; beräknar `_profitable_brake_minutes()` på oklippta framtida intervall så 30-minblock inte blir `29,85 min` in i kvarten; lägger till `preheat_shift_efficiency` i `HEPSDecision`. |
| `custom_components/pumpsteer/sensor.py` | Skickar `currently_braking=(self._heps_applied > 0.0)` till både `plan_heps_step()` och `build_heps_price_plan()`; sparar och skickar HEPS faktiska motpartsreferens (`recovery.effective_price` vid broms, `preheat_block_price` + `preheat_shift_efficiency` vid förvärmning inklusive ramp-out); håller Base orörd. |
| `custom_components/pumpsteer/savings.py` | Utökar `SavingsSample` med `method` och `SavingsEstimator` med `last_method`. |
| `custom_components/pumpsteer/savings_sensor.py` | Bevarar återställt saldo vid uppgradering och spårar transparent metodbyte via `method`, `previous_method`, `method_changed_at`, `total_at_method_change` och `total_since_method_change` (fortsatt `estimate_only: true`, `verified_economic_benefit: false`). |
| `custom_components/pumpsteer/manifest.json` & `settings.py` & `docs/CHANGELOG.md` | SemVer 2.0.0-synkronisering till `3.1.0-beta.2` enligt `VERSIONING.md`. |
| `tests/test_heps_planner.py`, `tests/test_savings.py`, `tests/test_heps_integration.py` | Nya enhets- och integrationstester för `short_spike` vid `t+9 s`, UI slot-0-paritet, motpartsredovisning (broms + förvärmning + ramp-out) och transparent metodövergång. |

---

## 2. Verifieringsresultat

- **SemVer-kontroll:** `python3 scripts/check_version.py --tag v3.1.0-beta.2` → `PumpSteer version validation passed: 3.1.0-beta.2`
- **Python-testsvit:** `pytest -q` → **`1091 passed in 8.08s`** (0 fel, 0 överhoppade)
- **Sidopaneltest:** `node --test tests/test_panel.mjs` → **`17/17 passed`**
- **Kausal återspelning mot anonymiserad referenshistorik:**
  - `short_spike`-rättningen återvann **58 minuters** bruten bromsning över två nattliga övergångar (`+9 s` in i kvartsblock).
  - Counterfactual `SavingsEstimator` ändrades från `-1,770 SEK` (`beta.1`-referens) till `+8,692 SEK` (`beta.2`-motpartsreferens) över utvärderingsperioden.
  - I 29-dygnssimuleringen (`tau=45 h`, `COP 2,5 %/°C`) sänks kostnaden jämnt över 15/45/90 h utan att bryta komfortgolvet (`0,00 h` under `16,5 °C`).

---

## 3. Fokusområden för oberoende kodgranskning (ChatGPT)

1. Kontrollera att `currently_braking` + oklippt `_profitable_brake_minutes()` i `price_planner.py` inte kan låsa kvar broms när `brake_save <= 0.0` (skall endast gälla lönsamma kvartar) eller när komfortgolvet nås (`sensor.py`).
2. Granska `build_heps_price_plan(..., currently_braking=...)` mot `plan_heps_step(...)` för slot 0–95 så att 24h-planen i sidopanelen överensstämmer 1:1 med styrenheten.
3. Granska `_heps_last_preheat_block_price` och `PumpSteerSavingsSensor._handle_sample()` vid uppgradering från `3.1.0-beta.1` (bevarat historiskt saldo + engångsregistrering av `total_at_method_change`), byte `heps ↔ base`, samt efter omstart via `RestoreEntity`.
4. Verifiera att Base-läget (`control_strategy: base`), PI-kontroll, Ohmigo/Relay Guard och Thermal Intelligence (passiv i `beta.2`) är helt opåverkade.

---

## 4. Återgångsvägar vid driftsättning

- **Snabb återgång i drift:** Byt `control_strategy` till `"base"` i PumpSteers alternativmeny.
- **Filåtergång:** Återställ `d88fd33` (`3.1.0-beta.1`) till `/config/custom_components/pumpsteer` eller gällande HA-backup före byte.
