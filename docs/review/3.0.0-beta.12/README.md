# PumpSteer 3.0.0-beta.12 review

The sidebar overview identifies the weighted indoor temperature when several indoor sensors are configured. Each row shows the sensor's configured weight and its current Home Assistant reading when the controller includes it. Individual readings follow Home Assistant entity permissions and may update between control cycles. An excluded sensor has a dash and an explicit status. The single-sensor overview keeps the beta.11 layout.

With both synthetic sensors available, 21 °C at weight 3 and 19 °C at weight 1 produce 20.5 °C.

![Overview with both sensors in use](normal.png)

When the hall sensor drops out, the controller uses the living room reading of 21 °C.

![Overview after the hall sensor drops out](drop.png)

Local verification covered 1,047 Python tests, 15 panel tests, Ruff and the release version check. The Base replay against official v2.3.0 produces the same results as beta.11, including the existing differences for source selection, safety fallback and the repeated DST hour. Screenshots use synthetic data in Chromium.
