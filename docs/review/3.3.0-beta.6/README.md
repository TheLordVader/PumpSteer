# PumpSteer 3.3.0-beta.6 · Sidebar settings and diagnostics

[Compare with beta.4](https://github.com/TheLordVader/PumpSteer/compare/352acdadc9f859d7af5a8ac42d63935a81d18dfd...dev/panel-settings) · [Upstream reference](https://github.com/JohanAlvedal/PumpSteer/tree/b5bc44f723e44953e79a8cb2bff60505d26a1958)

This development branch starts directly from beta.4. The other development branch is independent.

## Sidebar settings

Following upstream's settings and diagnostics work, the sidebar uses Home Assistant's existing administrator options flow. No additional write endpoint is registered. Choose sensors and receivers, additional sources, outputs, display, notifications or advanced optimisation. Review each group before saving. To change rooms, pump observations, calibration or complementary heat source definitions, use Installation.

![Swedish additional sources](sv.png)

[Mobile layout in English](en.png)

## Diagnostics

![Calculated signal and PI corrections](diagnostics.png)

The JSON download includes only selected numeric attributes and known mode and strategy identifiers. Treat the readings as private. It contains no configuration dump. The calculated signal does not establish physical delivery.

## Review

Run the Python and panel suites and compare Base and HEPS to beta.4. Exercise cancellation, validation and concurrent edits. Offline verification used isolated Core options flows and Chromium with their serialized schemas, synthetic entities and a simulated API. Screenshots omit Home Assistant's icon resources. Live frontend transport and device behaviour remain untested. This branch does not contain the independent beta.5 Ohmigo change.
