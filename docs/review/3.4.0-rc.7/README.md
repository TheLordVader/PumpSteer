# PumpSteer 3.4.0-rc.7

[Compare with RC.6](https://github.com/TheLordVader/PumpSteer/compare/b94a83b...dev/3.4.0-rc.7) · [RC.6 review](../3.4.0-rc.6/README.md)

This candidate supersedes the earlier local stable preparation. Two changes from the 3.4.1 work were replayed on b94a83b. Only the panel, sensor restore data and version fields differ in the integration. No settings, entities, activation or economic policy changes.

## Overview

The price chart follows temperature and daily controls. A compact Ohmigo step expands into a warning on a blocked write. Full receiver data, forecasts and technical details remain under Diagnostics. Inactive supplementary heat uses one line. Activity, residual heat, replacement and unknown sources retain the detailed presentation.

Chromium previews use synthetic entities and stand-in HA icons. Both languages passed navigation, ordering and width checks at 360, 390, 1100 and 1440 CSS pixels. Home Assistant themes and real devices may differ.

| Language | Idle on mobile | Replacement on desktop | Lost receiver metadata | Diagnostics |
|---|---|---|---|---|
| Swedish | [Overview](sv390.png) | [Overview](sv1100.png) | [Warning](sv-alert.png) | [Details](sv-debug.png) |
| English | [Overview](en390.png) | [Overview](en1100.png) | [Warning](en-alert.png) | [Details](en-debug.png) |

## Restart and safety

RC.6 can start preheating again after a restart during an already spent budget. RC.7 stores the two peak boundaries and elapsed minutes in existing HA restore data only when time has been spent. No independent storage writes or polling. A current price plan must qualify the next action. Downtime is excluded and no output is resumed by the new fields. Disjoint peaks have separate budgets. Invalid or expired windows are ignored.

A first upgrade from RC.6 cannot reconstruct minutes that RC.6 never saved. Schedule an upgrade outside active preheating. A crash may lose time since HA last persisted the state. Existing controller expiry, strategy resets and safety rules still apply. RC.6 can read the original fields on rollback but does not retain the new budget.

## Offline verification

- Python 3.12, 3.13 and 3.14 passed 1,286 tests each. Node passed 31 panel tests. Ruff and version consistency passed.
- Direct RC.6 to RC.7, reload and rollback preserved synthetic configuration, entity identity, thermal and adaptive history and source profiles. Base and HEPS with preheating enabled and disabled matched RC.6 in uninterrupted traces of 394 cycles and 321 calls each. The v2.3.0 comparison report matched RC.6 including known differences.
- Isolated Core 2026.12.2 restored a pending RC.6 fireplace comfort watch across staggered temperature reports. Output probes used simulated receivers at 0.1 and 0.5 degrees. No physical commands or field savings are claimed.

## Remaining work for 3.4.1

Evaluate metered full-cycle cost, recovery and displaced PI heat under comparable comfort and final stored energy. Separate auxiliary heat, hot water and external sources. Investigate condition-dependent pump response before changing preheat timing. Review missing post-peak tariffs and possible overlap of heat estimates in shared air. The previous sensitivity study showed both signs of cost change with a truncated price horizon. It does not justify a universal cutoff. Consider separating HEPS coordination only if further changes warrant it. Keep MQTT freshness and modulating-pump forecast validation separate. Rebase future work on the final 3.4.0 baseline without replaying these two fixes.
