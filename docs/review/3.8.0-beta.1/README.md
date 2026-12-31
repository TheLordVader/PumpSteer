# Reviewing 3.8.0-beta.1

The development base is 3.7.0-beta.11 (c1c986f). Also compare the upgrade path from 3.7.0-beta.9 (d529e2e). This branch is a review candidate.

## Decision path

- Read price_planner.py and strategy.py together. The chart reuses the control decision for the current period. Remaining rows are projections. The displayed comparison price includes the waiting penalty and assumed efficiency. It is neither a meter reading nor a saving.
- Try a 30-minute peak ten minutes into the first quarter. A cached forecast must not keep showing the initial brake when the current decision is to abstain. Missing current prices cannot substitute a future price. Overlapping quarters cannot complete a two-hour recovery window.
- Ordinary PI handles room warming. Verify fireplace detection, the existing integral guard, afterheat and blocked learning with simultaneous heat sources. No direct fireplace offset is reintroduced.

## Evidence and compatibility

- Replay a report five minutes into an hour followed by silence. A room needs evidence after the preceding checkpoint to verify the last segment. A late unchanged report can corroborate an endpoint when received. A changed value cannot reconstruct it. Also test a changed reading spanning two hours at the end of one hour. Retain the usual sample tolerance for schedule jitter. Check peer rooms, repeated equal reports, different weights and interrupted sessions.
- Restore saved events while sampling is paused. Match by physical identity. Display-only room metadata must not change the stored observations. Learning and shadow evaluation remain passive.
- No new settings, dependencies or restore keys. Preserve pre-upgrade state before downgrade. Older readers cannot preserve every field added in later versions.

Run from the root with the repository test environment.

```sh
python3 scripts/check_version.py
python3 -m pytest -q
node --test tests/test_panel.mjs
ruff check custom_components tests
ruff format --check custom_components tests
```

Include the independent HA Core probes with synthetic receivers in a disposable environment. A service acknowledgement is not proof of a physical change. Compare total cost through recovery and terminal heat before claiming an economic improvement. No measured field savings are claimed.
