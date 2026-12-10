# Fireplace heat substitution verification

Implementation: `5180e8e5821a8fe8b5cd3e3db68a37500542f8f1`. Baseline: `d0b8a20330f6132d1ce6c0ca996459ed83c2c6e5`.

## Offline results

- The paired replay used the same recorded inputs for both versions. With complementary heat influence disabled, all 398 replayed cycles agreed on control output, operating mode and receiver commands.
- With influence enabled, 10 of 38 simulated receiver commands changed after rounding, all towards lower primary heating demand. This establishes that the adjustment can reach the receiver interface. The replay holds measured temperatures fixed and cannot establish the energy, comfort or cost outcome of those alternative commands.
- A synthetic test exercised residual heat, withdrawal of the adjustment when PI already covered the contribution, and a smaller subsequent adjustment after a comfort shortfall. The learned shortfall survived profile export and restore.
- 1,121 Python tests and 19 panel tests passed. Ruff and the repository version check passed. The Base replay against official v2.3.0 retained the previously documented differences in startup grace, fallback, combined temperature inputs and the daylight-saving transition.

The synthetic regression can be run with `python -m pytest tests/test_external_heat.py -k replacement_budget_and_observed_recovery`. Installation traces and operating data are excluded from this public evidence.

## Economic evaluation

Evaluate a complete episode from before firing through active heat, residual heat and recovery, until comfort and heating demand have returned to comparable conditions. Mark unfinished or interrupted episodes separately. Sum purchased energy multiplied by its applicable price in each interval, including rebound heating and any metered change in other paid heat sources. Record comfort shortfall alongside cost. Account for incremental fuel cost if the comparison involves a different amount of fuel.

Estimate net benefit only against a credible baseline with comparable initial comfort, weather, prices and source use. The reported replay ended during firing. Recovery cost and realized net savings remain unmeasured.

## Review corrections

Continuous detector-to-HEPS tests exercise a fireplace with temperature alone and with temperature plus power. Both cases cover ignition, heat reaching the comfort sensors, a 0.2 °C shortfall during residual heat, sensor loss and return, changed weights and a changed set of inputs inside a composite sensor. The panel reports the fireplace contribution to the control signal before receiver rounding, in Swedish and English.

The corrected candidate passed 1,123 Python tests and 20 panel tests. With influence disabled, the 398-cycle replay matched the original candidate, including all 38 simulated commands. Enabling influence changed 11 of those commands on the same recorded inputs. The recording ends during firing, so it cannot establish the cost or comfort outcome through recovery.

## Switching influence during an episode

Two controller tests change the existing option through the options listener during firing and during residual heat. On activation the current comfort temperature becomes the earliest reference for substitution. A later rise on comparable inputs permits an adjustment. Disabling influence removes the adjustment while observation continues. The tests also change and restore contributors of a composite comfort sensor while influence is off, then re-enable influence. The earlier episode cannot supply evidence of heat spread across that change.

The two tests reproduce premature substitution on `22a2351`. The corrected candidate passes all 1,125 Python tests and 20 panel tests. The disabled replay matches all 398 cycles and 38 simulated commands of the preceding candidate.

## Restart and upgrade

The existing Home Assistant extra restore data now carries a small per-room observation checkpoint and completed braking samples from validated segments (up to the existing 240-sample window). Completed adaptive experience can survive a restart while adaptation is disabled. Older snapshots with only learned profiles or thermal summaries still load.

Resuming fireplace observation requires matching source, kind and comfort inputs, with new source and comfort reports after restart. The detector reuses its 65-minute comparison horizon. A fresh comparison establishes the starting temperature for replacement. No previous command is applied. A pending comfort watch can resume within its original window, including after the fire ends. A missed change of target, uncertain source or comfort deficit already incurred during the gap cannot be attributed to an intervention. An interrupted burn cannot teach a full duration or spread. Thermal validation starts a new measured segment after restart.

Offline tests cover firing, residual heat, post-fire recovery, changed inputs, stale or corrupt checkpoints, clock rollback and disabled adaptation. All 1,137 Python tests and 20 panel tests passed. The disabled Recorder replay matched all 398 cycles and 38 simulated commands of the preceding candidate. With 240 synthetic qualified samples, the compact JSON sample payload was approximately 5 KB. The implementation uses the existing HA restore mechanism without a new service, timer or database query.

### Cold start with staggered sensors

The isolated Core 2026.11.2 probe loads a synthetic post-fire comfort watch from HA restore storage and runs the normal Core start event. On `ed8ebfb`, the pre-start safe-mode poll erased the recovery record. The correction keeps the saved watch pending while required temperature reports arrive. Live replacement and active monitoring still stop in safe mode.

With only the outdoor report, PumpSteer selected the outdoor fallback. With one of two comfort sensors it resumed ordinary regulation and kept the watch pending. After both comfort sensors and the stove reported on the original basis, the watch resumed with zero replacement offset and recorded a subsequent 0.2 °C shortfall. A later loss of both comfort sensors stopped live monitoring. The probe uses synthetic prices and readings and has no physical output destination.

Run `python tests/probes/fireplace_restart_core.py` in an isolated Home Assistant Core environment. All 1,137 Python tests and 20 panel tests passed; the 398-cycle replay with influence disabled matched the preceding candidate.
