# 3.5.0-beta.5 • Extra zones

Reference a176490. A zone change or alarm deadline could run outside the
Home Assistant event loop. Core rejected the immediate entity write even
when a later control cycle showed the right value. The shared listener
now uses Home Assistant's callback decorator. No extra polling is needed.

In an isolated Python 3.14 environment with Home Assistant 2026.12.3 run
`python tests/probes/extra_zones_core.py`. Allow a full minute for the timer.
The probe uses a real entity platform, events and service calls. The local
notification sink must receive one alarm and one recovery. The cancelled
episode and unloading must leave no active alarm. No physical devices or
external messaging services are used.

Passive outdoor evidence now uses elapsed time during startup. Restored
budget windows use timestamp comparisons. No new settings, storage schema
or price rules. Compare both strategies and restore saved state in both
directions before approving a field trial. Follow the [installation and
rollback checks](../../INSTALLATION.md#fork-upgrades-and-rollback).
