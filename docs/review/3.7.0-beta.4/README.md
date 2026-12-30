# Reviewing 3.7.0-beta.4

The comparison point is [3.7.0-beta.3](https://github.com/TheLordVader/PumpSteer/commit/e65eb6f83f876dc4981158ea787be8e5ca1203b6). This development branch changes passive observation, validation and presentation. No new setup steps or services are required. The response estimates and shadow decisions have no output path to the controller.

## What to check

- Use the same three room traces with different comfort weights. A room that warms too much during low load loses its cooling sample. The other rooms can still contribute independently. Missing power evidence starts a gap. The next valid low reading starts a new window at that instant. Low electrical load does not establish a compressor stop.
- Let a slow room recover after the weighted temperature reaches its target. The room can still record its return. Cost accounting follows the original economic period.
- Move the weights during a window and then change them back. The open window must not span the discontinuity. Completed observations remain available by room. New weighted estimates use matching observations from the same times. A dip at minute 45 must survive reweighting even when the temperatures at minutes 30 and 60 are identical. Never add minima from different times.
- Historical records without enough information remain on their known basis. A bounded list of simultaneous samples supports exact recalculation of temperature minima under new weights. If the list would overflow, the original observation remains usable on its original basis. No invented outcomes or retrospective prediction scores.
- Compare forecasts frozen before an outcome against persistence, a fixed change and the prior median. A 0.06 °C error against a perfect reference cannot count as a tie. Even a reliable forecast provides no evidence of savings on its own.

## Local checks

Use a clean Python environment matching the repository CI and a current Node runtime.

```sh
python scripts/check_version.py --tag v3.7.0-beta.4
python -m pytest -q tests/test_response_rooms.py
python -m pytest -q
node --test tests/test_panel.mjs
ruff check .
ruff format --check .
```

For an isolated Home Assistant Core environment with the repository on PYTHONPATH, run `python tests/probes/response_core.py`. The probe starts disposable Core instances. Keep production credentials and hardware out of the test environment.

Review the new tests alongside the restore logic, the forecast evaluation in `response_metrics.py`, the shared load classification in `telemetry.py` and the Learning section of the panel. Check both normal and missing observations. Room forecasts depend on the observed heating policy and weather. They do not measure the causal effect of a different heat request.

## Example

Synthetic data in the mobile Learning view. Recorded field traces are excluded from the public repository.

![Learning details for an example room](learning.png)
