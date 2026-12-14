# PumpSteer 3.4.0-rc.3 · Focused Antigravity review

[Compare with reviewed RC.2](https://github.com/TheLordVader/PumpSteer/compare/f939ead108a7189294beb27db3fa71f4a27673e1...dev/3.4.0-rc.3) · [Receiver matrix and rollout limits](../3.4.0-rc.2/README.md)

Review the exact candidate SHA offline. Use synthetic entities and simulated services only. Record severity, trigger, file, line, impact and reproducer for any remaining issue. The two receiver fixes are isolated in ff49ea1. The admin controls are in 56fe655.

## Receiver checks

1. Reproduce the RC.2 cold start with an online number in `unknown`. Only a fully declared °C grid with step 0.1 or 0.5, valid bounds, aligned minimum and in-range command may receive the ordinary scheduled write. No probing or shortened interval. The panel reports initialization. Missing, unavailable, restored and incompatible inputs stay blocked.
2. Require the number to report the requested numeric value on the same grid before confirming an initializing write or authorizing ACTIVE. If a report comes after the service returns, a fresh scheduled write is required. Test mismatched values, temperature loss, a grid round trip and a later receiver restart. An earlier receipt must never become valid again. A switch state or service result does not verify physical heat pump response.
3. Switch receivers with the controller listener first, integration listener first, and the integration callback inside the awaited number service. A new receiver must be watched before dispatch. A late listener for that same receiver must preserve its new receipt. A real destination change during dispatch must revoke it.
4. Automatic resolution remains intentional. There is no manual grid setting. Before any separately authorized rollout, check receiver metadata and range, private backup and manual bypass. Reverting to half degrees on a receiver declaring tenths requires returning to a verified prior version such as deployed beta.3. Preserve current learning data before any rollback.

## Live controls

Adapted from [JohanAlvedal/PumpSteer #309](https://github.com/JohanAlvedal/PumpSteer/pull/309), commits 659f97c and 7e12ec3. The settings view uses existing switch entities and native options editing. Check admin and read permissions, separate entries, canceled and accepted Relay Guard enablement, disable, duplicate clicks, restored and unavailable states, service errors and the 12-second UI timeout. Never send a retry on timeout. Confirm the actual HA state independently of unsaved form edits.

![Swedish mobile confirmation with synthetic switches](live-sv.png)

![English pending switch with synthetic switches](live-en.png)

## Offline checks

Use the [RC.1 Core setup](../3.4.0-rc.1/README.md) with the RC.3 checkout. Both simulated number services start in `unknown`. Require HACS, Hassfest and the Python 3.12–3.14 matrix on this SHA. The tag argument below validates a string only.

```sh
python -m pytest -q tests/test_ohmigo_relay_guard.py tests/test_ohmigo_watchdog_safety.py tests/test_ohmigo_keepalive.py tests/test_thermal_confidence_scale.py
python -m pytest -q tests/
node --test tests/test_panel.mjs
ruff check
ruff format --check
python scripts/check_version.py --tag v3.4.0-rc.3
python -B tests/probes/base_output_parity.py --reference "$UPSTREAM_1011E5D"
python -B tests/probes/rc_340.py "$BETA3_0177509"
```

Check parity against beta.3 for both strategies on a half-degree receiver. The 20 known upstream v2.3.0 differences concern freshness, fallback, combined temperature sources and DST. Existing report-clock and thermal migration regressions remain in scope. No model or learning schema change is required.
