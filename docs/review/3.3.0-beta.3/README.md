# PumpSteer 3.3.0-beta.3

When a backup outdoor sensor is active, changing the primary after one valid recovery cycle could let the replacement take over immediately. PumpSteer now remembers which primary supplied that cycle. A replacement needs two consecutive valid control cycles while the backup remains available. A valid primary still takes over immediately if the backup fails.

A valid backup can also satisfy the outdoor availability check when selecting an unavailable primary or enabling adaptive control. A missing primary is still rejected. The configuration tests cover stale, restored and incompatible backup readings.

The regression in `tests/test_temperature_composition.py` exercises the options listener with weighted indoor sensors and a simulated receiver. It checks both backup states and reuses an unchanged temperature report on the second cycle. Existing freshness limits still apply. No new settings, stored data changes or panel changes are required.

Verification covers synthetic inputs and outputs. Physical failover and receiver behavior remain unverified.

[Compare with 3.3.0-beta.2](https://github.com/TheLordVader/PumpSteer/compare/9a7d704521ef634919fb3d217d463a54fc8eafd2...fix/primary-outdoor-3.3.0-beta.3)
