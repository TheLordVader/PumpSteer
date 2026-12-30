# PumpSteer 3.6.0-beta.11 review

Compare this branch with 3.6.0-beta.10 at `c94cfc3`. This is a development candidate. Existing options and the price planner are unchanged.

## Control changes to challenge

- Change a valid temperature during receiver dispatch. The interrupted cycle cannot confirm the receipt, renew PI memory or run control twice. Historical continuity is retained only with the same valid inputs. Check missing, invalid and replaced sensors separately.
- Exercise Relay Guard with an already confirmed output and an active relay. Repeat after expiration, a write failure, a bypass and a cold start. The periodic watchdog write is still required. A routine check alone cannot activate the relay.
- Drive the simulated outdoor signal to its ceiling for several hours. Check the integral on both sides of saturation and after a cold front. A negative baseline can be legitimate. Compare the effective HEPS overlay after the ceiling. Test the separate cold limit too.
- Edit the ceiling for disabled preheating after a successful candidate cycle. Only compatible inactive settings may reuse the additional memory fingerprint. Keep settings unchanged on first upgrade.

## What Learning can tell you

A bounded restore record extends the existing low-load observation without altering the physical cooling model. Natural transitions into low and higher load are descriptive. A load change alone cannot identify compressor output. A brake release has a separate clock starting at the first cycle without an applied price reduction. It includes the downstream lag once. Completed checkpoints at 15, 30, 60, 90 and 120 minutes survive an interruption. Only complete release follow-ups can verify the continued drop. A return to target outside the window is unknown.

At release we freeze a forecast from previous comparable releases. Scale the median drop per degree of indoor–outdoor difference by the current difference. Score the observed fall to the minimum against persistence, a fixed 0.10 °C drop and the previous median. Use at most one scored forecast per 24 hours within the rolling month. A one-sided paired sign check against each reference at 5% requires at least five decisive wins with no losses at the smallest sample size. Mean absolute error must improve as well. Check cold extrapolation, underprediction and loss of qualification. This screen limits repeated evidence from a single day. It cannot guarantee independence or future performance.

Shadow evaluation observes HEPS only. If the estimated fall reaches the economic comfort floor while HEPS still requests braking, record the first early release suggestion. Stop counting lead time at the observed taper or end. Incomplete or unqualified periods cannot establish agreement. No alternate controller is run. The comparison does not predict the temperature or cost under a different policy. A rolling 30-day count is limited to 128 evaluated periods for bounded storage. The new record is ignored and can be dropped on a downgrade. Preserve a snapshot before rollback if needed.

[Swedish mobile example with synthetic evidence](sv-mobile-qualified.png) · [English desktop example without history](en-desktop-empty.png)

## Reproduction

Run from the root using the repository test environment.

```sh
ruff check
ruff format --check
python scripts/check_version.py
python scripts/check_installation.py custom_components 3.6.0-beta.11
python -m pytest -q tests
node --test tests/test_panel.mjs
python tests/probes/base_output_parity.py --reference ../official-v2.3.0
```

The last command expects a separate local checkout of the official reference. In particular inspect `tests/test_response.py` for the forecast clock, disqualification, sensor continuity and side-effect comparisons. Compare saved PI, HEPS and legacy learning, billing, service calls and output under identical inputs with and without a qualified shadow. Site recordings are private and excluded from this branch.
