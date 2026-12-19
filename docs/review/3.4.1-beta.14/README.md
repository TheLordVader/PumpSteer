# 3.4.1-beta.14 · Decoupled external heat attribution and B11-01

Consolidated stabilization release built directly on deployed `3.4.1-beta.11` (`4feff140812255a15c50cf4e09cf8a2344f817eb`). Incorporates the verified improvements and fixes all defects and regressions found in the independent reviews of `beta.12` (`8db0025`) and `beta.13` (`0d45dc8`), plus extra-zone finding `B11-01`.

No new options, dependencies, or changes to `Base`/PI control logic, price planning, comfort guards, Ohmigo drivers, Relay Guard, or stored profile formats.

## Key changes

1. **Separated observation, PI control, and profile learning (`external_heat.py`, `sensor.py`):**
   - `source_uncertain` (healthy warm room consistent with heat spread from another tracked source) pauses passive `ThermalModel` fitting only.
   - `sensor.py` restricts `neg_integral_clamp = -1.5` and `neg_unwind_gain = 2.5` strictly to attributed active heat or afterheat (`ext_state.active or ext_state.afterheat`), so uncertain spread never alters PI output.
   - Overlapping attributed room episodes are marked `interrupted = True` so mixed episodes cannot fit separate duration/spread profiles.
2. **Bounded competing-heat context with clean recovery (`external_heat.py`):**
   - Replaced the unbounded `competing_peak` lock with a bounded tail (`_COMPETING_TAIL_SECONDS = 7200.0`, 2 h after the competing source ends).
   - Both baseline adaptation and `ThermalModel` fitting resume cleanly when the room cools below `0.55 °C` or the 2 h tail expires.
   - Within the 2 h tail, a clear new local rise (`_TAIL_NEW_FIRE_RISE_C = 0.80 °C` above the tail minimum) breaks out as a new `interrupted=True` episode instead of remaining permanently blocked.
   - Optional `competing_peak` and `competing_until` fields in `room_observations_v1` are validated on restore and ignored safely by `beta.11`.
3. **Short-outage continuity and solo-fireplace resilience (`external_heat.py`):**
   - Short `unavailable`/`stale` gaps retain episode identity with zero gain and `interrupted = True`; `frozen` or gaps beyond `_SLOPE_WINDOW_SECONDS` clear both episode and history.
   - Restored `_pending_rooms` are validated in the pre-update snapshot loop before room comparison.
   - Solo fireplaces are no longer dropped on empty history (e.g., `observe_composition` sensor loss) or early sparse jumps before the 15-minute slope window matures.
   - `local_rise` uses valid sparse jumps while long outages clear stale history before the next valid sample.
4. **Polling-rate-independent slope window and noise-resistant relights (`external_heat.py`):**
   - Replaced `deque(maxlen=90)` with time-bounded pruning (`_SLOPE_WINDOW_SECONDS = 3900.0`) and a target slope horizon (`_SLOPE_TARGET_SECONDS = 2400.0`, 40 min) with fallback up to 65 min for sparse sensors.
   - Relights require cumulative local rise (`_RELIGHT_MIN_LOCAL_RISE_C = 0.35 °C`) from the afterheat minimum or a sparse step (`>= 0.50 °C` with `abs_tol=1e-9`), rejecting single quantized bounces, `0.01 °C` sensor noise, and widely spaced `0.1 °C` bumps while preserving `0.50` and `0.75 °C/h` relights at both 10 s and 30 s polling.
5. **Overview card hygiene (`pumpsteer-panel.js`):**
   - `_heroHeat` only surfaces `unknown` sources whose health is not `"ok"`, keeping the overview calm during bounded `source_uncertain` tails while `_sources` still reports `"Activity unknown"` and `"OK"`.
6. **Extra-zone `B11-01` fix (`extra_zones.py`):**
   - Extracted shared `_validated_temperature()` used by both `observe()` and `notification_payload()` so out-of-order or contradictory timestamps no longer suppress a queued `sensor_fault` alert.

## Test note

- In `test_fireplace_catchup_and_independent_second_fire`, the second-fire pulse at minute 45 was raised from `20.1` (`excess = 0.9 <= competing peak 1.0`) to `20.4` (`excess = 1.2 > 1.0`) so it represents a genuinely stronger excursion than the tracked primary room rather than ambiguous spread.

## Remaining methodological limitations

- Temperature sensors alone cannot prove combustion when a secondary room warms at or below the excursion of a tracked primary source, when a secondary sensor is much more exposed than the primary sensor, or when two uninstrumented sources ignite simultaneously on the same cycle.
- Previously misattributed profiles stored by older versions cannot be retroactively reclassified from aggregate coefficients.
- Open-loop replays do not measure closed-loop energy savings or comfort outcomes under altered commands.
