# PumpSteer 3.5.0-beta.1

Development candidate based on 3.4.1-beta.19 (250da5f). Direct upgrade reference 3.4.1-beta.18 (e24cb5c). No intermediate installation is required.

## What changes

Base follows the simple PI and price path. HEPS keeps planning, comfort protection, thermal options and its own preheat budget. The separate Adaptive Base overlay, recovery learner, preheat learner and their configuration and display have been removed. A saved Base experiment now runs ordinary Base. A HEPS installation stays on HEPS. Old flags cannot enable a third control path. Historical releases remain available.

The panel still shows the house cooling model. The image uses synthetic Swedish values. Its quality indicator describes the model and does not establish savings.

![Swedish Base learning section with cooling statistics](learning-sv.png)

## Compatibility checks before installation

- Check templates, dashboards and history queries. Use `heps_thermal_active` for `heps_adaptive_active`. Replace `thermal_tau_ci_low_hours` and `thermal_tau_ci_high_hours` with `thermal_tau_iqr_low_hours` and `thermal_tau_iqr_high_hours`. These are empirical quartiles. Remove references to the retired overlay's `adaptive_*` and `experience_*` outputs.
- Preserve the original integration and HA backup. Replace the entire package together, including the frontend. Check strategy, room coverage, receiver precision and cap after upgrade. Keep economic options as configured. The new code ignores old learner records and stops exporting them. Restoring those retired learners requires the original backup. No historical Recorder rows need deletion.
- Direct rollback uses the previous version and its compatible state. Restore the matching backup for an exact prior snapshot. A changed control basis or an expired sample must prevent reuse of the integral.

## Review evidence and limits

Run `python -m pytest -q`, `node --test tests/test_panel.mjs`, Ruff check and format verification and `python scripts/check_version.py --tag v3.5.0-beta.1`. See [the beta.19 guide](../3.4.1-beta.19/README.md) for restart and pricing corrections carried forward. The regression matrix compares 394 ordered cycles per strategy at three cap settings with the overlay off. Check the duplicate field against the retained field before comparing decisions and rounded calls. Exercise the disabled legacy option separately.

The candidate removes two modules, reads a shared price source once per cycle and reuses weighted statistics until samples change. A synthetic Core round trip covers control memory, thermal records, fallback and simulated receivers. It cannot verify plant behaviour, consumer compatibility at every site or net savings.
