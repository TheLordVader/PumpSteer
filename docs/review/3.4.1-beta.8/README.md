# PumpSteer 3.4.1-beta.8 review

[Diff against beta.7](https://github.com/TheLordVader/PumpSteer/compare/241a697634759bcdfba492cc5ba6da15a7adc0f1...dev/3.4.1-beta.8)

## Scope

Read the WeatherCache in [forecast.py](../../../custom_components/pumpsteer/forecast.py) and the two consumers in [sensor.py](../../../custom_components/pumpsteer/sensor.py). One controller owns one volatile weather sample. No new configuration, storage, listeners or scheduled work. Control still runs every 30 seconds. Only the controller populates the cache. Diagnostics may wait 100 ms for a concurrent control fetch, then make an independent request. Control never waits for diagnostics. A diagnostic poll that precedes control on a miss may cost an extra call.

Only parsed hourly weather is reused. UTC timestamps retain the existing hourly rounding. The sample records completion time and a monotonic request start. Reuse stops at ten minutes or the next UTC hour, whichever comes first. This also handles short provider horizons and daylight-saving transitions. A different source or horizon cannot reuse the sample. Missing, restored or unavailable weather entities bypass reuse. A failed refresh does not extend the old sample. Normal service and missing-weather paths remain available. No provider issuance time is inferred from local receipt. A silent upstream failure cannot be detected from valid cached data alone.

Prices are read again and merged into fresh points per consumer. Thermal outlook, solar geometry, current comfort, heat replacement and PI decisions stay dynamic. Frozen thermal forecasts retain their original inputs. No new interpolation or changes to control algorithms.

## Evidence and trade-off

Isolated Core 2026.12.2, three synthetic days per version, 2,880 paired polls per day, 48 hourly rows per response. The two consumers ran in alternating launch order between days. Weather service dispatch used the real Core service registry with a synthetic service. The harness measured both forecast consumers, excluding other regulator work.

| Per simulated day | beta.7 | beta.8 |
| --- | ---: | ---: |
| Internal service calls | 5,760 | 144 |
| Weather timestamp parses | 276,480 | 6,912 |
| Median elapsed seconds | 1.042 | 0.397 |

These are local measurements under aligned polling. They do not measure production CPU, network requests or heating savings.

Stable inputs produced equal Base and HEPS traces in 394 existing cycles per strategy and 391 additional half-minute cycles per strategy with an available weather entity. Extra checks covered active HEPS preheat, solar planning, two fireplaces and frozen thermal forecasts.

A synthetic revision 30 seconds after a fetch delayed detection by 9.5 minutes. Changing upcoming temperatures by 0.2 °C across the 2 °C preheat drop threshold shortened Base preheat from 89 to 70 half-minute cycles. Four cycles had different outgoing calls. Ramping extended differences beyond the refresh. Five-minute reuse reduced the delay to 4.5 minutes at twice the fetch rate. An abrupt warm revision extended Base preheat by 9.5 minutes. An extreme heat revision delayed precooling for both strategies. HEPS did not preheat in these revision traces. Actual comfort, energy and cost effects cannot be inferred with fixed room inputs.

## Reproduction and review priorities

Run from the repository root with pytest, Ruff 0.15.8, Node and a separate offline Core interpreter. The tag argument below validates version text only.

```sh
ruff check .
ruff format --check .
python scripts/check_version.py --tag v3.4.1-beta.8
python -m pytest -q tests
node --test tests/test_panel.mjs
python tests/probes/base_output_parity.py --reference /path/to/clean-official-v2.3.0
"$CORE_PYTHON" tests/probes/response_core.py
```

[Cache regressions](../../../tests/test_weather_cache.py) exercise repricing, short forecasts, clock rollover, missing weather, renewal failure, cancellation, reload and independent diagnostic fallback. Check especially whether the bounded revision delay is acceptable at preheat and precooling thresholds. No change to production is part of this candidate.
