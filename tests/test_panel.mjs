// Run with node --test tests/test_panel.mjs. The panel normally gets these primitives from HA.
import assert from "node:assert/strict";
import test from "node:test";

let Panel;
globalThis.HTMLElement = class {
  attachShadow() {
    this.shadowRoot = {innerHTML: "", addEventListener() {}, querySelector() { return null; }};
  }
  addEventListener() {}
};
globalThis.customElements = {get() {}, define(_name, ctor) { Panel = ctor; }};
await import("../custom_components/pumpsteer/frontend/pumpsteer-panel.js");

function panel(language = "en") {
  const p = new Panel();
  const service = [];
  const ids = {
    control: "sensor.control", savings: "sensor.savings", target_temperature: "number.target",
    aggressiveness: "number.level", house_inertia: "number.inertia", summer_threshold: "number.summer",
    holiday: "switch.holiday", preheat: "switch.preheat",
    holiday_start: "datetime.start", holiday_end: "datetime.end",
  };
  const states = {};
  for (const [key, id] of Object.entries(ids)) {
    const state = {
      control: "3", savings: "20", target_temperature: "21", aggressiveness: "3", house_inertia: "2",
      summer_threshold: "17", holiday: "off", preheat: "on", holiday_start: "unknown", holiday_end: "unknown",
    }[key];
    states[id] = {state, attributes: {}, last_updated: "2026-01-01T12:00:00Z"};
  }
  Object.assign(states[ids.control].attributes, {
    mode: "normal", indoor_temperature: 20.5, target_temperature: 21, outdoor_temperature: 4,
    fake_outdoor_temperature: 3, price_category: "normal", thermal_confidence_percent: 30,
  });
  p._scheduleRender = () => {};
  p._hass = {
    states, language, user: {is_admin: true},
    callService: async (...args) => { service.push(args); },
    callWS: async () => ({}),
  };
  p._entries = [{entry_id: "house", title: "House", entities: ids}];
  const click = async (action, data = {}) => p._onClick({composedPath: () => [{dataset: {action, ...data}}]});
  return {p, states, ids, service, click};
}

test("overview exposes the active target, current decision and native options without fetching Recorder data", () => {
  const {p, ids, states} = panel();
  const requested = [];
  p._hass.callWS = async (msg) => { requested.push(msg.type); return {}; };
  p._render();
  let html = p.shadowRoot.innerHTML;
  assert.match(html, /20\.5<span>°C/);
  assert.match(html, /Active target<\/small><strong>21\.0°/);
  assert.match(html, /0\.5° below target/);
  assert.match(html, /Control mode/);
  assert.match(html, /href="\/config\/integrations\/integration\/pumpsteer"/);
  assert.deepEqual(requested, []);
  p._view = "history";
  p._render();
  assert.deepEqual(requested.sort(), ["history/history_during_period", "recorder/statistics_during_period"]);
  assert.match(p.shadowRoot.innerHTML, /Estimated savings/);
  p._view = "overview";
  p._hass.user.is_admin = false;
  states[ids.control].attributes = {mode: "normal", restored: true};
  p._render();
  html = p.shadowRoot.innerHTML;
  assert.match(html, /Waiting for a current control decision/);
  assert.doesNotMatch(html, /href="\/config|class="card hero warning"|0\.0°/);
});

test("physical safety and unknown startup have distinct presentation in both languages", () => {
  for (const [language, warning, unknown] of [["en", "Safe mode", "Mode unknown"], ["sv", "Säkert läge", "Driftläge okänt"]]) {
    const {p, ids, states} = panel(language);
    const st = states[ids.control];
    st.state = "unavailable";
    st.attributes = {mode: "safe_mode", status: "<escaped>", receiver_state: "unverified"};
    p._render();
    assert.ok(p.shadowRoot.innerHTML.includes(warning));
    assert.match(p.shadowRoot.innerHTML, /class="card hero warning"/);
    assert.match(p.shadowRoot.innerHTML, /&lt;escaped&gt;/);
    st.attributes = {mode: "normal", indoor_temperature: 22};
    p._lastSig = null;
    p._render();
    assert.ok(p.shadowRoot.innerHTML.includes(unknown));
    assert.doesNotMatch(p.shadowRoot.innerHTML, /class="card hero warning"|22\.0<span>/);
  }
});

test("savings visibility affects only the selected installation's history card and statistics request", async () => {
  const {p, ids} = panel("sv");
  const calls = [];
  p._hass.callWS = async (msg) => { calls.push(msg.type); return {}; };
  const enabled = p._entries[0];
  const hidden = {...enabled, entry_id: "cabin", entities: {...ids, savings: null}};
  p._entries = [hidden, enabled];
  p._view = "history";
  p._render();
  assert.match(p.shadowRoot.innerHTML, /Komfort och styrning/);
  assert.doesNotMatch(p.shadowRoot.innerHTML, /Uppskattad besparing/);
  assert.deepEqual(calls, ["history/history_during_period"]);
  await Promise.resolve();
  p._entryIndex = 1;
  p._render();
  assert.match(p.shadowRoot.innerHTML, /Uppskattad besparing/);
  assert.ok(calls.includes("recorder/statistics_during_period"));
});

test("compressor, valve and safe-mode explanations use the panel language", () => {
  for (const [lang, compressor, valve, missing] of [
    ["sv", "Kompressor", "Växelventil", "Elprisunderlag saknas."],
    ["en", "Compressor", "Diverter valve", "Electricity price data is missing."],
  ]) {
    const {p, states, ids} = panel(lang);
    const telemetry = {compressor: "sensor.speed", valve: "binary_sensor.valve"};
    const html = p._sources({}, {telemetry});
    assert.ok(html.includes(compressor) && html.includes(valve));
    states[ids.control].attributes = {mode: "safe_mode", status: "safe_mode: No price data from today='sensor.price'", safe_mode_reason: "missing_prices"};
    p._render();
    assert.ok(p.shadowRoot.innerHTML.includes(missing));
    assert.doesNotMatch(p.shadowRoot.innerHTML, /safe_mode: No price data/);
    states[ids.control].state = "unavailable";
    states[ids.control].attributes = {status: "error"};
    p._lastSig = null;
    p._render();
    assert.match(p.shadowRoot.innerHTML, /class="card hero warning"/);
    assert.ok(p.shadowRoot.innerHTML.includes(p._t.modes.error));
  }
});

test("source disclosure reports the selected indoor mix, reserve, missing sensors and telemetry", () => {
  const {p, states} = panel();
  Object.assign(states, {
    "sensor.room": {state: "20.25", attributes: {friendly_name: "<Room>", unit_of_measurement: "°C"}},
    "sensor.reserve": {state: "4", attributes: {friendly_name: "Reserve", unit_of_measurement: "°C"}},
  });
  const cfg = {indoor: [{entity_id: "sensor.room", weight: 0.01}, {entity_id: "sensor.missing", weight: 2.5}],
    outdoor: {primary: "sensor.missing_outdoor", backup: "sensor.reserve"}, telemetry: {supply: "sensor.supply"}};
  const a = {temperature_sources: {indoor_active: ["sensor.room", "sensor.hidden_private"], outdoor_active: "sensor.reserve"}};
  const html = p._sources(a, cfg);
  assert.match(html, /1\/2 indoor sensors in use/);
  assert.match(html, /&lt;Room&gt;/);
  assert.match(html, /Weight 0\.01 · In use/);
  assert.match(html, /remaining sensors share/);
  assert.match(html, /Backup · In use/);
  assert.match(html, /Not in use<\/small><\/div><b>Unavailable/);
  assert.match(html, /Heat pump signals/);
  assert.doesNotMatch(html, /sensor.hidden_private/);
  assert.doesNotMatch(p._sources(a, {indoor: [], outdoor: {}}), /sensor.room|sensor.hidden_private|sensor.reserve/);
  assert.doesNotMatch(p._sources(a), /sensor.hidden_private/);
  assert.match(p._sources({}, cfg), /Selection unknown/);
  assert.match(p._sources({temperature_sources: {outdoor_active: "sensor.missing_outdoor"}}, cfg), /Backup · Not in use<\/small><\/div><b>4.0 °C/);
});

test("slot names take precedence even when unavailable and zones stay outside the control mix", () => {
  for (const [language, mix, zone] of [["sv", "1/1 innegivare används", "Zon 4 · Endast övervakning"],
    ["en", "1/1 indoor sensors in use", "Zone 4 · Monitoring only"]]) {
    const {p, states} = panel(language);
    const cfg = {
      indoor: [{entity_id: "sensor.room", weight: 1, name: "Dining <Room>"}],
      outdoor: {primary: "sensor.out", backup: "sensor.reserve"},
      outdoor_names: {primary: "North wall", backup: "Garden & shed"},
      zones: [{slot: 4, entity_id: "sensor.cellar", name: "Cellar <East>"}],
    };
    p._entries[0].sources = cfg;
    for (const id of ["sensor.room", "sensor.out", "sensor.cellar"]) {
      states[id] = {state: "19", attributes: {friendly_name: "Old HA name"}, last_updated: "t1"};
    }
    const a = {temperature_sources: {indoor_active: ["sensor.room", "sensor.cellar"], outdoor_active: "sensor.out"}};
    const html = p._sources(a, cfg);
    for (const text of [mix, zone, "Dining &lt;Room&gt;", "North wall", "Garden &amp; shed", "Cellar &lt;East&gt;"]) {
      assert.ok(html.includes(text), text);
    }
    assert.ok(html.includes(zone + "</small>"));
    assert.doesNotMatch(html, /Old HA name|sensor.reserve|<Room>|<East>/);
    const signature = p._signature();
    states["sensor.cellar"].last_updated = "t2";
    assert.notEqual(p._signature(), signature);
  }
});

test("thermal confidence remains visible and retired attributes are ignored", () => {
  const {p} = panel();
  const a = {thermal_confidence_percent: 50, thermal_validated_sessions: 2,
    adaptive_learning: {recoveries: 3, pi_hours: 13, pi_change_c_per_hour: -0.2, recovery_shortfall_pct: 40}};
  const html = p._learning(a, {adaptive_enabled: true});
  for (const text of ["Model quality score", "50 %"]) {
    assert.ok(html.includes(text), text);
  }
  assert.doesNotMatch(html, /PI hours|recoveries|Adaptive control/);
  assert.match(p._learning({}, {adaptive_enabled: true}), /Waiting for learning data/);
  assert.doesNotMatch(p._learning({}, {}), /0 %|0 PI hours/);
});

test("Johan's helper actions, contextual help and holiday confirmations stay on native HA services", async () => {
  const {p, states, ids, click, service} = panel("sv");
  const settings = p._settings();
  for (const key of ["aggressiveness", "target_temperature", "preheat", "holiday", "house_inertia", "summer_threshold"]) {
    assert.ok(settings.includes('data-action="help" data-key="' + key + '"'));
  }
  await click("aggr", {value: "2"});
  await click("step", {key: "target_temperature", dir: "1"});
  await click("toggle", {key: "preheat"});
  assert.deepEqual(service, [
    ["number", "set_value", {entity_id: ids.aggressiveness, value: 2}],
    ["number", "set_value", {entity_id: ids.target_temperature, value: 21.5}],
    ["switch", "toggle", {entity_id: ids.preheat}],
  ]);
  states[ids.target_temperature].state = "unavailable";
  await click("step", {key: "target_temperature", dir: "1"});
  assert.equal(service.length, 3);
  states[ids.preheat].state = "unavailable";
  await click("toggle", {key: "preheat"});
  assert.equal(service.length, 3);
  await click("toggle", {key: "holiday"});
  assert.equal(service.length, 3);
  assert.match(p._confirmDialog(), /Slå på semesterläge/);
  await click("confirm-no");
  assert.equal(service.length, 3);
  await click("toggle", {key: "holiday"});
  await click("confirm-yes");
  assert.deepEqual(service.at(-1), ["switch", "turn_on", {entity_id: ids.holiday}]);
  const start = new Date(Date.now() + 86400000);
  const end = new Date(Date.now() + 2 * 86400000);
  p._confirm = {on: true, useDates: true, start: start.toISOString(), end: end.toISOString()};
  await p._confirmHoliday();
  assert.deepEqual(service.slice(-2), [
    ["datetime", "set_value", {entity_id: ids.holiday_start, datetime: start.toISOString()}],
    ["datetime", "set_value", {entity_id: ids.holiday_end, datetime: end.toISOString()}],
  ]);
  await click("help", {key: "aggressiveness"});
  assert.match(p._settings(), /nivå 3/);
});

test("ignores recorder results for a previous installation and range", async () => {
  const {p} = panel();
  let resolve;
  p._hass.callWS = () => new Promise((done) => { resolve = done; });
  const history = p._loadHistory();
  p._entries[0].entities.control = "sensor.other";
  resolve({"sensor.control": [{s: "9", lu: Date.now() / 1000, a: {mode: "normal"}}]});
  await history;
  assert.equal(p._hist, null);
  assert.equal(p._histKey, null);
  const stats = p._loadStats();
  p._range = 7;
  resolve({"sensor.savings": [{start: Date.now(), change: 999}]});
  await stats;
  assert.equal(p._stats, null);
  assert.equal(p._statsKey, null);
});

test("entity refresh preserves the selected installation, closes a stale confirmation, and retries WS errors", async () => {
  const {p, ids} = panel();
  const house = p._entries[0];
  const cabin = {entry_id: "cabin", title: "Cabin", entities: {...ids, holiday: "switch.cabin"}};
  p._hass.callWS = async () => [cabin, house];
  await p._loadEntities();
  assert.equal(p._entryIndex, 1);
  p._confirm = {key: "holiday"};
  p._hass.callWS = async () => [cabin];
  await p._loadEntities();
  assert.equal(p._entryIndex, 0);
  assert.equal(p._confirm, null);
  const orig = console.error;
  try {
    console.error = () => {};
    p._hass.callWS = async () => { throw Error("offline"); };
    await p._loadEntities();
    p._render();
    assert.match(p.shadowRoot.innerHTML, /data-action="retry"/);
    p._hass.callWS = async () => [cabin];
    await p._loadEntities();
    p._render();
    assert.doesNotMatch(p.shadowRoot.innerHTML, /data-action="retry"/);
  } finally {
    console.error = orig;
  }
});

test("running a refresh twice coalesces the call and ignores results from a disconnected session", async () => {
  const {p} = panel();
  const resolvers = [];
  p._hass.callWS = () => new Promise((resolve) => resolvers.push(resolve));
  const first = p._loadEntities();
  await p._loadEntities();
  assert.equal(resolvers.length, 1);
  p._hass.connection = {};
  const second = p._loadEntities();
  const expected = [{entry_id: "current", title: "Current", entities: {}}];
  resolvers[1](expected);
  await second;
  resolvers[0]([{entry_id: "old", title: "Old", entities: {}}]);
  await first;
  assert.deepEqual(p._entries, expected);
});

test("registry changes refresh rendered names without a state change, including during an active request", async () => {
  const {p} = panel();
  p.isConnected = true;
  const resolvers = [];
  p._hass.callWS = () => new Promise((resolve) => resolvers.push(resolve));
  const result = (name) => [{...p._entries[0], sources: {zones: [{slot: 1, entity_id: "sensor.cellar", name}]}}];
  p.hass = {...p.hass, areas: {}};
  p.hass = {...p.hass, devices: {}};
  p.hass = {...p.hass, entities: {}};
  assert.equal(resolvers.length, 1);
  resolvers[0](result("Former name"));
  await Promise.resolve();
  assert.equal(resolvers.length, 2);
  resolvers[1](result("New area name"));
  await Promise.resolve();
  p._render();
  assert.match(p.shadowRoot.innerHTML, /New area name/);
  assert.doesNotMatch(p.shadowRoot.innerHTML, /Former name/);
  p.hass = {...p.hass, states: {...p.hass.states}};
  assert.equal(resolvers.length, 2);
});

test("holiday dates are cleared on exit and invalid or stale confirmations cannot send a service", async () => {
  const {p, ids, states, click, service} = panel();
  states[ids.holiday].state = "on";
  states[ids.holiday_start].state = "2040-01-01T10:00:00Z";
  states[ids.holiday_end].state = "2040-01-02T10:00:00Z";
  await click("toggle", {key: "holiday"});
  assert.match(p._confirmDialog(), /holiday dates are cleared/);
  await click("confirm-yes");
  assert.deepEqual(service, [
    ["switch", "turn_off", {entity_id: ids.holiday}],
    ["datetime", "set_value", {entity_id: ids.holiday_start, datetime: "1970-01-01T00:00:00+00:00"}],
    ["datetime", "set_value", {entity_id: ids.holiday_end, datetime: "1970-01-01T00:00:00+00:00"}],
  ]);
  states[ids.holiday].state = "off";
  await click("toggle", {key: "holiday"});
  p._confirm.end = p._confirm.start;
  await click("confirm-yes");
  assert.equal(p._confirm.error, p._t.errEnd);
  assert.equal(service.length, 3);
  states[ids.holiday].state = "unavailable";
  await click("confirm-yes");
  assert.equal(service.length, 3);
  assert.equal(p._confirm, null);
});

test("a missing forecast or empty comparison cannot announce an all-clear or imply a zero price", () => {
  const {p, states, ids} = panel("sv");
  ids.outlook = "sensor.weather";
  states[ids.outlook] = {state: "idle", attributes: {night_min_temp: null, day_max_temp: null}};
  assert.doesNotMatch(p._plan({}), /Ingen särskild åtgärd|Natt min/);
  states[ids.outlook].attributes.night_min_temp = -4.5;
  assert.match(p._plan({}), /Natt min −?[-\d,]+°/);
  const reason = p._explain("braking", {current_price: 0.92, current_price_unit: "SEK/kWh", comfort_floor_c: 20});
  assert.match(reason, /0,92 SEK\/kWh/);
  assert.match(reason, /gräns för dyr el/);
  assert.doesNotMatch(reason, /P80|lägger till/);
  const snapshot = {price_offset_c: 2.1, outdoor_temperature: -4.2, fake_outdoor_temperature: -2.3};
  assert.match(p._explain("braking", snapshot), /Prisbromsen lägger till 2,1 °C/);
});

test("weighted overview uses the controller result and marks excluded sensors", () => {
  const {p, states, ids} = panel();
  const ctrl = states[ids.control];
  const a = ctrl.attributes;
  const cfg = {indoor: [
    {entity_id: "sensor.room", name: "Living room", weight: 3},
    {entity_id: "sensor.hall", name: "Hall", weight: 1},
  ]};
  states["sensor.room"] = {state: "21", attributes: {}};
  states["sensor.hall"] = {state: "19", attributes: {}};
  assert.doesNotMatch(p._hero(ctrl, a, "normal", {indoor: cfg.indoor.slice(0, 1)}), /Weighted indoor|indoor-readings/);
  a.temperature_sources = {indoor_configured: 2, indoor_active: ["sensor.room", "sensor.hall"]};
  assert.match(p._explain("normal", {...a,signal_limited:true,signal_limit_c:15,price_offset_c:0}), /No additional price adjustment/);
  assert.match(p._hero(ctrl, {...a,signal_limited:true,signal_limit_c:15}, "normal", cfg), /Limit 15/);
  let html = p._hero(ctrl, a, "normal", cfg);
  assert.match(html, /Weighted indoor temperature/);
  assert.match(html, /20\.5<span>°C/);
  assert.match(html, /Hall<\/span><b>19\.0°<\/b>\s+<small>Weight 1/);
  a.indoor_temperature = 21;
  a.temperature_sources.indoor_active = ["sensor.room"];
  html = p._hero(ctrl, a, "normal", cfg);
  assert.match(html, /21\.0<span>°C/);
  assert.match(html, /Hall<\/span><b>–<\/b>\s+<small>Weight 1 · Not in use/);
  a.indoor_temperature = null;
  a.temperature_sources.indoor_active = [];
  assert.match(p._hero(ctrl, a, "safe_mode", cfg), /class="temperature">–/);
});

test("HEPS explanation, planned_action chart, and learning disclosure render cleanly in sv and en", () => {
  for (const [lang, brakeTxt, recTxt, passiveTxt, activeTxt] of [
    ["sv", "Ekonomisk avsikt: broms 80 %, applicerad styrka: broms 65 %", "Återhämtningsfönster", "Adaptiv reglering är passiv i HEPS", "HEPS-förvärmning aktiverad och aktiv just nu"],
    ["en", "Economic intent: brake 80%, applied strength: brake 65%", "Recovery window", "Adaptive control is passive in HEPS", "HEPS preheating enabled and active now"],
  ]) {
    const {p} = panel(lang);
    const attrs = {
      control_strategy: "heps",
      heps_reason: "economic_brake",
      heps_desired_strength: 0.8,
      heps_applied_strength: 0.65,
      heps_recovery_price: 1.25,
      heps_recovery_start: "2026-12-07T14:00:00Z",
      heps_recovery_end: "2026-12-07T16:00:00Z",
      heps_preheat_enabled: true,
      heps_preheat_active: true,
      current_price: 3.5,
      current_price_unit: "SEK/kWh",
      price_reference: 2.1,
      price_category: "expensive",
      thermal_confidence_percent: 84.2,
      thermal_tau_hours: 42.5,
      thermal_tau_valid: true,
      thermal_clean_sessions: 7,
      eco_floor_c: 17.5,
      comfort_floor_c: 17.0,
      target_temperature: 18.0,
      preheat_ceiling_c: 19.5,
      price_plan: [
        {start: "2026-12-07T10:00:00Z", price: 3.5, category: "expensive", planned_action: "braking", planned_strength: 0.8},
        {start: "2026-12-07T10:15:00Z", price: 2.0, category: "normal", planned_action: "recovery_hold", planned_strength: 0.4},
        {start: "2026-12-07T10:30:00Z", price: 1.1, category: "cheap", planned_action: "preheating", planned_strength: 0.6},
      ],
    };
    const exp = p._explain("braking", attrs);
    assert.ok(exp.includes(brakeTxt));
    assert.ok(exp.includes(recTxt));
    const planHtml = p._plan(attrs);
    assert.match(planHtml, /recovery_hold \(40%\)/);
    assert.ok(planHtml.includes(recTxt));
    assert.doesNotMatch(planHtml, /Horizon reference · Horizon reference|Horisontreferens · Horisontreferens/);
    const learnHtml = p._learning(attrs, {control_strategy: "heps"});
    assert.ok(!learnHtml.includes(passiveTxt));
    assert.ok(learnHtml.includes(activeTxt));
    assert.match(learnHtml, /17[.,]0°.*17[.,]5°.*18[.,]0°.*19[.,]5°/);
    assert.match(p._technical({}, attrs, "braking"), /42[.,]5 h ✓/);
  }
});

test("HEPS UI distinguishes opposite-sign intent vs applied strength and preheat enabled vs active", () => {
  const {p, states, ids} = panel("en");
  const attrs = {
    control_strategy: "heps",
    heps_reason: "below_margin",
    heps_desired_strength: 0.0,
    heps_applied_strength: 0.45,
    heps_preheat_enabled: true,
    heps_preheat_active: false,
    current_price: 1.8,
    current_price_unit: "SEK/kWh",
    price_reference: 2.0,
  };
  const expResidual = p._explain("braking", attrs);
  assert.ok(expResidual.includes("Economic intent: none (0%), applied strength: brake 45%"));

  const expOpposite = p._explain("preheating", {
    ...attrs,
    heps_reason: "economic_brake",
    heps_desired_strength: 0.8,
    heps_applied_strength: -0.2,
  });
  assert.ok(expOpposite.includes("Economic intent: brake 80%, applied strength: preheat 20%"));

  const learnStandby = p._learning(attrs, {control_strategy: "heps"});
  assert.ok(learnStandby.includes("HEPS preheating enabled (standby until profitable window)"));

  const techHtml = p._technical(states[ids.control], attrs, "braking");
  assert.ok(techHtml.includes("Enabled · standby"));
  assert.ok(techHtml.includes("brake 45%"));
});

test("Base view stays free of HEPS noise while complementary heat sources render cleanly when configured", () => {
  for (const [lang, extHeading, frozenTxt, activeTxt] of [
    ["sv", "Kompletterande värmekällor (endast observation)", "Frusen givare ignorerad", "Aktiv extern värmekälla"],
    ["en", "Complementary heat sources (observation only)", "Frozen sensor ignored", "Active external heat source"],
  ]) {
    const {p, states} = panel(lang);
    const baseLearn = p._learning({control_strategy: "base", thermal_confidence_percent: 40}, {control_strategy: "base"});
    assert.doesNotMatch(baseLearn, /HEPS|Thermal Intelligence|tau/);
    const baseSources = p._sources({}, {indoor: [{entity_id: "sensor.room", weight: 1}], outdoor: {}, control_strategy: "base"});
    assert.ok(!baseSources.includes(extHeading));

    states["sensor.kok"] = {state: "23.4", attributes: {unit_of_measurement: "°C"}, last_updated: "t1"};
    states["sensor.dead"] = {state: "22.5", attributes: {unit_of_measurement: "°C"}, last_updated: "t0"};
    const cfg = {
      indoor: [{entity_id: "sensor.room", weight: 1}],
      outdoor: {},
      control_strategy: "heps",
      heps_thermal_coupling_enabled: true,
      external_heat_sources: [
        {id: "src_1", name: "Köksspis", kind: "fireplace", entities: [{role: "temp_entity", entity_id: "sensor.kok"}]},
        {id: "src_2", name: "Salong", kind: "fireplace", entities: [{role: "temp_entity", entity_id: "sensor.dead"}]},
      ],
    };
    const a = {
      control_strategy: "heps",
      heps_reason: "external_heat_active",
      heps_thermal_active: true,
      thermal_confidence_percent: 78,
      thermal_tau_hours: 62.5,
      thermal_tau_valid: true,
      external_heat_active: true,
      external_heat_source_name: "Köksspis",
      external_heat_gain_c: 2.1,
      external_heat_sensor_health: {src_1: "ok", src_2: "frozen"},
    };
    a.external_heat_source_activity = {src_1:"afterheat", src_2:"unknown"};
    a.external_heat_source_basis = {src_1:"learned", src_2:"heuristic_default"};
    const srcHtml = p._sources(a, cfg);
    assert.ok(srcHtml.includes(lang === "sv" ? "Eftervärme" : "Residual heat"));
    assert.ok(srcHtml.includes(lang === "sv" ? "Schablon" : "Heuristic"));
    assert.ok(srcHtml.includes(extHeading));
    assert.ok(srcHtml.includes("Köksspis"));
    assert.ok(srcHtml.includes(frozenTxt));
    const learnHtml = p._learning(a, cfg);
    assert.ok(p._technical({}, a, "normal").includes("62"));
    assert.ok(learnHtml.includes(activeTxt));
    assert.ok(learnHtml.includes("Köksspis"));
  }
});

test("Panel separates cached plan timestamp, thermal stage, and profile basis", () => {
  for (const [lang, cachedTxt, stageTxt, basisTxt] of [
    ["sv", "tidigare beräknad", "Inlärd modell (passiv, ej inkopplad)", "Inlärd från rumsgivare"],
    ["en", "cached", "Learned model (passive, not active)", "Learned from room sensor"],
  ]) {
    const {p} = panel(lang);
    const attrs = {
      control_strategy: "heps",
      heps_reason: "economic_brake",
      heps_thermal_stage: "learning",
      heps_thermal_active: false,
      heps_external_heat_control_enabled: false,
      external_heat_profile_basis: "learned",
      external_heat_source: "stove",
      external_heat_afterheat: true,
      price_plan_computed_at: "2026-12-08T10:00:00Z",
      price_plan_cached: true,
      price_plan: [
        {start: "2026-12-08T10:15:00Z", price: 2.0, category: "expensive", planned_action: "braking", planned_strength: 0.7},
      ],
    };
    const planHtml = p._plan(attrs);
    assert.ok(planHtml.includes(cachedTxt));
    const learnHtml = p._learning(attrs, {control_strategy: "heps"});
    assert.ok(learnHtml.includes(stageTxt));
    assert.ok(learnHtml.includes(basisTxt));
  }
});

test("the indoor card separates detected heat and residual heat cleanly", () => {
  for (const [language, observed, active, residual] of [
    ["sv", "Endast observation", "Eldning detekterad", "Eftervärme"],
    ["en", "Observation only", "Fire detected", "Residual heat"],
  ]) {
    const {p, ids, states} = panel(language);
    p._entries[0].sources = {
      indoor: [{entity_id: "sensor.room1"}, {entity_id: "sensor.room2"}],
      external_heat_sources: [
        {id: "fire", name: "Fireplace <A>", kind: "fireplace"},
        {id: "other", name: "Fireplace B", kind: "fireplace"},
      ],
    };
    const attrs = states[ids.control].attributes;
    Object.assign(attrs, {
      external_heat_source_activity: {fire: "idle", "fire:temp": "active", other: "afterheat"},
      heps_external_heat_control_enabled: false,
    });
    function hero() {
      p._lastSig = null;
      p._render();
      return p.shadowRoot.innerHTML.match(/<section class="card hero[^>]*>[\s\S]*?<\/section>/)[0];
    }
    let html = hero();
    assert.ok(html.includes(observed));
    assert.ok(html.includes(active));
    assert.ok(html.includes(residual));
    assert.equal(html.split("Fireplace &lt;A&gt;").length, 2);
    attrs.restored = true;
    html = hero();
    assert.ok(!html.includes(active));
  }
});

test("settings use only the selected entry's native HA flow and require admin", async () => {
  const {p, click} = panel();
  const calls = [];
  p._hass.callApi = async (method,path,data) => {
    calls.push({method,path,data});
    if (method === "DELETE") return;
    if (data.handler) return {type:"menu",handler:"house",flow_id:"A"};
    return {type:"form",handler:"house",flow_id:"A",step_id:"basic_settings",
      data_schema:[{name:"basic",schema:[{name:"indoor_temp_entity",selector:{entity:{domain:["sensor"]}},
        description:{suggested_value:'sensor.<script>'}}]}]};
  };
  p._hass.callWS = async () => ({resources:{"component.pumpsteer.options.step.basic_settings.sections.basic.data.indoor_temp_entity":"Indoor"}});
  p._hass.user.is_admin = false;
  await click("edit-options",{value:"basic"});
  assert.equal(calls.length,0);
  p._hass.user.is_admin = true;
  await click("view",{value:"options"});
  await click("edit-options",{value:"basic"});
  assert.deepEqual(calls.map(c=>c.data),[{handler:"house"},{next_step_id:"basic_settings"}]);
  assert.match(p._configuration(), /sensor.&lt;script&gt;/);
  await click("view",{value:"history"});
  assert.equal(calls.at(-1).method,"DELETE");
  assert.equal(p._editor,null);
});

test("only typed diagnostic fields leave the panel, restored values are excluded", () => {
  const {p} = panel();
  const ctrl = {state:"0",attributes:{mode:"normal",indoor_temperature:0,control_strategy:"heps",
    pi_p_term:"secret",heps_reason:"internal",entity_id:"sensor.room",price_offset_c:["secret"]}};
  assert.deepEqual(p._diagnosticData(ctrl),{indoor_temperature:0,mode:"normal",control_strategy:"heps"});
  ctrl.attributes.restored=true;
  assert.deepEqual(p._diagnosticData(ctrl),{});
});

for (const failure of ["settings_changed","lost"]) {
  test("discard stale settings after " + failure, async () => {
    const {p} = panel();
    const before = globalThis.window;
    globalThis.window = {confirm:()=>true};
    try {
      const field = {name:"indoor_temp_weight_1",selector:{number:{}}};
      p.shadowRoot.querySelector = () => ({reportValidity:()=>true,querySelector:()=>({}),
        elements:{namedItem:()=>({value:"60",valueAsNumber:60})}});
      let saves=0;
      p._hass.callApi = async (method,path,data) => {
        if (method==="DELETE") return;
        saves++;
        assert.deepEqual(data,{basic:{indoor_temp_weight_1:60}});
        if (failure==="lost") throw Error();
        return {type:"form",errors:{base:failure}};
      };
      p._editor={id:"house",group:"basic",path:"test",hass:p._hass,fields:[field],labels:{}};
      await p._saveOptions();
      await p._saveOptions();
      assert.equal(saves,1);
      assert.equal(p._editor,null);
      assert.ok(p._actionError);
    } finally { globalThis.window=before; }
  });
}

test("unified diagnostic data exports typed thermal and comfort fields only", () => {
  const {p} = panel();
  const ctrl = {state:"1",attributes:{
    thermal_k:0.025, thermal_tau_hours:40, thermal_clean_sessions:4,
    eco_floor_c:17.5, comfort_floor_c:17.0, preheat_ceiling_c:19.5,
    extra_secret:"private", thermal_shadow:{60:{reason:"private"}}
  }};
  const safe=p._diagnosticData(ctrl);
  assert.doesNotMatch(JSON.stringify(safe),/private|thermal_shadow/);
  assert.equal(safe.thermal_tau_hours, 40);
  assert.equal(safe.eco_floor_c, 17.5);
  assert.equal(safe.comfort_floor_c, 17.0);
  assert.equal(safe.preheat_ceiling_c, 19.5);
});

test("automatic Ohmigo resolution shows limitations without exporting receiver data", () => {
  for (const language of ["sv","en"]) {
    const {p}=panel(language);
    const r={status:"compatible",selected_step_c:0.1,declared_step:0.1,physical_verified:true,entity:"private"};
    const ctrl={state:"0",attributes:{ohmigo_resolution:r}};
    const safe=p._diagnosticData(ctrl);
    assert.equal(safe.ohmigo_resolution.physical_verified,false);
    assert.doesNotMatch(JSON.stringify(safe),/private/);
    assert.match(p._ohmigoCard(safe),/0[.,]1 °C.*(inte verifierad|unverified)/s);
    r.status="metadata_lost"; r.selected_step_c=null;
    assert.match(p._ohmigoCard(p._diagnosticData(ctrl)),/Skrivning spärrad|Write blocked/);
    r.status="private";
    assert.equal(p._ohmigoCard(p._diagnosticData(ctrl)),"");
  }
});

// Adapted from JohanAlvedal/PumpSteer #309 for the native options editor.
function livePanel(language="sv") {
  const ctx=panel(language);
  ctx.p._view="options";
  for (const key of ["notifications","ohmigo_push","relay_guard"]) {
    ctx.ids[key]="switch."+key;
    ctx.states[ctx.ids[key]]={state:key==="relay_guard"?"off":"on",attributes:{}};
  }
  return ctx;
}

test("live switches wait for actual HA state, suppress repeats and survive an open editor", async () => {
  const {p,states,ids,click}=livePanel();
  const calls=[];
  let finish;
  p._hass.callService=(...args)=>new Promise(resolve=>{calls.push(args);finish=resolve;});
  p._render();
  assert.match(p.shadowRoot.innerHTML,/Direktreglage/);
  const started=click("live-switch",{key:"notifications"});
  assert.match(p._liveControls(),/Ändrar…/);
  assert.match(p._liveControls(),/aria-checked="true"\s+aria-busy="true"/);
  await click("live-switch",{key:"notifications"});
  assert.deepEqual(calls,[["switch","turn_off",{entity_id:ids.notifications}]]);
  finish();
  await started;
  assert.match(p._liveControls(),/Väntar på bekräftelse/);
  const host={innerHTML:""};
  p._editor={fields:[{}]};
  p.shadowRoot.querySelector=sel=>sel===".options-form"?{}:host;
  const previous=p.shadowRoot.innerHTML;
  states[ids.notifications].state="off";
  states[ids.notifications].attributes.restored=true;
  p.hass={...p._hass};
  assert.doesNotMatch(p._liveControls(),/Ändringen är bekräftad/);
  states[ids.notifications].attributes.restored=false;
  p.hass={...p._hass};
  p._render();
  assert.match(host.innerHTML,/Ändringen är bekräftad/);
  assert.equal(p.shadowRoot.innerHTML,previous);
  states[ids.notifications].state="on";
  p.hass={...p._hass};
  p._render();
  assert.doesNotMatch(host.innerHTML,/Ändringen är bekräftad/);
});

test("Relay Guard requires admin, live state and confirmation only for enable",async t=>{
  const {p,states,ids,service,click}=livePanel("en");
  const old=globalThis.window;
  t.after(()=>{globalThis.window=old;p._resetLiveControls();});
  let prompts=0;
  globalThis.window={confirm:()=>++prompts>1};
  const guard=()=>click("live-switch",{key:"relay_guard"});
  await click("toggle",{key:"relay_guard"});
  p._hass.user.is_admin=false;
  await guard();
  assert.equal(p._liveControls(),"");
  p._hass.user.is_admin=true;
  const relay=states[ids.relay_guard];
  relay.state="unavailable";
  await guard();
  relay.state="off"; relay.attributes.restored=true;
  await guard();
  relay.attributes.restored=false;
  await guard();
  assert.equal(prompts,1);
  assert.equal(service.length,0);
  await guard();
  relay.state="on"; p.hass={...p._hass};
  await guard();
  assert.equal(prompts,2);
  assert.deepEqual(service.map(x=>x[1]),["turn_on","turn_off"]);
  assert.ok(service.every(x=>x[2].entity_id===ids.relay_guard));
});

test("live output error and 12s timeout never confirm or retry, entry change clears status",async t=>{
  const {p,click,ids}=livePanel("en");
  let timer,calls=0;
  t.mock.method(globalThis,"setTimeout",(fn,ms)=>{assert.equal(ms,12000); timer=fn; return 42;});
  t.mock.method(globalThis,"clearTimeout",()=>{timer=null;});
  t.mock.method(console,"error",()=>{});
  p._hass.callService=async()=>{if(++calls===1) throw Error("offline");};
  const send=()=>click("live-switch",{key:"ohmigo_push"});
  await send();
  assert.match(p._liveControls(),/role="alert"/);
  assert.equal(timer,null);
  await send(); timer();
  assert.equal(p._liveControlErrors.ohmigo_push,"timeout");
  assert.doesNotMatch(p._liveControls(),/Change confirmed/);
  assert.equal(calls,2);
  await send();
  p._entries.push({entry_id:"other",entities:{...ids,ohmigo_push:"switch.other"}});
  await click("entry",{value:"1"});
  assert.equal(timer,null);
  assert.deepEqual(p._liveControlPending,{});
});

test("overview prioritizes the price plan and expands only actionable details", () => {
  for (const language of ["sv","en"]) {
    const {p,states,ids}=panel(language);
    p._entries[0].sources={external_heat_sources:[{id:"a", name:"Fire A"}]};
    const a=states[ids.control].attributes;
    a.external_heat_source_activity={a:"idle"};
    const show=()=>{p._lastSig=null; p._render(); return p.shadowRoot.innerHTML.split("<main").at(-1);};
    assert.doesNotMatch(show(),/class="resolution"/);
    for (const [status,step] of [["compatible",0.1],["legacy",0.5]]) {
      a.ohmigo_resolution={status,selected_step_c:step};
      const h=show();
      assert.match(h,/hero-heat idle/);
      assert.match(h,/class="resolution">Ohmigo 0[.,][15]°/);
      assert.match(h,/overview-top[\s\S]*card plan[\s\S]*class="insights"/);
      assert.doesNotMatch(h,/class="(?:technical|card ohmigo|heat-impact|action-error)"/);
    }
    a.external_heat_source_activity.a="unknown";
    for (const status of ["initializing","unavailable","metadata_lost","unit","bounds","range","step"]) {
      a.ohmigo_resolution={status};
      const h=show();
      assert.doesNotMatch(h,/hero-heat idle/);
      assert.match(h,/Fire A/);
      assert.match(h,status==="initializing"?/role="status">Ohmigo/:/role="alert">Ohmigo/);
      assert.ok(h.indexOf('class="action-error"')<h.indexOf("card plan"));
    }
    p._view="debug";
    assert.match(show(),/card ohmigo[\s\S]*class="technical"/);
  }
});

test("balance is converted once in the source list; the advised value is already scaled", () => {
  for (const lang of ["en","sv"]) {
    const {p,states}=panel(lang);
    states["sensor.gm"]={state:"-661",attributes:{unit_of_measurement:"°min"}};
    const cfg={indoor:[],outdoor:{},telemetry:{balance:"sensor.gm"}};
    assert.match(p._sources({},cfg),/[-−]661/);
    const html=p._sources({},{...cfg,balance_scale:0.1});
    assert.match(html,/[-−]66[.,]1 °min/);
    assert.doesNotMatch(html,/[-−]661/);
    assert.equal(states["sensor.gm"].state,"-661");
  }
});

test("Reduced coverage explains effective weights and passive pause in both languages", () => {
  for (const language of ["en","sv"]) {
    const {p,states}=panel(language);
    const indoor=["living","office","hall"].map((name,i)=>({name,entity_id:"sensor."+name,weight:[60,30,10][i]}));
    for (const x of indoor) states[x.entity_id]={state:"18",attributes:{unit_of_measurement:"°C"}};
    const a={temperature_sources:{indoor_active:["sensor.office","sensor.hall"],indoor_configured:3,issues:{"sensor.living":"old"},effective_weights:{"sensor.office":.75,"sensor.hall":.25}}};
    const html=p._indoorReadings(a, indoor);
    states["sensor.living"].attributes.temperature_reported_at="2026-01-03T01:00:00Z";
    const sources=p._sources(a,{indoor,outdoor:{},telemetry:{}});
    assert.ok(sources.includes(new Date("2026-01-03T01:00:00Z").toLocaleString(p._lang,{dateStyle:"short",timeStyle:"short"})));
    assert.match(html,/75[.,]0%/);
    assert.match(html,/25[.,]0%/);
    assert.match(html,language==="sv"?/Väntar på ny rapport/:/Waiting for a fresh report/);
    assert.match(p._responseLearning({pi:{reason:"paused"}},true).body,language==="sv"?/Pausad/:/Paused/);
  }
});

test("hero heat stays compact for healthy uncertain spread but expands on unhealthy unknown", () => {
  for (const language of ["en", "sv"]) {
    const {p} = panel(language);
    const cfg = {external_heat_sources: [{id: "salon", name: "Salon", kind: "fireplace"}]};
    const healthy = p._heroHeat(
      {
        external_heat_source_activity: {salon: "unknown"},
        external_heat_sensor_health: {salon: "ok"},
      },
      cfg,
    );
    assert.match(healthy, /hero-heat idle/);
    const srcHealthy = p._sources(
      {
        external_heat_source_activity: {salon: "unknown"},
        external_heat_sensor_health: {salon: "ok"},
      },
      {indoor: [], outdoor: {}, telemetry: {}, external_heat_sources: [{id: "salon", name: "Salon", kind: "fireplace", entities: [{role: "temp_entity", entity_id: "sensor.salon"}]}]},
    );
    assert.ok(srcHealthy.includes(language === "sv" ? "Okänd aktivitet" : "Activity unknown"));
    const broken = p._heroHeat(
      {
        external_heat_source_activity: {salon: "unknown"},
        external_heat_sensor_health: {salon: "unavailable"},
      },
      cfg,
    );
    assert.doesNotMatch(broken, /hero-heat idle/);
    assert.match(broken, /Salon/);
  }
});

test("HEPS ignores legacy Base and labels modelled cost", () => {
  for (const language of ["en", "sv"]) {
    const {p} = panel(language);
    const attrs = { control_strategy: "heps", heps_preheat_enabled: false };
    const legacy = language === "sv" ? /Adaptiv reglering är passiv/ : /Adaptive control is passive/;
    assert.doesNotMatch(p._learning(attrs, {}), legacy);
    assert.doesNotMatch(p._learning(attrs, { adaptive_enabled: true }), legacy);
    p._view = "history";
    p._render();
    assert.match(p.shadowRoot.innerHTML, language === "sv" ? /elmätare/ : /electricity meter/);
  }
});

test("HEPS fireplace hero explains PI regulation, paused preheat, and protected learning", () => {
  for (const language of ["sv", "en"]) {
    const {p} = panel(language);
    const html = p._heroHeat({
      heps_external_heat_control_enabled: true,
      external_heat_source_activity: {stove:"active"},
      external_heat_relief_c: 1,
    }, {external_heat_sources: [{id:"stove", name:"Stove", kind:"fireplace"}]});
    assert.ok(html.includes(language === "sv" ? "PI reglerar värmen automatiskt" : "PI regulates heat automatically"));
    assert.ok(html.includes(language === "sv" ? "förvärmning pausad" : "preheating paused"));
    assert.ok(html.includes(language === "sv" ? "inlärning skyddad" : "learning protected"));
    assert.doesNotMatch(html, /is-applied|Minskad värmebegäran|Reduced heating request/);
  }
});

test("the price floor explains a normal cycle in both languages", () => {
  for (const language of ["sv", "en"]) {
    const {p} = panel(language);
    const explanation = p._explain("normal", {control_strategy:"heps", brake_price_blocked:true});
    assert.ok(explanation.includes(language==="sv" ? "bromsgräns" : "braking threshold"));
  }
});

test("electrical heat is observation only even with fireplace control enabled", () => {
  for (const language of ["sv", "en"]) {
    const {p} = panel(language);
    const html = p._heroHeat({
      heps_external_heat_control_enabled: true, external_heat_source_activity: {hp:"active"},
      external_heat_relief_c: 0
    }, {external_heat_sources: [{id:"hp", name:"Aux", kind:"aux_heatpump"}]});
    assert.ok(html.includes(language === "sv" ? "Endast observation" : "Observation only"));
    assert.doesNotMatch(html, /is-applied/);
  }
});

test("power with expired climate mode shows unknown direction", () => {
  for (const language of ["sv", "en"]) {
    const {p} = panel(language);
    const html = p._heroHeat({
      external_heat_source_activity: {hp:"active"},
      external_heat_sensor_health: {hp:"direction_unknown"},
    }, {external_heat_sources:[{id:"hp", name:"Unit", kind:"aux_heatpump"}]});
    assert.match(html, language === "sv" ? /driftläge okänt/ : /operating mode unknown/);
  }
});

test("passive shadow distinguishes no eligible brakes, proposals and measured response", () => {
  for (const [lang, proposal, status, empty] of [
    ["sv","Tidigare släpp","Kvalificerad","Väntar på"],
    ["en","Earlier releases","Qualified","Waiting for"],
  ]) {
    const {p} = panel(lang);
    const a = {control_strategy:"heps",thermal_response:{verified:0,reason:"evidence"}};
    const fresh=p._learning(a,{});
    assert.ok(fresh.includes(empty));
    assert.doesNotMatch(fresh,/NaN|undefined|0[.,]00 °C/);
    a.thermal_response={qualified:true,reason:"ready",verified:8,mae:0.065,reference_mae:0.08,improvement:14,earlier:2,
        low:7,high:4,releases:10,recovered:3,recovery_min:29,proposed_min:71,evaluated:5,drop:0.12};
    const html=p._learning(a,{});
    for(const text of [proposal,status,"71 min"]) assert.ok(html.includes(text),text);
    assert.doesNotMatch(html,/kWh|NaN|undefined/);
    assert.match(html,/0[.,]08 °C/);
    assert.doesNotMatch(html,/14 %/);
    a.thermal_response.reason="weather";a.thermal_response.qualified=false;
    assert.ok(!p._learning(a,{}).includes(status));
    assert.ok(!p._learning({...a,control_strategy:"base"},{}).includes(proposal));
  }
});

test("response evidence is independent by track and empty tracks stay honest", () => {
  for (const lang of ["en","sv"]) {
    const {p} = panel(lang);
    const response = {cooling:{qualified:true, reason:"ready", verified:6, mae:.025, outside_min:-10, outside_max:4},
      restart:{verified:0, reason:"paused"}, reason:"evidence", low:8, low_full:7, low_60:-.09, high:0,
      unresolved:2, tracking:1, recovered:1, recovery_min:512};
    const {preview,body} = p._responseLearning(response,true);
    assert.ok(preview.includes("6 "));
    for (const text of (lang==="sv" ? ["Låg värmeproduktion · Kvalificerad", "Naturlig återstart · Pausad", "Efter prisbroms · Samlar", "Avbrutna"] :
      ["Low heat output · Qualified", "Natural restart · Paused", "After price braking · Collecting", "Interrupted"])) assert.ok(body.includes(text),text);
    assert.match(body,/512 min/);
    assert.doesNotMatch(body,/undefined|NaN|kWh/);
  }
});

test("rooms and tariffs stay escaped, comparable and separate from hypothetical decisions", () => {
  for (const language of ["en","sv"]) {
    const {p} = panel(language);
    const r = {pi_hours:9, pi:{verified:5, reason:"reference",mae:0.03},
      rooms:{"sensor.a":{count:9, change:-.05, offset:-.12}},
      period:{time:1780000000,energy:.75,cost:1.75,unit:"<bad>/kWh",final_min:151,returned:512},
      partial_brakes:3,evaluated:0};
    const h=p._learning({control_strategy:"heps",thermal_response:r},{indoor:[{name:"<Hall>",entity_id:"sensor.a"}]});
    for(const text of ["&lt;Hall&gt;","&lt;bad&gt;","151 min","512 min","learn-rooms","learn-period","learn-shadow"]) assert.ok(h.includes(text),text);
    assert.doesNotMatch(h,/<Hall>|<bad>|NaN|undefined|Same decision|Samma beslut/);
    const blank=p._learning({thermal_response:{}},{});
    assert.doesNotMatch(blank,/learn-period|learn-rooms|NaN|undefined/);
  }
});

test("ready_simple forecast and per-room cooling/release metrics render in both languages", () => {
  for (const language of ["en","sv"]) {
    const {p} = panel(language);
    const res = p._responseLearning({
      verified: 7, qualified: true, forecast_reliable: true, beats_reference: false,
      reason: "ready_simple", method: "gradient", mae: 0.04, releases: 7,
      control_benefit: {evaluated: 0, earlier: 0, proposed_min: 0, partial_brakes: 0, proven: false},
      pi: {verified: 7, qualified: true, reason: "ready_simple", method: "median"},
      rooms: {
        "sensor.hall": {
          count: 5, change: -0.12, offset: -0.45,
          cooling_1h: -0.22, restart_1h: 0.35, release_drop: 0.28,
          release_count: 3, release_recovery_start_min: 42, release_recovery_target_min: 95,
        },
      },
    }, true, [{entity_id: "sensor.hall", name: "Hall"}]);
    assert.match(res.body, language === "sv" ? /Tillförlitlig enkel prognos/ : /Reliable simple forecast/);
    assert.match(res.body, language === "sv" ? /Temperaturskillnad/ : /Gradient/);
    assert.match(res.body, language === "sv" ? /Nej \(passiv\)/ : /No \(passive\)/);
    assert.match(res.body, language === "sv" ? /Åter till rummets starttemp/ : /Return to room start temp/);
    assert.match(res.body, language === "sv" ? /Åter till börvärde/ : /Return to target/);
    assert.match(res.body, /[-−]0[.,]22/);
    assert.match(res.body, /0[.,]28/);
    assert.doesNotMatch(res.body, language === "sv" ? /En enkel historisk median eller trend/ : /A simple historical median or trend/);
  }
});
test("room proof stays passive and a poor forecast is never presented as a percentage", () => {
  for (const language of ["sv","en"]) {
    const {p} = panel(language);
    const {preview,body} = p._responseLearning({pi:{verified:1,mae:.06,reference_mae:0,improvement:-572,reason:"reference"},
      rooms:{hall:{count:2,high_count:1,restart_1h:-.1,pi_eval:{mae:.07,reference_mae:.04,checked:1}}}},true);
    assert.match(preview,/0 (kvalificerade områden|qualified areas)/);
    assert.match(body,/learn-room-0/);
    assert.match(body,/0[.,]00 °C/);
    assert.match(body,/0[.,]07 °C/);
    assert.doesNotMatch(body,/572|Warming per hour|Uppvärmning per timme|undefined|NaN/);
  }
});
test("weight-independent room inertia, building inertia, and missing-data diagnostics render in sv and en", () => {
  for (const language of ["sv", "en"]) {
    const {p} = panel(language);
    const {body} = p._responseLearning({
      pi: {verified: 2, reason: "evidence"},
      low_full: 0,
      low_30: 3,
      building_inertia: {
        tau_learned_hours: 56.4,
        sessions: 4,
        valid: false,
        weight_independent: true,
        basis: "verified_idle",
        rooms_covered: 2,
        rooms_total: 3,
        full_coverage: false,
      },
      cooling_diag: {has_load_telemetry: true, meter_silent_steps: 120, low_short_events: 6, braking_low_steps: 40},
      rooms: {
        "sensor.hall": {
          count: 10,
          low_30_count: 3,
          cooling_30m: -0.05,
          inertia: {tau_hours: 24.5, sessions: 4, confidence_percent: 66.7, valid: true},
        },
      },
    }, true, [{entity_id: "sensor.hall", name: "Hall"}]);
    assert.match(body, /56[.,]4 h/);
    assert.match(body, /24[.,]5 h/);
    assert.match(body, /2 \/ 3/);
    assert.match(body, language === "sv" ? /Byggnadens tröghet/ : /Building inertia/);
    assert.match(body, language === "sv" ? /Verifierad vila/ : /Verified idle/);
    assert.match(body, language === "sv" ? /Preliminär låg last \(30 min\)/ : /Preliminary low load \(30 min\)/);
    assert.match(body, language === "sv" ? /Vad som saknas och varför/ : /What is missing and why/);
    assert.match(body, /120/);
    assert.doesNotMatch(body, /undefined|NaN/);
  }
});

test("beta.10 sampling_paused keeps verified badge and shows pause reason and room fire_spread", () => {
  for (const language of ["sv", "en"]) {
    const {p} = panel(language);
    const {preview, body} = p._responseLearning({
      sampling_paused: true,
      pause_reason: "external_afterheat",
      pi: {verified: 8, qualified: true, reason: "ready_simple", mae: 0.08, reference_mae: 0.14},
      rooms: {
        "sensor.hall": {
          count: 12,
          fire_spread: {
            kitchen: {source_name: "Kökskamin", typical_rise_c: 0.8, onset_lag_min: 30, afterheat_half_life_min: 95, episodes: 3},
          },
        },
      },
    }, true, [{entity_id: "sensor.hall", name: "Hall"}]);
    assert.match(preview, language === "sv" ? /8 prognoser/ : /8 forecasts/);
    assert.match(preview, language === "sv" ? /1 kvalificerat område/ : /1 qualified area/);
    assert.match(preview, language === "sv" ? /Insamling pausad/ : /Sampling paused/);
    assert.match(body, language === "sv" ? /Eftervärme efter eldning/ : /Afterheat following fire/);
    assert.match(body, language === "sv" ? /Tillförlitlig enkel prognos/ : /Reliable simple forecast/);
    assert.match(body, language === "sv" ? /Värmespridning vid eldning/ : /Fire heat spread/);
    assert.match(body, /Kökskamin/);
    assert.match(body, /\+0[.,]8 °C/);
    assert.match(body, /30 min/);
    assert.match(body, /95 min/);
    assert.doesNotMatch(body, /undefined|NaN/);
  }
});

test("beta.10 honest thermal_tau_source labels never present priors as verified", () => {
  for (const language of ["sv", "en"]) {
    const {p} = panel(language);
    const priorHtml = p._technical({state: "2"}, {
      control_strategy: "heps",
      thermal_tau_hours: 100,
      thermal_clean_sessions: 0,
      thermal_tau_valid: false,
      thermal_tau_source: "prior",
    }, "normal");
    assert.match(priorHtml, language === "sv" ? /100[.,]0 h \(startvärde\)/ : /100[.,]0 h \(default prior\)/);
    assert.doesNotMatch(priorHtml, /✓/);

    const legacyHtml = p._technical({state: "2"}, {
      control_strategy: "heps",
      thermal_tau_hours: 64.2,
      thermal_clean_sessions: 0,
      thermal_tau_valid: false,
      thermal_tau_source: "legacy",
    }, "normal");
    assert.match(legacyHtml, language === "sv" ? /64[.,]2 h \(ärvd, 0 nya perioder\)/ : /64[.,]2 h \(inherited, 0 new sessions\)/);

    const prelimHtml = p._learning({
      control_strategy: "heps",
      thermal_tau_hours: 58.0,
      thermal_clean_sessions: 2,
      thermal_tau_valid: false,
      thermal_tau_source: "preliminary",
    }, {control_strategy: "heps"});
    assert.match(prelimHtml, language === "sv" ? /58[.,]0 h \(preliminär\)/ : /58[.,]0 h \(preliminary\)/);

    const verifiedHtml = p._technical({state: "2"}, {
      control_strategy: "heps",
      thermal_tau_hours: 52.3,
      thermal_clean_sessions: 5,
      thermal_tau_valid: true,
      thermal_tau_source: "verified",
    }, "normal");
    assert.match(verifiedHtml, /52[.,]3 h ✓/);
  }
});

test("beta.10 fire_spread labels missing afterheat half-life honestly in sv and en", () => {
  for (const language of ["sv", "en"]) {
    const {p} = panel(language);
    const {body} = p._responseLearning({
      pi: {verified: 4, qualified: false, reason: "evidence"},
      rooms: {
        "sensor.vr": {
          count: 8,
          fire_spread: {
            kitchen: {source_name: "Kökskamin", typical_rise_c: 0.0, episodes: 2},
          },
        },
        "sensor.hall": {
          count: 8,
          fire_spread: {
            kitchen: {source_name: "Kökskamin", typical_rise_c: 0.6, onset_lag_min: 25, episodes: 1},
          },
        },
      },
    }, true, [{entity_id: "sensor.vr", name: "Vardagsrum"}, {entity_id: "sensor.hall", name: "Hall"}]);
    assert.match(body, language === "sv" ? /ingen mätbar påverkan/ : /no measurable impact/);
    assert.match(body, language === "sv" ? /eftervärme: otillräckligt underlag/ : /afterheat: insufficient data/);
    assert.doesNotMatch(body, /135[.,]1|90 min|undefined|NaN/);
  }
});

test("beta.11 fire_spread shows insufficient lag and partial timing counts in sv and en", () => {
  for (const language of ["sv", "en"]) {
    const {p} = panel(language);
    const {body} = p._responseLearning({
      pi: {verified: 4, qualified: false, reason: "evidence"},
      rooms: {
        "sensor.kontor": {
          count: 10,
          fire_spread: {
            kitchen: {source_name: "Kökskamin", typical_rise_c: 0.7, episodes: 2},
          },
        },
        "sensor.hall": {
          count: 10,
          fire_spread: {
            kitchen: {
              source_name: "Kökskamin",
              typical_rise_c: 0.9,
              onset_lag_min: 24,
              onset_samples: 1,
              afterheat_half_life_min: 48,
              afterheat_samples: 2,
              episodes: 3,
            },
          },
        },
      },
    }, true, [{entity_id: "sensor.kontor", name: "Kontor"}, {entity_id: "sensor.hall", name: "Hall"}]);
    assert.match(body, language === "sv" ? /fördröjning: otillräckligt underlag/ : /lag: insufficient data/);
    assert.match(body, language === "sv" ? /eftervärme: otillräckligt underlag/ : /afterheat: insufficient data/);
    assert.match(body, language === "sv" ? /fördröjning 24 min \(1\/3\)/ : /lag 24 min \(1\/3\)/);
    assert.match(body, language === "sv" ? /eftervärme ½ 48 min \(2\/3\)/ : /afterheat ½ 48 min \(2\/3\)/);
  }
});

test("HEPS identifies the adjusted recovery comparison as an estimate", () => {
  for (const language of ["sv","en"]) {
    const {p} = panel(language);
    const data = {current_price: 1.25, heps_recovery_price: 1.2, heps_comparison_price: 1.46,
      heps_reason:"below_margin", heps_recovery_start:"2026-01-01T10:00:00Z",
      heps_recovery_end:"2026-01-01T12:00:00Z", current_price_unit:"SEK/kWh"};
    const msg = p._hepsExplanation("normal", data);
    assert.match(msg, /1[.,]46/);
    assert.match(msg, language==="sv" ? /Faktisk kostnad/ : /Actual cost/);
    delete data.heps_comparison_price;
    assert.doesNotMatch(p._hepsExplanation("normal",data), /1[.,]46|undefined|NaN/);
  }
});

test("passive prices and power indications are bilingual and disclose missing coverage", () => {
  for(const lang of ["en","sv"]) {
    const {p}=panel(lang);
    const r={operation:{runs:2,short:1,starts:2,mean_min:30,max_step:3},
      review:{verdict:"load",price:2,expected:1.75,minutes:120,unit:"<bogus>",evaluated:1,uncertain:1,prefer_pi:0}};
    const {body}=p._responseLearning(r,true);
    assert.ok(body.includes(lang==="sv"?"Effektindikering":"Power indication"));
    assert.ok(body.includes(lang==="sv"?"Osäker flyttbar last":"Uncertain shiftable load"));
    assert.ok(body.includes("&lt;bogus&gt;"));
    assert.doesNotMatch(body,/undefined|NaN|<bogus>/);
    assert.doesNotMatch(p._responseLearning(r,false).body,/Passiv priskontroll|Passive price check/);
    assert.match(body,/Ofullständigt prisunderlag|Incomplete prices/);
    assert.doesNotMatch(body,/Absolut avvikelse|Absolute deviation/);
    Object.assign(r.review,{observed:1.6,window_error:0,window_price:1.75,release_shift_min:-10,follow_min:180});
    const result=p._responseLearning(r,true).body;
    assert.ok(result.includes(lang==="sv"?"Absolut prisfel":"Absolute price error"));
    assert.doesNotMatch(result,/Ofullständigt prisunderlag|Incomplete prices/);
    assert.ok(p._responseLearning(r,true).body.includes(lang==="sv"?"Ingen uppmätt besparing":"No measured savings"));
  }
});
