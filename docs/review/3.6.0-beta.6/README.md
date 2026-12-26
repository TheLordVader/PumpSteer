# Independent review guide · 3.6.0-beta.6

Compare with a293c09. No new settings, entities or hardware actions. Run the
repository CI checks and the following focused tests in isolation.

~~~sh
python -m pytest -q tests/test_360_beta6.py tests/test_360_beta5.py tests/test_ohmigo_watchdog_safety.py
~~~

1. Cross −20 °C during a brake, then test −25 °C and below the declared
   receiver minimum. Check Base, HEPS, unavailable indoor readings and
   safe recovery. Inspect both raw output and number calls. No command
   below measured weather is needed to reproduce the improvement.
   A service receipt cannot verify physical response. Avoid an extreme
   cold trial without independent verification of the full signal path.
2. In the 394-cycle v2.3.0 replay the five added expected differences
   are confined to pi_limits, rows 288–292. The first two send measured
   −35 °C through simulated outputs with no declared minimum. Suppressing
   positive windup changes subsequent integral and recovery commands.
   All earlier reference deltas remain in place.
3. Interrupt a number call, relay stabilization or verification with two
   opposing sensor changes. Check for an invalid cycle and no receipt.
   A matching command also needs a fresh transfer after interruption.
   Repeat the interruption and verify that expedited retry is bounded.
   Check receiver replacement, safe mode and clock-only reports separately.
4. Exercise a frozen aggregate with a reporting channel and silent zeros,
   with and without fresh independent evidence that the compressor is off.
   Stale nonzero, unavailable, restored and contradictory channels must
   not authorize learning. Retain the dual prospective skill requirement.
5. Check applied braking on both grids with no price floor. A raw offset
   is not evidence of delivery or savings. Uncapped preheat requests
   retain the existing budget semantics. Check passive heat observation
   during sustained cold and eligibility on return to ordinary operation.
