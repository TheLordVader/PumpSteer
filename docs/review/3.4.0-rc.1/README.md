# PumpSteer 3.4.0-rc.1 · Antigravity review

**Scope** — Independent code and offline review of the owner's development branch. No release, tag, production access, activation or hardware test is part of this review.

[Full comparison with the deployed beta.3 source](https://github.com/TheLordVader/PumpSteer/compare/01775097013e20f5893d3e0bce0bda1e64e229bc...dev/3.4.0-rc.1) · [Thermal changes after integration](https://github.com/TheLordVader/PumpSteer/compare/c04224b504904198a3d1c8f14910e42e583bd1bf...dev/3.4.0-rc.1)

Record the full reviewed HEAD and CI run URLs. Pin both comparisons to that SHA when recording findings. Report each finding with severity, file, line, failure condition, consequence and a minimal synthetic reproducer. Explicitly identify any remaining safety, data integrity or compatibility blocker.

## Lineage

| Revision | Scope |
|---|---|
| `01775097013e20f5893d3e0bce0bda1e64e229bc` | 3.3.0-beta.3 baseline |
| `352acdadc9f859d7af5a8ac42d63935a81d18dfd` | [Sensor contracts](../3.3.0-beta.4/README.md) |
| `4965131592ade9b7290489c3ee55bbb2a859d5ea` | [Optional decimal dispatch](../3.3.0-beta.5/README.md) |
| `28870c1be2764aac911055d1e55690d189362e88` | [Sidebar options](../3.3.0-beta.6/README.md) |
| `c04224b504904198a3d1c8f14910e42e583bd1bf` | Merged both children of beta.4. Conflicts were confined to version and documentation files. |

Upstream reference [JohanAlvedal/PumpSteer b5bc44f](https://github.com/JohanAlvedal/PumpSteer/tree/b5bc44f723e44953e79a8cb2bff60505d26a1958) includes PR #300. The thermal code and regression tests adapt [88b0620](https://github.com/JohanAlvedal/PumpSteer/commit/88b0620e361c56bab7fd9fb9e0b3d17b3d67fe37) and [388aad7](https://github.com/JohanAlvedal/PumpSteer/commit/388aad762b53ffe894ab887b688cd660c41d6b55). The repository license and upstream ownership details are retained.

## What to challenge

1. **Learning and migration.** Trace `ThermalModel.end_validation_session`, `restore_diagnostics` and the controller's extra restore data. Existing checks for external heat, residual heat, solar gain and pump activity still apply. The clean-session estimator, out-of-sample errors, thermal time constant, historical samples and HEPS coupling remain separate from the fitted cooling coefficient used for diagnostics. Short sessions can still contribute learning. New prediction validations require 60 minutes and an observed drop of at least 0.1 °C or a predicted drop of at least 0.3 °C. These gates can delay diagnostic refitting. They address short-window quantization. The lower-level sample and robust-learning gates are unchanged.
2. **Quality.** Confidence is a heuristic. A model with no predictive evidence or errors as large as its signal is capped at 50%. Relative MAE uses the observed mean drop with a 0.1 °C floor. Legacy causal MAE retains its count. The missing share of its scale is weighted at 0.1 °C. Only measured sessions count toward the published mean. Check the 27 old plus two new regression in `test_thermal_confidence_scale.py`. Earlier noncausal validation remains excluded by the existing basis check.
3. **Passive forecasts.** Follow `sensor.py` from completed output handling to `_report_shadow`. Under stable braking, a fitted model issues one fixed set of 60, 120 and 180 minute predictions. The first interval uses measured outdoor temperature. Subsequent intervals reuse the existing UTC weather profile when complete, otherwise the horizon uses constant outdoor temperature. There is no extra weather request. A five-minute observation gap limit and two minutes of target tolerance follow upstream. Test DST, missing hours, comfort release, source changes, standby reports, receiver failure, sensor loss and restart. Completed horizons survive interruptions. Outstanding targets cannot score across a restart. Missing predictions stay unavailable. Compare signed cooling error, MAE, bias and skill against a no-change baseline. Check that no score feeds PI, HEPS, relay permissions or learning. Verify the three bounded summaries in extra restore data and Recorder exclusion of `thermal_shadow`.
4. **Receiver safety.** Review `ohmigo.py`, `relay_guard.py`, `adaptive.py` and the sensor's output accounting. Decimal mode is opt-in. Loss of compatible metadata blocks decimal dispatch. A changed target, capability loss or a grid change cannot renew a previous grant. Verify keepalives, adaptive limits after quantization, startup, reload, stale data and retry. A service call and relay confirmation do not establish physical transfer. The independent generic output still receives the original numerical value.
5. **Settings and privacy.** Compare native options validation with the sidebar. Six groups use Home Assistant administrator options flows. Inspect stale edits, lost responses, interrupted navigation, keyboard submission and unchanged fields. Check diagnostic export against its numeric and enum allowlists. Configuration dumps, free text, entity IDs and templates must stay out of the download. Rooms, observation calibration and complementary source definitions remain in the native integration form.

## Offline evidence and reproduction

Use isolated clean source trees and synthetic receivers. Set `BETA3` to the clean beta.3 checkout above and `OFFICIAL` to upstream v2.3.0 at `1011e5de6ab737f8c0832af501b4ddf1b157635b`. Run from the RC root. The version check compares strings only.

```sh
git rev-parse HEAD
git diff --check 01775097013e20f5893d3e0bce0bda1e64e229bc HEAD
git merge-base --is-ancestor 4965131592ade9b7290489c3ee55bbb2a859d5ea HEAD
git merge-base --is-ancestor 28870c1be2764aac911055d1e55690d189362e88 HEAD
python -m pytest -q tests/
node --test tests/test_panel.mjs
ruff check
ruff format --check
python scripts/check_version.py --tag v3.4.0-rc.1
python -B tests/probes/base_output_parity.py --reference "$OFFICIAL"
python -B tests/probes/rc_340.py "$BETA3"
```

| Check | Local result |
|---|---|
| Python and panel suites | 1,233 and 26 passing |
| Default Base and HEPS against beta.3 | 394 cycles and 321 synthetic service calls per strategy, matching captured fields including command payloads, timing and HEPS attributes |
| Restored beta.3 to RC, RC restart and return to beta.3 | Original fixture fields preserved, including weights, level, controller ID, unknown option, clean sessions, OOS errors, validated samples, recovery and experience snapshots, fireplace profile and ramp. No restored output permission. |
| Official Base reference | Existing differences limited to extended source grace, fallback, composed sources and the repeated DST hour. Respectively 1, 10, 5 and 4 cycles with different rounded commands. |
| Supplemental HEPS decimal simulation | 134 of 160 number writes differed by up to 0.2 °C. No schedule or decision differences in the replay. |
| Core 2026.12.2 | Cold start, safe fallback, staggered rooms and resumed observation. Number handler before ACTIVE, loss and recovery, failed service and successful retry. Synthetic setpoints −3.5 and −3.3 °C. |
| Sidebar | Isolated Core options manager accepted valid edits and rejected stale and invalid writes. Chromium used serialized Core forms and simulated HTTP responses. Six groups, opt-in field, draft preservation and JSON download passed at 1150 px Swedish and 390 px English. |

In a separate offline environment with Home Assistant Core 2026.12.2, run the following. Both receiver paths use fake local services.

```sh
workspace=$(mktemp -d)
python -B tests/probes/fireplace_restart_core.py
python -B tests/probes/ohmigo_active_core.py "$workspace/legacy" legacy
python -B tests/probes/ohmigo_active_core.py "$workspace/tenths" tenths
```

Check HACS Validation, Hassfest and the Python 3.12–3.14 matrix on the exact candidate SHA. Pylint is advisory in the existing workflow. Browser checks did not exercise a live HA frontend or its icon assets.

## Review images

Synthetic data only. [Swedish settings](sv.png) · [English mobile layout](en.png)

![Passive forecasts and diagnostic fields](diagnostics.png)

## Decision and rollback boundaries

Block deployment for any unexplained command difference, lost history, changing identifiers, false output receipt, options overwrite, forecast-to-control dependency or failed required check. The offline result covers representative fixtures, not a live database or physical resolution. No production backup, installation or activation was performed.

A future authorized rollout should verify the existing private backup and manual fallback first. Keep 0.5 °C and all previous control choices through initial observation. Compare ordinary write cycles, selected sources, PI, HEPS, relay status and stored learning. If a rollback is authorized, return to the exact beta.3 source and verify configuration and history against the pre-change baseline. Preserve newer data before any backup restoration. Older code will not retain new forecast summaries. Physical tenths, any change in control mode and publication each remain separate decisions.
