# PumpSteer 3.3.0-beta.5 · Optional Ohmigo tenths

[Compare with beta.4](https://github.com/TheLordVader/PumpSteer/compare/352acdadc9f859d7af5a8ac42d63935a81d18dfd...dev/ohmigo-tenths) · [Upstream reference](https://github.com/JohanAlvedal/PumpSteer/tree/b5bc44f723e44953e79a8cb2bff60505d26a1958)

This development branch starts directly from beta.4. The other development branch is independent.

## Signal path

PI and price control calculate the virtual temperature. The public sensor rounds to one decimal. The number service uses the original calculation, rounded independently. The default is still 0.5 °C. With the new option in advanced outputs, PumpSteer uses [Johans upstream rounding](https://github.com/JohanAlvedal/PumpSteer/commit/5630f54) to 0.1 °C. Generic output templates keep their own precision.

The option requires an available Celsius number entity advertising step 0.1 and usable bounds. Incompatible metadata or a target beyond the bounds stops decimal dispatch and invalidates acceptance. No silent rescaling occurs. A scheduled keepalive still repeats the same value. A service receipt and an optional relay confirmation establish dispatch only.

## Verification and limits

Run the Ohmigo, Relay Guard, adaptive and configuration tests. Replay Base and HEPS against beta.4 with the option off. With synthetic decimal support, 134 of 160 HEPS commands changed by at most 0.2 °C across 394 cycles. The schedule and controller decisions were unchanged.

A physical trial requires separate approval. Compare time-aligned commands, device reports and independent pump outdoor readings across settled plateaus in both directions. Check sensor curve, relay position, filtering, delay and fallback first. Do not infer a 0.1 °C physical response from decimal telemetry. Disable the option to restore the previous output grid. No migration is required.
