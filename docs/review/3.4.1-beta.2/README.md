# PumpSteer 3.4.1-beta.2 — recovery timing fixes

[Compare with beta.1](https://github.com/TheLordVader/PumpSteer/compare/cd96780b9d39d3bff1eb0fdf7476936bdbccecf7...dev/3.4.1-beta.2) · [Observer design and limitations](../3.4.1-beta.1/README.md)

A delayed meter report now closes its interval using price observations through
the meter timestamp. Retain the last price known at that timestamp and all
subsequent observations for the next increment. Price changes between polls
can still be missed. Cost bounds apply to observed prices only.

At a late poll, first process a meter report timestamped within the closing
window, then settle the horizon before accepting a new room temperature,
price or later meter reading. An exact boundary report is included. Later
data can still contribute to an open 45-minute window. Existing stored
summaries are not retrospectively recalculated.

Run `python -m pytest -q tests/test_response_timing.py`. Cases cover rising,
falling and negative prices, several price changes, a delayed first reading,
late 30/45-minute polls and exact boundaries. No new settings, pairing rules,
control logic or model changes.

A summed power helper and an energy integral do not establish physical
meter identity. No paired energy or cost is shown without a qualifying meter.
Known non-heating and auxiliary signals exclude new starts but later load
changes remain in the observed whole-meter outcome. Changed or reduced
indoor sensor membership interrupts pending observations.

[Swedish phone](sv-debug-mobile.png) · [Swedish desktop](sv-debug.png) ·
[English phone](en-debug-mobile.png) · [English desktop](en-debug.png).
All examples use synthetic data.
