# PumpSteer 3.4.0-rc.2 · Focused Antigravity review

[Compare with reviewed RC.1](https://github.com/TheLordVader/PumpSteer/compare/67b7a09019cd84b93351e0d56f44dffdd5701902...dev/3.4.0-rc.2) · [Baseline and provenance](../3.4.0-rc.1/README.md)

Review the exact candidate SHA offline. Record the SHA, test results, severity, file, line, reproducer and impact for each finding. Report any remaining blocker. Keep the existing two-stage sidebar configuration flow. No live operations or hardware tests.

## Review boundaries

1. Trace the shared disturbance checks in thermal_model.py. Sun, local heating, external heat, residual heat and warming spikes stop pending forecasts. Evaluate pump activity fraction, net drift and anomalously flat cooling at a target, so a transient at startup alone cannot suppress a clean window. Check 60, 120 and 180 minutes, a later disturbance after a completed target, and the next episode. Learning still owns sample disposal and counters. Prior scores are retained.
2. Repeat a blocked write, change receiver, recover, then fail again. Expect one warning per continuous blockage per entry and receiver. Verify continued checks, independent generic output, no false receipts and no ACTIVE authorization on failure. Service exceptions remain visible.
3. Exercise the receiver matrix below during dispatch, between writes and across reload. Check the same grid in adaptive limits and recovery accounting. Ordinary numeric reports leave the contract intact. Changes to bounds, availability or step invalidate acceptance, including a change back. Scheduling alone never confirms a write. No extra commands are sent to probe capacity.

| HA receiver evidence | Result |
|---|---|
| Live number, °C, finite ordered bounds, aligned minimum, step 0.1 or 0.5 | Use the declared grid at the next due write. Check the rounded value against both limits. |
| Numeric legacy receiver without step or contradictory metadata | Keep 0.5 °C and label the limitation. Validate bounds when supplied. |
| Unavailable, restored, incompatible unit, invalid bounds, unknown explicit step, lost declaration or command outside range | Block the write and require fresh evidence. No clamping or silent downgrade. |

The old switch no longer selects a grid. A saved true flag protects the original receiver against missing metadata until replacement. Restore data retains the identity of a receiver known to declare a step. No receipt is restored. Without any saved or live evidence of a prior declaration, a numeric device missing its step is indistinguishable from a legacy receiver.

**Rollout impact** A compatible 0.1 °C receiver automatically changes from half degrees on upgrade, including when the old option was off. The RC.1 rollout assumption about preserving 0.5 °C no longer applies. HA metadata and transport receipts cannot establish the resolution at the heat pump. Any future rollout requires separate authorization, a backup and a verified fallback. For an authorized rollback restore the prior deployed source and check settings and learning against the baseline. Older versions can discard new diagnostic fields.

![Two synthetic states of the RC.2 sidebar at 390 CSS pixels](ohmigo.png)

## Offline reproduction

Use the [RC.1 environment and Core instructions](../3.4.0-rc.1/README.md) with the RC.2 checkout, fresh temporary directories and the following checks. The simulated legacy Core scenario declares 0.5 °C. Both Core scenarios exercise a temporary step change.

```sh
python -m pytest -q tests/test_{configuration_flow,ohmigo_watchdog_safety,thermal_shadow_predictions,ohmigo_keepalive,ohmigo_relay_guard}.py
python -m pytest -q tests/
node --test tests/test_panel.mjs
ruff check
ruff format --check
python scripts/check_version.py --tag v3.4.0-rc.2
python -B tests/probes/base_output_parity.py --reference "$UPSTREAM_1011E5D"
python -B tests/probes/rc_340.py "$BETA3_0177509"
```

The version check uses a string only. Require HACS, Hassfest and the Python 3.12–3.14 matrix on this SHA. Compare the synthetic 0.5 °C traces to beta.3. The known deviations from upstream v2.3.0 concern source freshness, fallback, combined sensors and elapsed time across DST.
