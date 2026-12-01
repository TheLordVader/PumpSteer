# PumpSteer 3.0.0-beta.6 review

For the current settings dialog, pump-signal handling and screenshots, see the [beta.9 review](../3.0.0-beta.9/README.md). The verification below applies to beta.6.

This preview builds on [Johan's v2.3.0](https://github.com/JohanAlvedal/PumpSteer/releases/tag/v2.3.0). It includes the full integration, regression suite and development history from that release. The integration was verified against the deployed beta.6 build. The public integration differs by one anonymized Python comment and a CI fix that imports the same temperature helper directly from its defining module. The public history also uses generic names in two test files.

## What changed since v2.3.0

| Area | Behaviour | Where to review |
| --- | --- | --- |
| Base and output safety | Johan's PI controller still computes the ordinary output. Temperature loss preserves the existing safe fallback. The branch also handles ramp resumption, price rollover, destination changes and receiver confirmation. Ohmigo adjustments are bounded after half-degree rounding. | [Controller](../../../custom_components/pumpsteer/sensor.py), [ramps](../../../custom_components/pumpsteer/control_ramps.py), [Ohmigo](../../../custom_components/pumpsteer/ohmigo.py), [Relay Guard](../../../custom_components/pumpsteer/relay_guard.py) |
| Adaptive price control | An optional layer can reduce an existing price offset toward the PI signal by at most 25% of the offset and 1 °C. Completed recoveries and ordinary PI periods inform later decisions. Recovery summaries use HA restore data. The rolling preheat experience lives in memory. An unconfirmed output or invalid inputs return the decision to Base. | [Bounds and recovery](../../../custom_components/pumpsteer/adaptive.py), [preheat experience](../../../custom_components/pumpsteer/preheat_experience.py), [storage tests](../../../tests/test_adaptive_storage.py) |
| Sensors and monitored rooms | Up to three weighted indoor sensors, a backup outdoor sensor and passive zone monitoring. Optional compatible pump observations can inform price adjustments. Optional display names use HA room and device information, with entity IDs beside any remaining duplicate names. A display-name edit preserves the control and learning context. | [Temperature inputs](../../../custom_components/pumpsteer/temperature_inputs.py), [pump observations](../../../custom_components/pumpsteer/heatpump_advice.py), [display names](../../../custom_components/pumpsteer/source_names.py) |
| Setup and sidebar | The initial form asks for indoor temperature, outdoor temperature and price. Settings are grouped by task. Johan's sidebar now explains price decisions, selected inputs, fallback and observed learning in Swedish and English. | [Settings](../../Configuration.md), [panel module](../../../custom_components/pumpsteer/frontend/pumpsteer-panel.js), [screenshots](#screenshots) |

## Verification

- 1,034 Python tests and 12 JavaScript panel tests passed. Run `python -m pytest -q`, `node --test tests/test_panel.mjs` and `python scripts/check_version.py --tag v3.0.0-beta.6`.
- A separate 386-cycle replay matched the pinned beta.1 Base reference with adaptation off. This is a regression comparison against the earlier Base configuration. The replay harness is included. The reference revision and site parameter file used for that run are outside this review branch.
- On Home Assistant Core 2026.11.3 the deployment check confirmed restored settings, entity identities and stored history, live panel registration and an ordinary output acknowledged by Ohmigo. This check establishes normal operation after restart. Seasonal energy and comfort improvements remain unverified.

## Screenshots

Screenshots show simulated Home Assistant entities and temperatures. The Swedish and English interfaces use the same flow.

| View | Screenshot |
| --- | --- |
| Initial setup | [English setup](setup-en.png) |
| Temperature sensor menu | [Swedish settings](sensors-sv.png) |
| One indoor sensor, display name and weight | [English sensor form](indoor-en.png) |
| Sidebar with indoor weights, outdoor reserve and a monitored zone | [Swedish sidebar](panel-sv.png) |
| Sidebar on a narrow screen | [English mobile sidebar](mobile-en.png) |

[Changelog](../../CHANGELOG.md) · [Architecture](../../ARCHITECTURE.md) · [Installation](../../INSTALLATION.md) · [AGPL-3.0 license](../../../LICENSE)
