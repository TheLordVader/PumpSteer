# Inverter response replay

Offline experiment from RC.7. Rebuild the archive from Recorder on each run.
The integration does not import the probe. No parameter, K update, HA store,
network call or control output is involved.

```sh
python -m pytest -q tests/test_inverter_response.py
python tests/probes/inverter_response.py /private/observations.jsonl.gz Europe/Stockholm
```

Use a private gzip JSON-lines extract, sorted by timestamp within each stream.
Keep unavailable events. Each line is a triple [stream, epoch seconds, value].
Include ["runs", [[start_seconds], ...]] for Recorder restart boundaries.

* ctrl contains the contemporaneous attributes mode, status, indoor_temperature,
  outdoor_temperature, thermal_k, thermal_k_valid, thermal_learning_reason,
  target_temperature, comfort_floor_c, control_strategy, heps_reason,
  external_heat_active, external_heat_afterheat, heps_solar_wm2_now and
  sources [active indoor IDs, coverage, active outdoor ID]. Keep the weight
  configuration fixed within an extract. inside is the independently logged
  weighted sensor state. A publication is not proof of a new physical sample.
* comp and valve use on/off, with valve on for hot water. aux is numeric with
  zero for inactive. Include defrost on/off where available. power is measured
  electrical kW. flow and setpoint are actual and calculated supply °C.
  gm is the recorded deficit in a consistent scale. command is the recorded
  virtual outdoor setting, oh its echo, received the pump's outdoor reading.
  These timestamps describe HA reports. Do not equate them to physical delays.

## Interpretation

One start per recorded braking stretch at the first active learning marker.
Freeze valid historical K and temperatures. Assume constant starting outdoor
temperature. Reject detected interruptions, changed sources, target changes,
external heat, solar disturbance and restarts. Missing historical disturbance
flags remain a limitation. Score the first numeric inside publication within
the original 60/120/180 minute windows. A held value contributes no outcome.
The separate event-time analysis evaluates a frozen curve at the first
publication in each following hour. It is conditional on reporting time.
Signed error is observed drop minus predicted drop. Positive means colder.
Compare with zero drop and with the median previous error added to the K
prediction in the same time band and strategy, only for heating starts.
A missing strategy label is grouped separately. Later release is an outcome.

Use actual setting changes of at least 0.5 K after ten minutes of heating
status for continuity with the earlier transport study. The report match
ends at a changed command or five minutes. Measure crossing of the midpoint
from a starting pump reading within 0.3 K of the prior command, followed
by an opposite supply target change of at least one nominal tenth.
Echo timing and pump timing are separate diagnostics.

Estimate change in median measured power between the preceding five minutes
and the final five minutes at each horizon. Require recorded samples in both
windows. Intermediate windows can be missing. The main score includes subsequent
policy changes and hot water. Held-command and continued heating subsets are
retrospective diagnostics. Report one forecast per transition separately,
even without a command step. Compare training on prior transitions of that
type against transfer from prior qualifying steps. Never mix their denominators.

At each local midnight only already ended outcomes are eligible. Compare
zero change, median change by demand direction, and median change among the
nearest floor(sqrt(n)) starts including ties, by sum of empirical rank
distances. Compare initial power alone, adding supply error, then deficit,
then signed step. The last feature is only used for step forecasts.
Missing features prevent that comparison. Day resampling uses 1,000 draws,
seed 7 and paired absolute error differences. Intervals describe retrospective
uncertainty conditional on the fitted predictions. They do not account for
method selection, multiple comparisons or dependence across days.

Freeze the method before testing later periods. Require repeatable benefit
over both baselines, including near the comfort floor. For economics use
meter energy and actual prices through recovery at comparable end state.
Electrical response alone cannot establish avoided heat, COP, a causal
response time or savings from an alternative policy.

## 3.4.1 development — frozen HEPS transfer

The independent module `custom_components/pumpsteer/power_response.py`
uses only the standard library. The integration does not instantiate it.
`PowerResponse.observe_step` learns from each completed start/end window
pair, once per horizon, in chronological order. Rebuild from history after
restart. Use one instance per consistent meter, units and feature mapping.
The caller owns measurement validation and interruption handling. Missing
power means no estimate. Invalid or absent supply error or deficit can be
omitted. A forecast includes its feature set, peer count, archive size and
latest eligible endpoint. A small peer set is descriptive, not a quality
certificate. Up to 1,024 completed observations per horizon bound the cost
of ranking. Neither the passive thermal store nor the actuator is accessed.

```sh
python -m pytest -q tests/test_power_response.py
python tests/probes/heps_response.py /private/observations.jsonl.gz Europe/Stockholm
```

The first labelled HEPS date sets the training boundary at local midnight.
Fit once from a physically truncated prefix. No fitting on validation data,
even after a validation outcome has matured. Preserve the prefix and first
HEPS marker for future runs. An optional third argument (ISO timestamp with
UTC offset) restricts scoring to later windows without moving training.
Append later private observations in timestamp order per signal with one
combined Recorder run list. Do not mix installations or bridge an outage.

Primary endpoint is the measured end-window median at 30 min per release,
secondary at 45 min. Both sides of the transition must be labelled HEPS.
The reference is unchanged power. Compare these paired variants:

* meter — train on recorded setting steps and power alone, without pump
  status selection. Score on the common evaluation set for comparability.
* level — same power feature, training starts restricted to space heating.
* hydraulic — add calculated minus measured supply.
* state — also include the raw deficit rank.

Score HEPS steps separately. Do not pool them with releases. The disjoint
subset is selected before checking future availability, reserving the
entire interval from five minutes before issue to the horizon. Day removal
drops a validation day at a time without retraining. Continuous operation
is a retrospective slice only. A setting change is not an intervention
experiment. There is no action argument, cost function or permission to
infer savings. Compare against future untouched releases before use.

### Whole-window sensitivity check

Each frozen prediction now carries its issue time. Call error_kw with a
validated median stamped at the forecast boundary. Missing or misaligned
outcomes return None. Positive error means actual demand exceeded forecast.

Run `python tests/probes/recovery_window.py /private/observations.jsonl.gz Europe/Stockholm`
with the same optional validation start. This offline comparison trains
the original rank method on the mean of consecutive five-minute medians.
Every bin requires actual reports. No gap filling. Compare with unchanged
power and the original endpoint estimate used as a proxy on identical
outcomes. The training sets differ because complete windows are rarer.
Treat the result as a profile statistic in kW. Recovering true kWh requires
meter differences and price-aligned intervals across the entire cycle.

In the original frozen HEPS period only two releases had complete profiles.
Across 80 disjoint 30-minute step windows the full-window estimator and
the endpoint proxy had MAE 0.222 and 0.221 kW. Across 45 disjoint 45-minute
windows the corresponding values were 0.232 and 0.193 kW. Selection may
favor varying loads that generate frequent reports. Keep this alternative
offline and retain the original primary endpoint for later blind testing.

### Frozen validation and measured purchases

PowerResponse.freeze(cutoff) copies only completed outcomes strictly before
the boundary. Keep this read-only reference while subsequent step reports
update the separate learner. It refuses overlapping five-minute input
windows. Freeze before eviction, archive the private input prefix and rebuild
the same cohort on restart. Never roll the validation boundary in response
to scores. No hooks into the HA loop or thermal storage are installed.

Run `python tests/probes/heating_cycle.py history.jsonl.gz prices-and-meter.jsonl.gz`
on the private extracts. The second stream consists of ordered rows per
key [meter or price, epoch seconds, state, unit] in kWh and SEK/kWh.
Use the original controller attributes including sources and comfort data.
For each contiguous price intervention containing braking, require normal
operation on both sides. Check sources, target, status, controller gaps,
restarts and subsequent interruptions. Report floor margin only where
recorded. The earlier strategy did not always publish a floor outside braking.

Use the first meter report at or after each boundary, shared between phases.
Reject resets and unknown prices. Apply each measured increment to the lowest
and highest logged price spanning it. Bounds capture price allocation for
the observed readings only. They exclude sensor lag, billing additions and
price-feed errors. Compare 45 and 90 minutes and separately the first normal
observation from 90 minutes onward reaching the original indoor temperature.
Censor at intervention or missing history. Matching air temperature does
not establish equal stored heat. Counts across horizons are not additive.

The six-release diagnostic multiplies the frozen endpoint kW and unchanged
kW by the same measured duration. This checks an approximation retrospectively.
It is not a forecast of the actual meter reporting schedule. No control
alternative or saving follows from these measurements.
