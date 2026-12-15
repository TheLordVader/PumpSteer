# PumpSteer 3.4.1-beta.3

Development candidate based on 04119f6. The observer runs after control output. It cannot change a command. No new settings, entities or learning store. Existing steps and aggregate errors are retained without retroactive attribution.

## Review checklist

1. Trace the selected power sensor to its registered channel. The energy sensor must share the device, integration, config entry and channel identifier ending in the corresponding power/energy role (hyphen or underscore). HA entity names are irrelevant. Only cumulative energy in Wh or kWh qualifies. Check the physical circuit independently. HA metadata cannot prove wiring or how a vendor obtains a reading.
2. For an explicit Min/Max sum, resolve the configured members through HA. Each must qualify separately. A total power channel with a matching total register also works. Opaque templates, ambiguous names, integrations of sampled power and unmatched channels provide no energy estimate. No new selectors or numerical integration fallback.
3. Check each register's own first and last HA reports within the existing boundary windows. A missing channel, decreasing register or identity change invalidates the energy result. Different spans retain their individual costs and measured energy but skip the common-duration constant-power proxy. HA report times may differ from physical sample times.
4. Calculate each increment over the tariff slots overlapping its interval. The slot starting at the closing reading belongs to the next interval. Missing or conflicting price coverage prevents a cost claim. Bounds represent timing ambiguity, excluding unmodelled fees and measurement error. A revised price cannot restate an already closed window.
5. Check interruption on known non-space-heating mode, auxiliary heat, external heat and residual heat. A valve alone cannot identify the cause. The last follow-up requires a validated heating basis and reported auxiliary off across observations to be labelled as heating. Unverified operation remains usable for actual power prediction. Aggregate forecast errors include unverified and legacy observations. They cannot establish pure space heat, causal effect or savings.

## Offline evidence

Run pytest against tests, node --test tests/test_panel.mjs and tests/probes/response_core.py in isolated Core 2026.12.2. See tests/test_response_channels.py, tests/test_response_timing.py and tests/test_price_slot_integrity.py for boundary, price, phase, quality and DST cases. The new delayed-price and disturbance subset reproduced six failures on beta.2. Local suites passed on Python 3.12, 3.13 and 3.14 (1,375 each), plus 31 panel tests. Synthetic RC.6 upgrade, reload and rollback preserved learning and configuration. Base and HEPS replay matched for 394 cycles and 321 simulated calls per comparison.

Synthetic diagnostics at [390 px in Swedish](sv-debug-mobile.png), [390 px in English](en-debug-mobile.png), [1100 px in Swedish](sv-debug.png) and [1100 px in English](en-debug.png). No production data.
