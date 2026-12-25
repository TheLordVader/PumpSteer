# PumpSteer 3.5.0-beta.2

Development candidate based on `3.5.0-beta.1` (`2cbad66`). Direct upgrade reference `3.4.1-beta.18` (`e24cb5c`). No intermediate installation is required.

## Intentional control fixes

- **F1 (deferred restart block proof):** `ControlMemory.record_cycle()` preserves `heps_block` while `resume_from` is still waiting for full indoor coverage or primary outdoor recovery.
- **F2 (independent HEPS preheat budget):** `PreheatBudget` tracks spent preheating minutes per peak window independently of PI 30-minute holds, internal update errors, temporary `summer_mode`, `aggressiveness=0`, and live strategy roundtrips.
- **F3 (consistent reference price weighting):** `_compute_reference_price()` keeps one temperature basis across the full horizon when weather or solar data covers only part of the price horizon.

## Behavior-preserving simplification

`sensor.py` now delegates state lifecycle, price parsing, passive extra zones, passive telemetry, and Base/HEPS control decisions to focused modules (`control_memory.py`, `electricity_price.py`, `extra_zones.py`, `telemetry.py`, `strategy.py`). Restore keys, learning history, safety checks, Ohmigo, Relay Guard, and external interfaces remain unchanged relative to `3.5.0-beta.1`.

## Upgrade and rollback notes

- Replace the entire `custom_components/pumpsteer` directory together, preserving your prior backup of `3.4.1-beta.18` and HA restore data.
- Upgrade during a calm period outside an active HEPS price block because `3.4.1-beta.18` does not persist `heps_block`.
- Keep `preheat_boost_enabled`, `solar_planning_enabled`, and `heps_thermal_coupling_enabled` disabled until separate field approval.
- Check external templates against retired `3.5.0-beta.1` attributes (`heps_adaptive_active`, `thermal_tau_ci_*`, `adaptive_*`, `experience_*`).

## Verification

Run:

```sh
python3 -m pytest -q
node --test tests/test_panel.mjs
ruff check
ruff format --check
python3 -B scripts/check_version.py --tag v3.5.0-beta.2
```
