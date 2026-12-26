# PumpSteer 3.6.0-beta.2 review guide

Development candidate derived from `3.6.0-beta.1` (`43e96ff`).

## Focus areas

- Reinstated `ThermalModel` measurement hygiene and disturbance guards (spatial divergence across multi-sensor rooms, intra-segment warming/non-finite/duplicate-timestamp guards, minimum drop resolution guard, solar 150–250 W/m² downweighting vs >= 250 W/m² rejection, uncertainty/bound-saturation validation gate) plus passive `heatpump_observations.compressor` telemetry fallback.
- External heat improvements: fresh low-power LLVP meter reading overrides false `hvac_action=heating` standby/fan reports, distinct `free` vs `purchased` external heat classification, and lightweight neutral-price thermal relief (`external_heat_relief_c`) without the legacy `replacement_offset` machinery.
- Adaptive curve-bias baseline (`steady_i` in `ControlMemory`) and error-gated PI negative unwind so houses with naturally negative heat-curve compensation never overshoot while post-fireplace/post-brake recovery stays responsive.
- Tightened last comfort margin (`eco_floor -> comfort_floor`) reserved for thermal inertia / forecast errors and truly extreme price spikes (`>= 2.0x` ref, `>= 1.50` / scale save), paired with inertia-scaled preheat budgeting (`HEPS_ETA_COP = 0.88` retained).
