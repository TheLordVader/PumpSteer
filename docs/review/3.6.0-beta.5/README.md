# Independent review guide · 3.6.0-beta.5

Compare with 23758de. No new settings, entities or dependencies. For control comparisons use 5e8a400 as the earlier deployment baseline. No physical output is needed for review.

Run the repository CI suite, including `python -m pytest -q tests/test_360_beta5.py`. For a negative control run that file from a temporary directory with the earlier beta.4 source and its tests on PYTHONPATH, importing ha_test_stubs first.

* Replay four slow cooling periods followed by two faster periods. Scores use the same observed drops and initial conditions for learned decay, configured decay and persistence. Check strict improvement over both references across retained scores and the latest two. The latter reuse the existing minimum evidence window. A change of inertia invalidates scores. Legacy sessions still inform the estimate, but two-column scores cannot qualify it. Enablement remains independent. This test checks predictive skill on idle segments only.
* Check unchanged channels using last_reported. A silent zero requires fresh aggregate, a live member and explicitly confirmed fresh compressor off. Restored, unavailable, negative, malformed and stale nonzero readings cannot use this exception. A pump prerequisite alone cannot confirm compressor state.
* Cross the lower signal boundary during braking with both strategies. Verify PI remains available, economic offsets drop out, steady learning pauses and the configured receiver still validates the command. No assumption of available capacity below the minimum is justified. Check the transition back in milder weather.
* Distinguish a scheduled taper from an actual upper cap. Check applied diagnostics after rounding. Change an input during a successful number call. The interrupted cycle cannot authorize a receipt. A different receiver setpoint can be corrected on the next valid cycle. Check equal commands and failed writes separately.
* Review normal and reduced coverage, warm restart, rollback, external heat and disabled features using the existing regression suite. Compare full cost and matching terminal conditions before drawing economic conclusions.
