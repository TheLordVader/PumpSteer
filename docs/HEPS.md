# HEPS-v4 — Horisont-ekonomisk prisstyrning i PumpSteer 3.1.0-beta.1

**Syfte:** Minimera total värmekostnad inom användarens komfortgränser genom att ersätta binära dygnspercentiler (`P30`/`P80`) med en framtidsbunden, verkningsgradsmedveten prisplanerare (`price_planner.py`).

---

## 1. Arkitektur och styrkontrakt

- **Strategival (`control_strategy`):**
  - `"heps"` *(standard)*: HEPS-v4 styr ekonomisk bromsning, prismedveten återhämtning och (när `switch.pumpsteer_preheat_boost` är på) tidsbudgeterad ekonomisk förvärmning.
  - `"base"`: Bevarar `v3.0.1-beta.2` Base + Adaptive helt intakt som verifierbar referens och reservväg.
- **Säkerhetsföreträde:** `safe_mode` → `summer_mode` → `precool` → `aggressiveness == 0` → `HEPS-v4`.
- **Direkt skyddsövertagande:** Vid `safe_mode`, `summer_mode`, `precool`, `aggressiveness == 0`, `indoor <= comfort_floor` (under bromsning), eller `preheat_disabled` / `indoor >= target + preheat_headroom` (under förvärmning) nollställs `self._heps_applied = 0.0` och `self._heps_last_t = None` omedelbart utan kvarvarande slew.
- **PI-frysningskontrakt:** `PIController`-integralen fryses **endast** när applicerad slew-begränsad prisoffset faktiskt förändrar styrsignalen (`abs(self._heps_applied) > 0` och icke-bortklippt offset). Vid `comfort_floor` eller noll offset återupptas PI-integrationen omedelbart utan ackumulerat tidsglapp.
- **Adaptive och `ThermalModel`:** `Adaptive` körs inte aktivt i HEPS `3.1.0-beta.1`, men inställningar och lagrade `adaptive_recovery_json`/`adaptive_experience_json`-snapshots bevaras orörda. `ThermalModel` fortsätter som passiv diagnostik.

---

## 2. Ekonomisk matematik

1. **Fast fysisk skiftverkningsgrad (`HEPS_ETA_COP = 0.88`):** Skild från `aggressiveness`.
2. **Teckensäker skiftkostnad:**
   $$\text{shifted\_cost}(p, \eta) = p + \left(\frac{1}{\eta} - 1\right)\max(0,\; p)$$
3. **Termisk tidskonstant:** $\tau = \text{clamp}(20 \cdot \text{house\_inertia},\; 15,\; 100)\text{ h}$.
4. **Framtidsbunden referenskostnad ($c_{\text{ref}}$):** Tidsviktad (och vid väderprognos efterfrågeviktad med $\max(1, T_{\text{target}} - T_{\text{out}})$) över kända framtida intervall upp till 24 h från `now` (aldrig passerade kvartar).
5. **Konservativt nåbart återhämtningsfönster ($c_{\text{alt}}$):** Billigaste sammanhängande framtida 120-minutersfönster som börjar efter nuvarande slot och **slutar senast `now + 8 h`**, justerat med $e^{\Delta t_{\text{mid}}/\tau}$ för positiva priser. Saknas komplett 2-timmarsfönster inom 8 h avstår HEPS från bromsning (`no_recovery_window`).
6. **Proportionell bromsning & prismedveten återhämtning:** Bromsar endast om $p_0 > 0$, $p_0 > \text{shifted\_cost}(c_{\text{alt}}, 0.88)$ och antingen sammanhängande lönsam period $\ge 30\text{ min}$ eller stark spik ($\text{gain\_ratio} \ge 0.25$). Vid $p_0 \le c_{\text{ref}}$ markeras beslutet som `recovery_hold` (håller mjuk broms tills det billigare återhämtningsfönstret börjar).
7. **Saving level (`aggressiveness` 0–5):** Styr ekonomisk känslighet (`gain ∈ {0, 0.60, 0.80, 1.00, 1.25, 1.50}`) och komfortutrymme (`0,5–3,0 °C` bromsmarginal, `0,3–1,5 °C` förvärmningstak). Högre nivå ger större ekonomiskt handlingsutrymme, aldrig omotiverad bromsning.
8. **Kontinuerlig komfortavtrappning & slew-rate:** Bromsavsikten skalas med $f_{\text{comfort}} = \text{clamp}((T_{\text{in}} - T_{\text{floor}}) / (T_{\text{target}} - T_{\text{floor}}), 0, 1)$ innan `slew_rate_step()` begränsar förändringstakten mot `ramp_in`/`ramp_out`.

---

## 3. Ekonomisk förvärmning och orsaksåtgärder

HEPS-förvärmningen styrs av befintligt `switch.pumpsteer_preheat_boost`-reglage:
- Skannar i **verklig tid** ($\text{clamp}(0.25\,\tau, 4\text{ h}, 10\text{ h})$) efter första sammanhängande dyrblock $\ge 30\text{ min}$, värderar blockets medelpris mot $\text{shifted\_cost}(p_0, \eta_{\text{COP}} \cdot e^{-\Delta t_{\text{mid}}/\tau})$ och budgeterar högst $\text{clamp}(\text{block\_min}, 30\text{ min}, 180\text{ min})$ ackumulerat per överlappande dyrblock bland de billigaste intervallen med tie-break närmast blocket.
- **Två orsaksåtgärder från offline-analysen:**
  1. **Rensad negativ PI-integral vid broms under mål:** `PIController.clear_negative_integral()` rensar endast negativ integral när HEPS faktiskt går från föregående förvärmning in i bromsning under mål (bevarar legitim negativ integral vid vanlig bromsning).
  2. **Icke-staplande förvärmningsboost:** `effective_boost = max(0.0, raw_boost - 0.5 * max(0.0, pi_demand))` förhindrar att full `+4 °C` boost staplas ovanpå ett redan högt positivt PI-behov och minskar därmed effekttopparna.

---

## 4. UI och besparingsuppskattning

- **Sidopanel (`pumpsteer-panel.js`):** Planraden ritas nu från regulatorns verkliga `planned_action`/`planned_strength` (med `recovery_hold` som egen färg), och visar horisontens referenspris, nåbart återhämtningsfönster, önskad vs. applicerad styrka, samt applicerad bromsstyrka/prisoffset i historiken.
- **Besparingssensor (`savings.py`):** Värderar skiftad energi mot `shifted_cost(reference_price, 0.88)` i HEPS-läge (`1.0` i Base) och förblir en ren styrsignaluppskattning (`estimate_only: true`, `verified_economic_benefit: false`).

---

## 5. Kvarstående begränsningar

- Tvåtimmarsfönstret är en kapacitetsproxy och modellerar inte verklig kompressoreffekt eller gradminutskuld hos en specifik värmepump.
- Offline-jämförelserna använder en 1-zoners RC-husmodell med antagen COP-känslighet; verklig nettobesparing och komfort måste bekräftas i passiv skugga och senare fältprov efter separat GO.
