# 3.5.0-beta.4 • Clock transitions

Starting point is 9263ac7. The two occurrences of 02:00 in Stockholm on
2026-10-25 are an hour apart. Subtracting Python datetimes with the same
ZoneInfo object can instead return zero. In March the reverse jump adds
an hour to the wall-clock difference.

* Use elapsed seconds for ramps, hold, budget, freshness, startup and
  savings samples. Existing limits on gaps and negative steps still apply.
* Compare HEPS intervals and compute planning windows in UTC. Keep local
  price dates and the installation's day/night hours. A clipped timestamp
  can now be represented in UTC. Missing-solar thermal samples follow
  the session's local start hour even on a UTC host.
* No settings, storage schema, comfort limits or receiver rules change.

Run `python -m pytest tests/test_elapsed_time.py` and the complete suite.
Use real instants for each sample, converting to local time last. Adding
zero to a repeated-hour datetime can erase its fold flag. With a 15 °C
ceiling and no preheat the test expects 0.858 applied before release,
0.667 at release and 3.4 °C after 45 minutes on both transitions.
Base parity pins the six affected cycles against upstream, including calls.
Test the direct upgrade and rollback offline before any field trial.
