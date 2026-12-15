# PumpSteer 3.4.0-rc.6 review

Candidate for independent review against [RC.5](../3.4.0-rc.5/README.md) (2b0eb5c). Direct upgrade reference 75bdc5b (RC.3). No activation or release. No changes to stored learning formats, configuration, receiver protection or relay handling.

## Cases to challenge

* Revise a peak while preheating. The current forecast determines the ramp deadline. Carry elapsed minutes across overlap, start a separate budget for a disjoint peak and respect the previous deadline during a fading boost if the plan vanishes. A price cutoff preserves the slew clock. Check the last output interval and the first brake command.
* Prepaid energy follows the union of overlapping purchase windows. Disjoint purchases replace pending credit. The estimator charges the purchase even if no subsequent brake is observed. Displaced PI heat, physical lag and actual recovery cost cannot be inferred from that ledger. Its sign can differ from the actual bill.
* A visible cheap partial recovery or equal immediate recovery tariff can rule out preheating. A missing forecast still gives no evidence about later prices. The panel projects each source from the original observation time.
* A fireplace in afterheat requires renewed local warming and consistent firing evidence. A strong sparse rise can qualify outside the slope window. Falling whole-house temperature alone cannot restart a fire. Temperature-only detection remains indirect.

## Verification

Run the Python suite on 3.12–3.14 (1,285 tests each), node --test tests/test_panel.mjs (30), Ruff checks and scripts/check_version.py --tag v3.4.0-rc.6. Isolated Core 2026.12.2 probes exercised cold start, staggered rooms and simulated receivers at 0.1 and 0.5 degrees. No physical commands.

RC.3 → candidate → reload → RC.3 preserved synthetic settings and learned state. Base and HEPS with preheating disabled matched across 394 cycles and 321 calls in their respective traces. With preheating enabled the equal-price scenario and its recovery changed. The upstream v2.3.0 parity report matches RC.5 including existing startup, fallback, combined sensor and DST differences.

Historical open-loop replays covered one and two fires. Replacement stayed unchanged in the dual-source trace. These observations cannot establish counterfactual costs.

The separate review pack contains 72-hour paired simulations. A 30-second controller drives a simulated receiver holding the delivered value between writes. In one synthetic no-fire case, changing the first-order response from 15 to 45 minutes changes the cost of enabling preheat from −0.15 to +0.38 SEK. Valuing the final indoor temperature difference at the final tariff and COP 3 gives −0.09 and +0.53 SEK. These are sensitivity tests. Neither the response nor a saving has been established for a real building.

## Field decision and 3.4.1

Keep preheating off by default during evaluation. Any separately authorised trial should compare complete peaks and recovery, account for other heat and hot water, check actual metered power into the peak, comfort and residual stored energy, and stop on adverse outcomes. A fast receiver acknowledgement cannot determine an economic cutoff.

For 3.4.1 investigate condition-dependent power response, uncertainty when post-peak prices are missing, consistent accounting for displaced PI heat and recovery, and a shared peak lifecycle if further changes warrant it. Keep MQTT and inverter forecast validation separate.
