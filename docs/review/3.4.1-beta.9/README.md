# Review of PumpSteer 3.4.1-beta.9

Compare with [beta.8](https://github.com/TheLordVader/PumpSteer/compare/bc18a00...dev/3.4.1-beta.9) for this change and [beta.7](https://github.com/TheLordVader/PumpSteer/compare/241a697...dev/3.4.1-beta.9) for the combined weather optimization.

## Review focus

- Inspect WeatherCache in [forecast.py](../../../custom_components/pumpsteer/forecast.py) and run `python -m pytest -q tests/test_weather_cache.py`. Check expiry at 300 seconds on either clock, UTC rollover, concurrent reads, source loss, reload and independent diagnostic fallback. The control interval remains 30 seconds. Only the controller populates the cache.
- Remove hour +1 from an hourly response containing hours 0 and +2. Diagnostics may reuse that response. Control retries on its next read. A second incomplete answer resumes normal reuse until a contiguous sample rearms the early retry. The check compares the elapsed span with the count of distinct UTC hours. A short continuous forecast or a missing leading or trailing row alone does not establish an internal gap. There is no interpolation. Empty responses and invalid temperatures retain the existing uncached path.
- A missing hour can hide an extreme or shift a temperature-only lookahead. Price rows cannot supply missing weather. Timestamp-based solar inputs can lack cloud information. A missing next hour makes new 120/180-minute shadow forecasts fall back to constant outdoor temperature. The 60-minute prediction starts from measurement as usual. Frozen forecasts are never backfilled. A new hole during a persistent gap may wait until ordinary expiry.

## Isolated verification

Synthetic 24-hour runs in HA Core 2026.12.2 used a registered hourly service returning 48 rows and 2,880 paired polls. Each beta.7 run made 5,760 internal calls.

| Order or input | beta.9 calls |
|---|---:|
| Concurrent | 288 |
| Control completes first | 288 |
| Separate diagnostic completes first | 576 |
| Core entity platform polling with adapters in registration order | 288 |
| Platform with a persistent internal hole | 289 |
| Platform with hour +1 restored after 30 seconds | 289 |

The platform probe runs the actual polling routine with adapters calling the controller weather path and outlook update. It does not time the entire controller or simulate live scheduling jitter. Separate diagnostic refreshes do not block control. The 90–95% reduction for complete feeds measures internal service calls only.

Stable weather gave identical Base and HEPS traces against beta.7. Separate checks covered preheat, solar planning, two fireplaces and passive forecasts. A revision 30 seconds after refresh was visible 4.5 minutes later than beta.7, versus 9.5 minutes with ten-minute reuse. In a synthetic cold revision, Base preheated for 80 instead of 89 half-minute cycles. Ramp differences lasted beyond refresh. A warm revision prolonged preheat by nine cycles. A hot revision delayed precooling under both strategies. HEPS braking counts were unchanged in the cold and warm cases. These are command comparisons with prescribed inputs. They do not measure comfort, energy or financial savings.

Run `python -m pytest -q tests`, `node --test tests/test_panel.mjs`, `ruff check .`, `ruff format --check .` and `python scripts/check_version.py --tag v3.4.1-beta.9`. Local checks covered Python 3.12–3.14, 32 panel tests, direct beta.7 upgrade, cold restore and rollback using synthetic history. No configuration or storage migration was introduced.
