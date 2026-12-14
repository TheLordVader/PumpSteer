# PumpSteer 3.3.0-beta.3

## Relay Guard

An unchanged temperature can arrive with a new `source_report_clock` during dispatch, stabilization or relay verification. The guard now checks both event snapshots and revalidates the live control inputs. Only a clock-only update with a valid unchanged temperature and identical remaining attributes can pass. A missing snapshot, source change, sensor outage or changed temperature still interrupts confirmation, even when the previous value returns immediately.

The simulated receiver tests cover all three phases and check the receipt used by savings accounting. If a change arrives during verification, the relay command may already have been sent. Withholding the receipt does not undo that command. A confirmed transfer alone does not establish physical delivery or energy savings.

After an authorized installation, compare several scheduled writes with the relay, receiver temperature and accounting status. If the behavior regresses, restore the previous integration and its matching configuration from the verified backup.

## Outdoor sensor recovery

When a backup outdoor sensor is active, changing the primary after one valid recovery cycle could let the replacement take over immediately. PumpSteer now remembers which primary supplied that cycle. A replacement needs two consecutive valid control cycles while the backup remains available. A valid primary still takes over immediately if the backup fails.

A valid backup can also satisfy the outdoor availability check when selecting an unavailable primary or enabling adaptive control. A missing primary is still rejected. The configuration tests cover stale, restored and incompatible backup readings.

The regression in `tests/test_temperature_composition.py` exercises the options listener with weighted indoor sensors and a simulated receiver. It checks both backup states and reuses an unchanged temperature report on the second cycle. Existing freshness limits still apply. No new settings, stored data changes or panel changes are required.

Verification covers synthetic inputs and outputs. Physical failover and receiver behavior remain unverified.

[Compare with 3.3.0-beta.2](https://github.com/TheLordVader/PumpSteer/compare/9a7d704521ef634919fb3d217d463a54fc8eafd2...fix/primary-outdoor-3.3.0-beta.3)
