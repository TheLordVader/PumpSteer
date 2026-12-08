# Granskningspaket — PumpSteer `3.1.0-beta.2` (förberedd för oberoende kodgranskning)

**Datum:** 2026-12-08  
**Repository & gren:** `TheLordVader/PumpSteer`, gren [`fix/heps-v3.1.0-beta.2`](https://github.com/TheLordVader/PumpSteer/tree/fix/heps-v3.1.0-beta.2)  
**Commit:** [`6b77bdbe09af31603bc12695bc6bc92bbd4d1828`](https://github.com/TheLordVader/PumpSteer/commit/6b77bdbe09af31603bc12695bc6bc92bbd4d1828) (ovanpå [`d88fd33062b615a6d38e56eb52685fba1eff2df1`](https://github.com/TheLordVader/PumpSteer/commit/d88fd33062b615a6d38e56eb52685fba1eff2df1) / `3.1.0-beta.1`)  
**Diff:** [beta2_vs_beta1.diff](./beta2_vs_beta1.diff) ([GitHub compare `3.1.0-beta.1...3.1.0-beta.2`](https://github.com/TheLordVader/PumpSteer/compare/d88fd33062b615a6d38e56eb52685fba1eff2df1...6b77bdbe09af31603bc12695bc6bc92bbd4d1828); `11` ändrade filer, `+723 / -28` rader, `1 099` diff-rader)  
**Paketintegritet (`custom_components/pumpsteer`, 37 spårade filer):**  
- Samlad SHA256 (`git ls-files | sort | xargs sha256sum | sha256sum`): `5de37daae5a629ecd0eda573a65b270781b50c75477249070a712f82e43a47f4`  
- Sidopanel (`frontend/pumpsteer-panel.js`): `b718f9bd6f5b7b6201bf92b7ad8f7807fb4f90b0213b6099cbb2a692bd88c9c9`  
- Diff-fil (`beta2_vs_beta1.diff`): `f67dd733c2c816e32d6949550b4a5009ea70fda7179d8dd7942bdd1c4aeca0c6`

> **Status:** Ingen produktionsdriftsättning, ingen Git-taggning (`v3.1.0-beta.2` är inte skapad), ingen merge till `main` och ingen GitHub Release har utförts. Avgränsat helt från utvecklingsgrenen `feat/v3.2.0-beta.1`.

---

## 1. Ändringsöversikt (`d88fd33..6b77bdb`, inklusive granskningsåtgärder)

| Fil | Ändring |
| --- | --- |
| `custom_components/pumpsteer/price_planner.py` | Separerar återstående lönsamma bromsminuter (`remaining_prof_min`) från oavkortad blocklängd (`scheduled_prof_min`), så att ny broms (`currently_braking=False`) inte startar på passerad tid utan kräver minst `30,0 min` återstod (eller `25,0 min` kvar av ett `>= 30,0 min`-block, eller `gain_ratio >= 0,25`). Behåller hysteres när `currently_braking=True`, exponerar `scheduled_block_minutes`, och korrigerar referensprisets fönsterbredd vid förvärmning. |
| `custom_components/pumpsteer/sensor.py` | Skickar strikt `currently_braking=self._heps_actively_braking` (endast `True` efter aktiv broms, inte under ramp-out) till `plan_heps_step()` och `build_heps_price_plan()`; skickar HEPS faktiska motpartsreferens (`recovery.effective_price` vid broms, `preheat_block_price` + `preheat_shift_efficiency` vid förvärmning inklusive ramp-out); håller Base orörd. |
| `custom_components/pumpsteer/savings.py` | Inför förvärmningskredit-ledger med `12 h` avklingning (`preheat_credit_kwh`, `paired_kwh`, `double_count_guard="preheat_energy_ledger"`) så att urladdad förvärmningsenergi inte dubbelräknas vid efterföljande broms (`0,0 SEK` dubbelräkning), plus `method` och `last_method`. |
| `custom_components/pumpsteer/savings_sensor.py` | Bevarar återställt saldo vid uppgradering, exponerar `paired_preheat_brake_kwh`, `pending_preheat_credit_kwh`, `double_count_guard`, `metric_role="estimated_price_shift_only"`, `not_for_verified_cost_comparison=True`, samt metodövergång (`method`, `previous_method`, `method_changed_at`, `total_at_method_change`, `total_since_method_change`). |
| `custom_components/pumpsteer/frontend/pumpsteer-panel.js` | Tydliggör i gränssnittet att beloppet är en uppskattad prisomfördelningsindikator och inte en verifierad elfaktura- eller totalbesparing. |
| `custom_components/pumpsteer/manifest.json` & `settings.py` & `docs/CHANGELOG.md` | SemVer 2.0.0-synkronisering till `3.1.0-beta.2` enligt `VERSIONING.md`. |
| `tests/test_heps_planner.py`, `tests/test_savings.py`, `tests/test_heps_integration.py` | Utökade enhets- och integrationstester för sent inträde (`t+14m` nekas, `t+4m59s` accepteras, fortsatt broms vid `t+15m09s` behålls), förvärmnings-ledger mot dubbelräkning och transparent metodövergång. |

---

## 2. Verifieringsresultat (`6b77bdb`)

- **SemVer-kontroll:** `python3 scripts/check_version.py --tag v3.1.0-beta.2` -> `PumpSteer version validation passed: 3.1.0-beta.2`
- **Python-testsvit:** `pytest -q` -> **`1094 passed in 8.01s`** (`0` fel, `0` överhoppade)
- **Sidopaneltest:** `node --test tests/test_panel.mjs` -> **`17/17 passed`** (`0` fel)
- **Granskningskontroller (`BM 0a` i `run_v320_verification.py`):**
  - Verifierar att sena inträden mitt i sista kvartsblocket inte startar ny broms enbart på historisk blocklängd, medan aktiv broms hålls kvar över `15m`-gränsen (`hysteres`).
  - Verifierar att dubbelräkning mellan förvärmning och direkt efterföljande bromsning stoppas via `preheat_energy_ledger` (`0,0 SEK` extra under parad urladdning).

---

## 3. Fokusområden för oberoende kodgranskning

1. Kontrollera i `price_planner.py` (`remaining_prof_min` / `scheduled_prof_min`) att sent inträde aldrig triggar oavsiktlig kortbroms medan pågående broms med `currently_braking=self._heps_actively_braking` släpps rent vid `ramp-out` eller komfortgolv.
2. Granska energi-ledgern i `savings.py` och `savings_sensor.py` (12h halveringstid av förvärmningskredit + motpartsreferens + attributmarkeringar `estimated_price_shift_only` / `not_for_verified_cost_comparison`) vid uppgradering från `3.1.0-beta.1` och efter `RestoreEntity`.
3. Verifiera att Base-läget (`control_strategy: base`), PI-kontroll, Ohmigo/Relay Guard och Thermal Intelligence (passiv i `beta.2`) är helt opåverkade.

---

## 4. Återgångsvägar vid driftsättning

- **Snabb återgång i drift:** Byt `control_strategy` till `"base"` i PumpSteers alternativmeny.
- **Filåtergång:** Återställ `d88fd33` (`3.1.0-beta.1`) till `/config/custom_components/pumpsteer` eller gällande HA-backup före byte.
