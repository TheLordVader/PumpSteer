# PumpSteer 3.4.1-beta.4

Development candidate from 25d325f. Only the passive response monitor changes at runtime. No changes to the forecasting algorithm, settings, actuator path or thermal history.

## Two regressions to verify

1. A Min/Max sum can keep reporting while a numeric phase stops reporting. Each registered member now needs a valid HA last_reported timestamp in the same trailing five minutes used for the power median. The left edge is excluded. An unchanged value with a new report qualifies. A new total by itself cannot renew a member. HA report time does not certify physical sample time. Missing reports interrupt the observation and discard unfinished windows.
2. Changing members without changing the helper name used to reuse learned responses and error scores. The existing per-source storage key for sums now includes sorted channel identities from the HA registry. Reordering members preserves the key. Switching back restores that combination's completed history. Renaming the helper or recreating a registry entry may start a separate history. Earlier unlabelled aggregate stores remain on disk because their historical membership cannot be proven. Direct sensor keys remain unchanged.

Support covers explicit sums of registered, individually observable channels. Unresolved, duplicate, self-referencing or nested helper members cannot be qualified. Other integrations may obscure the hardware behind a stable ID. A changed electrical connection without any registry change cannot be detected.

## Offline verification

- Run python -m pytest -q tests/test_response_members.py. The stale numeric member and same-helper membership cases both fail on 25d325f. All 15 cases pass here.
- Run tests/probes/response_core.py in isolated Home Assistant Core 2026.12.2. The two processes reuse the same HA registration. Verify separate two- and three-channel predictions, reversed order, preserved legacy data, direct sensor history and interrupted pending work.
- Python 3.12, 3.13 and 3.14 passed 1,390 tests each. Panel tests passed 31 cases. Chromium covered Swedish and English at four widths. Simulated RC.6 upgrade, reload and rollback preserved configuration and learning. Base and HEPS traces each matched over 394 cycles and 321 simulated calls.
