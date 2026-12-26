# PumpSteer 3.6.0-beta.3 review

Development branch only. Compare with 114883a for the candidate and 5e8a400 for upgrades. The official v2.3.0 Base reference remains pinned. The workflow retrieves the same ancestor from the fork.

## Review priorities

1. Inspect RestoreEntity snapshots before upgrading and after each of three cold starts. Old thermal samples, quality evidence and shadow history remain available for rollback. New cooling rows use `cooling_v1` with independent duration and weight. A zero legacy timestamp means unknown. Returning to 3.5 cannot carry future 3.6-only observations forward. Back up files and data together before either transition.
2. Check missing, disabled and enabled options independently. Observation is passive. Solar planning, thermal coupling and external heat relief require their existing switches. The controller never commands a complementary source. Solar evidence may still exclude contaminated cooling sessions. A live compressor vetoes idle classification even with a low meter reading. Configured metering without usable evidence cannot certify an idle segment. An installation without pump telemetry keeps the temperature-based path.
3. Interrupt the output while a reading changes. A partial input, pending restart, limited signal or interrupted cycle must not train the normal HEPS integral baseline. Verify cold recovery with and without a learned negative offset. The estimate tracks controller balance and can drift with weather. It is not a measurement of building heat loss.
4. Set an economic drop smaller than the maximum comfort drop. Even exceptional prices must respect the economic limit. Thermal inertia can still cause undershoot. The additional reserve is not a guarantee of room temperature. Check preheat off, capped preheat, heat spreading between rooms and recovery after a fire.
5. Check applied external relief after caps and receiver rounding. The panel reports a controller request. It cannot certify a compressor response or savings. Price accounting excludes external relief. Migrate consumers of the former heps_replacement_offset_c field to external_heat_relief_c. Check unknown and purchased sources separately.

[Swedish narrow card](card-sv.png) · [English wide card](card-en.png). Synthetic browser fixtures with the actual panel template and styles, without the HA shell.

## Reproduction

Run in an isolated checkout with pytest, Ruff 0.15.8 and Node. CORE points to a separate Home Assistant Core 2026.12.3 Python. REF points to a clean Git checkout of official v2.3.0, commit 1011e5de6ab737f8c0832af501b4ddf1b157635b.

```sh
ruff check
ruff format --check
python scripts/check_version.py
python scripts/check_installation.py custom_components 3.6.0-beta.3
python -m pytest -q tests
node --test tests/test_panel.mjs
python tests/probes/base_output_parity.py --reference "$REF"
"$CORE" tests/probes/fireplace_restart_core.py
"$CORE" tests/probes/extra_zones_core.py
"$CORE" tests/probes/ohmigo_active_core.py "$(mktemp -d)/half"
"$CORE" tests/probes/ohmigo_active_core.py "$(mktemp -d)/tenths" tenths
```

Local test matrix includes 394 cycles per strategy and cap setting against 3.5.0-beta.6 with optional influences inactive. This cannot establish parity for deliberately changed economic actions. Historical probes importing retired response modules require their original checkout.

## Economic evidence

Use `python tests/probes/heat_outcome.py quarters.jsonl` outside HA over a full event including recovery. Each line contains a UTC quarter number (Unix seconds divided by 900, rounded down), variable price per kWh or null, weighted minimum, fixed target, optional phase flags and separate cumulative-meter increments.

```json
{"slot":100,"rate":1.20,"low":19.8,"target":20,"brake":true,"external":false,"meters":{"primary":[0,890,0.35,0.01]}}
{"slot":101,"rate":2.10,"low":19.6,"target":20,"meters":{"primary":[-10,880,0.32,0.02]}}
```

Meter fields are first and final offsets in seconds from quarter start, total kWh increment and smallest constituent increment. Include the previous read as the start of the next interval. Prevalidate source identity, units and price validity. Use null for uncertain prices. A constant missing variable charge can be supplied once via `--extra-per-kwh`. Resets or overlapping intervals stop the audit. Cross-price intervals report lower and upper cost bounds. Unpriced consumption stays visible. Counts describe observed quarters, not durations. Compare identical services, weather and end states. Include auxiliary heat, solar opportunity cost and battery effects separately where known.

A synthetic one-day price event followed by six days of recovery produced both signs for the added value of preheating. At −2 °C with immediate response it reduced modelled cost by 1.08 relative to braking alone. With curve bias and an hour of lag it increased cost by 0.61. Changing COP assumptions can reverse the ranking. These are sensitivity tests, not measured savings. Do not enable additional controls based on them.

## Optional minimum price for braking

Under Advanced optimization, leave the price field empty to preserve existing behaviour. Enter the price as supplied by the active price list, with its currency, scale, taxes and other included fees. For example, 0.80 in currency units per kWh means 80 in cents per kWh. A numeric zero is an explicit threshold. Check it again after changing the tariff, price source or unit. There is no conversion or automatic tax adjustment.

Below that price, Base also vetoes anticipatory braking and holding through short dips. HEPS excludes ineligible slots from profitable blocks and its display plan. A live or restored brake is released in the controller on the first qualifying cycle. Normal output intervals, rounding and receiver safeguards still apply. The actual heating system can take longer to respond.

Equality permits evaluation. It does not force braking, bypass existing Base classification or override HEPS safeguards on non-positive prices. The floor is a comfort preference. It does not estimate savings. Preheat can still use low prices. PI, complementary heat and safety logic retain their roles. Price categories and raw price data are preserved.

Recheck tests/test_min_brake_price.py, the settings round trip, the bilingual panel and a cold restart with a revised current price. Compare projected thermal end states and total variable cost including recovery before inferring any benefit.
