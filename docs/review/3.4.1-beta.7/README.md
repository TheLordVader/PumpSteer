# PumpSteer 3.4.1-beta.7 review

[Changes from beta.6](https://github.com/TheLordVader/PumpSteer/compare/890635b4c55def12d4b28d4528fde723f742a294...dev/3.4.1-beta.7) · [Direct upgrade from beta.4](https://github.com/TheLordVader/PumpSteer/compare/1bc9dd62effc17ea728bee62a78b058f3c780b60...dev/3.4.1-beta.7)

## What to check

1. Hold a valid space-heating valve position for over an hour. At 3,600 seconds beta.6 loses the pending recovery. In beta.7 a held mode can still exclude an incompatible run. It cannot refresh a measurement, qualify a water-temperature pair or confirm a space-heating outcome. Check `heatpump_advice.py` and `tests/test_passive_modes.py`.
2. Drop the signal, return an unavailable or restored state, or supply an invalid device timestamp. The passive observer must interrupt. Exercise an actual stop, zero power, auxiliary heat, other valve positions and external heat. An old compressor frequency cannot stand in for a maintained switch. An integration that keeps reporting a plausible state through an outage can still conceal that outage.
3. Under optional pump signals, use **Run prerequisite for power learning** only if off reliably rules out compressor operation. An example is a circulation pump required whenever the compressor runs. Leave the field blank otherwise. On permits observation after the existing five-minute power input window has cleared the change. It cannot establish that the compressor started. No fixed start delay or wattage is assumed. The compressor field remains separate.
4. Check `response_monitor.py`, `sensor.py` and `tests/test_response_members.py`. Changing the prerequisite selects a separate response history. It stays out of control options, the building model and compressor feedback. Electricity-only installations remain supported. Observations without a complete mode basis can describe electrical load, including cycling. The room-heating label applies only to a fully supported measured follow-up. There is no separate learned model of delivered room heat.
5. Check scale changes and reconnection. Identical explicit factors, entity IDs and channel mappings intentionally reopen their own stored histories. If a data source changes meaning while retaining all those identifiers, give it a distinct identity. Restore original options with the original code on downgrade. Earlier releases may ignore new fields.

## Evidence and limits

The forecast method is unchanged from beta.6. It selects disjoint matches after ranking. Check that training outcomes precede the input window and that fewer than three disjoint matches produce no prediction.

A chronological, single-installation replay used 452 command changes and eight brake releases. Counts below are completed electrical training examples. The replay used recorded controller, receiver, mode, power and three physical meter streams. The registry and storage were simulated. Only reported timestamps available in Recorder were used. Some unchanged reports may be absent.

| Mapping | 30 min | 45 min |
| --- | ---: | ---: |
| beta.4 | 129 | 103 |
| beta.5 | 18 | 4 |
| beta.6 | 18 | 4 |
| beta.7 | 129 | 103 |
| beta.7 with prerequisite and corrected deficit scale | 121 | 98 |

Each removed example overlapped standby or a start transition in the audit window. The optional profile retained all 120 and 98 examples without a detected transition. One retained 30-minute example had a start counter change in the nominal lookback but the first actual power sample used came after that change. A prerequisite can precede a start by an unknown amount.

From an empty history, beta.7 issued two forecasts per horizon. Neither release produced a paired score. Other releases had measurements but insufficient matches. With older training examples, two 30-minute and one 45-minute comparisons were possible in beta.7. This is insufficient to establish forecast superiority or savings. Historical replay observes the policy that ran. It cannot measure the cost of a different decision.

## Reproduce the public checks

Run from the repository root in an isolated environment with pytest and Ruff 0.15.8. For the Core probes use a separate Home Assistant Core environment with synthetic entities.

```sh
ruff check .
ruff format --check .
python scripts/check_version.py --tag v3.4.1-beta.7
python -m pytest -q tests
node --test tests/test_panel.mjs
python tests/probes/base_output_parity.py --reference /path/to/clean-official-v2.3.0
"$CORE_PYTHON" tests/probes/response_core.py
"$CORE_PYTHON" tests/probes/ohmigo_active_core.py "$(mktemp -d)" tenths
```

Local checks passed on Python 3.12–3.14 with 1,433 tests each, 32 panel checks and isolated Core 2026.12.2 probes. Base and HEPS matched beta.4 in 394 synthetic cycles each. The differences from official v2.3.0 remain the existing source protection, fallback, combined sensors and daylight-saving cases. Physical delivery and field performance require separate verification.

Synthetic browser examples in [Swedish](sv390.png) and [English](en1100.png). Private replay inputs and installation details are excluded.
