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
