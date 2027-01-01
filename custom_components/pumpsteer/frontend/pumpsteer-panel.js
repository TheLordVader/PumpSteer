/*
 * PumpSteer sidebar panel.
 *
 * Uses native HA options flows for administrator edits. Reads PumpSteer entities, calls the normal number/switch
 * services for settings, and reads long-term statistics for the savings
 * chart. No build step, no external dependencies, fully local.
 */

// Mirrors settings.py (COMFORT_FLOOR_BY_AGGRESSIVENESS, PREHEAT_HEADROOM_BY_AGGRESSIVENESS,
// RAMP_SCALE, RAMP_MIN/MAX_MINUTES, RAMP_OUT_FACTOR, HOLIDAY_TEMP). Help text only.
const COMFORT_DROP = [0, 0.5, 1.0, 1.5, 2.0, 3.0];
const PREHEAT_HEADROOM = [0, 0.3, 0.5, 0.7, 1.0, 1.5];
const RAMP = { scale: 6, min: 15, max: 60, outFactor: 0.5 };
const HOLIDAY_TEMP = 17;

// Live controls adapted from JohanAlvedal/PumpSteer PR #309 (659f97c).
const LIVE_KEYS = ["notifications", "ohmigo_push", "relay_guard"];
const TEXT = {
  sv: {
    sourceControls: "Direktreglage",
    liveOn: "På",
    liveOff: "Av",
    liveUnavailable: "Ej tillgänglig",
    liveSending: "Ändrar…",
    liveWaiting: "Väntar på bekräftelse från Home Assistant…",
    liveConfirmed: "Ändringen är bekräftad i Home Assistant",
    liveFailed: "Kunde inte ändra läget. Kontrollera Home Assistants loggar.",
    liveTimedOut: "Ändringen har inte bekräftats. Kontrollera brytarens verkliga status.",
    sourceLiveLabels: { notifications: "Prisnotiser", ohmigo_push: "Ohmigo-utskick", relay_guard: "Ohmigo Relay Guard" },
    sourceGuardConfirm: "Är du säker på att Ohmigos relä, signalväg och watchdog är kontrollerade? Relay Guard får inte aktiveras med fel inkoppling.",
    sourceControlsHelp: "Ändringar gäller direkt. Home Assistant bekräftar brytarens läge. Kontrollera Ohmigos inkoppling och watchdog innan du aktiverar Relay Guard.",
    reloadOptions:"Sparandet kunde inte bekräftas. Öppna gruppen på nytt och kontrollera värdena.",
    shadowTitle:"Innetemperatur vid fortsatt bromsning", dropError:"avvikelse", dropRate:"Förväntad avsvalning nu", relativeError:"Relativt prognosfel för validerade perioder",
    shadowHelp:"Prognoserna låses när bromsningen är stabil och påverkar inte styrningen. Avvikelsen är uppmätt minus förväntat temperaturfall. Ett positivt värde betyder att huset svalnade mer än väntat.",
    forecastState:{idle:"Väntar på bromsning",pending:"Prognos",complete:"Utvärderad prognos",interrupted:"Avbruten",unavailable:"Underlag saknas"},
    computed:"Beräknad styrtemperatur", proportional:"PI · Korrigering för aktuell avvikelse", integral:"PI · Korrigering för kvarstående avvikelse", verified:"Validerade termiska perioder",
    debug:"Diagnostik", debugHelp:"Aktuellt styrbeslut. Signalen visar beräknad temperatur. Värmepumpens mottagna värde kan avvika. JSON-filen innehåller utvalda mätvärden och driftläge. Granska den före delning.", download:"Hämta diagnostik (JSON)",
    configHelp:"Spara en grupp i taget. Ändringar kan påverka värmen direkt. Rum, kompletterande värmekällor och övriga val finns under Installation.",
    groups:{basic:"Givare och mottagare",additional_sources:"Fler givare och rapportålder",output_settings:"Utgångar och intervall",display:"Visning och besparing",notifications:"Aviseringar",advanced_optimization:"Strategi och optimering"},
    apply:"Spara denna grupp i Home Assistant? Ändringen kan påverka styrningen direkt.", saved:"Inställningarna har sparats.", cancelEdit:"Avbryt",saveEdit:"Spara grupp",
    historyFailed: "Kunde inte läsa historiken från Home Assistant.", statsFailed: "Kunde inte läsa besparingsstatistiken från Home Assistant.", retry: "Försök igen", loadFailed: "Kunde inte hämta PumpSteers entiteter.",
    overview: "Översikt", historyTab: "Historik", navigation: "Panelvyer", installation: "Installation", entry: "Anläggning",
    comfort: "Temperatur inne", activeTarget: "Aktuellt mål", above: "över målet", below: "under målet", atTarget: "Vid målet",
    decision: "Reglerläge", unavailable: "Uppgift saknas", unknownMode: "Driftläge okänt",
    noPumpSignals: "Inga extra pumpsignaler visas. PumpSteer kan styra värmen med temperaturgivarna ändå.",
    noDecision: "Väntar på ett aktuellt styrbeslut.", daily: "Värmestyrning", moreControls: "Fler reglage",
    signal: "Signal till pumpen", outdoor: "Utomhus", sensors: "Temperaturkällor", sourceIntro: "Värdena kommer från Home Assistant. Urvalet gäller det senaste styrbeslutet.", model: "Inlärning",
    zone: "Zon", monitored: "Endast övervakning",
    primary: "Ordinarie", backup: "Reserv", used: "Används", standby: "Används inte", unconfirmed: "Urval okänt",
    weightedIndoor: "Viktad inomhustemperatur",
    heroHeat: {idle: "Inaktiv", fire: "Eldning detekterad", observe: "Endast observation", pending: "PI reglerar värmen automatiskt · förvärmning pausad · inlärning skyddad",
      applied: "PI reglerar värmen automatiskt · förvärmning pausad · inlärning skyddad", rounding: "Styrtemperatur före avrundning"},
    usedIndoor: "innegivare används", noSources: "Uppgifter om valda källor saknas.", weight: "Vikt", weightHelp: "Rumstemperaturen är ett viktat medelvärde av de innegivare som används. Om en givare faller bort fördelas vikten mellan de övriga.",
    pumpInputs: "Signaler från värmepumpen", thermalModel: "Husets avsvalning", confidence: "Modellens interna kvalitetsmått",
    sessions: "Avsvalningsperioder",
    waitingEvidence: "Väntar på inlärningsunderlag",
    thermalHelp: "Modellen lär sig hur snabbt huset svalnar under prisbromsning.",
    maeLabel: "Prediktionsfel (MAE)",
    hepsLabel: "Ekonomisk styrning (HEPS & Thermal Intelligence)",
    thermalTau: "Skattad tidskonstant",
    thermalStageLabel: "Termisk modell",
    thermalStages: {
      observing: "Observerar passivt",
      validating: "Validerar avsvalningspass",
      learning: "Inlärd modell (passiv, ej inkopplad)",
      influencing: "Påverkar HEPS-styrningen aktivt",
    },
    hepsInfluenceLabel: "Modellernas roll i styrningen",
    optPassive: "Observation/passiv",
    optActive: "Aktiv påverkan",
    optThermal: "Tröghet",
    optSolar: "Sol", optEnabled: "Tillåten i planeringen",
    optExtHeat: "Kompletterande värme", replacementLabel: "Eldstadens tillägg till styrtemperaturen före avrundning",
    extBasisLabel: "Profilgrund",
    sourcePhases: {active: "Aktiv", afterheat: "Eftervärme", idle: "Ingen aktivitet detekterad", unknown: "Okänd aktivitet"},
    extBases: {
      observation: "Endast observation",
      heuristic_default: "Schablon",
      partial_learned: "Delvis inlärd (drifttid)",
      learned: "Inlärd från rumsgivare",
    },
    planComputed: "Plan beräknad",
    planCachedTag: "tidigare beräknad",
    thermalCouplingActive: "Inlärd tröghet används aktivt i HEPS.",
    thermalCouplingPassive: "Thermal Intelligence observerar passivt.",
    extHeatTitle: "Kompletterande värmekällor (endast observation)",
    extHeatActive: "Aktiv extern värmekälla",
    extHeatAfterheat: "Eftervärme observeras",
    extHeatKinds: { fireplace: "Eldstad/kamin", aux_heatpump: "Luft-luftvärmepump", other: "Övrig källa" },
    extHealthLabels: { direction_unknown: "Effekt registrerad, driftläge okänt", uncertain: "Osäker värmekälla", non_heating: "Kylning eller avfuktning", conflict: "Motstridiga signaler", frozen: "Frusen givare ignorerad", stale: "Föråldrad", unavailable: "Otillgänglig" },
    hepsPreheatOn: "HEPS-förvärmning aktiverad via Förvärmning-reglaget.",
    hepsPreheatActive: "HEPS-förvärmning aktiverad och aktiv just nu.",
    hepsPreheatStandby: "HEPS-förvärmning aktiverad (väntar på lönsamt fönster).",
    hepsPreheatOff: "HEPS-förvärmning avstängd via Förvärmning-reglaget.",
    economicIntent: "Ekonomisk avsikt",
    preheatStatus: "Förvärmning",
    preheatStatusActive: "Aktiverad · aktiv nu",
    preheatStatusStandby: "Aktiverad · vilande",
    preheatStatusOff: "Avstängd",
    horizonRef: "Horisontreferens",
    recoveryWin: "Återhämtningsfönster",
    planBrakeHold: "återhämtningsbroms",
    appliedStrength: "Applicerad styrka",
    priceOffset: "Prispåslag",
    tech: "Tekniska uppgifter",
    recentDecision: "Senaste styrbeslut", noRanges: "Elpriset saknas för perioden.", commandError: "Home Assistant kunde inte utföra ändringen.",
    safeReasons: { temperatures_changed: "Temperaturunderlaget ändrades under beräkningen.", starting: "Väntar på att Home Assistant startar.", missing_temperatures: "Temperaturunderlag saknas.", missing_prices: "Elprisunderlag saknas." },
    telemetryLabels: { power: "Värmepumpens eleffekt", compressor: "Kompressor", run_prerequisite: "Driftvillkor för effektinlärning", valve: "Växelventil", supply: "Framledning", calculated_supply: "Beräknad framledning", return: "Retur", balance: "Pumpbalans", auxiliary: "Tillsats", space_heating: "Rumsvärme" },
    yes: "På", no: "Av", planTitle: "Elpris och värmeplan", thresholds: "Prisgränser", outlookStates: { preheat: "Vädret talar för förvärmning", precool: "Risk för övervärme", idle: "Ingen särskild åtgärd" },
    historyPoint: "Välj tidpunkt i diagrammet", temperatureDiff: "Skillnad mot ute",
    title: "PumpSteer",
    toPump: "Till värmepumpen",
    realOut: "Verklig ute",
    indoor: "Inomhus",
    target: "Mål",
    priceNow: "Elpris nu",
    outlook: "Väderutsikt",
    nightMin: "Natt min",
    next24: "Närmaste dygnet",
    cheap: "Billigt",
    normal: "Normalt",
    expensive: "Dyrt",
    plan: "Planerad åtgärd (prognos)",
    planBrake: "broms",
    planPreheat: "förvärmning",
    planNormal: "normal",
    noPlan: "Ingen prisplan ännu – väntar på nästa uppdatering.",
    why: "Varför?",
    savings: "Uppskattad besparing",
    savingsSub: "Beräknas från styrsignalen, antagen energiförskjutning och prisskillnaden. HEPS räknar förvärmning som en kostnad. Om PI senare minskar värmen utan prisbroms syns inte den nyttan här. Verklig kostnadsbesparing kräver en oberoende jämförelse.",
    savedIn: "Uppskattad besparing",
    perDay: "Snitt per dag",
    total: "Totalt sedan start",
    shifted: "Bromsad energi",
    d7: "7 d",
    d30: "30 d",
    year: "År",
    rangeName: { 7: "senaste 7 dagarna", 30: "senaste 30 dagarna", 365: "senaste året" },
    noStats: "Ingen statistik ännu. Home Assistant sammanställer den en gång i timmen.",
    collecting: "Samlar data – staplarna fylls på dag för dag. Besparing uppstår bara när PumpSteer bromsar eller förvärmer.",
    estimateNote: "Modellen använder en schablon för kWh per °C och timme. Kontrollera verklig förbrukning med elmätare och inkludera återhämtningen.",
    settings: "Inställningar",
    aggressiveness: "Sparnivå",
    aggrNames: ["Av – bara komfort", "Mycket försiktig", "Försiktig", "Balanserad", "Sparsam", "Max besparing"],
    preheat: "Förvärmning vid billig el",
    preheatSub: "Värm extra inför dyra perioder",
    holiday: "Semesterläge",
    holidaySub: "Lägre måltemperatur",
    targetTemp: "Måltemperatur",
    summer: "Sommargräns",
    cancel: "Avbryt",
    holidayOnTitle: "Slå på semesterläge?",
    holidayOnBtn: "Slå på",
    holidayOffTitle: "Stänga av semesterläge?",
    holidayOffBtn: "Stäng av",
    holidayOnText: `Måltemperaturen sänks till ${HOLIDAY_TEMP}° och huset blir kallare.`,
    holidayOnManual: "Inga datum är satta, så semesterläget gäller tills du stänger av det.",
    holidayOffText: "PumpSteer går tillbaka till din vanliga måltemperatur och värmer upp huset igen.",
    holidayPeriod: "Semesterperiod",
    holidayClears: "Semesterdatumen rensas också, så att läget inte slås på igen automatiskt.",
    holidayUntilOff: "Tills jag stänger av",
    holidayWithDates: "Välj datum",
    holidayStart: "Start",
    holidayEnd: "Slut",
    holidaySave: "Spara",
    holidayFuture: "Semesterläget slås på automatiskt vid start och av vid slut. Du får en notis båda gångerna.",
    errEnd: "Slutet måste vara efter starten och i framtiden.",
    errMissing: "Fyll i både start och slut.",
    summerSub: "Ute över detta = ingen styrning",
    helpLabel: "Förklaring",
    help: {
      aggressiveness: (n) =>
        n === 0
          ? "Nivå 0 stänger av all prisstyrning. PumpSteer håller bara innetemperaturen mot målet med PI-reglering."
          : `Anger ekonomisk handlingsfrihet och komfortutrymme. Högre nivå ger större ekonomiskt handlingsutrymme, aldrig omotiverad bromsning. På nivå ${n} tillåts nedgång till målet −${COMFORT_DROP[n].toLocaleString("sv")}° och förvärmning upp till +${PREHEAT_HEADROOM[n].toLocaleString("sv")}° över målet.`,
      target_temperature: () =>
        "Innetemperaturen PumpSteer styr mot. PI-regulatorn justerar signalen till värmepumpen så att inne hamnar här, och både bromsens komfortgräns och förvärmningens tak räknas från detta värde.",
      preheat: () =>
        "När en dyr period närmar sig och väderprognosen visar kyla värmer PumpSteer huset lite extra medan elen är billigare. Huset lagrar värmen och klarar sedan bromsen bättre. Stängs av automatiskt om inne redan når taket för vald aggressivitet.",
      holiday: () =>
        `Sänker måltemperaturen till ${HOLIDAY_TEMP}° under semesterperioden (start och slut ställs in med PumpSteers datum-entiteter). Prislogiken fungerar som vanligt.`,
      house_inertia: (v) => {
        const rin = Math.max(RAMP.min, Math.min(RAMP.max, (v ?? 2) * RAMP.scale));
        const rout = Math.max(RAMP.min, rin * RAMP.outFactor);
        return `Hur mjukt bromsen går in och ut. Värde × ${RAMP.scale} = minuter för inrampning (${RAMP.min}–${RAMP.max} min). Nu: in på ${Math.round(rin)} min, ut på ${Math.round(rout)} min. Bromsen börjar också rampa in så långt före en dyr period. Tyngre hus (betong, golvvärme) tål ett högre värde.`;
      },
      summer_threshold: () =>
        "När den riktiga utetemperaturen är på eller över gränsen går PumpSteer i sommarläge och skickar den riktiga utetemperaturen vidare oförändrad. Ingen bromsning eller förvärmning sker.",
    },
    ramp: "Husets värmetröghet",
    rampSub: "Styr bromsens ramptid och HEPS uppskattning av avsvalningen",
    status: "Status",
    updated: "Uppdaterad",
    learning: "Termisk inlärning",
    notFound: "Hittar inga PumpSteer-entiteter. Är integrationen laddad?",
    loading: "Laddar…",
    now: "Nu",
    history: "Komfort och styrning",
    historySub: "Innetemperatur mot mål – bakgrunden visar när PumpSteer bromsade eller förvärmde",
    braked: "Bromsade",
    preheated: "Förvärmde",
    lowestIndoor: "Lägsta inne",
    sIndoor: "Inne",
    sTarget: "Mål",
    sFake: "Pumpsignal",
    sOutdoor: "Ute",
    noHist: "Ingen historik hittades för perioden.",
    modes: {
      normal: "Normal", braking: "Bromsar", pre_braking: "Förbromsar", brake_hold: "Håller broms",
      preheating: "Förvärmer", precool: "Förkyler", summer_mode: "Sommarläge", holiday: "Semester",
      safe_mode: "Säkert läge", error: "Fel",
    },
  },
  en: {
    sourceControls: "Live controls",
    liveOn: "On",
    liveOff: "Off",
    liveUnavailable: "Unavailable",
    liveSending: "Changing…",
    liveWaiting: "Waiting for Home Assistant confirmation…",
    liveConfirmed: "Change confirmed in Home Assistant",
    liveFailed: "Could not change the switch. Check the Home Assistant logs.",
    liveTimedOut: "Change was not confirmed. Check the actual switch state.",
    sourceLiveLabels: { notifications: "Price notifications", ohmigo_push: "Ohmigo output", relay_guard: "Ohmigo Relay Guard" },
    sourceGuardConfirm: "Have you verified the physical Ohmigo relay, signal path and watchdog? Relay Guard must not be armed with incorrect wiring.",
    sourceControlsHelp: "Changes take effect immediately. Home Assistant confirms the switch state. Only enable Relay Guard after checking the Ohmigo wiring and watchdog.",
    reloadOptions:"Save could not be confirmed. Reopen this group and check the values.",
    shadowTitle:"Indoor temperature under continued braking", dropError:"drop error", dropRate:"Expected cooling now", relativeError:"Relative error across validated sessions",
    shadowHelp:"Forecasts are fixed during stable braking and have no control effect. Drop error is observed minus predicted cooling. A positive value means the house cooled more than expected.",
    forecastState:{idle:"Waiting for braking",pending:"Forecast",complete:"Scored forecast",interrupted:"Interrupted",unavailable:"Insufficient data"},
    computed:"Calculated control temperature", proportional:"PI · Current error correction", integral:"PI · Accumulated error correction", verified:"Validated thermal periods",
    debug:"Diagnostics", debugHelp:"Current decision. The calculated signal may differ from the temperature received by the heat pump. Review the selected readings and control mode in the JSON file before sharing.", download:"Download diagnostics (JSON)",
    configHelp:"Save one group at a time. Changes may affect heating immediately. Use Installation for rooms, complementary heat sources and other options.",
    groups:{basic:"Sensors and receivers",additional_sources:"More sensors and report age",output_settings:"Outputs and intervals",display:"Display and savings",notifications:"Notifications",advanced_optimization:"Strategy and optimisation"},
    apply:"Save this group in Home Assistant? This may affect heating immediately.", saved:"Settings saved.",cancelEdit:"Cancel",saveEdit:"Save group",
    historyFailed: "Could not read history from Home Assistant.", statsFailed: "Could not read savings statistics from Home Assistant.", retry: "Retry", loadFailed: "Could not load the PumpSteer entities.",
    overview: "Overview", historyTab: "History", navigation: "Panel views", installation: "Installation", entry: "Installation",
    comfort: "Indoor temperature", activeTarget: "Active target", above: "above target", below: "below target", atTarget: "At target",
    decision: "Control mode", unavailable: "Unavailable", unknownMode: "Mode unknown",
    noPumpSignals: "No extra heat pump signals are shown. PumpSteer can still control heating using the temperature sensors.",
    noDecision: "Waiting for a current control decision.", daily: "Heating controls", moreControls: "More controls",
    signal: "Signal to heat pump", outdoor: "Outdoor", sensors: "Temperature sources", sourceIntro: "Values come from Home Assistant. Source selection reflects the last control decision.", model: "Learning",
    zone: "Zone", monitored: "Monitoring only",
    primary: "Primary", backup: "Backup", used: "In use", standby: "Not in use", unconfirmed: "Selection unknown",
    weightedIndoor: "Weighted indoor temperature",
    heroHeat: {idle: "Inactive", fire: "Fire detected", observe: "Observation only", pending: "PI regulates heat automatically · preheating paused · learning protected",
      applied: "PI regulates heat automatically · preheating paused · learning protected", rounding: "Control temperature before rounding"},
    usedIndoor: "indoor sensors in use", noSources: "No source selection details available.", weight: "Weight", weightHelp: "Indoor temperature is the weighted average of the sensors in use. If one drops out, the remaining sensors share its weight.",
    pumpInputs: "Heat pump signals", thermalModel: "House cooling", confidence: "Model quality score",
    sessions: "Cooling periods",
    waitingEvidence: "Waiting for learning data",
    thermalHelp: "The model learns how quickly the house cools during price braking.",
    maeLabel: "Prediction error (MAE)",
    hepsLabel: "Economic control (HEPS & Thermal Intelligence)",
    thermalTau: "Estimated time constant",
    thermalStageLabel: "Thermal model stage",
    thermalStages: {
      observing: "Observing passively",
      validating: "Validating cooling sessions",
      learning: "Learned model (passive, not active)",
      influencing: "Actively influencing HEPS control",
    },
    hepsInfluenceLabel: "Active model influences",
    optPassive: "Observation/passive",
    optActive: "Active influence",
    optThermal: "Inertia",
    optSolar: "Solar", optEnabled: "Enabled for planning",
    optExtHeat: "Complementary heat", replacementLabel: "Fireplace adjustment to control temperature before rounding",
    extBasisLabel: "Profile basis",
    sourcePhases: {active: "Active", afterheat: "Residual heat", idle: "No activity detected", unknown: "Activity unknown"},
    extBases: {
      observation: "Observation only",
      heuristic_default: "Heuristic default",
      partial_learned: "Partially learned (runtime)",
      learned: "Learned from room sensor",
    },
    planComputed: "Plan computed",
    planCachedTag: "cached",
    thermalCouplingActive: "Learned thermal inertia is active in HEPS.",
    thermalCouplingPassive: "Thermal Intelligence is observing passively.",
    extHeatTitle: "Complementary heat sources (observation only)",
    extHeatActive: "Active external heat source",
    extHeatAfterheat: "External afterheat observed",
    extHeatKinds: { fireplace: "Fireplace/stove", aux_heatpump: "Air-to-air heat pump", other: "Other source" },
    extHealthLabels: { direction_unknown: "Power detected, operating mode unknown", uncertain: "Heat source uncertain", non_heating: "Cooling or drying", conflict: "Conflicting signals", frozen: "Frozen sensor ignored", stale: "Stale", unavailable: "Unavailable" },
    hepsPreheatOn: "HEPS preheating enabled via Preheat boost switch.",
    hepsPreheatActive: "HEPS preheating enabled and active now.",
    hepsPreheatStandby: "HEPS preheating enabled (standby until profitable window).",
    hepsPreheatOff: "HEPS preheating disabled via Preheat boost switch.",
    economicIntent: "Economic intent",
    preheatStatus: "Preheating",
    preheatStatusActive: "Enabled · active now",
    preheatStatusStandby: "Enabled · standby",
    preheatStatusOff: "Disabled",
    horizonRef: "Horizon reference",
    recoveryWin: "Recovery window",
    planBrakeHold: "recovery hold",
    appliedStrength: "Applied strength",
    priceOffset: "Price offset",
    tech: "Technical details",
    recentDecision: "Last control decision", noRanges: "No prices for this period.", commandError: "Home Assistant could not apply the change.",
    safeReasons: { temperatures_changed: "The temperature inputs changed during the calculation.", starting: "Waiting for Home Assistant to start.", missing_temperatures: "Temperature data is missing.", missing_prices: "Electricity price data is missing." },
    telemetryLabels: { power: "Heat pump electrical power", compressor: "Compressor", run_prerequisite: "Power learning prerequisite", valve: "Diverter valve", supply: "Supply", calculated_supply: "Calculated supply", return: "Return", balance: "Pump balance", auxiliary: "Auxiliary heat", space_heating: "Space heating" },
    yes: "On", no: "Off", planTitle: "Electricity price and heating plan", thresholds: "Price thresholds", outlookStates: { preheat: "Weather favours preheating", precool: "Overheating risk", idle: "No action indicated" },
    historyPoint: "Select a point in the chart", temperatureDiff: "Difference from outdoor",
    title: "PumpSteer",
    toPump: "Sent to heat pump",
    realOut: "Real outdoor",
    indoor: "Indoor",
    target: "Target",
    priceNow: "Price now",
    outlook: "Weather outlook",
    nightMin: "Night min",
    next24: "Next 24 hours",
    cheap: "Cheap",
    normal: "Normal",
    expensive: "Expensive",
    plan: "Planned action (forecast)",
    planBrake: "brake",
    planPreheat: "preheat",
    planNormal: "normal",
    noPlan: "No price plan yet – waiting for the next update.",
    why: "Why?",
    savings: "Estimated savings",
    savingsSub: "Estimated from the control signal, assumed energy shifted and price difference. HEPS charges preheating as a cost. Later reductions by PI alone are missing from this estimate. Verifying actual savings requires an independent comparison.",
    savedIn: "Estimated savings",
    perDay: "Average per day",
    total: "Total since start",
    shifted: "Braked energy",
    d7: "7 d",
    d30: "30 d",
    year: "Year",
    rangeName: { 7: "last 7 days", 30: "last 30 days", 365: "last year" },
    noStats: "No statistics yet. Home Assistant compiles them once per hour.",
    collecting: "Collecting data – bars fill in day by day. Savings only accrue while PumpSteer brakes or preheats.",
    estimateNote: "The model assumes a number of kWh per °C and hour. Check actual consumption with an electricity meter and include the recovery period.",
    settings: "Settings",
    aggressiveness: "Saving level",
    aggrNames: ["Off – comfort only", "Very gentle", "Gentle", "Balanced", "Saving", "Max saving"],
    preheat: "Preheat on cheap power",
    preheatSub: "Heat extra before expensive periods",
    holiday: "Holiday mode",
    holidaySub: "Lower target temperature",
    targetTemp: "Target temperature",
    summer: "Summer threshold",
    cancel: "Cancel",
    holidayOnTitle: "Turn on holiday mode?",
    holidayOnBtn: "Turn on",
    holidayOffTitle: "Turn off holiday mode?",
    holidayOffBtn: "Turn off",
    holidayOnText: `The target temperature drops to ${HOLIDAY_TEMP}° and the house gets colder.`,
    holidayOnManual: "No dates are set, so holiday mode stays on until you turn it off.",
    holidayOffText: "PumpSteer returns to your normal target temperature and heats the house up again.",
    holidayPeriod: "Holiday period",
    holidayClears: "The holiday dates are cleared too, so the mode does not turn itself back on.",
    holidayUntilOff: "Until I turn it off",
    holidayWithDates: "Choose dates",
    holidayStart: "Start",
    holidayEnd: "End",
    holidaySave: "Save",
    holidayFuture: "Holiday mode turns on automatically at the start and off at the end. You get a notification both times.",
    errEnd: "The end must be after the start and in the future.",
    errMissing: "Fill in both start and end.",
    summerSub: "Outdoor above this = no control",
    helpLabel: "Explanation",
    help: {
      aggressiveness: (n) =>
        n === 0
          ? "Level 0 turns off all price control. PumpSteer only holds the indoor temperature at target with PI control."
          : `Sets economic leeway and comfort margin. Higher levels grant wider economic freedom, never unmotivated braking. At level ${n}, indoor may dip to target −${COMFORT_DROP[n]}° and preheat up to +${PREHEAT_HEADROOM[n]}° above target.`,
      target_temperature: () =>
        "The indoor temperature PumpSteer steers towards. The PI controller adjusts the signal to the heat pump so indoor ends up here; the brake's comfort floor and the preheat ceiling are both counted from this value.",
      preheat: () =>
        "When an expensive period is approaching and the forecast is cold, PumpSteer heats the house a little extra while power is cheaper. The house stores the heat and handles the brake better. Stops automatically when indoor reaches the ceiling for the chosen aggressiveness.",
      holiday: () =>
        `Lowers the target to ${HOLIDAY_TEMP}° during the holiday period (start and end are set with PumpSteer's date entities). Price logic works as usual.`,
      house_inertia: (v) => {
        const rin = Math.max(RAMP.min, Math.min(RAMP.max, (v ?? 2) * RAMP.scale));
        const rout = Math.max(RAMP.min, rin * RAMP.outFactor);
        return `How softly the brake engages and releases. Value × ${RAMP.scale} = ramp-in minutes (${RAMP.min}–${RAMP.max} min). Now: in over ${Math.round(rin)} min, out over ${Math.round(rout)} min. The brake also starts ramping in this long before an expensive period. Heavier houses (concrete, underfloor heating) tolerate a higher value.`;
      },
      summer_threshold: () =>
        "When the real outdoor temperature is at or above this threshold, PumpSteer enters summer mode and passes the real outdoor temperature through unchanged. No braking or preheating.",
    },
    ramp: "House thermal inertia",
    rampSub: "Sets the brake ramp and the initial HEPS cooling estimate",
    status: "Status",
    updated: "Updated",
    learning: "Thermal learning",
    notFound: "No PumpSteer entities found. Is the integration loaded?",
    loading: "Loading…",
    now: "Now",
    history: "Comfort and control",
    historySub: "Indoor vs target – the background shows when PumpSteer braked or preheated",
    braked: "Braked",
    preheated: "Preheated",
    lowestIndoor: "Lowest indoor",
    sIndoor: "Indoor",
    sTarget: "Target",
    sFake: "Pump signal",
    sOutdoor: "Outdoor",
    noHist: "No history found for this period.",
    modes: {
      normal: "Normal", braking: "Braking", pre_braking: "Pre-braking", brake_hold: "Holding brake",
      preheating: "Preheating", precool: "Precooling", summer_mode: "Summer mode", holiday: "Holiday",
      safe_mode: "Safe mode", error: "Error",
    },
  },
};

const CAT_COLOR = { cheap: "#4fa3ff", normal: "#8a929c", expensive: "#ff9f43" };
const MODE_COLOR = {
  braking: "#ff9f43", pre_braking: "#ff9f43", brake_hold: "#ff9f43", precool: "#ff9f43",
  preheating: "#4fa3ff", normal: "#3ecf8e", holiday: "#a78bfa",
  summer_mode: "#8a929c", safe_mode: "#ef5350", error: "#ef5350",
};
const SAVE_COLOR = "#3ecf8e";

const PHASE = { braking: "braked", pre_braking: "braked", brake_hold: "braked", preheating: "preheated" };
const PHASE_COLOR = { braked: "rgba(255, 159, 67, 0.22)", preheated: "rgba(79, 163, 255, 0.22)" };

const toLocalInput = (d) => {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
};

const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const num = (v) => {
  const n = typeof v === "number" ? v : parseFloat(v);
  return Number.isFinite(n) ? n : null;
};

class PumpSteerPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._entries = null;
    this._entityRequest = null;
    this._entityError = false;
    this._refreshEntities = () => this._loadEntities();
    this._connection = null;
    this._entryIndex = 0;
    this._liveControlPending = {};
    this._liveControlErrors = {};
    this._liveControlConfirmed = {};
    this._view = "overview";
    this._expanded = new Set();
    this._actionError = "";
    this._range = 30;
    this._stats = null;
    this._statsKey = null;
    this._statsLoading = false;
    this._statsFailed = false;
    this._histFailed = false;
    this._lastSig = null;
    this._raf = null;
    this._histHours = 24;
    this._chartIndex = 0;
    this._helpOpen = new Set();
    this._confirm = null;
    this._onKey = (ev) => {
      if (ev.key === "Escape" && this._confirm) {
        this._confirm = null;
        this._scheduleRender();
      }
    };
    this._hist = null;
    this._histKey = null;
    this._histLoading = false;
    this.shadowRoot.addEventListener("toggle", (ev) => {
      const key = ev.target.dataset?.section;
      if (!key || !ev.target.isConnected) return;
      if (ev.target.open) this._expanded.add(key);
      else this._expanded.delete(key);
    }, true);
    this.shadowRoot.addEventListener("click", (ev) => this._onClick(ev));
    this.shadowRoot.addEventListener("pointermove", (ev) => this._onHover(ev));
    this.shadowRoot.addEventListener("pointerdown", (ev) => this._onHover(ev));
    this.shadowRoot.addEventListener("focusin", (ev) => {
      if (ev.target.dataset?.focus === "history-chart") this._readHistory(this._chartIndex);
    });
    this.shadowRoot.addEventListener("focusout", (ev) => {
      if (ev.target.dataset?.focus === "history-chart") this._hideReadout();
    });
    this.shadowRoot.addEventListener("keydown", (ev) => {
      if (ev.target.dataset?.focus !== "history-chart" || !this._hist?.rows.length) return;
      const last = this._hist.rows.length - 1;
      const keys = {ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1, Home: -last, End: last};
      if (!Object.hasOwn(keys, ev.key)) return;
      ev.preventDefault();
      this._readHistory(Math.max(0, Math.min(last, this._chartIndex + keys[ev.key])));
    });
    this.shadowRoot.addEventListener("submit", ev => ev.preventDefault());
    this.shadowRoot.addEventListener("input", (ev) => this._onInput(ev));
    this.shadowRoot.addEventListener("change", (ev) => this._onInput(ev));
    this.addEventListener("pointerleave", () => this._onHover(null));
  }

  set hass(hass) {
    const changed = !this._hass || hass.connection !== this._hass.connection;
    const registryChanged = this._hass && (
      hass.entities !== this._hass.entities || hass.devices !== this._hass.devices || hass.areas !== this._hass.areas
    );
    if (this._editor && (changed || !hass.user?.is_admin || this._hass.user?.id !== hass.user?.id)) this._closeOptions();
    const userChanged = this._hass?.user?.id !== hass.user?.id || this._hass?.user?.is_admin !== hass.user?.is_admin;
    if (changed || userChanged) this._resetLiveControls();
    this._hass = hass;
    this._reconcileLiveControls();
    if (changed && this.isConnected) {
      this._watchConnection(hass.connection);
    }
    if ((changed || registryChanged || userChanged) && this.isConnected) this._loadEntities(registryChanged || userChanged);
    this._scheduleRender();
  }

  get hass() {
    return this._hass;
  }

  set narrow(v) {
    this._narrow = v;
    this._lastSig = null;
    this._scheduleRender();
  }

  set panel(v) {
    this._panel = v;
  }

  _watchConnection(connection) {
    this._connection?.removeEventListener?.("ready", this._refreshEntities);
    this._connection = connection;
    connection?.addEventListener?.("ready", this._refreshEntities);
  }

  connectedCallback() {
    if (this._hass) {
      this._watchConnection(this._hass.connection);
      this._loadEntities();
    }
    window.addEventListener("focus", this._refreshEntities);
    window.addEventListener("keydown", this._onKey);
    this._statsTimer = setInterval(() => {
      this._loadEntities();
      this._statsKey = null;
      this._histKey = null;
      this._scheduleRender();
    }, 5 * 60 * 1000);
  }

  disconnectedCallback() {
    this._resetLiveControls();
    if (this._editor) this._closeOptions();
    this._watchConnection(null);
    this._entityRequest = null;
    window.removeEventListener("focus", this._refreshEntities);
    window.removeEventListener("keydown", this._onKey);
    clearInterval(this._statsTimer);
  }

  get _t() {
    const lang = (this._hass?.language || "en").toLowerCase();
    return lang.startsWith("sv") ? TEXT.sv : TEXT.en;
  }

  get _lang() {
    return this._hass?.locale?.language || this._hass?.language || "en";
  }

  async _loadEntities(registryChanged = false) {
    if (!this._hass) return;
    const connection = this._hass.connection;
    if (this._entityRequest && this._entityRequest.connection === connection) {
      if (registryChanged) this._entityRequest.refreshAgain = true;
      return;
    }
    const request = {connection};
    this._entityRequest = request;
    try {
      const entries = await this._hass.callWS({type: "pumpsteer/entities"});
      if (this._entityRequest !== request) return;
      const prev = this._entries?.[this._entryIndex];
      const selected = prev?.entry_id;
      const index = entries.findIndex((entry) => entry.entry_id === selected);
      this._entries = entries;
      this._entryIndex = Math.max(0, index);
      const current = this._entries[this._entryIndex];
      if (prev?.entry_id !== current?.entry_id || LIVE_KEYS.some(k => prev?.entities[k] !== current?.entities[k])) this._resetLiveControls();
      if (this._editor && current?.entry_id !== this._editor.id) this._closeOptions();
      if (prev && (prev.entry_id !== current?.entry_id || prev.entities.control !== current?.entities.control || prev.entities.savings !== current?.entities.savings)) {
        this._stats = null;
        this._statsKey = null;
        this._hist = null;
        this._histKey = null;
        this._expanded.clear();
        this._helpOpen.clear();
      }
      if (this._confirm && (prev?.entry_id !== current?.entry_id || ["holiday", "holiday_start", "holiday_end"].some((key) => prev.entities[key] !== current?.entities[key]))) {
        this._confirm = null;
      }
      this._entityError = false;
    } catch (err) {
      if (this._entityRequest !== request) return;
      console.error("PumpSteer: could not load entities", err);
      this._entityError = true;
    } finally {
      if (this._entityRequest === request) {
        this._entityRequest = null;
        if (request.refreshAgain) this._loadEntities();
        this._lastSig = null;
        this._scheduleRender();
      }
    }
  }


  get _ids() {
    return this._entries?.[this._entryIndex]?.entities || {};
  }

  _state(key) {
    const id = this._ids[key];
    return id ? this._hass.states[id] : undefined;
  }

  _scheduleRender() {
    if (this._raf) return;
    this._raf = requestAnimationFrame(() => {
      this._raf = null;
      this._render();
    });
  }

  _signature() {
    // Re-render only when one of our entities changed (hass updates are frequent).
    const parts = Object.values(this._ids).map((id) => this._hass.states[id]?.last_updated || "");
    const sources = this._entries?.[this._entryIndex]?.sources;
    const inputIds = [
      ...(sources?.indoor || []).map((row) => row.entity_id),
      ...Object.values(sources?.outdoor || {}),
      ...(sources?.zones || []).map((row) => row.entity_id),
      ...Object.values(sources?.telemetry || {}),
      ...(sources?.external_heat_sources || []).flatMap((src) => (src.entities || []).map((e) => e.entity_id)),
      ...(sources?.solar_radiation_entity ? [sources.solar_radiation_entity] : []),
    ];
    for (const id of inputIds) parts.push(this._hass.states[id]?.last_updated || "");
    return [this._view, this._liveControlSignature(), this._lang, this._hass.language, this._actionError, this._hass.user?.is_admin, parts.join("|"), this._range, this._entryIndex, this._statsKey, this._narrow, !!this._stats, this._histHours, this._histKey, [...this._helpOpen].join(","), this._confirm ? this._confirm.key : ""].join("#");
  }

  async _loadStats() {
    const id = this._ids.savings;
    if (!id || this._statsLoading) return;
    const key = `${id}:${this._range}`;
    if (this._statsKey === key) return;
    this._statsLoading = true;
    const period = this._range === 365 ? "month" : "day";
    const start = new Date();
    start.setHours(0, 0, 0, 0);
    if (this._range === 365) {
      start.setDate(1);
      start.setMonth(start.getMonth() - 11);
    } else {
      start.setDate(start.getDate() - (this._range - 1));
    }
    try {
      const res = await this._hass.callWS({
        type: "recorder/statistics_during_period",
        start_time: start.toISOString(),
        statistic_ids: [id],
        period,
        types: ["change"],
      });
      if (key !== `${this._ids.savings}:${this._range}`) return;
      this._statsFailed = false;
      this._stats = (res?.[id] || []).map((r) => ({
        start: typeof r.start === "number" ? new Date(r.start) : new Date(r.start),
        change: num(r.change) ?? 0,
      }));
    } catch (err) {
      console.error("PumpSteer: statistics failed", err);
      if (key === `${this._ids.savings}:${this._range}`) {
        this._stats = [];
        this._statsFailed = true;
      }
    } finally {
      if (key === `${this._ids.savings}:${this._range}`) this._statsKey = key;
      this._statsLoading = false;
      this._lastSig = null;
      this._scheduleRender();
    }
  }

  _fmt(v, digits = 1) {
    let n = num(v);
    if (n === null) return "–";
    if (Math.abs(n) < 0.5 * 10 ** -digits) n = 0; // avoid "−0,0"
    return n.toLocaleString(this._lang, { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  _money(v, digits = 0) {
    const n = num(v);
    if (n === null) return "–";
    const cur = this._state("savings")?.attributes?.unit_of_measurement || "";
    return `${n.toLocaleString(this._lang, { minimumFractionDigits: digits, maximumFractionDigits: digits })} ${esc(cur)}`.trim();
  }

  _time(d) {
    // 24 h clock unless the user explicitly chose 12 h in their HA profile.
    const h12 = this._hass?.locale?.time_format === "12";
    return new Date(d).toLocaleTimeString(this._lang, { hour: "2-digit", minute: "2-digit", hour12: h12 });
  }

  async _onClick(ev) {
    const first = ev.composedPath()[0];
    if (first && first.tagName === "DIALOG" && this._confirm) {
      // Click on the backdrop (outside the dialog content) cancels.
      this._confirm = null;
      this._scheduleRender();
      return;
    }
    const el = ev.composedPath().find((n) => n.dataset && n.dataset.action);
    if (!el) return;
    const a = el.dataset.action;
    if (el.disabled) return;
    this._actionError = "";
    const hass = this._hass;
    try {
      if (a === "live-switch") return await this._toggleLiveControl(el.dataset.key);
      if (a === "edit-options") return await this._editOptions(el.dataset.value);
      if (a === "save-options") return await this._saveOptions();
      if (a === "cancel-options") return this._closeOptions();
      if (a === "download-debug") return this._downloadDebug();
      if (a === "entry" || a === "view") {
        if (this._editor?.saving) return;
        if (this._editor) this._closeOptions();
        this._saved = false;
      }
      if (a === "retry") {
        await this._loadEntities();
      } else if (a === "view") {
        this._view = el.dataset.value;
        this._scheduleRender();
      } else if (a === "aggr") {
        if (num(this._state("aggressiveness")?.state) === null) return;
        await hass.callService("number", "set_value", { entity_id: this._ids.aggressiveness, value: Number(el.dataset.value) });
      } else if (a === "step") {
        const key = el.dataset.key;
        const st = this._state(key);
        const attrs = st?.attributes || {};
        const step = num(attrs.step) ?? 0.5;
        const cur = num(st?.state);
        if (cur === null) return;
        let next = cur + step * Number(el.dataset.dir);
        if (num(attrs.min) !== null) next = Math.max(attrs.min, next);
        if (num(attrs.max) !== null) next = Math.min(attrs.max, next);
        await hass.callService("number", "set_value", { entity_id: this._ids[key], value: Math.round(next * 100) / 100 });
      } else if (a === "toggle") {
        const key = el.dataset.key;
        if (!["holiday","preheat"].includes(key) || !["on", "off"].includes(this._state(key)?.state)) return;
        if (key === "holiday") {
          // Holiday mode changes comfort a lot: always ask first.
          const on = this._state(key)?.state !== "on";
          const dates = this._holidayDates();
          const start = new Date();
          start.setSeconds(0, 0);
          this._confirm = {
            key,
            on,
            useDates: !!dates,
            start: toLocalInput(dates ? dates.start : start),
            end: dates ? toLocalInput(dates.end) : "",
            error: "",
          };
          this._scheduleRender();
          return;
        }
        await hass.callService("switch", "toggle", { entity_id: this._ids[key] });
      } else if (a === "confirm-yes") {
        await this._confirmHoliday();
      } else if (a === "confirm-no") {
        this._confirm = null;
        this._scheduleRender();
      } else if (a === "range" || a === "retry-stats") {
        if (a === "range") this._range = Number(el.dataset.value);
        this._stats = null;
        this._statsKey = null;
        this._scheduleRender();
      } else if (a === "help") {
        const k = el.dataset.key;
        if (this._helpOpen.has(k)) this._helpOpen.delete(k);
        else this._helpOpen.add(k);
        this._scheduleRender();
      } else if (a === "hist" || a === "retry-history") {
        if (a === "hist") this._histHours = Number(el.dataset.value);
        this._chartIndex = 0;
        this._hist = null;
        this._histKey = null;
        this._scheduleRender();
      } else if (a === "entry") {
        this._chartIndex = 0;
        this._resetLiveControls();
        this._entryIndex = Number(el.dataset.value);
        this._helpOpen.clear();
        this._expanded.clear();
        this._stats = null;
        this._statsKey = null;
        this._hist = null;
        this._histKey = null;
        this._lastSig = null;
        this._scheduleRender();
      }
    } catch (err) {
      console.error("PumpSteer: action failed", err);
      this._actionError = this._t.commandError;
      this._scheduleRender();
    }
  }

  _pumpReport(observation) {
    if (!observation) return "";
    const sv = this._t === TEXT.sv;
    const v = observation.reported || {};
    const parts = [];
    for (const [key, label, unit] of [
      ["supply_minus_target_c", sv ? "Framledning minus börvärde" : "Supply minus target", "°C"],
      ["supply_minus_return_c", sv ? "Framledning minus retur" : "Supply minus return", "°C"],
      ["balance", sv ? "Pumpens balans" : "Pump balance", esc(v.balance_unit || "")],
    ]) {
      if (Number.isFinite(v[key])) parts.push(label + " " + this._fmt(v[key]) + " " + unit);
    }
    if (!Number.isFinite(v.supply_minus_target_c) && !Number.isFinite(v.supply_minus_return_c)) {
      for (const [key, label] of [["supply", sv ? "Framledning" : "Supply"], ["return", sv ? "Retur" : "Return"], ["calculated_supply", sv ? "Beräknad framledning" : "Supply target"]]) {
        if (Number.isFinite(v[key])) parts.push(label + " " + this._fmt(v[key]) + " °C");
      }
    }
    if (v.auxiliary === "on") parts.push(sv ? "Tillsats rapporterad aktiv" : "Auxiliary heat reported on");
    if (observation.decision === "omit_extra_preheat")
      parts.push(sv ? "Förslag: utelämna extra förvärmning medan tillsatsen värmer huset." : "Suggestion: omit the preheat boost while auxiliary heat is heating the house.");
    if (observation.decision === "ease_price_brake")
      parts.push(sv ? "Förslag: mildra prisbromsen eftersom pumpen har ett värmeunderskott." : "Suggestion: ease price braking because the pump reports a heat deficit.");
    return parts.length ? '<p class="small muted">' + parts.join(" · ") + '</p>' : "";
  }


  _statusText(a) {
    if (Object.hasOwn(this._t.safeReasons, a.safe_mode_reason)) return this._t.safeReasons[a.safe_mode_reason];
    if (a.status === "ok") return "OK";
    if (a.status === "error") return this._t.modes.error;
    return a.status || "";
  }

  _hepsSignedStrength(val) {
    const sv = this._t === TEXT.sv;
    const v = num(val) ?? 0;
    const pct = Math.round(Math.abs(v) * 100);
    if (pct === 0) return sv ? "ingen (0 %)" : "none (0%)";
    const dir = v > 0 ? this._t.planBrake : this._t.planPreheat;
    return sv ? `${dir} ${pct} %` : `${dir} ${pct}%`;
  }

  _hepsExplanation(mode, a) {
    const sv = this._t === TEXT.sv;
    const unit = esc(a.current_price_unit || "");
    const price = `${this._fmt(a.current_price, 2)} ${unit}`.trim();
    const refPrice = `${this._fmt(a.price_reference, 2)} ${unit}`.trim();
    const desired = num(a.heps_desired_strength) ?? 0;
    const applied = num(a.heps_applied_strength) ?? 0;
    const recPrice = num(a.heps_recovery_price) !== null ? `${this._fmt(a.heps_recovery_price, 2)} ${unit}`.trim() : null;
    const recWindow = a.heps_recovery_start && a.heps_recovery_end
      ? `${this._time(a.heps_recovery_start)}–${this._time(a.heps_recovery_end)}`
      : null;
    const comparison = num(a.heps_comparison_price);
    const adjusted = comparison === null ? "" : `${this._fmt(comparison, 2)} ${unit}`.trim();
    const recInfo = recPrice && recWindow
      ? (sv ? ` Återhämtningsfönster ${recWindow}, snitt ${recPrice}.` : ` Recovery window ${recWindow}, average ${recPrice}.`)
        + (adjusted ? (sv
          ? ` Med väntetid och antagen verkningsgrad jämförs priset nu med ${adjusted}. Faktisk kostnad kan avvika.`
          : ` Allowing for delay and assumed efficiency, the comparison price is ${adjusted}. Actual cost may differ.`) : "")
      : "";
    const strengthInfo = (Math.abs(desired) > 0.005 || Math.abs(applied) > 0.005)
      ? ` ${this._t.economicIntent}: ${this._hepsSignedStrength(desired)}, ${this._t.appliedStrength.toLowerCase()}: ${this._hepsSignedStrength(applied)}.`
      : "";
    const reasons = {
      economic_brake: sv
        ? `HEPS bromsar vid ${price} eftersom återhämtningen beräknas bli billigare.${recInfo}`
        : `HEPS brakes at ${price} because reheating later is estimated to cost less.${recInfo}`,
      recovery_hold: sv
        ? `Priset (${price}) är fortfarande för högt jämfört med kommande återhämtningsfönster – håller mjuk broms för att undvika dyr återhämtning.${recInfo}`
        : `Price (${price}) remains high compared to the upcoming recovery window – holding soft brake to avoid costly recovery.${recInfo}`,
      economic_preheat: sv
        ? `Elpriset (${price}) är tillräckligt billigt mot kommande högprisblock (${refPrice} referens) för ekonomisk förvärmning.`
        : `Price (${price}) is low enough vs upcoming peak (${refPrice} reference) for economic preheating.`,
      below_margin: sv
        ? `Priset nu (${price}) ger för liten marginal för att bromsa.${recInfo}`
        : `At ${price}, the margin is too small to brake.${recInfo}`,
      no_recovery_window: sv
        ? `Prisunderlaget saknar två sammanhängande timmar för återtag inom åtta timmar. Ingen prisbroms.`
        : `No two continuous hours of recovery prices within eight hours. No price braking.`,
      non_positive_price: sv
        ? `Elpriset (${price}) är noll eller negativt – ingen bromsning.`
        : `Price (${price}) is zero or negative – no braking.`,
      short_spike: sv
        ? `Kort pristopp under 30 min – avstår från broms.`
        : `Short price spike under 30 min – holding off braking.`,
      comfort_floor: sv
        ? `Komfortgolvet (${this._fmt(a.comfort_floor_c)}°) är nått – ekonomisk broms släppt omedelbart.`
        : `Comfort floor (${this._fmt(a.comfort_floor_c)}°) reached – economic brake released immediately.`,
      preheat_ceiling: sv
        ? `Förvärmningens komforttak (${this._fmt(a.preheat_ceiling_c)}°) är nått – förvärmning avslutad.`
        : `Preheat comfort ceiling (${this._fmt(a.preheat_ceiling_c)}°) reached – preheating stopped.`,
      preheat_complete: sv
        ? `Förvärmningen avslutas inför den dyra perioden.`
        : `Preheating ends before the high-price period.`,
      preheat_disabled: sv
        ? `Förvärmning är avstängd via reglaget.`
        : `Preheating is disabled via the switch.`,
      preheat_budget_reached: sv
        ? `Förvärmningens tidsbudget inför kommande dyrblock är förbrukad.`
        : `Preheating time budget for the upcoming expensive block has been reached.`,
      fireplace_replacement: sv
        ? `HEPS reglerar mot måltemperaturen. Värmeersättningen justerar signalen till pumpen inom samma reglerläge.`
        : `HEPS regulates towards the temperature target. Heat replacement adjusts the signal to the heat pump within the same control mode.`,
      external_heat_active: sv
        ? `Kompletterande värmekälla ger värme just nu – onödig förvärmning pausas.`
        : `Complementary heat source is warming the home – unnecessary preheating is paused.`,
    };
    const baseMsg = Object.hasOwn(reasons, a.heps_reason)
      ? reasons[a.heps_reason]
      : (sv ? `HEPS reglerar mot måltemperaturen.` : `HEPS is regulating towards the temperature target.`);
    return `${baseMsg}${strengthInfo}`;
  }

  _explain(mode, a) {
    const t = this._t;
    const sv = t === TEXT.sv;
    if (a.signal_limited && !["summer_mode", "safe_mode", "error"].includes(mode)) {
      const limit = this._temp(a.signal_limit_c);
      const shift = num(a.price_offset_c);
      const effect = shift === 0 ? (sv ? " Ingen extra prisstyrning når utgången." : " No additional price adjustment reaches the output.") : "";
      return (sv ? `Temperaturtaket ${limit} begränsar regleringen.` : `The ${limit} ceiling limits control.`) + effect;
    }
    if (mode === "normal" && a.brake_price_blocked === true) {
      return sv ? "Priset ligger under din bromsgräns. Ingen prisbromsning." :
        "The price is below your braking threshold. Price braking is off.";
    }
    if ((a.control_strategy === "heps" || a.heps_reason) && !["summer_mode", "precool", "holiday", "safe_mode", "error"].includes(mode) && num(a.aggressiveness) !== 0) {
      return this._hepsExplanation(mode, a);
    }
    const unit = esc(a.current_price_unit || "");
    const price = `${this._fmt(a.current_price, 2)} ${unit}`.trim();
    const brakeOffset = num(a.price_offset_c);
    const min = num(a.minutes_until_expensive);
    const minTxt = min !== null ? `${Math.round(min)} min` : "–";
    if (!Object.hasOwn(t.modes, mode)) return t.noDecision;
    switch (mode) {
      case "braking": {
        const contribution = brakeOffset === null ? "" : sv
          ? ` Prisbromsen lägger till ${this._fmt(brakeOffset, 1)} °C på den ordinarie temperatursignalen.`
          : ` Price braking adds ${this._fmt(brakeOffset, 1)} °C to the ordinary temperature-control signal.`;
        return sv
          ? `Elpriset (${price}) ligger över dagens gräns för dyr el.${contribution} Bromsen släpper om innetemperaturen går under ${this._fmt(a.comfort_floor_c)}°.`
          : `The price (${price}) is above today's high-price threshold.${contribution} The brake releases if the indoor temperature drops below ${this._fmt(a.comfort_floor_c)}°.`;
      }
      case "pre_braking":
        return sv
          ? `En dyr period börjar om ${minTxt}. Bromsen rampas in i förväg så att den är på plats när priset stiger.`
          : `An expensive period starts in ${minTxt}. The brake ramps in early so it is in place when the price rises.`;
      case "brake_hold":
        return sv
          ? `Kort billigare paus mellan två dyra perioder – bromsen hålls kvar i stället för att släppa och ta i igen.`
          : `Short cheaper gap between two expensive periods – the brake is held instead of releasing and re-engaging.`;
      case "preheating": {
        return sv
          ? `Dyr el om ${minTxt} och kallt väder väntas. Förvärmningstillägget till PI-signalen är ${this._fmt(a.preheat_boost_c)} °C.`
          : `Expensive power in ${minTxt} and cold weather ahead. The preheat boost on the PI signal is ${this._fmt(a.preheat_boost_c)} °C.`;
      }
      case "precool":
        return sv
          ? `Varmt väder väntas. Signalen höjs för att undvika övervärmning.`
          : `Warm weather ahead. The signal is raised to avoid overheating.`;
      case "summer_mode":
        return sv
          ? `Ute är varmare än sommargränsen – den riktiga utetemperaturen skickas oförändrad.`
          : `Outdoor is above the summer threshold – the real outdoor temperature is passed through.`;
      case "holiday":
        return sv ? `Semesterläge: lägre måltemperatur, annars samma prislogik.` : `Holiday mode: lower target, otherwise the same price logic.`;
      case "error":
        return sv ? "PumpSteer kunde inte slutföra styrberäkningen." : "PumpSteer could not complete the control calculation.";
      case "safe_mode":
        return sv
          ? `Säkert läge – optimeringen är pausad. ${esc(this._statusText(a))}`
          : `Safe mode – optimisation paused. ${esc(this._statusText(a))}`;
      default: {
        if (num(a.aggressiveness) === 0) {
          return sv ? `Prisstyrning avstängd (aggressivitet 0). PumpSteer håller bara inomhustemperaturen.` : `Price control off (aggressiveness 0). PumpSteer only holds the indoor temperature.`;
        }
        if ((num(a.price_offset_c) ?? 0) > 0.05) {
          return sv ? `Bromsen rampas ut mjukt efter en dyr period.` : `The brake is ramping out softly after an expensive period.`;
        }
        const kind = ["cheap", "normal", "expensive"].includes(a.price_category) ? t[a.price_category].toLowerCase() : "";
        return (sv ? "PumpSteer reglerar rumstemperaturen mot målet." : "PumpSteer is regulating room temperature towards the target.")
          + (kind ? (sv ? ` Elpriset är ${kind}.` : ` The electricity price is ${kind}.`) : "");
      }
    }
  }

  _priceChart(a, preheatOn) {
    const t = this._t;
    const plan = Array.isArray(a.price_plan) ? a.price_plan : [];
    if (!plan.length) return `<div class="muted">${t.noPlan}</div>`;
    const max = Math.max(...plan.map((p) => num(p.price) ?? 0), 0.0001);
    const min = Math.min(...plan.map((p) => num(p.price) ?? 0), 0);
    const span = max - Math.min(min, 0) || 1;
    const bars = plan
      .map((p, i) => {
        const v = num(p.price) ?? 0;
        const h = Math.max(3, Math.round(((v - Math.min(min, 0)) / span) * 100));
        const tip = `${this._time(p.start)} · ${this._fmt(v, 2)}`;
        return `<div class="bar${i === 0 ? " now" : ""}" title="${esc(tip)}" style="height:${h}%;background:${CAT_COLOR[p.category] || CAT_COLOR.normal};opacity:${i === 0 ? 1 : 0.6}"></div>`;
      })
      .join("");
    const planRow = plan
      .map((p) => {
        if (p.planned_action) {
          const str = num(p.planned_strength) ?? 0;
          const color = p.planned_action === "braking"
            ? MODE_COLOR.braking
            : p.planned_action === "recovery_hold"
              ? MODE_COLOR.brake_hold
              : p.planned_action === "preheating"
                ? MODE_COLOR.preheating
                : "var(--ps-track)";
          const op = p.planned_action === "normal" ? 1 : (0.35 + 0.65 * Math.min(1, Math.max(0, str))).toFixed(2);
          const tip = `${this._time(p.start)} · ${p.planned_action} (${Math.round(str * 100)}%)`;
          return `<div class="seg" title="${esc(tip)}" style="background:${color};opacity:${op}"></div>`;
        }
        const c = p.category === "expensive" ? MODE_COLOR.braking : p.category === "cheap" && preheatOn ? MODE_COLOR.preheating : "var(--ps-track)";
        return `<div class="seg" style="background:${c}"></div>`;
      })
      .join("");
    const labels = plan
      .map((p) => {
        const d = new Date(p.start);
        const show = d.getMinutes() === 0 && d.getHours() % 3 === 0;
        return `<div class="lbl">${show ? String(d.getHours()).padStart(2, "0") : ""}</div>`;
      })
      .join("");
    const cols = `grid-template-columns:repeat(${plan.length},minmax(0,1fr))`;
    const t0 = new Date(plan[0].start).getTime();
    const slotMs = plan.length > 1 ? new Date(plan[1].start).getTime() - t0 : 3600000;
    const frac = Math.min(1, Math.max(0, (Date.now() - t0) / slotMs));
    const nowLeft = ((frac / plan.length) * 100).toFixed(3);
    return `
      <div class="chart-wrap">
        <div class="chart" style="${cols}">${bars}</div>
        <div class="nowline" style="left:${nowLeft}%"><span>${t.now} ${this._time(Date.now())}</span></div>
      </div>
      <div class="labels" style="${cols}">${labels}</div>
      <div class="small muted" style="margin:14px 0 6px">${t.plan}</div>
      <div class="planrow" style="${cols}">${planRow}</div>
      <div class="legend">
        <span><i style="background:${CAT_COLOR.cheap}"></i>${t.cheap}</span>
        <span><i style="background:${CAT_COLOR.normal}"></i>${t.normal}</span>
        <span><i style="background:${CAT_COLOR.expensive}"></i>${t.expensive}</span>
        <span class="sep"></span>
        <span><i style="background:${MODE_COLOR.braking}"></i>${t.planBrake}</span>
        <span><i style="background:${MODE_COLOR.brake_hold}"></i>${t.planBrakeHold}</span>
        <span><i style="background:${MODE_COLOR.preheating}"></i>${t.planPreheat}</span>
      </div>`;
  }

  _savingsSlots() {
    // One slot per day (or month) in the selected range, so a fresh install
    // shows a single thin bar at the right instead of one huge block.
    const year = this._range === 365;
    const key = (d) => (year ? `${d.getFullYear()}-${d.getMonth()}` : `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`);
    const byKey = new Map();
    (this._stats || []).forEach((r) => {
      const k = key(r.start);
      byKey.set(k, (byKey.get(k) ?? 0) + r.change);
    });
    const slots = [];
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    if (year) d.setDate(1);
    const n = year ? 12 : this._range;
    for (let i = n - 1; i >= 0; i--) {
      const s = new Date(d);
      if (year) s.setMonth(s.getMonth() - i);
      else s.setDate(s.getDate() - i);
      slots.push({ start: s, value: byKey.has(key(s)) ? byKey.get(key(s)) : null });
    }
    return slots;
  }

  _moneyAuto(v) {
    const n = Math.abs(num(v) ?? 0);
    return this._money(v, n < 10 ? 2 : n < 100 ? 1 : 0);
  }

  _savingsSection() {
    const t = this._t;
    const sav = this._state("savings");
    if (!sav) return "";
    const attrs = sav.attributes || {};
    const cur = esc(attrs.unit_of_measurement || "");
    const ranges = [7, 30, 365]
      .map((r) => `<button class="seg-btn ${r === this._range ? "on" : ""}" aria-pressed="${r === this._range}" data-action="range" data-value="${r}">${r === 7 ? t.d7 : r === 30 ? t.d30 : t.year}</button>`)
      .join("");
    const tiles = (sum, perDay) => `
      <div class="tiles">
        <div class="tile"><div class="cap">${t.savedIn}, ${t.rangeName[this._range]}</div><div class="big" style="color:var(--primary-text-color)">${sum}</div></div>
        <div class="tile"><div class="cap">${t.perDay}</div><div class="big">${perDay}</div></div>
        <div class="tile"><div class="cap">${t.total}</div><div class="big">${this._moneyAuto(sav.state)}</div></div>
        <div class="tile"><div class="cap">${t.shifted}</div><div class="big">${this._fmt(attrs.reduced_kwh, num(attrs.reduced_kwh) < 10 ? 1 : 0)} kWh</div></div>
      </div>`;
    let body;
    if (!this._stats) {
      body = `<div class="muted">${t.loading}</div>`;
    } else if (this._statsFailed) {
      body = `<div class="muted">${t.statsFailed} <button class="btn" data-action="retry-stats">${t.retry}</button></div>`;
    } else {
      const year = this._range === 365;
      const slots = this._savingsSlots();
      const have = slots.filter((s) => s.value !== null);
      const sum = have.reduce((a, s) => a + s.value, 0);
      const days = year ? Math.max(1, have.length * 30.4) : Math.max(1, have.length);
      // Fixed minimum scale so near-zero days stay near zero instead of filling the chart.
      const minScale = year ? 10 : 1;
      const hi = Math.max(minScale, ...have.map((s) => s.value));
      const lo = Math.min(0, ...have.map((s) => s.value));
      const span = hi - lo;
      const Y = (v) => ((hi - v) / span) * 100; // % from top
      const zero = Y(0);
      const bars = slots
        .map((s) => {
          const label = s.start.toLocaleDateString(this._lang, year ? { month: "long", year: "numeric" } : { weekday: "short", day: "numeric", month: "short" });
          if (s.value === null) return `<div class="sb empty" title="${esc(label)}"></div>`;
          const top = Math.min(Y(s.value), zero);
          const h = Math.max(0.8, Math.abs(Y(s.value) - zero));
          const color = s.value >= 0 ? SAVE_COLOR : "#ef5350";
          return `<div class="sb" title="${esc(label)} · ${this._moneyAuto(s.value)}"><div style="top:${top.toFixed(2)}%;height:${h.toFixed(2)}%;background:${color}"></div></div>`;
        })
        .join("");
      const grid = [hi, hi / 2, 0];
      if (lo < 0) grid.push(lo);
      const gridHtml = grid
        .map((g) => `<div class="gl${g === 0 ? " zero" : ""}" style="top:${Y(g).toFixed(2)}%"><span>${this._fmt(g, hi < 10 ? 1 : 0)}</span></div>`)
        .join("");
      const step = year ? 1 : this._range <= 7 ? 1 : 5;
      const labels = slots
        .map((s, i) => {
          const isLast = i === slots.length - 1;
          const show = year || this._range <= 7 || isLast || (slots.length - 1 - i) % step === 0;
          const txt = year
            ? s.start.toLocaleDateString(this._lang, { month: "narrow" })
            : this._range <= 7
              ? s.start.toLocaleDateString(this._lang, { weekday: "short" })
              : String(s.start.getDate());
          return `<div>${show ? esc(txt) : ""}</div>`;
        })
        .join("");
      const cols = `grid-template-columns:repeat(${slots.length},minmax(0,1fr))`;
      const collecting = have.length < 2 ? `<div class="small muted collecting">${t.collecting}</div>` : "";
      body = `
        ${tiles(have.length ? this._moneyAuto(sum) : "–", have.length ? this._moneyAuto(sum / days) : "–")}
        ${collecting}
        <div class="sv-chart">
          <div class="sv-axis-unit small muted">${cur}</div>
          <div class="lc" style="height:180px">
            ${gridHtml}
            <div class="sv-bars" style="${cols}">${bars}</div>
          </div>
          <div class="sv-labels" style="${cols}">${labels}</div>
        </div>`;
    }
    return `
      <section class="card">
        <div class="row-head">
          <div><h2>${t.savings}</h2><div class="small muted">${t.savingsSub}</div></div>
          <div class="segs">${ranges}</div>
        </div>
        ${body}
        <div class="small muted note">${t.estimateNote}</div>
      </section>`;
  }

  async _loadHistory() {
    const id = this._ids.control;
    if (!id || this._histLoading) return;
    const key = `${id}:${this._histHours}`;
    if (this._histKey === key) return;
    this._histLoading = true;
    const t1 = Date.now();
    const t0 = t1 - this._histHours * 3600000;
    try {
      const res = await this._hass.callWS({
        type: "history/history_during_period",
        start_time: new Date(t0).toISOString(),
        entity_ids: [id],
        minimal_response: false,
        no_attributes: false,
        significant_changes_only: false,
      });
      let lastA = {};
      let rows = (res?.[id] || [])
        .map((r) => {
          const a = r.a || lastA;
          lastA = a;
          const ts = r.lu ?? r.lc ?? r.last_updated;
          const t = typeof ts === "number" ? ts * 1000 : Date.parse(ts);
          return { t: Math.max(t, t0), s: num(r.s ?? r.state), a };
        })
        .filter((r) => Number.isFinite(r.t));
      // Keep the browser responsive: thin out dense data but keep every mode change.
      const maxRows = 1500;
      if (rows.length > maxRows) {
        const stride = Math.ceil(rows.length / maxRows);
        rows = rows.filter((r, i) => i % stride === 0 || i === rows.length - 1 || r.a.mode !== rows[i - 1]?.a.mode);
      }
      if (key === `${this._ids.control}:${this._histHours}`) {
        this._hist = { t0, t1, rows };
        this._histFailed = false;
      }
    } catch (err) {
      console.error("PumpSteer: history failed", err);
      if (key === `${this._ids.control}:${this._histHours}`) {
        this._hist = { t0, t1, rows: [] };
        this._histFailed = true;
      }
    } finally {
      if (key === `${this._ids.control}:${this._histHours}`) this._histKey = key;
      this._histLoading = false;
      this._lastSig = null;
      this._scheduleRender();
    }
  }

  _ticks(t0, t1) {
    const hours = (t1 - t0) / 3600000;
    const step = hours <= 6 ? 1 : hours <= 24 ? 3 : 6;
    const out = [];
    const d = new Date(t0);
    d.setMinutes(0, 0, 0);
    d.setHours(d.getHours() + 1);
    for (; d.getTime() < t1; d.setHours(d.getHours() + 1)) {
      if (d.getHours() % step === 0) {
        out.push({ left: ((d.getTime() - t0) / (t1 - t0)) * 100, label: String(d.getHours()).padStart(2, "0") });
      }
    }
    return out;
  }

  _lineChart(series, { t0, t1, height = 150, fixed = null, unit = "", digits = 1, bands = "" }) {
    const vals = series.flatMap((s) => s.points.map((p) => p[1]).filter((v) => v !== null));
    if (!vals.length) return "";
    let lo = fixed ? fixed[0] : Math.min(...vals);
    let hi = fixed ? fixed[1] : Math.max(...vals);
    if (!fixed) {
      const pad = (hi - lo) * 0.08 || 0.5;
      lo -= pad;
      hi += pad;
    }
    const X = (t) => (((t - t0) / (t1 - t0)) * 1000).toFixed(1);
    const Y = (v) => (100 - ((v - lo) / (hi - lo)) * 100).toFixed(2);
    const paths = series
      .map((s) => {
        let d = "";
        let open = false;
        s.points.forEach(([t, v]) => {
          if (v === null) {
            open = false;
            return;
          }
          d += open ? ` H${X(t)} V${Y(v)}` : ` M${X(t)} ${Y(v)}`;
          open = true;
        });
        if (open) d += ` H1000`;
        return `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="${s.width || 2}" ${s.dash ? 'stroke-dasharray="6 4"' : ""} vector-effect="non-scaling-stroke"></path>`;
      })
      .join("");
    const grid = [hi, (hi + lo) / 2, lo];
    if (lo < 0 && hi > 0) {
      const near = (g) => Math.abs(g) / (hi - lo) < 0.12;
      for (let k = grid.length - 1; k >= 0; k--) if (near(grid[k])) grid.splice(k, 1);
      grid.push(0);
    }
    const gridHtml = grid
      .map((g) => `<div class="gl${g === 0 ? " zero" : ""}" style="top:${Y(g)}%"><span>${this._fmt(g, digits)}${unit}</span></div>`)
      .join("");
    const legend = series.map((s) => `<span><i class="${s.dash ? "dash" : ""}" style="${s.dash ? `border-color:${s.color}` : `background:${s.color}`}"></i>${s.name}</span>`).join("");
    return `
      <div class="lc" style="height:${height}px">
        ${bands}
        ${gridHtml}
        <svg viewBox="0 0 1000 100" preserveAspectRatio="none" aria-hidden="true">${paths}</svg>
      </div>
      <div class="legend compact">${legend}</div>`;
  }

  _historySection() {
    const t = this._t;
    const hh = [24, 48]
      .map((h) => `<button class="seg-btn ${h === this._histHours ? "on" : ""}" aria-pressed="${h === this._histHours}" data-action="hist" data-value="${h}">${h} h</button>`)
      .join("");
    const h = this._hist;
    let body;
    if (!h) {
      body = `<div class="muted">${t.loading}</div>`;
    } else if (this._histFailed) {
      body = `<div class="muted">${t.historyFailed} <button class="btn" data-action="retry-history">${t.retry}</button></div>`;
    } else if (!h.rows.length) {
      body = `<div class="muted">${t.noHist}</div>`;
    } else {
      const R = h.rows;
      const span = h.t1 - h.t0;
      // Group consecutive rows into control phases (braking, preheating, ...).
      const runs = [];
      R.forEach((r) => {
        const g = PHASE[r.a.mode] || null;
        const last = runs[runs.length - 1];
        if (last && last.g === g) return;
        if (last) last.end = r.t;
        runs.push({ g, start: r.t, end: h.t1 });
      });
      const hours = (g) => runs.filter((r) => r.g === g).reduce((acc, r) => acc + (r.end - r.start), 0) / 3600000;
      const bands = runs
        .filter((r) => r.g)
        .map((r) => {
          const left = ((r.start - h.t0) / span) * 100;
          const w = ((r.end - r.start) / span) * 100;
          const label = `${t[r.g]} ${this._time(r.start)}–${this._time(r.end)}`;
          return `<div class="phase" style="left:${left.toFixed(3)}%;width:${w.toFixed(3)}%;background:${PHASE_COLOR[r.g]}" title="${esc(label)}"></div>`;
        })
        .join("");
      const indoorVals = R.map((r) => num(r.a.indoor_temperature)).filter((v) => v !== null);
      const minIn = indoorVals.length ? Math.min(...indoorVals) : null;
      const chart = this._lineChart(
        [
          { name: t.sIndoor, color: "var(--primary-text-color)", points: R.map((r) => [r.t, num(r.a.indoor_temperature)]), width: 2.5 },
          { name: t.sTarget, color: "#3ecf8e", points: R.map((r) => [r.t, num(r.a.target_temperature)]), dash: true },
        ],
        { t0: h.t0, t1: h.t1, height: 220, unit: "°", bands }
      );
      const ticks = this._ticks(h.t0, h.t1)
        .map((k) => `<span style="left:${k.left.toFixed(2)}%">${k.label}</span>`)
        .join("");
      body = `
        <div class="hist-sum">
          <div><span class="dot" style="background:${MODE_COLOR.braking}"></span>${t.braked} <b>${this._fmt(hours("braked"), 1)} h</b></div>
          <div><span class="dot" style="background:${MODE_COLOR.preheating}"></span>${t.preheated} <b>${this._fmt(hours("preheated"), 1)} h</b></div>
          <div>${t.lowestIndoor} <b>${this._fmt(minIn)}°</b></div>
        </div>
        <div class="hov" tabindex="0" role="slider" data-focus="history-chart" aria-label="${t.historyPoint}" aria-valuemin="0" aria-valuemax="${R.length - 1}" aria-valuenow="${Math.min(this._chartIndex, R.length - 1)}">
          ${chart.replace('<div class="legend compact">', `<div class="ticks">${ticks}</div><div class="legend compact">`)}
          <div class="cursor" hidden></div>
          <div class="readout" hidden></div>
        </div>`;
    }
    return `
      <section class="card">
        <div class="row-head">
          <div><h2>${t.history}</h2><div class="small muted">${t.historySub}</div></div>
          <div class="segs">${hh}</div>
        </div>
        ${body}
      </section>`;
  }

  _onHover(ev) {
    const box = ev && ev.composedPath().find((n) => n.classList && n.classList.contains("hov"));
    const root = this.shadowRoot.querySelector(".hov");
    if (!root) return;
    if (!box || !this._hist?.rows.length) {
      if (this.shadowRoot.activeElement !== root) this._hideReadout();
      return;
    }
    const rect = root.getBoundingClientRect();
    const AXIS = 40; // px reserved for the y-axis labels
    const f = Math.min(1, Math.max(0, (ev.clientX - rect.left - AXIS) / Math.max(1, rect.width - AXIS)));
    const { t0, t1, rows } = this._hist;
    const tt = t0 + f * (t1 - t0);
    let lo = 0;
    let hi = rows.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (rows[mid].t <= tt) lo = mid;
      else hi = mid - 1;
    }
    this._readHistory(lo, tt);
  }

  _hideReadout() {
    const root = this.shadowRoot.querySelector(".hov");
    if (root) {
      root.querySelector(".cursor").hidden = true;
      root.querySelector(".readout").hidden = true;
    }
  }

  _readHistory(index, time) {
    const root = this.shadowRoot.querySelector(".hov");
    const hist = this._hist;
    if (!root || !hist?.rows.length) return;
    this._chartIndex = Math.min(index, hist.rows.length - 1);
    const r = hist.rows[this._chartIndex];
    const tt = time ?? r.t;
    const f = Math.max(0, Math.min(1, (tt - hist.t0) / (hist.t1 - hist.t0)));
    const rect = root.getBoundingClientRect();
    const AXIS = 40;
    const cur = root.querySelector(".cursor");
    const out = root.querySelector(".readout");
    const t = this._t;
    const a = r.a;
    cur.hidden = false;
    const x = AXIS + f * (rect.width - AXIS);
    cur.style.left = `${x.toFixed(1)}px`;
    out.hidden = false;
    out.style.left = f > 0.55 ? "auto" : `${(x + 10).toFixed(1)}px`;
    out.style.right = f > 0.55 ? `${(rect.width - x + 10).toFixed(1)}px` : "auto";
    const strengthTxt = num(a.heps_applied_strength) !== null
      ? this._hepsSignedStrength(a.heps_applied_strength)
      : (num(a.brake_factor) !== null ? `${Math.round(Math.abs(num(a.brake_factor)) * 100)}%` : null);
    const offset = num(a.price_offset_c);
    out.innerHTML = `
      <b>${this._time(tt)} · ${esc(t.modes[a.mode] || a.mode || "")}</b>
      <div>${t.sIndoor} ${this._fmt(a.indoor_temperature)}° · ${t.sTarget} ${this._fmt(a.target_temperature)}°</div>
      <div>${t.sFake} ${this._fmt(r.s)}° · ${t.sOutdoor} ${this._fmt(a.outdoor_temperature)}°</div>
      <div>${t.priceNow} ${this._fmt(a.current_price, 2)}${strengthTxt !== null ? ` · ${t.appliedStrength} ${esc(strengthTxt)}` : ""}${offset !== null ? ` · ${t.priceOffset} ${offset > 0 ? "+" : ""}${this._fmt(offset, 1)}°` : ""}</div>`;
    root.setAttribute("aria-valuenow", String(this._chartIndex));
    root.setAttribute("aria-valuetext", out.textContent.trim());
  }

  _holidayDates() {
    const dt = (key) => {
      const st = this._state(key);
      const d = st && !["unknown", "unavailable", ""].includes(st.state) ? new Date(st.state) : null;
      return d && !Number.isNaN(d.getTime()) && d.getFullYear() > 1970 ? d : null;
    };
    const start = dt("holiday_start");
    const end = dt("holiday_end");
    return start && end && end > start ? { start, end } : null;
  }

  _onInput(ev) {
    const el = ev.composedPath()[0];
    if (this._editor?.fields && el?.form?.classList.contains("options-form")) {
      el.dataset.edited = "yes";
      return;
    }
    const field = el?.dataset?.field;
    if (!field || !this._confirm) return;
    if (field === "mode") {
      this._confirm.useDates = el.value === "dates";
      this._confirm.error = "";
      this._refreshDialog();
      this.shadowRoot.querySelector(".modal input[type=radio]:checked")?.focus();
    } else {
      this._confirm[field] = el.value;
      if (field === "start") {
        const button = this.shadowRoot.querySelector('.modal [data-action="confirm-yes"]');
        if (button) button.textContent = new Date(el.value).getTime() > Date.now() ? this._t.holidaySave : this._t.holidayOnBtn;
        const end = this.shadowRoot.querySelector('.modal [data-field="end"]');
        if (end) end.min = el.value;
      }
      if (this._confirm.error) {
        this._confirm.error = "";
        this.shadowRoot.querySelector(".modal .err")?.remove();
      }
    }
  }

  _refreshDialog() {
    const old = this.shadowRoot.querySelector("dialog.modal");
    if (old) old.remove();
    if (!this._confirm) return;
    this.shadowRoot.querySelector(".page")?.insertAdjacentHTML("beforeend", this._confirmDialog());
    const dlg = this.shadowRoot.querySelector("dialog.modal");
    if (!dlg) return;
    try {
      dlg.showModal(); // top layer: always centred in the viewport
    } catch (_e) {
      dlg.setAttribute("open", "");
    }
    // Native Escape closes the dialog; keep our state in step.
    dlg.addEventListener("cancel", () => {
      this._confirm = null;
      this._scheduleRender();
    });
  }

  async _confirmHoliday() {
    const c = this._confirm;
    if (!c) return;
    const hass = this._hass;
    const ids = this._ids;
    if (this._state("holiday")?.state !== (c.on ? "off" : "on")) {
      this._confirm = null;
      this._actionError = this._t.commandError;
      this._scheduleRender();
      return;
    }
    const setDt = (key, iso) => (ids[key] ? hass.callService("datetime", "set_value", { entity_id: ids[key], datetime: iso }) : null);
    const CLEARED = "1970-01-01T00:00:00+00:00"; // holiday.py treats 1970 as "no date"

    if (!c.on) {
      this._confirm = null;
      this._scheduleRender();
      await hass.callService("switch", "turn_off", { entity_id: ids.holiday });
      if (this._holidayDates()) await Promise.all([setDt("holiday_start", CLEARED), setDt("holiday_end", CLEARED)]);
      return;
    }

    if (!c.useDates) {
      this._confirm = null;
      this._scheduleRender();
      if (this._holidayDates()) await Promise.all([setDt("holiday_start", CLEARED), setDt("holiday_end", CLEARED)]);
      await hass.callService("switch", "turn_on", { entity_id: ids.holiday });
      return;
    }

    const start = c.start ? new Date(c.start) : null;
    const end = c.end ? new Date(c.end) : null;
    if (!start || !end || Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) {
      c.error = this._t.errMissing;
      this._refreshDialog();
      return;
    }
    if (end <= start || end.getTime() <= Date.now()) {
      c.error = this._t.errEnd;
      this._refreshDialog();
      return;
    }
    this._confirm = null;
    this._scheduleRender();
    await Promise.all([setDt("holiday_start", start.toISOString()), setDt("holiday_end", end.toISOString())]);
    // Started already: switch on now. Future start: holiday.py turns it on at the start time.
    if (start.getTime() <= Date.now()) await hass.callService("switch", "turn_on", { entity_id: ids.holiday });
  }

  _holidayPeriodText() {
    const dates = this._holidayDates();
    if (!dates) return "";
    const fmt = (d) => `${d.toLocaleDateString(this._lang, { day: "numeric", month: "short" })} ${this._time(d)}`;
    return esc(`${fmt(dates.start)} – ${fmt(dates.end)}`);
  }

  _confirmDialog() {
    const c = this._confirm;
    if (!c) return "";
    const t = this._t;
    const dates = this._holidayDates();
    const fmt = (d) => `${d.toLocaleDateString(this._lang, { day: "numeric", month: "short" })} ${this._time(d)}`;
    const canDates = !!(this._ids.holiday_start && this._ids.holiday_end);
    let body;
    let primary;
    if (!c.on) {
      const lines = [t.holidayOffText];
      if (dates) lines.push(`${t.holidayPeriod}: ${fmt(dates.start)} – ${fmt(dates.end)}`, t.holidayClears);
      body = lines.map((l) => `<p>${esc(l)}</p>`).join("");
      primary = t.holidayOffBtn;
    } else {
      const startFuture = c.useDates && c.start && new Date(c.start).getTime() > Date.now();
      const choice = canDates
        ? `<div class="radio-row" role="radiogroup">
            <label class="radio ${!c.useDates ? "on" : ""}"><input type="radio" name="ps-mode" value="manual" data-field="mode" ${!c.useDates ? "checked" : ""}>${t.holidayUntilOff}</label>
            <label class="radio ${c.useDates ? "on" : ""}"><input type="radio" name="ps-mode" value="dates" data-field="mode" ${c.useDates ? "checked" : ""}>${t.holidayWithDates}</label>
          </div>`
        : "";
      const fields = c.useDates
        ? `<div class="date-grid">
            <label>${t.holidayStart}<input type="datetime-local" data-field="start" value="${esc(c.start)}"></label>
            <label>${t.holidayEnd}<input type="datetime-local" data-field="end" value="${esc(c.end)}" min="${esc(c.start)}"></label>
          </div>
          <p>${esc(t.holidayFuture)}</p>`
        : `<p>${esc(t.holidayOnManual)}</p>`;
      body = `<p>${esc(t.holidayOnText)}</p>${choice}${fields}${c.error ? `<p class="err" role="alert">${esc(c.error)}</p>` : ""}`;
      primary = c.useDates && startFuture ? t.holidaySave : t.holidayOnBtn;
    }
    return `
      <dialog class="modal" aria-labelledby="ps-dlg-title">
        <div class="modal-in">
          <h2 id="ps-dlg-title">${c.on ? t.holidayOnTitle : t.holidayOffTitle}</h2>
          ${body}
          <div class="modal-actions">
            <button class="btn" data-action="confirm-no">${t.cancel}</button>
            <button class="btn primary" data-action="confirm-yes">${primary}</button>
          </div>
        </div>
      </dialog>`;
  }

  _helpBtn(key, label) {
    const open = this._helpOpen.has(key);
    return `<button class="help-btn ${open ? "on" : ""}" data-action="help" data-key="${key}" aria-expanded="${open}" aria-label="${this._t.helpLabel} · ${label}">?</button>`;
  }

  _helpText(key, arg) {
    if (!this._helpOpen.has(key)) return "";
    const fn = this._t.help[key];
    return fn ? `<div class="help-text">${esc(fn(arg))}</div>` : "";
  }

  _settings() {
    const t = this._t;
    const aggr = num(this._state("aggressiveness")?.state);
    const aggrBtns = [0, 1, 2, 3, 4, 5]
      .map((n) => `<button class="seg-btn big-btn ${aggr === n ? "on accent" : ""}" data-action="aggr" data-value="${n}" ${aggr === null ? "disabled" : ""} aria-pressed="${aggr === n}" aria-label="${t.aggressiveness} ${n} · ${t.aggrNames[n]}">${n}</button>`)
      .join("");
    const label = (key, main, sub) => `
      <div class="lbl-wrap">
        <div class="lbl-line"><span class="lbl-main">${main}</span>${this._helpBtn(key, main)}</div>
        ${sub ? `<div class="small muted">${sub}</div>` : ""}
      </div>`;
    const sw = (key, main, sub) => {
      const st = this._state(key);
      if (!st) return "";
      const on = st.state === "on";
      return `<div class="set-item"><div class="set-row">
          ${label(key, main, sub)}
          <button class="switch ${on ? "on" : ""}" role="switch" ${["on", "off"].includes(st.state) ? "" : "disabled"} aria-checked="${on}" aria-label="${main}" data-action="toggle" data-key="${key}"><span></span></button>
        </div>${this._helpText(key)}</div>`;
    };
    const stepper = (key, main, sub, digits, unit = "") => {
      const st = this._state(key);
      if (!st) return "";
      const value = num(st.state);
      const min = num(st.attributes?.min);
      const max = num(st.attributes?.max);
      return `<div class="set-item"><div class="set-row">
          ${label(key, main, sub)}
          <div class="stepper">
            <button data-action="step" data-key="${key}" data-dir="-1" ${value === null || (min !== null && value <= min) ? "disabled" : ""} aria-label="${main} −">−</button>
            <span>${this._fmt(st.state, digits)}${unit}</span>
            <button data-action="step" data-key="${key}" data-dir="1" ${value === null || (max !== null && value >= max) ? "disabled" : ""} aria-label="${main} +">+</button>
          </div>
        </div>${this._helpText(key, num(st.state))}</div>`;
    };
    const advanced = stepper("house_inertia", t.ramp, t.rampSub, 1) + stepper("summer_threshold", t.summer, t.summerSub, 1, "°");
    return `
      <section class="card controls">
        <h2>${this._icon("tune-variant")}${t.daily}</h2>
        ${stepper("target_temperature", t.targetTemp, "", 1, "°")}
        ${this._state("aggressiveness") ? `
        <div class="set-block">
          <div class="row-head" style="margin-bottom:10px">
            <div class="lbl-line"><span class="lbl-main">${t.aggressiveness}</span>${this._helpBtn("aggressiveness", t.aggressiveness)}</div>
            <span class="small muted">${aggr !== null ? t.aggrNames[aggr] || "" : ""}</span>
          </div>
          <div class="segs full">${aggrBtns}</div>
          ${this._helpText("aggressiveness", aggr ?? 0)}
        </div>` : ""}
        ${sw("preheat", t.preheat, t.preheatSub)}
        ${sw("holiday", t.holiday, this._holidayPeriodText() || t.holidaySub)}
        ${advanced ? this._details("more-controls", t.moreControls, "", advanced) : ""}
      </section>`;
  }

  _icon(name) {
    return `<ha-icon icon="mdi:${name}" aria-hidden="true"></ha-icon>`;
  }

  _details(key, heading, preview, body, icon) {
    return `<details class="disclosure" data-section="${key}" ${this._expanded.has(key) ? "open" : ""}>
      <summary data-focus="${key}">${icon ? `<span class="section-icon">${this._icon(icon)}</span>` : ""}
        <span class="summary-copy"><strong>${heading}</strong>${preview ? `<small>${preview}</small>` : ""}</span>
        <span class="chevron" aria-hidden="true"></span>
      </summary><div class="details-body">${body}</div></details>`;
  }

  _stat(label, value) {
    return `<div class="stat-row"><span>${label}</span><b>${value}</b></div>`;
  }

  _temp(value) {
    return num(value) === null ? "–" : `${this._fmt(value)}°`;
  }

  _sourceIssue(coverage, id) {
    const code = coverage?.issues?.[id];
    const sv = this._t === TEXT.sv;
    return ({
      old: sv ? "Väntar på ny rapport" : "Waiting for a fresh report",
      time: sv ? "Ogiltig rapporttid" : "Invalid report time",
      invalid: sv ? "Ogiltig temperatur eller enhet" : "Invalid temperature or unit",
      missing: this._t.unavailable,
      restored: sv ? "Återläst värde" : "Restored value",
    })[code] || "";
  }

  _indoorReadings(a, sensors) {
    const active = a.temperature_sources?.indoor_active;
    const t = this._t;
    return `<ul class="indoor-readings">${sensors.map(({entity_id, weight, name}) => {
      const used = active?.includes(entity_id);
      const state = this._hass.states[entity_id];
      const reading = used ? num(state?.state) : null;
      const label = name || this._hass.states[entity_id]?.attributes?.friendly_name || entity_id;
      const formattedWeight = num(weight) === null ? "–" :
        Number(weight).toLocaleString(this._lang, {maximumSignificantDigits: 15});
      const issue = this._sourceIssue(a.temperature_sources, entity_id);
      const status = used ? t.unavailable : active ? t.standby : t.unconfirmed;
      const share = a.temperature_sources?.effective_weights?.[entity_id];
      const caption = used && share != null ? (this._t === TEXT.sv ? "Aktiv vikt " : "Active weight ") + this._fmt(100 * share, 1) + "%" : t.weight + " " + formattedWeight;
      return `<li><span>${esc(label)}</span><b>${this._temp(reading)}</b>
        <small>${issue || (caption + (reading === null ? " · " + status : ""))}</small></li>`;
    }).join("")}</ul>`;
  }

  _replacementTemperature(offset) {
    if (offset > 0 && offset < 0.05) return `&lt;${this._fmt(0.1)} °C`;
    return `${offset > 0 ? "+" : ""}${this._fmt(offset)} °C`;
  }

  _heroHeat(a, cfg) {
    const t = this._t;
    const activity = a.external_heat_source_activity;
    if (!activity) return "";
    const sources = cfg?.external_heat_sources ?? (a.external_heat_source ? [{
      id: a.external_heat_source, name: a.external_heat_source_name || a.external_heat_source,
    }] : []);
    if (!sources.length) return "";

    const extHealth = a.external_heat_sensor_health || {};
    const observed = sources.map(({id, name, kind}) => {
      // A combined appliance can report its room-temperature phase separately.
      const phases = [activity[id], activity[`${id}:temp`]];
      const phase = ["active", "afterheat", "idle"].find((value) => phases.includes(value)) || "unknown";
      return {id, name, kind, phase, label: extHealth[id] === "direction_unknown" ? t.extHealthLabels.direction_unknown : phase === "active" && kind === "fireplace" ? t.heroHeat.fire : t.sourcePhases[phase]};
    });
    const present = observed.filter(({phase}) => phase === "active" || phase === "afterheat");
    const unknown = observed.filter(
      ({id, phase}) =>
        phase === "unknown" &&
        extHealth[id] !== "ok" &&
        extHealth[`${id}:temp`] !== "ok",
    );
    const rows = [...present, ...unknown].map(({name, label}) =>
      `<li><strong>${esc(name)}</strong><span>${label}</span></li>`).join("");
    const enabled = a.heps_external_heat_control_enabled === true;
    if (!rows) {
      return `<div class="hero-heat idle">${this._icon("fire")}<span>${t.optExtHeat} · ${t.heroHeat.idle}</span></div>`;
    }
    const impact = enabled && present.some(s => !s.kind || s.kind === "fireplace")
      ? `<span>${t.heroHeat.pending}</span>`
      : `<span>${t.heroHeat.observe}</span>`;
    return `<div class="hero-heat${present.length ? " has-heat" : ""}">
      ${this._icon("fire")}
      <div>
        <h3>${t.optExtHeat}</h3>
        ${rows ? `<ul>${rows}</ul>` : `<p>${t.sourcePhases.idle}</p>`}
        <p class="heat-impact">${impact}</p>
      </div>
    </div>`;
  }

  _hero(ctrl, a, mode, cfg) {
    const receiver = a.ohmigo_resolution;
    const resolution = ["compatible","legacy"].includes(receiver?.status) && [0.1,0.5].includes(receiver.selected_step_c)
      ? `<small class="resolution">Ohmigo ${this._fmt(receiver.selected_step_c, 1)}°</small>` : "";
    const t = this._t;
    const sensors = cfg?.indoor || [];
    const weighted = sensors.length > 1 || a.temperature_sources?.indoor_configured > 1;
    const heading = weighted ? t.weightedIndoor : t.comfort;
    const indoor = num(a.indoor_temperature);
    const target = num(a.target_temperature);
    const difference = indoor === null || target === null ? null : Math.round((indoor - target) * 10) / 10;
    const comparison = difference === null ? "" : difference === 0 ? t.atTarget :
      `${this._fmt(Math.abs(difference))}° ${difference > 0 ? t.above : t.below}`;
    const modeLabel = Object.hasOwn(t.modes, mode) ? t.modes[mode] : t.unknownMode;
    const warning = ["safe_mode", "error"].includes(mode);
    const hue = MODE_COLOR[mode] || "var(--secondary-text-color)";
    const when = new Date(a.last_updated || NaN);
    const stamp = Number.isFinite(when.getTime()) ? `<time class="updated" datetime="${esc(when.toISOString())}" title="${t.recentDecision} · ${esc(when.toLocaleString(this._lang))}">${t.updated} ${when.toDateString() === new Date().toDateString() ? this._time(when) : esc(when.toLocaleDateString(this._lang))}</time>` : "";
    return `<section class="card hero${warning ? " warning" : ""}" aria-label="${heading}">
      <h2>${this._icon("home-thermometer-outline")}${heading}</h2>
      <div class="reading">
        <div class="temperature">${indoor === null ? "–" : this._fmt(indoor)}${indoor === null ? "" : `<span>°C</span>`}</div>
        <div class="target-reading"><small>${t.activeTarget}</small><strong>${this._temp(target)}</strong></div>
      </div>
      ${comparison ? `<div class="difference">${comparison}</div>` : ""}
      ${weighted && sensors.length ? this._indoorReadings(a, sensors) : ""}
      ${!warning && mode !== "unknown" ? this._heroHeat(a, cfg) : ""}
      <div class="decision">
        <div class="decision-line"><h3>${t.decision}</h3><span class="mode" style="--mode-color:${hue}"><i></i>${modeLabel}</span>${stamp}</div>
        <p>${this._explain(mode, a)}</p>
      </div>
      <dl class="hero-facts">
        <div><dt>${t.outdoor}</dt><dd>${this._temp(a.outdoor_temperature)}</dd></div>
        <div><dt>${t.signal}</dt><dd>${this._temp(num(a.fake_outdoor_temperature) ?? (mode !== "unknown" ? ctrl.state : null))}${resolution}${a.signal_limited ? `<small class="resolution">${t === TEXT.sv ? "Tak" : "Limit"} ${this._temp(a.signal_limit_c)}</small>` : ""}</dd></div>
        <div><dt>${t.priceNow}</dt><dd>${this._fmt(a.current_price, 2)} <small>${esc(a.current_price_unit)}</small></dd></div>
      </dl>
    </section>`;
  }

  _sources(a, cfg) {
    const t = this._t;
    const coverage = a.temperature_sources || {};
    const activeIndoor = Array.isArray(coverage.indoor_active) ? coverage.indoor_active : null;
    const configured = cfg?.indoor || [];
    const indoors = cfg ? configured : (activeIndoor || []).filter((id) => this._hass.states[id]).map((entity_id) => ({entity_id}));
    const inUse = indoors.filter(({entity_id}) => activeIndoor?.includes(entity_id)).length;
    const preview = activeIndoor && indoors.length ? `${inUse}/${indoors.length} ${t.usedIndoor}` : t.unconfirmed;
    const stateOf = (id) => this._hass.states[id];
    const sensor = (id, category, active, resolvedName, scale = 1) => {
      const state = stateOf(id);
      const name = resolvedName || state?.attributes?.friendly_name || id;
      let val = state?.state;
      const available = val != null && !["unknown", "unavailable", ""].includes(val);
      if (!available) val = t.unavailable;
      else if (val === "on" || val === "off") val = val === "on" ? t.yes : t.no;
      else {
        const number = Number(val) * scale;
        const value = Number.isFinite(number) && val.trim?.() !== "" ? this._fmt(number) : val;
        val = `${value} ${state?.attributes?.unit_of_measurement || ""}`.trim();
      }
      const issue = this._sourceIssue(coverage, id);
      const date = Date.parse(state?.attributes?.temperature_reported_at ?? state?.last_reported);
      const detail = issue && Number.isFinite(date) && coverage?.issues?.[id] === "old" ? " · " + new Date(date).toLocaleString(this._lang,{dateStyle:"short", timeStyle:"short"}) : "";
      return `<div class="source"><div><strong>${esc(name)}</strong><small>${esc(category)}${active === undefined ? "" : ` · ${active === null ? t.unconfirmed : active ? t.used : t.standby}`}${issue ? " · " + esc(issue + detail) : ""}</small></div><b>${esc(val)}</b></div>`;
    };
    const sources = indoors.map(({entity_id, weight, name}) => sensor(entity_id,
      indoors.length > 1 && num(weight) !== null ? `${t.indoor} · ${t.weight} ${Number(weight).toLocaleString(this._lang, {maximumSignificantDigits: 15})}` : t.indoor,
      activeIndoor ? activeIndoor.includes(entity_id) : null, name));
    const outdoor = cfg?.outdoor || (this._hass.states[coverage.outdoor_active] ? {primary: coverage.outdoor_active} : {});
    for (const [role, id] of Object.entries(outdoor)) {
      if (id) sources.push(sensor(id, `${t.outdoor} · ${role === "backup" ? t.backup : t.primary}`,
        Object.hasOwn(coverage, "outdoor_active") ? coverage.outdoor_active === id : null, cfg?.outdoor_names?.[role]));
    }
    for (const {slot, entity_id, name} of cfg?.zones || []) {
      const zone = a.extra_temperature_zones?.[slot];
      const details = [t.monitored];
      if (zone?.enabled) {
        const sv = t === TEXT.sv;
        if (num(zone.threshold) !== null) details.push(`${sv ? "Larmgräns" : "Alert limit"} ${this._temp(zone.threshold)}`);
        if (zone.events?.temperature) details.push(sv ? "Temperaturlarm" : "Low temperature");
        if (zone.events?.sensor_fault) details.push(sv ? "Givaren är otillgänglig" : "Sensor unavailable");
        if (zone.events?.heat_shortage) details.push(sv ? "Svag värmerespons" : "Weak heating response");
        if (zone.events?.forecast && num(zone.estimated_hours_to_threshold) !== null)
          details.push(`${sv ? "Kan nå gränsen inom" : "May reach the limit within"} ${this._fmt(zone.estimated_hours_to_threshold)} h`);
        const reported = Date.parse(zone.last_reported);
        if (Number.isFinite(reported)) details.push(`${sv ? "Senast rapporterad" : "Last reported"} ${new Date(reported).toLocaleString(this._lang)}`);
      }
      sources.push(sensor(entity_id, `${t.zone} ${slot} · ${details.join(" · ")}`, undefined, name));
    }
    const telemetry = Object.entries(cfg?.telemetry || {}).filter(([role, id]) => id && Object.hasOwn(t.telemetryLabels, role));
    const pumpRows = telemetry.map(([role, id]) => sensor(id, t.telemetryLabels[role], undefined, undefined, role === "balance" ? cfg.balance_scale : 1)).join("");
    const extHealth = a.external_heat_sensor_health || {};
    const extRows = (cfg?.external_heat_sources || []).map((src) => {
      const ents = src.entities || [];
      const kind = t.extHeatKinds?.[src.kind] || src.kind || "";
      return ents.map(({role, entity_id}) => {
        const tempKey = `${src.id}:temp`;
        const key = role === "temp_entity" && Object.hasOwn(extHealth, tempKey) ? tempKey : src.id;
        const phase = t.sourcePhases[a.external_heat_source_activity?.[key]];
        const basis = t.extBases[a.external_heat_source_basis?.[key]];
        const duration = num(a.external_heat_source_duration_minutes?.[key]);
        const typical = duration === null ? "" : `${t === TEXT.sv ? "Typisk varaktighet" : "Typical duration"} ${this._fmt(duration, 0)} min`;
        const status = t.extHealthLabels[extHealth[key]];
        const name = ents.length === 1 ? src.name : `${src.name} · ${stateOf(entity_id)?.attributes?.friendly_name || entity_id}`;
        return sensor(entity_id, [kind, phase, basis, typical, status].filter(Boolean).join(" · "), undefined, name);
      }).join("");
    }).join("");
    const body = (sources.length ? `<p class="small muted">${t.sourceIntro}</p>` + sources.join("") : `<p class="muted">${t.noSources}</p>`)
      + (indoors.length > 1 ? `<p class="small muted">${t.weightHelp}</p>` : "")
      + (extRows ? `<h3>${t.extHeatTitle}</h3>${extRows}` : "")
      + (pumpRows ? `<h3>${t.pumpInputs}</h3>${pumpRows}` : cfg ? `<p class="small muted">${t.noPumpSignals}</p>` : "");
    return this._details("sources", t.sensors, preview, body, "access-point");
  }

  _responseLearning(r, heps, sensors = []) {
    const tr = (sv, en) => this._lang.startsWith("sv") ? sv : en;
    const count = v => Math.max(0, Math.trunc(num(v) ?? 0));
    const label = q => q.qualified ? (q.reason === "ready_simple" ? tr("Tillförlitlig enkel prognos", "Reliable simple forecast") : tr("Kvalificerad", "Qualified"))
      : q.reason === "paused" ? tr("Pausad", "Paused")
      : q.reason === "reference" ? tr("Enkel uppskattning räcker", "Simple estimate sufficient")
      : count(q.verified) ? tr("Under utvärdering", "Under evaluation") : tr("Samlar underlag", "Collecting data");
    const why = {
      paused: tr("Väntar på ett sammanhängande förlopp utan kända störningar.", "Waiting for a continuous period without known disturbances."),
      evidence: tr("Väntar på fler oberoende prognosutfall.", "Waiting for more independent forecast outcomes."),
      weather: tr("Dagens temperaturer ligger utanför det prövade intervallet.", "Current temperatures are outside the verified range."),
      under: tr("Ett temperaturfall har underskattats eller en uppvärmning överskattats med mer än 0,1 °C. Fler träffsäkra prognoser behövs.", "A fall was underestimated or warming overestimated by more than 0.1 °C. More accurate forecasts are needed."),
      skill: tr("Prognosen behöver oftare slå antagandet att temperaturen står still.", "The forecast needs to beat an unchanged temperature more consistently."),
      reference: tr("En enkel jämförelse har lägre fel.", "A simple baseline has a smaller error."),
      ready_simple: tr("Prognosen klarar säkerhetskraven och slår oförändrad temperatur, i nivå med enkla referenser.", "The forecast passes the safety checks and beats an unchanged temperature, matching simple baselines."),
      ready: tr("Prognoserna har klarat jämförelsen vid liknande temperaturer.", "Forecasts passed the checks at similar temperatures."),
    };
    const methodLabel = {
      gradient: tr("Temperaturskillnad", "Gradient"),
      median: tr("Historisk median", "Historical median"),
      trend: tr("Trend", "Trend"),
      flat: tr("Oförändrad", "Flat"),
    };
    const stat = (sv,en,v,unit="",digits=0) => num(v) === null ? "" :
      this._stat(tr(sv,en), this._fmt(v,digits) + unit);
    const note = text => `<p class="small muted">${text}</p>`;
    const celsius = (sv,en,v) => stat(sv,en,v," °C",2);
    const time = (sv,en,v) => stat(sv,en,v," min");
    const group = (id,title,preview,body) => this._details("learn-"+id,title,preview,body);
    const pi = r.pi || {}, cooling = r.cooling || {}, restart = r.restart || {};
    const types = [pi, cooling, restart, r];
    const verified = types.reduce((n,q) => n + count(q.verified),0);
    const skills = types.filter(q => q.qualified).length;
    const pauseLabels = {
      external_heat: tr("Aktiv externvärme / eldning", "Active external heat / fire"),
      external_afterheat: tr("Eftervärme efter eldning", "Afterheat following fire"),
      external_heat_pending: tr("Inväntar ny externvärmeavläsning", "Waiting for fresh external heat reading"),
      solar_gain: tr("Stark solinstrålning", "Strong solar gain"),
      incomplete_indoor: tr("Ofullständigt innegivarunderlag", "Incomplete indoor sensor coverage"),
      control_mode: tr("Tillfälligt driftläge", "Temporary control mode"),
      sensor_invalid: tr("Ogiltig eller gammal givarsignal", "Invalid or stale sensor signal"),
      observer_error: tr("Observationsavbrott", "Observer interruption"),
      paused: tr("Känd störning", "Known disturbance"),
    };
    const samplingPaused = r.sampling_paused === true;
    const pauseReasonText = samplingPaused ? (pauseLabels[r.pause_reason] || pauseLabels.paused) : "";
    const preview = (verified ? verified + (verified === 1 ? tr(" prognos"," forecast") : tr(" prognoser"," forecasts")) : (samplingPaused ? tr("Pausad","Paused") : label(pi)))
      + " · " + skills + (skills === 1 ? tr(" kvalificerat område"," qualified area") : tr(" kvalificerade områden", " qualified areas"))
      + (samplingPaused ? tr(" · Insamling pausad", " · Sampling paused") : "")
      + tr(" · Passiv", " · Passive");
    const errors = q => celsius("Genomsnittligt absolut fel","Mean absolute error",q.mae)
      + celsius("Bästa enkla jämförelse, fel","Best simple baseline error",q.reference_mae);
    const track = (id,title,q,n,measured,help) => {
      let html = note(why[q.reason] || why.evidence);
      if (count(n)) html += stat("Uppmätta förlopp","Observed events",n) + measured;
      html += stat("Prövade prognoser","Forecasts checked",count(q.verified));
      if (count(q.verified)) {
        if (q.method && methodLabel[q.method])
          html += this._stat(tr("Använd prognosmetod","Forecast method used"), methodLabel[q.method]);
        html += errors(q);
        if (num(q.outside_min) !== null && num(q.outside_max) !== null)
          html += this._stat(tr("Utomhus vid prövning","Outdoor range tested"),
            this._fmt(q.outside_min,1) + tr(" till "," to ") + this._fmt(q.outside_max,1) + " °C");
      }
      if (id === "release" && r.control_benefit)
        html += this._stat(tr("Styrnytta styrkt","Control benefit proven"),
          r.control_benefit.proven ? tr("Ja","Yes") : tr("Nej (passiv)","No (passive)"));
      return group(id,title+" · "+label(q), "",html + note(help));
    };
    const change = v => celsius("Typisk förändring på en timme","Typical change in one hour",v);
    const checked = count(r.evaluated);
    let body = note(tr("PumpSteer följer temperaturerna utan att ändra värmen. Ett lägre prognosfel är bättre. Kvalificering visar träffsäkerhet, inte besparing.",
      "PumpSteer observes temperatures without adjusting heating. Lower errors are better. Qualification measures accuracy, not savings."));
    if (samplingPaused) {
      body += note(`<strong>${tr("Insamling pausad","Sampling paused")}:</strong> ${esc(pauseReasonText)}. ${tr("Tidigare verifierad kvalificering behålls.","Previously verified qualification is preserved.")}`);
    }
    body += track("pi",tr("Vanlig drift","Normal operation"),pi,r.pi_hours,change(r.pi_change),
      tr("Jämför hela timmar utan prisbroms. Även en enda innegivare räcker.", "Compares full hours without price braking. A single room sensor is enough."));
    const entries = Object.entries(r.rooms || {});
    if (entries.length) {
      let rooms = note(tr("Varje givare följs separat över vanlig drift, avsvalning, återstart, bromssläpp och byggnadströghet. Erfarenheterna bevaras vid omviktning. Bara den viktade temperaturen reglerar värmen.",
        "Each sensor is tracked separately across normal operation, cooling, restarts, brake releases, and thermal inertia. History is preserved across weight changes. Heating still uses the weighted temperature."));
      entries.forEach(([id, room], index) => {
        const name = sensors.find(s => s.entity_id === id)?.name || this._hass?.states?.[id]?.attributes?.friendly_name || id;
        const outcomes = q => q?.checked ? stat("Prövade rumsprognoser","Room forecasts checked",q.checked) + errors(q) : "";
        const area = (title, n, value, q) => count(n) || value ?
          "<h3>" + title + "</h3>" + stat("Förlopp","Events",n) + value + outcomes(q) : "";
        let detail = "";
        if (room.inertia && num(room.inertia.tau_hours) !== null) {
          detail += "<h3>" + tr("Termisk tröghet (viktoberoende)","Thermal inertia (weight-independent)") + "</h3>"
            + stat("Rummets tidskonstant (τ)","Room time constant (τ)",room.inertia.tau_hours," h",1)
            + stat("Rena avkylningar","Clean cooling sessions",room.inertia.sessions)
            + stat("Säkerhet","Confidence",room.inertia.confidence_percent," %",0);
        }
        const spreadEntries = Object.entries(room.fire_spread || {});
        if (spreadEntries.length) {
          detail += "<h3>" + tr("Värmespridning vid eldning","Fire heat spread") + "</h3>";
          spreadEntries.forEach(([sid, sp]) => {
            const labelSrc = esc(sp.source_name || sid);
            const parts = [];
            const eps = count(sp.episodes);
            const hasRise = num(sp.typical_rise_c) !== null;
            const measurable = !hasRise || num(sp.typical_rise_c) >= 0.15;
            const timingSuffix = s => num(s) !== null && num(s) > 0 && eps > 0 && num(s) < eps ? ` (${count(s)}/${eps})` : "";
            if (hasRise) parts.push("+" + this._fmt(sp.typical_rise_c, 1) + " °C");
            if (num(sp.onset_lag_min) !== null) parts.push(tr("fördröjning ", "lag ") + this._fmt(sp.onset_lag_min, 0) + " min" + timingSuffix(sp.onset_samples));
            else if (measurable) parts.push(tr("fördröjning: otillräckligt underlag", "lag: insufficient data"));
            if (num(sp.afterheat_half_life_min) !== null) parts.push(tr("eftervärme ½ ", "afterheat ½ ") + this._fmt(sp.afterheat_half_life_min, 0) + " min" + timingSuffix(sp.afterheat_samples));
            else if (!measurable && num(sp.onset_lag_min) === null) parts.push(tr("ingen mätbar påverkan", "no measurable impact"));
            else parts.push(tr("eftervärme: otillräckligt underlag", "afterheat: insufficient data"));
            if (eps) parts.push(eps + (eps === 1 ? tr(" eldning", " fire") : tr(" eldningar", " fires")));
            detail += this._stat(labelSrc, parts.join(" · ") || "–");
          });
        }
        detail += area(tr("Vanlig drift","Normal operation"),room.count,
          change(room.change) + celsius("Avvikelse från dåvarande mål","Difference from target at the time",room.offset),room.pi_eval);
        if (count(room.comparable)) detail += this._stat(tr("Under ekonomigränsen när snittet höll","Below the limit while the average held"),
          count(room.below) + " / " + count(room.comparable));
        detail += area(tr("Preliminär låg last (30 min)","Preliminary low load (30 min)"),room.low_30_count,change(room.cooling_30m),null)
          + area(tr("Låg last (60 min)","Low load (60 min)"),room.low_count,change(room.cooling_1h),room.cooling_eval)
          + area(tr("Efter återstart","After restart"),room.high_count,change(room.restart_1h)
            + time("Åter till rummets starttemp","Return to room start temp",room.restart_recovery_start_min)
            + time("Åter till börvärde","Return to target",room.restart_recovery_target_min),room.restart_eval)
          + area(tr("Efter prisbroms","After price braking"),room.release_count,
            celsius("Fall efter bromssläpp","Drop after brake release",room.release_drop)
            + time("Tid till lägsta temperatur","Time to minimum",room.release_bottom_min)
            + time("Åter till rummets starttemp","Return to room start temp",room.release_recovery_start_min ?? room.release_recovery_min)
            + time("Åter till börvärde","Return to target",room.release_recovery_target_min),room.release_eval);
        if (count(room.falls)) detail += this._stat(tr("Tillbaka till start efter fall","Back to start after a drop"),
          count(room.returns) + " / " + count(room.falls));
        if (num(room.bottom_vs_usual) !== null) detail += celsius("Minimum jämfört med rummets vanliga nivå","Minimum vs usual room level",room.bottom_vs_usual)
          + note(tr("Median efter bromssläpp, jämförd med rummets vanliga avvikelse från börvärdet. Ingen egen larmgräns.",
            "Median after release relative to the room’s usual offset from target. No separate alarm limit."));
        const inertiaHint = room.inertia && num(room.inertia.tau_hours) !== null
          ? " · τ " + this._fmt(room.inertia.tau_hours,1) + " h" : "";
        const summary = count(room.count) + tr(" hela timmar i vanlig drift"," full hours in normal operation") + inertiaHint;
        rooms += group("room-" + index,esc(name),summary,detail);
      });
      body += group("rooms",tr("Rum för rum","Room by room"),"",rooms+note(tr("Jämförelsen använder timslut då snittet låg på eller över ekonomigränsen. Återgångstider räknas från rummets minimum. Rumsprognoser räknas per förlopp, husets högst en gång per dygn och område.", "The comparison uses hour endpoints when the weighted average met the economic limit. Returns are timed from the room minimum. Room forecasts count each event, house forecasts at most one per day and category.")));
    }
    const bi = r.building_inertia;
    if (bi && num(bi.tau_learned_hours) !== null) {
      const biSessions = count(bi.sessions);
      const basisLabel = {
        verified_idle: tr("Verifierad vila","Verified idle"),
        commanded_brake: tr("Beordrad broms (utan pumptelemetri)","Commanded brake (no pump telemetry)"),
        legacy_weighted: tr("Äldre viktad historik","Legacy weighted history"),
      }[bi.basis] || tr("Okänd grund","Unknown basis");
      const cov = num(bi.rooms_total) ? `${count(bi.rooms_covered)} / ${count(bi.rooms_total)}` : null;
      const covNote = bi.full_coverage === false
        ? tr(" Otillräcklig rumstäckning – byggnadens sammanfattning speglar bara rummen med egna sessioner.", " Incomplete room coverage – building summary reflects only rooms with sessions.")
        : "";
      const tauSuffix = bi.valid ? " ✓" : (biSessions === 0 ? tr(" (startvärde)"," (default prior)") : (bi.basis === "legacy_weighted" ? tr(" (ärvd, 0 nya)"," (inherited, 0 new)") : tr(" (preliminär)"," (preliminary)")));
      body += group("inertia", tr("Byggnadens tröghet","Building inertia"),
        "τ " + this._fmt(bi.tau_learned_hours,1) + " h" + tauSuffix,
        stat("Tidskonstant (τ)","Time constant (τ)",bi.tau_learned_hours," h",1)
        + this._stat(tr("Underlag","Basis"), basisLabel)
        + this._stat(tr("Viktoberoende","Weight-independent"), bi.weight_independent ? tr("Ja","Yes") : tr("Nej (äldre import)","No (legacy import)"))
        + (cov ? this._stat(tr("Täckta rum","Rooms covered"), cov) : "")
        + stat("Sessioner (max per rum)","Sessions (max per room)",biSessions)
        + this._stat(tr("Kvalificerad tröghetsmodell","Qualified inertia model"), bi.valid ? tr("Ja","Yes") : tr("Nej","No"))
        + note(tr("Byggs av aktiva rums rena avkylningsperioder.", "Built from active rooms' clean cooling periods.") + covNote));
    }
    const cd = r.cooling_diag;
    if (count(r.low) || count(r.high)) {
      body += track("low",tr("Låg värmeproduktion","Low heat output"),cooling,r.low_full,change(r.low_60)+celsius("Förändring från minut 30 till 90","Change from minute 30 to 90",r.settled_60),
        tr("Tecken på låg last. Kvarvarande värme kan hålla temperaturen uppe.", "Low load inferred from pump data. Residual heat can keep the temperature up."));
      body += track("restart",tr("Naturlig återstart","Natural restart"),restart,r.high_full,change(r.high_60),
        tr("Första timmen efter ökad last. Pumpens elanvändning visar inte hur mycket värme huset har fått.", "First hour after load increases. Power draw alone cannot measure heat delivered."));
    } else body += note(tr("För låg last och återstart behövs sammanhängande underlag från effekt eller kompressorstatus.", "Tracking low load and restarts requires continuous power or compressor evidence."));
    if (cd && !count(r.low_full)) {
      const reasons = [];
      if (!cd.has_load_telemetry) reasons.push(tr("Ingen effekt- eller kompressorgivare rapporterar.", "No power or compressor sensor is reporting."));
      if (count(cd.meter_silent_steps)) reasons.push(tr("Effektmätaren har varit tyst eller motstridig ("+count(cd.meter_silent_steps)+" steg).", "Power meter was silent or inconsistent ("+count(cd.meter_silent_steps)+" steps)."));
      if (count(cd.low_short_events)) reasons.push(tr("Kortare låglastperioder än 60 min: "+count(cd.low_short_events)+" st.", "Low-load spells shorter than 60 min: "+count(cd.low_short_events)+"."));
      if (count(r.low_30)) reasons.push(tr("Preliminära 30-minutersförlopp registrerade: "+count(r.low_30)+" st.", "Preliminary 30-minute low-load spells recorded: "+count(r.low_30)+"."));
      if (count(cd.braking_low_steps)) reasons.push(tr("Låglast under prisbroms ("+count(cd.braking_low_steps)+" steg) följs i tröghetsmodellen i stället.", "Low load during braking ("+count(cd.braking_low_steps)+" steps) is tracked in the inertia model instead."));
      if (reasons.length) body += group("missing", tr("Vad som saknas och varför","What is missing and why"), tr("Låg last: 0 timmar","Low load: 0 hours"), note(reasons.join(" ")));
    }
    if (heps || count(r.releases))
      body += track("release",tr("Efter prisbroms","After price braking"),r,r.releases,
        celsius("Typiskt fall till minimum","Typical drop to minimum",r.drop)
        + time("Nedtrappning","Release ramp",r.ramp_min)
        + time("Tid till minimum vid fall","Time to minimum when falling",r.minimum_min)
        + stat("Underskattade fall","Underestimated drops",r.underestimated),
        tr("Följs från beslutet genom nedtrappningen och två timmar därefter. Senare fall följs i återhämtningen.", "From the decision through taper and two hours beyond. Later falls are tracked during recovery."));
    if (count(r.recovered) || count(r.unresolved)) {
      body += group("back",tr("Åter till börvärdet","Back to target"),"",
        stat("Observerade återgångar","Observed returns",r.recovered)
        + time("Median från senaste minimum till mål","Median from last minimum to target",r.recovery_min)
        + time("Från släppbeslut till mål","From release decision to target",r.return_min)
        + stat("Pågående","In progress",r.tracking)
        + stat("Avbrutna utan bekräftad återgång","Interrupted before confirmed return",Math.max(0,count(r.unresolved) - count(r.tracking)))
        + note(tr("Tiderna avser bekräftade återgångar. Långa avbrutna förlopp kan göra medianen för kort.", "Only confirmed returns are timed. Long interrupted periods can skew the median low.")));
    }
    const op = r.operation;
    if (op) {
      const kind = op.compressor ? tr("Kompressorstatus","Compressor status") : tr("Effektindikering","Power indication");
      body += group("runs",tr("Pumpdrift sedan start","Pump operation since startup"),"",
        celsius("Största steg i styrvärdet","Largest command step",op.max_step)
        + (count(op.starts) ? this._stat(kind,op.valve ? tr("Värmeläge","Heating mode") : tr("Varmvatten kan ingå","May include hot water"))
          + stat("Observerade starter","Observed starts",op.starts)
          + stat("Hela körningar","Complete runs",op.runs)
          + stat("Därav under 30 min","Of which under 30 min",op.short)
          + time("Genomsnittlig aktiv tid","Mean active time",op.mean_min)
          : note(tr("Inga säkra startövergångar ännu.","No confirmed transitions yet.")))
        + note(tr("Effektbaserade starter kräver två höga avläsningar. Endast tid med hög last ingår, inte förstart eller eftergång. Mätluckor bryter uppföljningen. Styrvärdet är inte en mottagarkvittens.",
          "Power-based starts require two high readings. Active time excludes lead-in and run-on. Gaps interrupt tracking. Commands do not confirm delivery.")));
    }
    if (heps) {
      const v = r.review;
      if (v) {
        const price = (sv,en,value) => stat(sv,en,value," "+esc(v.unit),3);
        const verdict = v.verdict === "pi" ? tr("Ordinarie reglering föreslagen","Standard control suggested")
          : v.verdict === "load" ? tr("Osäker flyttbar last","Uncertain shiftable load") : tr("Möjlig prisskillnad","Potential price advantage");
        body += group("review",tr("Passiv priskontroll","Passive price check"),verdict,
          note(tr("Senaste jämförbara broms sedan start. Alternativet räknades vid bromsstart och påverkar inte värmen.",
            "Last comparable brake since startup. The alternative was frozen at brake start and cannot affect heating."))
          + stat("Jämförda perioder","Periods compared",v.evaluated)
          + stat("Därav ordinarie reglering föreslagen","Standard control suggested",v.prefer_pi)
          + stat("Därav osäker last","Uncertain load",v.uncertain)
          + price("Planerat block, snitt","Planned block average",v.price)
          + price("HEPS valda återhämtning","HEPS recovery window",v.planned)
          + price("Direkt efter planerat slut","Immediately after scheduled end",v.expected)
          + time("Planerad jämförelsetid","Planned comparison window",v.minutes)
          + stat("Tidigare återhämtningar","Prior recoveries",v.prior)
          + time("Hög last under broms","High load while braking",v.active_min)
          + stat("Hög last efter broms","High load after braking",v.high_share," %")
          + time("Bromsslut mot plan (+ senare)","Brake end vs plan (+ later)",v.release_shift_min)
          + time("Faktisk uppföljningstid","Actual follow-up duration",v.follow_min)
          + (num(v.window_error) === null
            ? note(tr("Ofullständigt prisunderlag för det planerade tidsfönstret.","Incomplete prices for the scheduled window."))
            : price("Utfall samma tidsfönster, tidssnitt","Same window, time average",v.window_price)
              + price("Absolut prisfel, samma tidsfönster","Absolute price error, same window",v.window_error))
          + note(tr("Prisfelet gäller bara alternativets fasta period. Uppföljningstiden är inte en uppmätt återhämtningstid.",
            "Price error covers only the fixed alternative window. Follow-up duration is not measured recovery time."))
          + price("Efter faktisk broms, energiviktat","After actual braking, energy weighted",v.observed)
          + stat("El efter bromsen","Electricity after braking",v.recovery_kwh," kWh",2)
          + stat("Högsta eleffekt efteråt","Peak electrical input afterwards",v.peak_kw," kW",2)
          + note(num(v.observed) === null ? tr("Inget energiviktat pris kan beräknas.","No energy-weighted price available.")
            : tr("Uppskattat från effekt under uppföljningen. Inkluderar ordinarie behov. Lastandel visar tid, inte kapacitetsutnyttjande. Ingen uppmätt besparing.",
              "Estimated from power during follow-up. Includes normal demand. Load share measures time, not capacity utilization. No measured savings.")));
      }
      const p=r.period || {};
      let shadow = checked ? stat("Bedömda bromsperioder","Evaluated brake periods",checked)
        + stat("Samma beslut","Same decision", checked - count(r.earlier))
        + stat("Tidigare släpp föreslaget","Earlier releases suggested",r.earlier)
        + time("Föreslagen kortare bromstid","Proposed time reduction",r.proposed_min)
        : note(tr("Inga hela bromsperioder har kunnat jämföras ännu.", "No complete brake periods could be compared yet."));
      if (count(r.partial_brakes)) shadow += stat("Utan fullständigt beslutsunderlag","Without full decision coverage",r.partial_brakes);
      shadow += note(tr("Ett tidigare släpp föreslås vid risk för att nå komfortgränsen. Förslagen ändrar inga styrsignaler.", "An earlier release is suggested if the comfort limit is at risk. Suggestions never change heating commands."));
      body += group("shadow",tr("Skuggstyrning · 30 dygn","Shadow decisions · 30 days"),"",shadow);
      if (num(p.time) !== null) {
        const stamp = new Date(p.time*1000).toLocaleString(this._lang,{dateStyle:"short",timeStyle:"short"});
        body += group("period",tr("Senast följda bromssläpp","Last observed brake release"),esc(stamp),
          time("Föreslagen tidigareläggning","Suggested earlier release",p.earlier_min)
          + celsius("Prognos för fall","Predicted drop",p.expected) + celsius("Uppmätt fall i prognosperioden","Observed drop in forecast window",p.observed)
          + time("Nedtrappning","Ramp",p.ramp) + time("Från beslut till senaste minimum","Decision to last minimum",p.final_min)
          + celsius("Totalt observerat fall","Total observed drop",p.final_drop)
          + time("Från beslut till mål","Decision to target",p.returned)
          + time("Uppföljd tid från bromsstart","Time tracked from brake start",p.minutes)
          + time("Under ekonomisk komfortgräns","Below economic comfort limit",p.below_min)
          + time("Billigare tid efter bromsen","Cheaper time after braking",p.cheap_min)
          + stat("Uppskattad el från effekt","Electricity estimated from power",p.energy," kWh",2)
          + stat("Uppskattad kostnad","Estimated cost",p.cost," "+esc((p.unit||"").split("/")[0]),2)
          + note(tr("Billigare tid jämförs med medelpriset under bromsen. Kostnad kräver fullständiga effekt- och prisuppgifter och visar ingen besparing.",
            "Cheaper time is relative to the average price during braking. Cost needs full power and price coverage and does not measure savings.")));
      }
    }
    body += note(tr("Högst en prognos per dygn och typ räknas vid prövningen. Minst fem behövs.", "At most one forecast per day and type counts towards the check. At least five are needed."));
    return {preview,body};
  }

  _learning(a, cfg) {
    const t = this._t;
    const confidence = num(a.thermal_confidence_percent);
    const isHeps = (a.control_strategy ? a.control_strategy === "heps" : cfg?.control_strategy === "heps") || !!a.heps_reason;
    const preheatEnabled = a.heps_preheat_enabled ?? a.preheat_enabled ?? (this._state("preheat")?.state === "on");
    const preheatActive = a.heps_preheat_active === true || a.mode === "preheating";
    const preheatText = !preheatEnabled
      ? t.hepsPreheatOff
      : (preheatActive ? t.hepsPreheatActive : t.hepsPreheatStandby);
    const extOn = a.heps_external_heat_control_enabled ?? (cfg?.heps_external_heat_control_enabled === true);
    const stageKey = a.heps_thermal_stage || (a.heps_thermal_active ? "influencing" : (a.thermal_tau_valid ? "learning" : "observing"));
    const stageTxt = t.thermalStages?.[stageKey] || stageKey;
    const sv = this._lang.startsWith("sv");
    const comfortBand = isHeps && num(a.eco_floor_c) !== null && num(a.comfort_floor_c) !== null
      ? this._stat(sv ? "Komfortband (min / eko / mål / max)" : "Comfort band (min / eco / target / max)",
          `${this._temp(a.comfort_floor_c)} / ${this._temp(a.eco_floor_c)} / ${this._temp(a.target_temperature)} / ${this._temp(a.preheat_ceiling_c)}`)
      : "";
    const couplingTxt = a.heps_thermal_active
      ? t.thermalCouplingActive
      : t.thermalCouplingPassive;
    const extBasisKey = a.external_heat_source && a.external_heat_profile_basis;
    const extBasisTxt = extBasisKey ? (t.extBases?.[extBasisKey] || extBasisKey) : "";
    const extActiveTxt = a.external_heat_active || a.external_heat_afterheat
      ? this._stat(
          a.external_heat_active ? t.extHeatActive : t.extHeatAfterheat,
          `${esc(a.external_heat_source_name || a.external_heat_source || "–")}${num(a.external_heat_gain_c) > 0 ? ` (+${this._fmt(a.external_heat_gain_c, 1)} °C)` : ""}${extBasisTxt ? ` · ${esc(extBasisTxt)}` : ""}`
        )
      : (extBasisTxt ? this._stat(t.extBasisLabel, esc(extBasisTxt)) : "");
    const sessionsNum = num(a.thermal_clean_sessions);
    const tauSource = a.thermal_tau_source
      || (a.thermal_tau_valid ? "verified" : (sessionsNum === 0 ? "prior" : (sessionsNum > 0 ? "preliminary" : "prior")));
    const tauTag = (src) => ({
      verified: " ✓",
      preliminary: sv ? " (preliminär)" : " (preliminary)",
      legacy: sv ? " (ärvd, 0 nya perioder)" : " (inherited, 0 new sessions)",
      prior: sv ? " (startvärde)" : " (default prior)",
    }[src] || "");
    const tauSummaryVal = num(a.thermal_tau_hours ?? a.heps_tau_active_hours);
    const hepsBlock = isHeps
      ? `<h3>${t.hepsLabel}</h3><p class="small muted">${preheatText}</p><p class="small muted">${couplingTxt}</p>${comfortBand}${this._stat(t.thermalStageLabel, esc(stageTxt))}${tauSummaryVal !== null ? this._stat(t.thermalTau, `${this._fmt(tauSummaryVal, 1)} h${tauTag(tauSource)}`) : ""}${this._stat(t.optExtHeat, extOn ? t.optEnabled : t.optPassive)}${extActiveTxt}`
      : "";
    const strategy = isHeps ? t.hepsLabel : "Base";
    const quality = confidence === null ? t.waitingEvidence : `${t.confidence} ${this._fmt(confidence, 0)} %`;
    const response = this._responseLearning({...a.thermal_response,...a.response_detail}, isHeps,cfg?.indoor);
    const preview = a.thermal_response ? response.preview : `${strategy} · ${quality}`;
    return this._details("learning", t.model, preview,
      `${response.body}${this._details("learn-model",t.thermalModel,"",hepsBlock+`<p class="small muted">${t.thermalHelp}</p>
       ${this._stat(t.confidence, confidence !== null ? `${this._fmt(confidence, 0)} %` : "–")}
       ${this._stat(t.sessions, this._fmt(a.thermal_clean_sessions, 0))}`)}`, "chart-timeline-variant");
  }

  _technical(ctrl, a, mode) {
    const t = this._t;
    const time = Date.parse(a.last_updated);
    const updated = Number.isFinite(time) ? new Date(time).toLocaleString(this._lang, {dateStyle: "short", timeStyle: "short"}) : "–";
    const outdoor = num(a.outdoor_temperature);
    const signal = num(a.fake_outdoor_temperature) ?? (mode === "unknown" ? null : num(ctrl.state));
    const delta = (value) => `${value > 0 ? "+" : ""}${this._fmt(value, 2)} °C`;
    const isHeps = a.control_strategy === "heps" || !!a.heps_reason;
    const preheatEnabled = a.heps_preheat_enabled ?? a.preheat_enabled ?? (this._state("preheat")?.state === "on");
    const preheatActive = a.heps_preheat_active === true || mode === "preheating";
    const sv = this._lang.startsWith("sv");
    const tauVal = num(a.thermal_tau_hours ?? a.heps_tau_active_hours);
    const sessionsNum = num(a.thermal_clean_sessions);
    const tauSource = a.thermal_tau_source
      || (a.thermal_tau_valid ? "verified" : (sessionsNum === 0 ? "prior" : (sessionsNum > 0 ? "preliminary" : "prior")));
    const tauBadge = {
      verified: " ✓",
      preliminary: sv ? " (preliminär)" : " (preliminary)",
      legacy: sv ? " (ärvd, 0 nya perioder)" : " (inherited, 0 new sessions)",
      prior: sv ? " (startvärde)" : " (default prior)",
    }[tauSource] || "";
    const hepsStats = isHeps
      ? (num(a.heps_desired_strength) !== null ? this._stat(t.economicIntent, esc(this._hepsSignedStrength(a.heps_desired_strength))) : "")
        + (num(a.heps_applied_strength) !== null ? this._stat(t.appliedStrength, esc(this._hepsSignedStrength(a.heps_applied_strength))) : "")
        + this._stat(t.preheatStatus, esc(!preheatEnabled ? t.preheatStatusOff : (preheatActive ? t.preheatStatusActive : t.preheatStatusStandby)))
      : "";
    const body = this._stat(t.recentDecision, esc(updated)) + this._stat(t.status, esc(this._statusText(a) || "–"))
      + (outdoor !== null && signal !== null ? this._stat(t.temperatureDiff, delta(signal - outdoor)) : "")
      + (isHeps && tauVal !== null ? this._stat(t.thermalTau, `${this._fmt(tauVal, 1)} h${tauBadge}`) : "") + hepsStats;
    return this._details("technical", t.tech, "", body, "pulse");
  }

  _plan(a) {
    const t = this._t;
    const outlook = this._state("outlook");
    const priceCat = ["cheap", "normal", "expensive"].includes(a.price_category) ? t[a.price_category] : "";
    const isHeps = a.control_strategy === "heps" || !!a.heps_reason;
    const thresholds = isHeps
      ? (num(a.price_reference) !== null ? `${t.horizonRef} ${this._fmt(a.price_reference, 2)}` : "")
      : (num(a.p30) !== null && num(a.p80) !== null ? `${t.thresholds} · P30 ${this._fmt(a.p30, 2)} · P80 ${this._fmt(a.p80, 2)}` : "");
    const recFoot = isHeps && num(a.heps_recovery_price) !== null && a.heps_recovery_start && a.heps_recovery_end
      ? ` · ${t.recoveryWin} ${this._time(a.heps_recovery_start)}–${this._time(a.heps_recovery_end)} (${this._fmt(a.heps_recovery_price, 2)})`
      : "";
    const weather = outlook && !["unavailable", "unknown"].includes(outlook.state)
      && [outlook.attributes?.night_min_temp, outlook.attributes?.day_max_temp].some((v) => num(v) !== null)
      ? `<div class="weather"><span class="section-icon">${this._icon("weather-night")}</span><span><strong>${t.outlook}</strong>
      <small>${num(outlook.attributes?.night_min_temp) !== null ? t.nightMin + " " + this._temp(outlook.attributes.night_min_temp) : (t === TEXT.sv ? "Dagsmaximum" : "Day high") + " " + this._temp(outlook.attributes.day_max_temp)} · ${esc(t.outlookStates[outlook.state] || outlook.state)}</small></span></div>` : "";
    const planTime = Date.parse(a.price_plan_computed_at);
    const planMeta = Number.isFinite(planTime)
      ? ` · ${t.planComputed} ${this._time(planTime)}${a.price_plan_cached ? ` (${t.planCachedTag})` : ""}`
      : "";
    return `<section class="card plan"><div class="plan-head"><div><h2>${t.planTitle}</h2><span class="small muted">${t.next24}${planMeta}</span></div>${weather}</div>
      ${this._priceChart(a, this._state("preheat")?.state === "on")}
      ${thresholds ? `<div class="small muted plan-foot">${thresholds}${recFoot}${priceCat ? ` · ${t.now} ${priceCat.toLowerCase()}` : ""}</div>` : ""}
    </section>`;
  }

  // Use HA's admin-only Options Flow for both validation and persistence.
  // One complete section per save keeps other sections out of the request.
  _closeOptions() {
    const editor = this._editor;
    this._editor = null;
    if (editor?.path && !editor.saving) editor.hass.callApi("DELETE", editor.path).catch(() => {});
    this._lastSig = null;
    this._scheduleRender();
  }

  async _editOptions(group) {
    const hass = this._hass;
    const entry = this._entries?.[this._entryIndex];
    if (!entry || !hass.user?.is_admin || this._editor || !Object.hasOwn(this._t.groups, group)) return;
    this._saved = false;
    const editor = this._editor = {group, hass, id: entry.entry_id};
    this._lastSig = null;
    this._scheduleRender();
    try {
      const root = "config/config_entries/options/flow";
      const menu = await hass.callApi("POST", root, {handler: editor.id});
      if (!menu.flow_id || menu.handler !== editor.id || menu.type !== "menu") throw Error();
      editor.path = root + "/" + encodeURIComponent(menu.flow_id);
      if (this._editor !== editor) {
        await hass.callApi("DELETE", editor.path);
        return;
      }
      const advanced = group === "advanced_optimization";
      const step = advanced ? group : "basic_settings";
      const [form, labels, choices] = await Promise.all([
        hass.callApi("POST", editor.path, {next_step_id: step}),
        hass.callWS({type:"frontend/get_translations", language:this._t === TEXT.sv ? "sv" : "en", category:"options", integration:["pumpsteer"]}),
        hass.callWS({type:"frontend/get_translations", language:this._t === TEXT.sv ? "sv" : "en", category:"selector", integration:["pumpsteer"]}),
      ]);
      if (this._editor !== editor) return;
      if (form.type !== "form" || form.step_id !== step || form.flow_id !== menu.flow_id || form.handler !== editor.id) throw Error();
      const fields = advanced ? form.data_schema : form.data_schema.find(s => s.name === group)?.schema;
      const prefix = "component.pumpsteer.options.step." + step + (advanced ? "" : ".sections." + group);
      if (!fields?.length || !fields.every(f => f.selector && !Object.values(f.selector)[0]?.multiple &&
          ["select","number","boolean","text","entity"].includes(Object.keys(f.selector)[0]) && labels.resources[prefix+".data."+f.name])) throw Error();
      Object.assign(editor, {fields, prefix, labels:labels.resources, choices:choices.resources, advanced});
      this._lastSig = null;
      this._scheduleRender();
    } catch {
      if (this._editor !== editor) return;
      this._actionError = this._t.commandError;
      this._closeOptions();
    }
  }

  _optionField(editor, field) {
    const {name, selector, description} = field;
    const label = editor.labels[editor.prefix + ".data." + name];
    const help = editor.labels[editor.prefix + ".data_description." + name];
    const value = description?.suggested_value ?? field.default ?? "";
    const attr = `name="${esc(name)}" ${field.required ? "required" : ""}`;
    let control;
    if (selector.boolean) {
      control = `<input type="checkbox" ${attr} ${value === true ? "checked" : ""}>`;
    } else if (selector.select) {
      const options = selector.select.options.map(o => [o.value ?? o, o.label ?? editor.choices?.["component.pumpsteer.selector."+selector.select.translation_key+".options."+o] ?? o]);
      if (value !== "" && !options.some(([k]) => k === value)) options.push([value, value]);
      control = `<select ${attr}>${value === "" || !selector.select.translation_key ? '<option value="">–</option>' : ""}
        ${options.map(([k, v]) => `<option value="${esc(k)}" ${k === value ? "selected" : ""}>${esc(v)}</option>`).join("")}</select>`;
    } else if (selector.text?.multiline) {
      control = `<textarea rows="4" ${attr}>${esc(value)}</textarea>`;
    } else if (selector.number) {
      const n = selector.number;
      control = `<input type="number" step="${esc(n.step ?? "any")}" min="${esc(n.min)}" max="${esc(n.max)}" ${attr} value="${esc(value)}">`;
    } else {
      const domains = selector.entity?.domain;
      const list = domains ? Object.keys(this._hass.states).filter(id => {
        if (!domains.includes(id.split(".")[0])) return false;
        const kind = this._hass.states[id].attributes?.device_class;
        return !kind || !selector.entity.device_class || selector.entity.device_class.includes(kind);
      }) : [];
      control = `<input type="text" ${attr} value="${esc(value)}" ${domains ? `list="ids-${esc(name)}"` : ""}>
        ${domains ? `<datalist id="ids-${esc(name)}">${list.map(id => `<option value="${esc(id)}">${esc(this._hass.states[id].attributes?.friendly_name)}</option>`).join("")}</datalist>` : ""}`;
    }
    return `<label><strong>${esc(label)} ${esc(selector.number?.unit_of_measurement)}</strong>${control}
      ${help ? `<span class="muted small">${esc(help)}</span>` : ""}</label>`;
  }

  async _saveOptions() {
    const e = this._editor;
    if (!e?.fields || e.saving || !this._hass.user?.is_admin || e.id !== this._entries[this._entryIndex]?.entry_id) return;
    const form = this.shadowRoot.querySelector(".options-form");
    if (!form?.reportValidity()) return;
    const values = {};
    for (const f of e.fields) {
      const input = form.elements.namedItem(f.name);
      // Preserve untouched templates, aliases and optional defaults verbatim.
      if (input.dataset && !input.dataset.edited) {
        const original = f.description?.suggested_value ?? f.default;
        if (original != null) values[f.name] = original;
      } else if (f.selector.boolean) values[f.name] = input.checked;
      else if (input.value !== "") values[f.name] = f.selector.number ? input.valueAsNumber : input.value;
    }
    if (!window.confirm(this._t.apply)) return;
    e.saving = true;
    form.querySelector("fieldset").disabled = true;
    const alert = form.querySelector("[role=alert]");
    try {
      const result = await e.hass.callApi("POST", e.path, e.advanced ? values : {[e.group]:values});
      if (this._editor !== e) return;
      if (result.type === "create_entry") {
        e.path = null;
        this._saved = true;
        this._closeOptions();
        await this._loadEntities(true);
        return;
      }
      const code = result.errors?.base;
      if (!code || code === "settings_changed") {
        this._actionError = e.labels["component.pumpsteer.options.error." + code] || this._t.commandError;
        e.saving = false;
        this._closeOptions();
        return;
      }
      alert.textContent = e.labels["component.pumpsteer.options.error." + code] || this._t.commandError;
    } catch {
      // A lost conflict response may already have advanced the server snapshot.
      if (this._editor === e) {
        this._actionError = this._t.reloadOptions;
        e.saving = false;
        this._closeOptions();
      }
    } finally {
      e.saving = false;
      form.querySelector("fieldset").disabled = false;
    }
  }

  _liveState(key) {
    const st = this._state(key);
    return st?.attributes?.restored ? undefined : st?.state;
  }

  _liveControlSignature() {
    return LIVE_KEYS.map((key) => {
      const entityId = this._ids[key];
      return [
        entityId || "", this._liveState(key) || "",
        this._liveControlPending[key]?.phase || "",
        this._liveControlErrors[key] || "",
        this._liveControlConfirmed[key]?.state || "",
      ].join(":");
    }).join("|");
  }

  _resetLiveControls() {
    // Cancel UI-only timeouts; never send extra commands to physical outputs.
    for (const pending of Object.values(this._liveControlPending)) {
      if (pending.timer !== null) clearTimeout(pending.timer);
    }
    this._liveControlPending = {};
    this._liveControlErrors = {};
    this._liveControlConfirmed = {};
  }

  _completeLiveControl(key, pending, error = null) {
    if (this._liveControlPending[key] !== pending) return;
    if (pending.timer !== null) clearTimeout(pending.timer);
    delete this._liveControlPending[key];
    if (error) {
      this._liveControlErrors[key] = error;
      delete this._liveControlConfirmed[key];
    } else {
      delete this._liveControlErrors[key];
      this._liveControlConfirmed[key] = { entityId: pending.entityId, state: pending.target };
    }
    this._lastSig = null;
    this._scheduleRender();
  }

  _reconcileLiveControls() {
    // Show success only after Home Assistant reports the requested state.
    for (const key of LIVE_KEYS) {
      const pending = this._liveControlPending[key];
      if (pending && pending.entityId === this._ids[key] && this._liveState(key) === pending.target) {
        this._completeLiveControl(key, pending);
      }
      const confirmed = this._liveControlConfirmed[key];
      if (confirmed && (confirmed.entityId !== this._ids[key] || this._liveState(key) !== confirmed.state)) {
        delete this._liveControlConfirmed[key];
        this._lastSig = null;
      }
    }
  }

  async _toggleLiveControl(key) {
    if (!this._hass?.user?.is_admin) return;
    if (!LIVE_KEYS.includes(key)) return;
    if (this._liveControlPending[key]) return;
    const entityId = this._ids[key];
    const current = this._liveState(key);
    if (current !== "on" && current !== "off") return;
    if (key === "relay_guard" && current === "off" &&
      !window.confirm(this._t.sourceGuardConfirm)) return;
    const target = current === "on" ? "off" : "on";
    const pending = { entityId, target, phase: "sending", timer: null };
    this._liveControlPending[key] = pending;
    delete this._liveControlErrors[key];
    delete this._liveControlConfirmed[key];
    this._lastSig = null;
    this._scheduleRender();
    pending.timer = setTimeout(() => {
      this._reconcileLiveControls();
      if (this._liveControlPending[key] === pending) {
        this._completeLiveControl(key, pending, "timeout");
      }
    }, 12000);
    try {
      await this._hass.callService(
        "switch", target === "on" ? "turn_on" : "turn_off", { entity_id: entityId }
      );
      if (this._liveControlPending[key] !== pending) return;
      this._reconcileLiveControls();
      if (this._liveControlPending[key] !== pending) return;
      pending.phase = "waiting";
      this._lastSig = null;
      this._scheduleRender();
    } catch (err) {
      console.error("PumpSteer: live switch command failed", key, err);
      this._completeLiveControl(key, pending, "failed");
    }
  }

  _liveControls() {
    const t = this._t;
    if (!this._hass.user?.is_admin) return "";
    const content = LIVE_KEYS.map((key) => {
      const entityId = this._ids[key];
      const st = entityId && this._hass?.states?.[entityId];
      if (!st) return "";
      const state = this._liveState(key);
      const on = state === "on";
      const available = on || state === "off";
      const pending = this._liveControlPending[key];
      const error = this._liveControlErrors[key];
      const confirmed = this._liveControlConfirmed[key];
      const message = error === "failed" ? t.liveFailed
        : error === "timeout" ? t.liveTimedOut
        : pending?.phase === "sending" ? t.liveSending
        : pending?.phase === "waiting" ? t.liveWaiting
        : confirmed ? t.liveConfirmed
        : !available ? t.liveUnavailable : "";
      const status = pending ? "pending" : error ? "error" : confirmed ? "success" : "";
      const label = t.sourceLiveLabels[key] || key;
      return `<div class="live-control-row">
        <span class="live-control-name">${esc(label)}</span>
        <div class="live-control-side">
          <button type="button" class="live-toggle ${on ? "on" : "off"} ${pending ? "pending" : ""}"
                  role="switch" aria-label="${esc(label)}" aria-checked="${on}"
                  aria-busy="${!!pending}" data-action="live-switch" data-key="${key}"
                  ${available && !pending ? "" : "disabled"}>
            <span class="live-toggle-track" aria-hidden="true"><span class="live-toggle-thumb"></span></span>
            <strong>${esc(available ? on ? t.liveOn : t.liveOff : t.liveUnavailable)}</strong>
          </button>
          ${message ? `<span class="live-message ${status}" role="${error ? "alert" : "status"}">${pending ? '<span class="live-spinner" aria-hidden="true"></span>' : ""}${esc(message)}</span>` : ""}
        </div>
      </div>`;
    }).join("");
    return content
      ? `<section class="card"><h3>${esc(t.sourceControls)}</h3>
          <p class="small muted">${esc(t.sourceControlsHelp)}</p>${content}</section>`
      : "";
  }

  _configuration() {
    const t = this._t, e = this._editor;
    if (!e) return `<section class="card"><h2>${t.settings}</h2><p class="muted">${t.configHelp}</p>
      ${this._saved ? `<p role="status">${t.saved}</p>` : ""}
      <div class="option-groups">${Object.entries(t.groups).map(([k,label]) =>
        `<button class="btn" data-action="edit-options" data-value="${k}">${label}</button>`).join("")}</div></section>`;
    if (!e.fields) return `<section class="card" role="status">${t.loading}</section>`;
    return `<section class="card"><h2>${t.groups[e.group]}</h2><p class="muted">${t.configHelp}</p>
      <form class="options-form" autocomplete="off"><fieldset>
      <div class="option-grid">${e.fields.map(f => this._optionField(e,f)).join("")}</div>
      <p class="action-error" role="alert"></p>
      <div class="modal-actions"><button type="button" class="btn" data-action="cancel-options">${t.cancelEdit}</button>
      <button type="button" class="btn primary" data-action="save-options">${t.saveEdit}</button></div>
      </fieldset></form></section>`;
  }

  _diagnosticData(ctrl) {
    const a = ctrl?.attributes;
    if (!a || a.restored || ["unknown","unavailable"].includes(ctrl.state)) return {};
    // Never serialize free text, entity IDs, raw attributes, templates or service data.
    const keys = ["indoor_temperature","target_temperature","outdoor_temperature","fake_outdoor_temperature",
      "signal_limited","signal_limit_c","preheat_boost_c","heating_demand_c","pi_p_term","pi_i_term","price_offset_c","heps_applied_strength",
      "eco_floor_c","comfort_floor_c","active_comfort_floor_c","preheat_ceiling_c",
      "thermal_k","thermal_tau_hours","thermal_tau_prior_hours","thermal_clean_sessions","thermal_confidence_percent"];
    const data = Object.fromEntries(keys.filter(k => Number.isFinite(a[k])).map(k => [k,a[k]]));
    const r = a.ohmigo_resolution;
    if (["compatible","legacy","initializing","unavailable","metadata_lost","step","unit","bounds","range"].includes(r?.status)) {
      data.ohmigo_resolution = {
        status:r.status, selected_step_c:[0.1,0.5].includes(r.selected_step_c) ? r.selected_step_c : null,
        declared_step:Number.isFinite(r.declared_step) ? r.declared_step : null, physical_verified:false
      };
    }
    if (Object.hasOwn(this._t.modes,a.mode) && typeof a.mode === "string") data.mode = a.mode;
    if (["base","heps"].includes(a.control_strategy)) data.control_strategy = a.control_strategy;
    return data;
  }

  _ohmigoStatus(r) {
    const sv = this._t === TEXT.sv;
    const reasons = {
      initializing: sv ? "Väntar på första numeriska börvärdet" : "Waiting for the first numeric setpoint",
      compatible: sv ? "Kompatibel" : "Compatible",
      legacy: sv ? "Äldre mottagare utan deklarerat steg" : "Legacy receiver without a declared step",
      unavailable: sv ? "Mottagaren saknar giltigt aktuellt värde" : "No valid live receiver value",
      metadata_lost: sv ? "Tidigare deklarerat steg saknas" : "Previously declared step missing",
      step: sv ? "Steget stöds inte" : "Unsupported step",
      unit: sv ? "Enheten måste vara °C" : "Unit must be °C",
      bounds: sv ? "Ogiltigt intervall eller förskjutet steg" : "Invalid range or misaligned step",
      range: sv ? "Senaste börvärdet låg utanför intervallet" : "Last setpoint outside range"
    };
    if (!Object.hasOwn(reasons, r?.status)) return "";
    const blocked = !["compatible","legacy","initializing"].includes(r.status);
    return `${blocked ? (sv ? "Skrivning spärrad. " : "Write blocked. ") : ""}${reasons[r.status]}.`;
  }

  _ohmigoNotice(r) {
    if (!r || ["compatible","legacy"].includes(r.status)) return "";
    const text = this._ohmigoStatus(r);
    const hint = this._t === TEXT.sv ? "Se Diagnostik." : "See Diagnostics.";
    return text ? `<div class="action-error" role="${r.status === "initializing" ? "status" : "alert"}">Ohmigo · ${text} ${hint}</div>` : "";
  }

  _ohmigoCard(data) {
    const r = data.ohmigo_resolution;
    if (!r) return "";
    const sv = this._t === TEXT.sv;
    const number = v => v == null ? "–" : v.toLocaleString(this._lang,{maximumSignificantDigits:15});
    return `<section class="card ohmigo"><h2>Ohmigo · ${sv ? "Automatisk upplösning" : "Automatic resolution"}</h2>
      ${this._stat(sv ? "Deklarerat steg i HA" : "HA declared step",number(r.declared_step))}
      ${this._stat(sv ? "Valt styrsteg" : "Selected step",r.selected_step_c ? number(r.selected_step_c)+" °C" : "–")}
      <p>${this._ohmigoStatus(r)}</p>
      <p class="muted">${sv ? "Värmepumpens fysiska respons är inte verifierad." : "Physical heat pump response is unverified."}</p></section>`;
  }

  _diagnostics(ctrl) {
    const t = this._t, data = this._diagnosticData(ctrl);
    if (!Object.keys(data).length) return `<section class="card">${t.noDecision}</section>`;
    const a = ctrl.attributes;
    return `<section class="card"><h2>${t.debug}</h2><p class="muted">${t.debugHelp}</p>
      ${this._stat(t.computed,this._temp(data.fake_outdoor_temperature))}
      ${this._stat(t.comfort,this._temp(data.indoor_temperature))}${this._stat(t.activeTarget,this._temp(data.target_temperature))}
      ${this._stat(t.proportional,this._temp(data.pi_p_term))}${this._stat(t.integral,this._temp(data.pi_i_term))}
      ${this._stat(t.priceOffset,this._temp(data.price_offset_c))}
      ${this._stat(t.verified,esc(data.thermal_clean_sessions ?? "–"))}
      <button class="btn" data-action="download-debug">${t.download}</button></section>
      ${this._ohmigoCard(data)}
      <div class="technical">${this._technical(ctrl,a,data.mode || "unknown")}</div>`;
  }

  _downloadDebug() {
    const data = this._diagnosticData(this._state("control"));
    if (!Object.keys(data).length) return;
    const link = document.createElement("a");
    link.download = "pumpsteer-diagnostics.json";
    link.href = URL.createObjectURL(new Blob([JSON.stringify(data,null,2)], {type:"application/json"}));
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href),1000);
  }

  _render() {
    if (!this._hass) return;
    const t = this._t;
    const ctrl = this._state("control");
    if (this._view === "history" && ctrl) {
      this._loadStats();
      this._loadHistory();
    }
    // Update switches separately so a live report never replaces unsaved inputs.
    const liveSig = this._liveControlSignature();
    if (this._editor?.fields && this.shadowRoot.querySelector(".options-form")) {
      const host = this.shadowRoot.querySelector(".live-controls");
      if (host && liveSig !== this._liveSig) host.innerHTML = this._liveControls();
      this._liveSig = liveSig;
      return;
    }
    this._liveSig = liveSig;
    const sig = this._signature();
    if (sig === this._lastSig || (this._confirm && this.shadowRoot.querySelector(".modal"))) return;
    this._lastSig = sig;
    const active = this.shadowRoot.activeElement;
    const returnToHoliday = !!this.shadowRoot.querySelector(".modal") && !this._confirm;
    const focusKey = active && Array.from(active.attributes)
      .filter(({name}) => ["data-action", "data-key", "data-value", "data-dir", "data-focus"].includes(name))
      .map(({name, value}) => `[${name}="${CSS.escape(value)}"]`).join("");
    let body;
    if (this._view === "options" && this._hass.user?.is_admin && this._entries?.length) body = this._configuration() + `<div class="live-controls">${this._liveControls()}</div>`;
    else if (!ctrl && this._entityError) body = "";
    else if (!ctrl) body = `<section class="card muted" role="status">${this._entries === null ? t.loading : t.notFound}</section>`;
    else if (this._view === "debug") body = this._diagnostics(ctrl);
    else if (this._view === "history") body = this._historySection() + this._savingsSection();
    else {
      const attrs = ctrl.attributes || {};
      const reportedMode = attrs.status === "error" ? "error" : attrs.mode;
      const offline = attrs.restored || (num(ctrl.state) === null && !["safe_mode", "error"].includes(reportedMode));
      const a = offline ? {} : attrs;
      const mode = !offline && Object.hasOwn(t.modes, reportedMode) ? reportedMode : "unknown";
      const cfg = this._entries[this._entryIndex]?.sources;
      body = `<div class="overview-top">${this._hero(ctrl, a, mode, cfg)}${this._settings()}</div>
        ${this._ohmigoNotice(a.ohmigo_resolution)}
        ${this._plan(a)}
        <section class="insights">${this._sources(a, cfg)}${this._learning(a, cfg)}</section>`;
    }
    this.shadowRoot.innerHTML = `${this._style()}<div class="page">${this._header()}
      <main>${this._entityError ? `<div class="action-error" role="alert">${t.loadFailed} <button class="btn" data-action="retry">${t.retry}</button></div>` : ""}${this._actionError ? `<div role="alert" class="action-error">${esc(this._actionError)}</div>` : ""}${body}</main></div>`;
    if (this._confirm) {
      this._refreshDialog();
      this.shadowRoot.querySelector('.modal [data-action="confirm-no"]')?.focus();
    } else if (returnToHoliday) {
      this.shadowRoot.querySelector('[data-action="toggle"][data-key="holiday"]')?.focus({preventScroll:true});
    } else if (focusKey) {
      this.shadowRoot.querySelector(focusKey)?.focus({preventScroll:true});
    }
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) {
      menu.hass = this._hass;
      menu.narrow = this._narrow;
    }
  }

  _header() {
    const t = this._t;
    const entries = this._entries || [];
    const entry = entries[this._entryIndex];
    const entryTabs = entries.length > 1 ? `<div class="entry-tabs segs" role="group" aria-label="${t.entry}">${entries.map((e, i) =>
      `<button class="seg-btn ${i === this._entryIndex ? "on" : ""}" aria-pressed="${i === this._entryIndex}" data-action="entry" data-value="${i}">${esc(e.title)}</button>`).join("")}</div>` : "";
    const opts = this._hass.user?.is_admin ? `<a class="install" href="/config/integrations/integration/pumpsteer">${this._icon("cog-outline")}${t.installation}</a>` : "";
    return `<header><div class="masthead"><div class="title">${this._narrow ? "<ha-menu-button></ha-menu-button>" : ""}
      <span class="brand">${this._icon("heat-pump-outline")}</span><h1>${t.title}</h1>
      ${entries.length === 1 && entry?.title && entry.title !== t.title ? `<span class="entry-name">${esc(entry.title)}</span>` : ""}</div>${opts}</div>
      ${entryTabs}<nav aria-label="${t.navigation}">${[["overview", t.overview], ["history", t.historyTab], ["debug",t.debug], ...(this._hass.user?.is_admin ? [["options",t.settings]] : [])].map(([view, label]) =>
        `<button class="nav-btn" data-action="view" data-value="${view}" aria-current="${this._view === view ? "page" : "false"}">${label}</button>`).join("")}</nav></header>`;
  }

  _style() {
    return `<style>
      :host {
        display: block; min-height: 100%; color: var(--primary-text-color, #172a26);
        background: var(--primary-background-color, #f4f6f5);
        --ps-card: var(--ha-card-background, var(--card-background-color, #fff));
        --ps-track: var(--secondary-background-color, #edf1ef);
        --ps-border: var(--ha-card-border-color, var(--divider-color, #d4dad7));
        --ps-radius: var(--ha-card-border-radius, 16px);
        --ps-accent: var(--primary-color, #00796d);
        --ps-soft: color-mix(in srgb, var(--ps-accent) 8%, var(--ps-card));
        font: 400 15px/1.45 var(--ha-font-family-body, Roboto, system-ui, sans-serif);
        font-variant-numeric: tabular-nums;
      }
      * { box-sizing: border-box; }
      h1,h2,h3,p,dl,dd { margin: 0; }
      button,a { -webkit-tap-highlight-color: transparent; }
      button { font: inherit; color: inherit; cursor: pointer; }
      button:disabled { opacity: .5; cursor: default; }
      small,.small,.muted { font-size: 13px; }
      small,.muted,.cap,dt { color: var(--secondary-text-color, #52645e); }
      .page { max-width: 1180px; margin: 0 auto; padding: 0 clamp(14px, 3vw, 38px) 36px; }
      header { margin-bottom: 20px; }
      .masthead,.title,nav,.install,.decision-line,.plan-head,.weather { display:flex; align-items:center; }
      .masthead { min-height: 78px; justify-content:space-between; gap: 12px; }
      .title { gap:10px; min-width:0; flex-wrap:wrap; }
      .brand,.section-icon { display:grid; place-items:center; flex:none; background:var(--ps-soft); color:var(--ps-accent); }
      .brand { width:36px; height:36px; border-radius:10px; }
      .section-icon { width:38px; height:38px; border-radius:50%; }
      ha-icon { --mdc-icon-size: 20px; display:inline-flex; flex:none; }
      h1 { font-size:23px; font-weight:650; letter-spacing:-.035em; }
      .entry-name { color:var(--secondary-text-color); padding-left:10px; border-left:1px solid var(--ps-border); overflow-wrap:anywhere; }
      .install { gap:7px; color:inherit; font-size:14px; text-decoration:none; padding:8px 10px; border-radius:9px; min-height:44px; }
      .install:hover, .nav-btn:hover { background:var(--ps-soft); }
      .live-control-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 12px 0; border-top: 1px solid var(--divider-color); }
      .live-control-name { font-weight: 500; }
      .live-control-side { display: flex; flex-wrap: wrap; justify-content: flex-end; align-items: center; gap: 10px; }
      .live-toggle { display: inline-flex; align-items: center; justify-content: center; gap: 10px; min-width: 100px; min-height: 42px; padding: 6px 12px; border-radius: 999px; border: 1px solid var(--divider-color); background: var(--secondary-background-color); color: var(--primary-text-color); font: inherit; cursor: pointer; }
      .live-toggle.on { border-color: var(--success-color, #2e9b67); }
      .live-toggle:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 3px; }
      .live-toggle:disabled { opacity: .8; cursor: not-allowed; }
      .live-toggle-track { display: block; width: 40px; height: 22px; background: var(--disabled-color, #7d858d); border-radius: 999px; padding: 3px; transition: background .15s ease; flex: none; }
      .live-toggle-thumb { display: block; width: 16px; height: 16px; background: white; border-radius: 50%; transition: transform .15s ease; }
      .live-toggle.on .live-toggle-track { background: var(--success-color, #2e9b67); }
      .live-toggle.on .live-toggle-thumb { transform: translateX(18px); }
      .live-message { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; max-width: 330px; }
      .live-message.pending { color: var(--warning-color, #c99b25); }
      .live-message.error { color: var(--error-color, #d64b4b); }
      .live-message.success { color: var(--success-color, #2e9b67); }
      .live-spinner { display: inline-block; width: 12px; height: 12px; border: 2px solid currentColor; border-right-color: transparent; border-radius: 50%; animation: ps-live-spin .8s linear infinite; }
      @keyframes ps-live-spin { to { transform: rotate(360deg); } }
      .options-form fieldset { border:0; margin:0; padding:0; min-width:0; }
      .option-grid,.option-groups { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr)); gap:18px; margin:20px 0; }
      .option-grid label { display:grid; gap:7px; align-content:start; overflow-wrap:anywhere; }
      .option-grid input,.option-grid select,.option-grid textarea { width:100%; min-width:0; min-height:44px; border:1px solid var(--ps-border); border-radius:8px; padding:8px; background:var(--ps-card); color:inherit; font:inherit; }
      .option-grid input[type=checkbox] { width:24px; accent-color:var(--ps-accent); margin:0; }
      .option-grid .small { line-height:1.45; }
      .options-form [role=alert]:empty { display:none; }
      .option-groups button { text-align:left; height:auto; padding-block:14px; }
      nav { flex-wrap:wrap; gap:8px; border-bottom:1px solid var(--ps-border); }
      .nav-btn { min-height:44px; border:0; border-bottom:3px solid transparent; background:transparent; padding:7px 15px; color:var(--secondary-text-color); font-weight:600; }
      .nav-btn[aria-current=page] { border-color:var(--ps-accent); color:var(--primary-text-color); }
      .entry-tabs { margin-bottom:8px; }
      main { display:grid; gap:16px; min-width:0; }
      .overview-top { display:grid; grid-template-columns:minmax(0,1.36fr) minmax(310px,1fr); gap:16px; align-items:start; }
      .card,.insights,.technical { background:var(--ps-card); border:1px solid var(--ps-border); border-radius:var(--ps-radius); min-width:0; }
      .card { padding:clamp(16px,2.2vw,26px); }
      h2 { font-weight:620; font-size:19px; line-height:1.3; letter-spacing:-.018em; }
      h3 { font-size:14px; font-weight:600; }
      .hero h2,.controls h2 { display:flex; align-items:center; gap:9px; }
      .hero h2 ha-icon,.controls h2 ha-icon { color:var(--ps-accent); }
      .hero { background:linear-gradient(135deg,var(--ps-soft),var(--ps-card) 65%); display:flex; flex-direction:column; align-self:stretch; }
      .indoor-readings { list-style:none; margin:12px 0 0; padding:0; }
      .indoor-readings li { display:flex; flex-wrap:wrap; align-items:baseline; gap:4px 10px; padding:5px 0; border-top:1px solid var(--ps-border); font-size:14px; }
      .indoor-readings li span { flex:1 1 8em; overflow-wrap:anywhere; }
      .indoor-readings small { color:var(--secondary-text-color); }
      .reading { display:flex; flex-wrap:wrap; gap:12px 22px; align-items:center; margin-top:18px; }
      .temperature { font-size:clamp(56px,5.9vw,84px); line-height:1; letter-spacing:-.065em; font-weight:500; }
      .temperature span { font-size:.39em; font-weight:450; letter-spacing:-.055em; vertical-align:top; display:inline-block; margin:5px 0 0 3px; }
      .target-reading { border-left:1px solid var(--ps-border); padding-left:20px; display:grid; }
      .target-reading strong { font-size:24px; line-height:1.2; font-weight:550; }
      .difference { margin-top:5px; font-size:13px; color:var(--secondary-text-color); }
      .hero-heat { --heat-accent:var(--secondary-text-color); display:grid; grid-template-columns:20px minmax(0,1fr);
        gap:10px; align-items:start; margin-top:14px; padding:9px 11px; border-radius:9px;
        border:1px solid var(--ps-border); background:color-mix(in srgb,var(--heat-accent) 8%,var(--ps-card)); }
      .hero-heat.idle { align-items:center; font-size:13px; color:var(--heat-accent); padding:0; border:0; background:none; }
      .hero-facts .resolution { display:block; color:var(--secondary-text-color); }
      .hero-heat.has-heat { --heat-accent:var(--warning-color,#c8792e); }
      .hero-heat > ha-icon { color:var(--heat-accent); --mdc-icon-size:18px; }
      .hero-heat h3 { font-size:13px; margin:0 0 3px; }
      .hero-heat ul { list-style:none; margin:0; padding:0; }
      .hero-heat li, .heat-impact { display:flex; flex-wrap:wrap; column-gap:9px; overflow-wrap:anywhere; }
      .hero-heat li span, .hero-heat p { font-size:12px; color:var(--secondary-text-color); }
      .hero-heat p { margin:0; }
      .hero-heat .heat-impact { margin-top:4px; }
      .hero-heat.is-applied .heat-impact strong { color:var(--primary-text-color); }
      .decision { padding:16px 0; margin-top:auto; }
      .updated { margin-inline-start:auto; color:var(--secondary-text-color); font-size:12px; }
      .decision-line { gap:10px; flex-wrap:wrap; }
      .decision p { margin-top:7px; line-height:1.48; }
      .mode { display:inline-flex; align-items:center; gap:6px; background:color-mix(in srgb,var(--mode-color) 13%,var(--ps-card)); border-radius:999px; padding:3px 9px; font-size:12px; font-weight:650; }
      .mode i { width:8px; height:8px; border-radius:50%; background:var(--mode-color); }
      .hero.warning { border-color:color-mix(in srgb, var(--error-color,#d95555) 55%, var(--ps-border)); }
      .hero-facts { border-top:1px solid var(--ps-border); padding-top:13px; display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:10px; }
      .hero-facts dt { font-size:12px; }
      .hero-facts dd { font-size:21px; line-height:1.3; font-weight:560; overflow-wrap:anywhere; }
      .hero-facts dd small { font-weight:400; font-size:12px; white-space:normal; }
      .insights { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); align-items:start; }
      .insights > details+details { border-inline-start:1px solid var(--ps-border); }
      .disclosure { min-width:0; }
      .disclosure summary { display:flex; align-items:center; gap:12px; cursor:pointer; list-style:none; min-height:48px; padding:12px 18px; }
      summary::-webkit-details-marker { display:none; }
      .summary-copy { display:grid; min-width:0; gap:2px; }
      .summary-copy strong { font-size:15px; font-weight:600; }
      .chevron { margin-inline-start:auto; width:8px; height:8px; border:solid var(--secondary-text-color); border-width:0 1.5px 1.5px 0; transform:rotate(45deg); margin-inline-end:3px; flex:none; }
      details[open] > summary .chevron { transform:rotate(225deg); }
      .details-body { padding:0 18px 14px; }
      .details-body > .disclosure { border-top:1px solid var(--ps-border); }
      .details-body > .disclosure > summary { padding:7px 2px; min-height:40px; }
      .details-body > .disclosure > .details-body { padding:0 2px 12px; }
      .details-body > .disclosure .summary-copy strong { font-size:14px; }
      .details-body h3 { overflow-wrap:anywhere; margin:12px 0 5px; }
      .details-body p { margin:4px 0 10px; }
      .source { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:8px 0; border-top:1px solid var(--ps-border); }
      .source div { display:grid; overflow-wrap:anywhere; }
      .source strong,.source b { font-weight:550; font-size:14px; }
      .source b { flex:none; }
      .plan-head { justify-content:space-between; align-items:flex-start; flex-wrap:wrap; gap:10px; margin-bottom:16px; }
      .plan-head h2 { margin-bottom:2px; }
      .plan-foot { border-top:1px solid var(--ps-border); margin-top:12px; padding-top:10px; }
      .weather { gap:9px; }
      .weather small { display:block; }
      .weather strong { font-size:13px; font-weight:550; }
      .action-error { background:var(--ps-card); border-inline-start:3px solid var(--error-color,#c44); padding:10px; }
      .tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(125px,1fr)); gap:12px; }
      .tile .cap,.cap { font-size:13px; }
      .big { font-size:24px; font-weight:600; }
      .dot { width:8px; height:8px; border-radius:50%; }
      .chart { display: grid; gap: 1px; align-items: end; height: 130px; }
      .chart .bar { border-radius: 3px 3px 1px 1px; min-width: 0; }
      .labels, .planrow { display: grid; gap: 1px; }
      .labels { margin-top: 6px; }
      .lbl { font-size: 11px; color: var(--secondary-text-color); overflow: visible; white-space: nowrap; }
      .planrow .seg { height: 10px; border-radius: 2px; }
      .legend { display: flex; flex-wrap: wrap; gap: 14px; margin-top: 12px; font-size: 12px; color: var(--secondary-text-color); align-items: center; }
      .legend span { display: inline-flex; align-items: center; gap: 6px; }
      .legend i { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }
      .legend i.dash { width: 16px; height: 0; border-top: 2px dashed var(--primary-text-color); border-radius: 0; }
      .legend .sep { width: 1px; height: 12px; background: var(--divider-color); }
      .row-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 14px; }
      .row-head h2 { margin-bottom: 4px; }
      .segs { display: inline-flex; gap: 4px; background: var(--ps-track); padding: 4px; border-radius: 10px; flex-wrap: wrap; }
      .segs.full { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); width: 100%; }
      .seg-btn { border: none; background: transparent; color: var(--primary-text-color); font: inherit; font-size: 13px; font-weight: 600; min-width: 52px; min-height: 40px; border-radius: 7px; cursor: pointer; padding: 0 10px; }
      .seg-btn.on { background: var(--ps-card); }
      .seg-btn.on.accent { background: var(--primary-color); color: var(--text-primary-color, #fff); }
      .big-btn { height: 44px; font-size: 15px; min-width: 0; }
      .chart-wrap { position: relative; }
      .collecting { margin: 4px 0 10px; }
      .sv-chart { position: relative; margin-top: 30px; }
      .sv-axis-unit { position: absolute; top: -22px; left: 0; font-size: 11px; }
      .sv-bars { position: absolute; inset: 0; display: grid; gap: 3px; }
      .sb { position: relative; min-width: 0; max-width: 36px; width: 100%; justify-self: center; }
      .sb > div { position: absolute; left: 0; right: 0; border-radius: 3px; opacity: .9; }
      .sb:hover > div { opacity: 1; }
      .sv-labels { display: grid; gap: 3px; margin: 6px 0 0 40px; font-size: 11px; color: var(--secondary-text-color); text-align: center; white-space: nowrap; }
      .chart-wrap svg { position: absolute; inset: 0; width: 100%; height: 100%; overflow: visible; pointer-events: none; }
      .note { margin-top: 12px; }
      .set-block { margin-bottom: 8px; }
      .set-item { border-top: 1px solid var(--divider-color); }
      .set-row { display: flex; justify-content: space-between; align-items: center; gap: 12px; min-height: 56px; padding: 6px 0; }
      .lbl-line { display: flex; align-items: center; gap: 6px; }
      .help-btn { flex: none; width: 22px; height: 22px; border-radius: 50%; border: 1px solid var(--divider-color); background: transparent; color: var(--secondary-text-color); font: inherit; font-size: 12px; font-weight: 700; cursor: pointer; padding: 0; line-height: 1; position: relative; }
      .help-btn::after { content: ""; position: absolute; inset: -11px; }
      .help-btn.on { background: var(--primary-color); border-color: var(--primary-color); color: var(--text-primary-color, #fff); }
      .help-text { font-size: 13px; line-height: 1.5; color: var(--secondary-text-color); background: var(--ps-track); border-radius: 8px; padding: 10px 12px; margin: 0 0 10px; }
      .set-block .help-text { margin-top: 10px; }
      .lbl-main { font-size: 14px; font-weight: 500; }
      .switch { flex: none; width: 52px; height: 30px; border-radius: 999px; border: none; padding: 3px; cursor: pointer; display: flex; justify-content: flex-start; background: var(--ps-track); }
      .switch.on { justify-content: flex-end; background: var(--primary-color); }
      .switch span { width: 24px; height: 24px; border-radius: 50%; background: #fff; display: block; }
      .stepper { display: flex; align-items: center; gap: 6px; }
      .stepper button { width: 44px; height: 44px; border: none; border-radius: 10px; background: var(--ps-track); color: var(--primary-text-color); font-size: 20px; cursor: pointer; }
      .stepper span { min-width: 48px; text-align: center; font-weight: 600; }
      .stat-row { display: flex; justify-content: space-between; gap: 12px; padding: 9px 0; border-top: 1px solid var(--divider-color); font-size: 14px; }
      .stat-row b { flex: 0 0 auto; max-width: 48%; font-weight:550; color: var(--secondary-text-color); text-align: right; overflow-wrap: anywhere; }
      .chart .bar.now { opacity: 1; animation: ps-pulse 1.6s ease-in-out infinite; box-shadow: 0 0 0 2px var(--primary-text-color); }
      @keyframes ps-pulse { 0%, 100% { filter: brightness(1); } 50% { filter: brightness(1.6); } }
      @media (prefers-reduced-motion: reduce) { .chart .bar.now { animation: none; } }
      .nowline { position: absolute; top: -18px; bottom: 0; width: 0; border-left: 2px solid var(--primary-text-color); pointer-events: none; }
      .nowline span { position: absolute; top: 0; left: 4px; font-size: 11px; font-weight: 600; white-space: nowrap; background: var(--ps-card); padding: 0 4px; border-radius: 4px; }
      section.card > .chart-wrap { margin-top: 22px; }
      .hov { position: relative; touch-action: pan-y; }
      .lc { position: relative; margin-left: 40px; }
      .lc svg { position: absolute; inset: 0; width: 100%; height: 100%; overflow: visible; }
      .phase { position: absolute; top: 0; bottom: 0; }
      .hist-sum { display: flex; flex-wrap: wrap; gap: 8px 20px; font-size: 13px; color: var(--secondary-text-color); margin-bottom: 14px; }
      .hist-sum b { color: var(--primary-text-color); font-weight: 600; margin-left: 4px; }
      .hist-sum .dot { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 6px; vertical-align: -1px; }
      .gl { position: absolute; left: 0; right: 0; border-top: 1px solid var(--divider-color); }
      .gl.zero { border-top: 1px solid var(--secondary-text-color); }
      .gl span { position: absolute; right: calc(100% + 6px); top: -8px; font-size: 11px; color: var(--secondary-text-color); white-space: nowrap; }
      .legend.compact { margin: 8px 0 0 40px; gap: 12px; }
      .ticks { position: relative; height: 16px; margin: 6px 0 0 40px; }
      .ticks span { position: absolute; transform: translateX(-50%); font-size: 11px; color: var(--secondary-text-color); }
      .cursor { position: absolute; top: 0; bottom: 52px; width: 0; border-left: 1px dashed var(--primary-text-color); pointer-events: none; }
      .readout { position: absolute; top: 8px; z-index: 2; pointer-events: none; background: var(--ps-card); border: 1px solid var(--divider-color); border-radius: 8px; padding: 8px 10px; font-size: 12px; line-height: 1.5; box-shadow: 0 4px 16px rgba(0,0,0,.25); white-space: nowrap; }
      dialog.modal { background: var(--ps-card); color: var(--primary-text-color); border: 1px solid var(--divider-color); border-radius: var(--ps-radius); padding: 0; max-width: min(420px, calc(100vw - 32px)); width: 100%; box-shadow: 0 12px 40px rgba(0, 0, 0, .4); }
      dialog.modal::backdrop { background: rgba(0, 0, 0, .55); }
      .modal-in { padding: 22px; }
      .modal h2 { font-size: 18px; margin: 0 0 10px; }
      .modal p { margin: 0 0 10px; line-height: 1.5; color: var(--secondary-text-color); font-size: 14px; }
      .radio-row { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; background: var(--ps-track); padding: 4px; border-radius: 10px; margin: 6px 0 12px; }
      .radio { display: flex; align-items: center; justify-content: center; min-height: 40px; border-radius: 7px; font-size: 14px; font-weight: 600; cursor: pointer; text-align: center; padding: 0 8px; }
      .radio input { position: absolute; opacity: 0; pointer-events: none; }
      .radio.on { background: var(--ps-card); }
      .radio:focus-within { outline: 2px solid var(--primary-color); outline-offset: 1px; }
      .date-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; margin-bottom: 10px; }
      .date-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 13px; color: var(--secondary-text-color); }
      .date-grid input { min-height: 44px; border-radius: 8px; border: 1px solid var(--divider-color); background: var(--ps-track); color: var(--primary-text-color); font: inherit; padding: 0 10px; color-scheme: dark light; }
      .modal .err { color: #ef5350; }
      .modal-actions { display: flex; justify-content: flex-end; gap: 10px; margin-top: 16px; flex-wrap: wrap; }
      .btn { min-height: 44px; padding: 0 18px; border-radius: 10px; border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); font: inherit; font-weight: 600; cursor: pointer; }
      .btn.primary { background: var(--primary-color); border-color: var(--primary-color); color: var(--text-primary-color, #fff); }
      :is(button, a, summary, input, .hov):focus-visible { outline:2px solid var(--ps-accent); outline-offset:2px; }
      .controls h2 { margin-bottom:12px; }
      .controls .set-block { padding:8px 0 2px; border-top:1px solid var(--ps-border); }
      .controls .disclosure { border-top:1px solid var(--ps-border); }
      .controls .disclosure summary { padding:6px 2px; min-height:44px; }
      .controls .summary-copy strong { font-size:14px; }
      .controls .details-body { padding:0; }
      .set-row { min-height:52px; }
      .set-row .small { font-size:12px; }
      .switch::before { content:""; position:absolute; inset:-7px 0; }
      .switch { position:relative; border:1px solid color-mix(in srgb, var(--primary-text-color) 32%,var(--ps-track)); align-items:center; }
      .switch:not(.on) span { background:var(--secondary-text-color); }
      .btn:disabled,.stepper button:disabled,.seg-btn:disabled { opacity:.45; }
      @media (max-width:800px) {
        .overview-top { grid-template-columns:minmax(0,1fr); }
        .page { max-width:760px; } .temperature { font-size:64px; }
      }
      @media (max-width:590px) {
        .page { padding-inline:12px; } header { margin-bottom:12px; }
        .masthead { min-height:60px; } .title { gap:6px; }
        .entry-name { flex-basis:100%; border:0; padding:0; font-size:13px; }
        .brand { width:30px; height:30px; } h1 { font-size:21px; }
        .overview-top,main { gap:12px; } .insights { grid-template-columns:minmax(0,1fr); }
        .insights > details+details { border-inline-start:0; border-top:1px solid var(--ps-border); }
        .install { padding-inline:5px; } .temperature { font-size:58px; }
        .hero-facts dd { font-size:18px; } .weather { padding-top:2px; }
        .readout { white-space:normal; max-width:calc(100% - 30px); }
        .date-grid { grid-template-columns:minmax(0,1fr); }
        .stepper { gap:2px; } .stepper span { min-width:40px; }
        .stepper button { width:40px; } .legend { gap:6px 12px; }
      }
    </style>`;
  }
}

if (!customElements.get("pumpsteer-panel")) {
  customElements.define("pumpsteer-panel", PumpSteerPanel);
}
