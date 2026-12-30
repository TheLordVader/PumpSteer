# Independent review of 3.7.0-beta.1

[Changes from 3.6.0-beta.12](https://github.com/TheLordVader/PumpSteer/compare/fad4a438ae4291ee634d4a83f9595da65360afa1...dev/3.7.0-beta.1) · [Changelog](../../CHANGELOG.md)

## What changes in a home

During normal heating, the Learning section now shows how individual rooms behave over an hour. It also shows how often a room ended below the economic comfort limit while the weighted average met it. These are counts of observed endpoints. The weighted average still controls the heating. A single room and an outdoor sensor are enough to begin observing ordinary operation. A power reading can additionally identify low load and a subsequent restart.

The same bounded journal follows the temperature after economic braking. The screen separates a predicted drop, the observed minimum in the forecast window, a later minimum and the eventual return to target. A hypothetical earlier release does not operate a receiver. If prices and input power cover the period, the displayed cost estimates the energy actually used at the configured prices. It cannot say what a different decision would have cost.

| Compact view | Expanded view |
| --- | --- |
| [New installation, Swedish phone](sv-mobile-empty.png) | [Room observations and shadow, Swedish phone](sv-mobile-qualified.png) |
| [Release and recovery, English desktop](en-desktop-weather.png) | Synthetic states rendered by the candidate panel in Chromium. The standalone harness omits the HA icon set. |

## Boundaries for a reviewer

- Compare `strategy.py` against the base commit. Base and HEPS share PI demand and the output clamp. Their price decisions remain separate. Keep existing frost, summer, comfort, fire, sensor, acknowledgement and relay protection.
- Trace `sensor.py` after dispatch and accounting. Inject invalid input and observer exceptions. Room and episode details are excluded from Recorder. No new entities, settings, dependencies or active thermal input are introduced.
- In `response.py` check interrupted, overlapping and sparse observations, the hour before a weight change, a fresh report with unchanged temperature and a restart without previous load evidence. The physical cooling model retains its own clean data. The separate low-load sampler is retired. Old `low_load_v1` data is retained for reading and downgrade. New observations, including the settled 30–90 minute measure, use `response_v1`.
- In `response_metrics.py` check that every forecast is frozen before its outcome. Gradient scaling competes with the prior median. Consecutive ordinary hours also allow persistence and continuation of the last trend. The selector uses only prior paired scores. A forecast needs daily evidence, an advantage over simple baselines and checks against recent misses and out-of-range weather. Qualification is evidence for that forecast type only. Common weather and feedback can still correlate successive days.
- Learning during ordinary PI operation describes closed-loop behaviour. It cannot establish an actuator gain or the benefit of a different heat input. Economic release decisions require separate evidence from real releases. A period with gaps cannot count as agreement. A system with few brakes can legitimately have no evaluated shadow periods.
- Recheck a direct upgrade from 3.6.0-beta.10, two cold starts and a return to the original package. Preserve the pre-upgrade state. Export the newer response history separately before downgrading, since beta.10 does not retain this extension. No production changes are part of this review.

## Reproduce the public checks

Use the repository's CI dependencies and an isolated checkout of upstream v2.3.0 at `1011e5de6ab737f8c0832af501b4ddf1b157635b`.

```sh
ruff check .
ruff format --check .
python scripts/check_version.py
python scripts/check_installation.py custom_components 3.7.0-beta.1
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q -p no:cacheprovider tests
node --test tests/test_panel.mjs
python tests/probes/base_output_parity.py --reference ../reference
```

The upstream comparison includes differences from existing fork-specific protections and options. The separate beta.12 comparison checks exact equality on the same input sequence. Private Recorder exports and site-specific experiments are intentionally excluded from this branch.
