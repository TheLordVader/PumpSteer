# 3.6.0-beta.1 review

[Compare with 3.5.0-beta.6](https://github.com/TheLordVader/PumpSteer/compare/5e8a4000326481d32908d8e1259a61eb18e72ddf...dev/3.6.0-beta.1)

Major architectural simplification and economic optimization release built on top of verified `3.5.0-beta.6` (`5e8a400`).

## Highlights
- **User-configurable comfort bounds (relative to `target_temperature`):** optional `eco_setback_c`, `max_comfort_drop_c`, and `max_preheat_rise_c` options. Ordinary HEPS braking respects `eco_floor_c`; only extreme spikes may dip toward the hard `comfort_floor_c`.
- **Economic preheating:** 6–12 h lookahead selecting the highest-value expensive block, uncertainty/storage/COP discounting, weather-weighted need, currency-scaled minimum arbitrage margin, and target-based control that clears stale negative PI integral.
- **External heat & PI unwind:** removed low-yield `replacement_offset` logic; HEPS now unwinds deeply negative PI integrals faster (`2.5×` below `-1.5`) even after fireplace afterheat ends without resetting mild steady-state integrals.
- **Technical debt cleanup:** removed `response_monitor.py`, `power_response.py`, `heatpump_advice.py`, `thermal_shadow`, legacy `braking_samples` tracking, and redundant option toggles; unified `ThermalModel` around restartable idle cooling segments (`8` core attributes instead of `36`).

Base strategy, Ohmigo safety/resolution, Relay Guard, Extra Zones, Temperature Input Guard, Safe Mode, Signal Ceiling, Holiday Mode, and `3.5.0-beta.6` control-memory validity remain intact.
No storage migration is required; older options are safely ignored without breaking rollback to `3.5.0-beta.6`.
