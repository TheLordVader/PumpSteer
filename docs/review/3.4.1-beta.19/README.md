# 3.4.1-beta.19 candidate review

Compare against [beta.18](https://github.com/TheLordVader/PumpSteer/commit/e24cb5cc302f260ea633a9d4cb3d4380792f4bc4). This branch is for review. No installation is required.

## Intentional control changes

1. A temporary backup reading can drive live PI but cannot consume a pending primary snapshot. Require a matching basis on return, including sensor identity.
2. Keep the last complete indoor observation and its original deadline through reduced coverage. Restarts do not renew the 30 minute window.
3. Before bypassing the minimum start duration for an ongoing brake, require evidence of a previously applied brake and matching remaining price slots, unit and boundaries. Re-evaluate the current recovery opportunity and comfort. A fading ramp or a beta.18 snapshot alone cannot establish continuation.
4. When external heat decays before the end of the price horizon, use the same fallback outdoor temperature throughout the demand weighting. The resulting price reference and requested strength can change. Comfort, ramps, limits and receiver rounding still apply.

## Operation and compatibility

New configurations offer Base and HEPS. Existing adaptive settings and learned data stay readable. The legacy Base path remains available to entries with a saved option. No automatic migration or deletion. The independent HEPS preheat budget, fireplace profiles, safety routing and receiver checks are retained.

The live passive power response report and its independent model storage remain. Recorder omits the detailed `power_response` attribute in new history. Earlier history is untouched. Check any external history reports using that attribute. Estimate updates with unchanged visible values are skipped. Consumers should avoid treating repeated unchanged reports as a heartbeat.

![Savings estimate in Swedish using synthetic data](estimate-sv.png)

The estimate uses an assumed energy response. Compare independent meter data over the intervention and recovery window to evaluate real cost.

## Reproduce

Run from the repository root with Python 3.12–3.14, pytest, Ruff 0.15.8 and Node.

```sh
python -m pytest -q tests
node --test tests/test_panel.mjs
ruff check
ruff format --check
python scripts/check_version.py --tag v3.4.1-beta.19
python -B tests/probes/base_output_parity.py --reference /path/to/clean-official-v2.3.0
```

The upstream reference is 1011e5de6ab737f8c0832af501b4ddf1b157635b. Inspect the known differences in fallback, composed sources and the repeated autumn hour separately. Check tests/test_restart_continuity.py for midnight rollover, changed prices, comfort limits, invalid evidence and repeated restarts. Compare with tests/test_heps_planner.py for the reference price. Use simulated receivers only. The offline checks do not prove physical delivery, savings or post-upgrade field stability.
