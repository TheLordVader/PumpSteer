# PumpSteer 3.0.0-beta.10 review

This release restores the short-outage controller memory and forecast preheat logic from official PumpSteer v2.3.0. It keeps existing installations on the effective beta.9 brake delta while making 15 °C the default for new entries. Explicit overrides and stored learning are retained.

The test reference is official v2.3.0 at `1011e5de6ab737f8c0832af501b4ddf1b157635b`. The [offline replay](../../../tests/probes/base_output_parity.py) runs 394 paired cycles in 20 scenarios with adaptation disabled. Both versions use the same synthetic prices, reports, receiver and restore data. The replay compares new entries with the shared 15 °C default. Migration has separate tests.

| Retained difference | Cycles with different rounded receiver commands |
| --- | ---: |
| Five-minute startup grace ends in both versions. Configured report-age limits in the extended source profile still reject older reports. | 1 |
| With a valid outdoor backup, beta.10 continues regulation when upstream lacks its primary outdoor input. | 10 |
| Weighted room sources and backup outdoor sources change the selected temperatures or whether the controller can continue. | 5 |
| Elapsed time keeps receiver updates on schedule during the repeated autumn hour. | 4 |

The other 16 scenarios match across the recorded fields. The replay is synthetic and provides no evidence of a physical installation. The existing UI is illustrated by the [beta.9 screenshots](../3.0.0-beta.9/README.md).
