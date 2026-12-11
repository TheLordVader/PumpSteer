# PumpSteer 3.3.0-beta.2

The weighted indoor temperature card shows which complementary heat sources are active or still giving off residual heat. Observation and HEPS heat replacement have separate labels. When HEPS reduces its heating request, the card displays the adjustment in °C on the control temperature before receiver rounding, shown to one decimal place. The control mode remains visible while heat replacement adjusts the signal. This value describes the control decision. Energy use and cost are measured separately.

This candidate changes the panel presentation. Existing diagnostics provide the data. Configuration, entity identities and control behavior are unchanged.

[Compare with the deployed 3.3.0-beta.1](https://github.com/TheLordVader/PumpSteer/compare/4ba533ed236f296415fd5dfc9bfe66c689ef726c...experiment/kursk-heat-replacement)

## Examples

The screenshots show the candidate panel rendered in Chromium with synthetic data.

| Observation | Residual heat | Applied heat replacement |
| --- | --- | --- |
| ![Detected fire with observation only](observation-sv.png) | ![Residual heat without adjustment](afterheat-en.png) | ![Detected fire with an adjustment applied](replacement-sv.png) |
