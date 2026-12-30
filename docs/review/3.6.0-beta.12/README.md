# PumpSteer 3.6.0-beta.12 review guide

Compare with [beta.11](https://github.com/TheLordVader/PumpSteer/tree/1ab18b37ca9a62acf1f7cb4cacdc8fd253a0d2da). The direct upgrade source is [beta.10](https://github.com/TheLordVader/PumpSteer/tree/c94cfc318f70d650549a83f983c8c2ebf8b97100). This branch is for independent review.

## Receiver and controller

- In a simulated number write, change a valid temperature and change it back. Repeat with a link quality change. Both sequences must invalidate the output receipt and keep the last completed control state. A later successful cycle is needed to verify the output. Check that the cycle does not commit PI time twice or erase an active fire, residual heat or the brake ramp.
- Repeat with a transient unavailable state, a changed contributor or a sensor loss following an ordinary update. These still take the safety path even if the final value matches. Check the watchdog renewal, relay recovery and bypass separately.
- Exercise ceilings in Base and HEPS, including an already negative integral. The anti-windup logic is inherited from beta.11. Keep all settings unchanged across the first upgrade. An older restore record may lack the compatibility fingerprint for edits to a disabled preheat limit.

## Three passive comparisons

The existing response observer stores at most 30 checkpoint sets per class for up to 180 days. Retention favors separate days and temperature extremes. The memory is local to the observation context. Changing a target or economic floor ends an open window without invalidating the entire temperature record. Changes to sensor composition, actual input channels or weights isolate the evidence.

| Start | Frozen quantity to predict | Reference in addition to persistence and earlier median |
| --- | --- | --- |
| Transition to low measured load | Signed temperature change after one hour | Fall of 0.10 °C |
| Natural restart | Signed temperature change after one hour, including residual heat | Rise of 0.10 °C |
| HEPS stops requesting a brake | Largest drop from the decision through two hours after the applied brake reaches zero | Fall of 0.10 °C |

The forecast scales the historical median response per degree of indoor–outdoor difference. Checkpoints at 15, 30, 60, 90 and 120 minutes survive interruptions. A shorter observation does not verify a longer horizon. A delayed unchanged report can confirm a held room value later while the source stays valid. A different reading cannot confirm it. A new brake, invalid data, a context change or restart can leave the return to target unresolved. A late trough changes the recovery clock only. The original forecast horizon remains fixed.

A separate preliminary comparison uses restart drops after at least 45 minutes of observed low load. It never certifies a price release. Measured load is a proxy for system activity. Power alone cannot identify the heat delivered to a room.

### Challenge the evidence

At most one scored start per class per 24 hours contributes to a paired sign screen against persistence. Five wins without ties or losses are the earliest possible pass at 5% one-sided. The history must also improve on persistence by over 0.01 °C on average and beat the strongest simple reference unless all errors are within 0.01 °C. Any overly optimistic error above 0.10 °C in eligible retained forecasts vetoes qualification, including between scored days. Both outdoor temperature and the indoor–outdoor difference must lie in the tested range. This screen can withdraw qualification. It does not establish statistical independence of nearby weather or guarantee future performance.

Test with a cold front, an undersized heater, residual emitter heat, asynchronous rooms and a restart partway through a release ramp. In a fully observed qualified brake, an earlier hypothetical release is proposed if the expected fall reaches the economic floor. Compare to the real start of taper, counting the ramp only once. An incomplete comparison must never become an identical decision. No hypothetical decision changes a command or a savings counter.

## Reproduce

From the repository root with the usual test tools installed, run

```sh
python scripts/check_version.py
python scripts/check_installation.py custom_components 3.6.0-beta.12
ruff check
ruff format --check
python -m pytest -q tests
node --test tests/test_panel.mjs
```

The targeted tests are in [test_response.py](../../../tests/test_response.py) and [test_ohmigo_watchdog_safety.py](../../../tests/test_ohmigo_watchdog_safety.py). Use the existing isolated Core probes for restart, zones, and relay handling. The integration creates no new entities, options, tables or external connections. The restore payload is separate from the compact Learning summary. A rollback to beta.10 drops the unrecognized response extension on the next save. Preserve it separately if needed.

[Swedish mobile example](sv-mobile-qualified.png) · [English empty state](en-desktop-empty.png). The browser fixtures use synthetic data. Neither the figures nor the shadow counts represent field results.
