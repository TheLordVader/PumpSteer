# PumpSteer 3.4.1-beta.6

[Compare with beta.5](https://github.com/TheLordVader/PumpSteer/compare/4a67efaab4c1826f2c673c6c498dc60fa6824248...dev/3.4.1-beta.6)

Development branch for offline review. No output, safety, panel, or automatic compressor detection changes.

## Balance history

An unchanged mapping with implicit unity keeps its existing store. A newly connected or reselected source after removal records an explicit factor, including 1.0. This can start a separate history even when the sensor did not change physically. Reusing the same explicit scale and mapping restores the corresponding history. No store is deleted. A source change that silently alters units cannot be detected automatically. Check the factor when updating the source.

## Forecast support

Rank all eligible training rows first, keeping the previous distance cutoff and ties. Among those matches select disjoint windows in earliest-finish order, counting the preceding five minutes as input. Each selected window gets one vote. Require at least three. In a synthetic example with five equal-distance rows, three overlapping high readings and two separate low readings now produce the low median. The reverse case is tested too.

This does not establish statistical independence. Repeated rows can still affect ranks, and earliest-finish selection can favor an earlier match. Existing scores are cumulative across versions. Use newly issued predictions for comparisons.

## Verification

Run the following in a clean checkout with the project test dependencies.

```sh
python -m pytest -q
node --test tests/test_panel.mjs
ruff check
ruff format --check
python scripts/check_version.py --tag v3.4.1-beta.6
```

For focused comparisons, run the two changed test files against both implementations. The new tests cover removal and reconnection, extreme responses, frozen and live forecasts, and touching windows. Compare Base with the official v2.3.0 checkout as described in AGENTS.md.

Before drawing performance conclusions rerun tests/probes/heps_response.py on the same private input for both versions. Compare coverage and paired errors at 30 and 45 minutes on matching timestamps. Review new independent heating episodes separately. Do not infer savings. Standby and restarts can still enter observations without reliable compressor telemetry.
