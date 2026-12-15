# PumpSteer 3.4.1-beta.1 — passive recovery diagnostics

Development branch only. [Changes from RC.7](https://github.com/TheLordVader/PumpSteer/compare/8e2b3d33018754b50a05e45d586049267689af14...dev/3.4.1-beta.1) · [Offline methodology](../../INVERTER_RESPONSE.md).

## What the card shows

[English desktop](en-debug.png) · [English phone](en-debug-mobile.png) · [Svenska dator](sv-debug.png) · [Svenska mobil](sv-debug-mobile.png). All images use synthetic inputs.

The observer uses existing optional pump power and numeric Ohmigo receiver
entities. No new settings, entities or services. Without power and receiver
mapping the controller works as before and this card is omitted. Internal
signals can add supply error and deficit ranks. A receiver state change
is an observation of HA state, not independent physical confirmation.

At each controller poll after the output path the observer samples the
latest reports. A change of at least 0.5 K starts a learning example for
continuity with the original replay. Smaller steps are not yet validated.
A held power timestamp cannot fill a new five-minute window. Reports
between polls can be missed. Exclude known non-heating valve positions,
non-heating status and auxiliary operation from new step starts. Without
mode telemetry the data describe whole-meter demand. Later changes of
operating mode may affect the outcome.

On a transition from braking or hold to normal, freeze examples completed
before the input window, then predict the median electrical kW in the
last five minutes at 30 and 45 minutes. Keep paired mean absolute errors
against unchanged power. This is rolling prospective scoring. A later
forecast may use a previously scored episode. The separate historical
transfer test uses a single fixed cutoff. There is no counterfactual
controller, claim of energy savings or feedback into PI or HEPS.

A power sensor ending in _power can be paired with its _energy sibling
only on the same registered device and platform, with energy class,
total or total_increasing and Wh or kWh. Verify channel identity on
multi-channel hardware before interpreting results. Show the actual
meter interval, measured difference and estimated cost range in the
quoted price unit. Missing observations, meter resets or incompatible
units suppress affected results. Price bounds use prices seen at polls,
not a billing ledger. The kWh error series treats endpoint kW as constant
over that meter interval. Lowest observed temperature describes the
recovery window, not complete thermal equilibrium.

## Lifecycle and isolation

Only completed learning, paired scores and the last summary are saved.
A separate versioned HA Store is keyed by entry and signal mapping.
Atomic delayed writes use a detached snapshot and background serialization.
Abrupt termination may lose the latest checkpoint. Interrupted samples
and unfinished forecasts are intentionally discarded. The learner keeps
at most 1,024 completed outcomes per horizon. Failed load leaves the
observer unavailable without touching controller or thermal storage.

Run pytest tests, node --test tests/test_panel.mjs and Ruff. With an
isolated Core environment run python -B tests/probes/response_core.py
and the existing receiver and restart probes. Direct RC.6 upgrade and
rollback were checked on synthetic settings and learning snapshots.
Returning to RC.6 leaves the separate observer store unused. Preserve
that store when moving forward again. No production installation or
physical receiver test is part of this candidate.
