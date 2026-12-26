# Independent review · 3.6.0-beta.7

Compare with 4e2843a. Run normal CI and the focused cases below with synthetic entities.

    python -m pytest -q tests/test_360_beta7.py tests/test_360_beta6.py tests/test_restart_continuity.py

* With a negative PI correction, alternate −20.1 and −19.9 °C at the output interval. Check both strategies, restart in the band, then warm to −19.5. The latch only changes eligibility. A larger swing can still cross both thresholds. Check actual device bounds separately.
* Hold price and target constant. Compare flat, warming and cooling rooms. The difference between current temperature and a time-weighted average over the release ramp reserves room for cooling. Only a drop reduces braking. Check positive residual ramps as well as initiation. No added writes. Test sensor substitution, dropout, time gaps and target changes. History for this estimate is intentionally transient.
* Compare a direct meter in W and kW with a helper sum. A direct meter needs no individual channels. An aggregate with known inputs must retain its live-channel and contradiction checks. A fresh publication alone cannot certify physical measurement.
* Compare costs over recovery at equivalent comfort and final stored heat. Synthetic changes in comfort or timing are not measured savings. Check the desired relative margins explicitly on upgrade. Existing installations retain their own settings and defaults.
