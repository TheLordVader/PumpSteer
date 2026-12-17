# 3.4.1-beta.11 · Zone alarms and temperature report times

Review against f61acbaa286bd007327e304113d69503f6f22694 (beta.10).
No new settings or dependencies. No changes to the controller, forecasts,
learning models, receiver, or weather cache.

## Which time counts?

By default, the age limit refers to the latest report to Home Assistant.
An unchanged value may be reported again. A receipt does not prove that the
device measured the temperature again. Allow for normal reporting intervals.
For indoor or outdoor sources that provide a separate temperature_reported_at
attribute, the age limit applies to that original temperature report. The
publisher must keep the time and value together, even across a restart. An
unrelated update must not refresh this time. Keep clocks synchronized.

Use an ISO date and time with a zone, for example 2026-10-11T11:30:00Z or
2026-10-11T13:30:00+02:00. The parser accepts T or a space, minutes with
optional seconds, optional fractional seconds, and Z or a signed hour offset
with optional minutes. Prefer the formats above. Precision is microseconds.
An explicit malformed, null or future time invalidates the reading. Omitting
the attribute entirely retains HA receipt semantics. No inference from other
attributes, radio activity or a specific vendor.

## Regression cases

- Review utils.parse_temperature_time before datetime conversion. Python alone
  normalizes some invalid offsets and accepts arbitrary date separators.
- In extra_zones, retain the last accepted time and value for each matching
  zone across invalid observations and restoration. An older warm packet cannot
  clear a newer low alarm. Reject conflicting values for one explicit source
  instant. A valid unchanged low reading still satisfies the configured delay
  without an extra report. Invalid input cancels a pending delay. Existing
  hysteresis and the final notification check still apply.
- Check tests/test_extra_zones.py and tests/test_temperature_composition.py.
  Vary elapsed time, offsets, gaps, equivalent instants and restored episodes.
  Older snapshots do not contain the new ordering fields. No timestamps are
  invented for those snapshots. Source ordering outside zone monitoring
  remains the publisher's responsibility.

## Verification

Run pytest -q tests and node --test tests/test_panel.mjs. Local verification
covered Python 3.12–3.14, 33 panel tests and 20 independent challenge cases.
Simulated Base and HEPS matched beta.7 and beta.10 on ordinary inputs for
394 cycles and 321 service calls each. Comparison with upstream v2.3.0
retains the existing differences. A weather simulation over 2,880 pairs gave
288 service calls with controller first or parallel updates, 576 with separate
diagnostics first. No real equipment, performance or savings claims.
