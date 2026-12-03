# PumpSteer 3.0.0-beta.11 review

Direct upgrades from the official v2.3.0 config-entry schema keep its effective 15 °C brake default. An old fork entry keeps the 10 °C default when it has fork-specific adaptation or telemetry options, or matches the fork's original setup form. Explicit brake overrides keep their existing scope.

Both versions used schema 1.1. An upstream entry that previously ran an older beta and has no persisted fork-specific settings can be indistinguishable from an upstream entry. Such entries use the official 15 °C default. Beta.10 entries keep their already saved values, including manually selected values.

Regression tests exercise both direct upgrade paths and preservation of beta.10 settings. See the [Base comparison and UI screenshots](../3.0.0-beta.10/README.md).
