# 3.4.0-rc.4 · Independent review

Base commit 75bdc5bf82bb40501cfb2e0f59ff4de7e22ad42d. Review the change in ExternalHeatTracker._update_room and tests/test_external_heat.py. Retain the [RC.3 checks](../3.4.0-rc.3/README.md).

A negative room baseline lets an initially cold room catch up to the weighted indoor temperature and satisfy the weak relative slope test. For a fireplace, that path now also requires the local reading to exceed the current weighted temperature. Moderate and strong evidence remain independent. Other source types, PI, HEPS, output limits, history format and temperature age limits are unchanged.

Challenge a cold room heated slowly by its own stove, passive heat spread above the house mean, source ordering, sparse reports, multiple stoves and restart. This is a conservative classification heuristic. A weak real fire in a cold room may be detected later. Temperature alone cannot prove ignition.

Private Recorder replay, no measurements included here. A single-fire trace reproduced the second false positive on RC.3. RC.4 retained the first source and its tail with no second episode. The replay starts with fresh detector history and cannot reconstruct every report or saved profile. A separate two-fire trace had identical serialized outputs across 4,924 cycles, including 236 simultaneous active observations and 1,163 overlapping active or tail observations. Replays use recorded control inputs and cannot estimate savings.

Offline checks passed on Python 3.12, 3.13 and 3.14 (1,270 tests per interpreter), Node (30), Ruff, version check, isolated Core 2026.12.2 cold start and both simulated output grids. Base and HEPS each matched RC.3 for 394 synthetic cycles with 321 service calls. Configuration and learning survived round trips to RC.3 and 0177509. Official 1011e5d Base differences remain confined to the reference probe's existing four cases.

Run pytest tests, node --test tests/test_panel.mjs and the probes under tests/probes. For the direct RC.3 round trip use a scratch copy of rc_340.py with DEPLOYED set to the base SHA above. No field configuration or activation is part of this candidate.
