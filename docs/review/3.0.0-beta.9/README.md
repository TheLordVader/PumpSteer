# PumpSteer 3.0.0-beta.9 review

This prerelease of the fork builds on Johan Älvedal’s PumpSteer. Beta.9 focuses on configuring an existing installation, delivering room alerts and using optional heat pump reports. Base selects the heating mode and computes the ordinary PI and price output. Adaptive price control remains an explicit opt-in. [Changes since beta.8](https://github.com/TheLordVader/PumpSteer/compare/v3.0.0-beta.8...v3.0.0-beta.9) · [Full change since upstream v2.3.0](https://github.com/TheLordVader/PumpSteer/compare/1011e5de6ab737f8c0832af501b4ddf1b157635b...v3.0.0-beta.9) · [Earlier review of changes since upstream v2.3.0](../3.0.0-beta.6/README.md) · [Changelog](../../CHANGELOG.md)

## What to review

| Change | Behavior to check |
| --- | --- |
| Configure | Open the expandable sections in a single HA form. Check the names and relative weights of your temperature sensors. An ambiguous room name can resolve to a more specific HA label or an entity ID. [Configuration](../../Configuration.md) |
| Room alerts | Each monitored room has a minimum temperature and alarm delay. An older installation uses the active limit from its frost or comfort profile. Choose a shared room notification destination or override it for one room. Room monitoring has no control output. [Room monitoring](../../../custom_components/pumpsteer/extra_zones.py) |
| Pump observations | Ordinary HA receipts can qualify, including repeated unchanged reports. Device measurement timestamps take precedence when available. An exclusive heating source or a running compressor with a mapped valve can qualify space heating. The installation must distinguish hot water and defrost. [Signal selection and timing](../../TUNING.md#optional-heat-pump-observations) |
| Balance calibration | Set the signed start and full thresholds using the native unit from the selected pump sensor. A missing calibration or mismatched unit keeps this signal out of adaptive decisions. [Advice and input validation](../../../custom_components/pumpsteer/heatpump_advice.py) |

## Synthetic screenshots

| View | Screenshot |
| --- | --- |
| Native settings dialog in Swedish | [Settings](settings-sv.png) |
| Pump balance calibration in English | [Calibration](calibration-en.png) |
| Sidebar in Swedish | [Panel](panel-sv.png) |

## Verification and limits

In a synthetic Home Assistant installation, both language versions supported expanding and collapsing sections before a single save. Saving the sample beta.8 entry added its active room limit and preserved its previous fields. Replaying beta.8 and this candidate with adaptation off produced identical results across 386 synthetic Base cycles. Four room slots retain their existing configuration and alarm identities.

From the checkout for this tag, run `python -m pytest -q`, `node --test tests/test_panel.mjs`, `ruff check`, `ruff format --check` and `python scripts/check_version.py --tag v3.0.0-beta.9`. The pump tests simulate HA receipts, stale device times, mode transitions and output decisions. The sidebar tests use synthetic states. [Pump observation tests](../../../tests/test_heatpump_advice.py) · [Adaptive dispatch tests](../../../tests/test_adaptive_base.py) · [Panel tests](../../../tests/test_panel.mjs)

The tests exercise the software. Physical valve position, heat delivery and seasonal savings require separate evidence from the installation. Earlier field observations in the beta.6 guide describe that build only. [License](../../../LICENSE)
