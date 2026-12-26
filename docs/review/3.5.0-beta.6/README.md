# 3.5.0-beta.6 review

[Compare with beta.5](https://github.com/TheLordVader/PumpSteer/compare/65f7599baecb3a1d21640a5ce957106a1a4a2fa2...dev/3.5.0-beta.6)

A valid control cycle at minute zero is followed by a change of outdoor sensor availability during a service call at minute 29. At minute 31 the original memory must have expired. Previously both live control time and, with complete coverage, the restart snapshot could be renewed before the final sensor check. A partial update could advance the live clock even when the persisted timestamp stayed correct.

Run `python -m pytest -q tests/test_restart_continuity.py` for Base and HEPS, full and partial coverage, with and without another restart. Review the ordering in sensor.py. A valid interval-limited cycle can still update memory. Input validity is distinct from physical reception. Output accounting and safety handling remain independent.

No storage migration or change to PI tuning, price thresholds, heat source detection or safety limits. The automated checks use simulated devices. Field verification is pending.
