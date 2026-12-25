# PumpSteer 3.5.0-beta.3

Development candidate based on `3.5.0-beta.2` (`ef18515`). Direct upgrade reference `3.4.1-beta.18` (`e24cb5c`). No intermediate installation is required.

## Intentional control fixes

- **F4 (preheat budget across Base restarts):** `ControlMemory.restore_from_extra()` restores any still-future `PreheatBudget` regardless of active strategy (`base` or `heps`), preventing `HEPS → Base → restart → HEPS` from granting a second preheat window. `record_cycle()` and `hold_or_reset()` prune expired budgets in RAM.
- **F5 (no resurrection of stale resume snapshots):** `ControlMemory.on_strategy_change()`, `summer_mode`, and entering `aggressiveness=0` discard pending `resume_from`/`snapshot` state while keeping any valid future `PreheatBudget`. Steady-state `aggressiveness=0` restarts with complete indoor coverage preserve PI continuity.
- **F6 (30-minute hold/expiry on update errors):** Internal `async_update()` exceptions call `ControlMemory.hold_or_reset()`, pausing the PI clock during short errors and resetting PI/ramps past 30 minutes while keeping `PreheatBudget`.
- **`heps_had_preheat` restart continuity:** Stored only when `True` so a short restart right after preheating still clears a negative PI integral when braking below target.

## Behavior-preserving simplification

- `strategy.py` is organized around frozen `CycleContext` and `_HepsContext` dataclasses with unified `evaluate_control_step()` dispatch across all six modes. Every function has `<= 7` parameters and `<= 94` lines.
- `ControlMemory` owns brake and preheat ramp stepping; `ExtraZoneController.__init__` accepts `(sensor, ...)` (3 params instead of 12); `telemetry.py` deduplicates power parsing, UTC-hour alignment, and solar estimation; `sensor.py` drops 12 dead/redundant wrappers and replaces verbose compatibility `@property` blocks with `_delegate`.
- Restore keys, learning history, safety checks, Ohmigo, Relay Guard, and external interfaces remain compatible with `3.4.1-beta.18`.

## Upgrade and rollback notes

- Replace the entire `custom_components/pumpsteer` directory together, preserving your prior backup of `3.4.1-beta.18` and HA restore data.
- Upgrade during a calm period outside an active HEPS price block because `3.4.1-beta.18` does not persist `heps_block`.
- Keep `preheat_boost_enabled`, `solar_planning_enabled`, and `heps_thermal_coupling_enabled` disabled until separate field approval.
- Check private HA `.storage/` dashboards/automations against retired `3.5.0-beta.1` attributes (`heps_adaptive_active`, `thermal_tau_ci_*`, `adaptive_*`, `experience_*`).

## Verification

Run:

```sh
python3 -m pytest -q
node --test tests/test_panel.mjs
ruff check
ruff format --check
python3 -B scripts/check_version.py --tag v3.5.0-beta.3
```
