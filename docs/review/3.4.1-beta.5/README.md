# PumpSteer 3.4.1-beta.5

[Compare with beta.4](https://github.com/TheLordVader/PumpSteer/compare/1bc9dd62effc17ea728bee62a78b058f3c780b60...dev/3.4.1-beta.5)

## Safety output

On loss of a required input, a valid outdoor reading can reach Ohmigo immediately. Only the interval check is bypassed. The enable switch, source validation, receiver contract, rounding and relay supervision still apply. The generic output keeps its own timing. The next normal Ohmigo write re-arms this exception. A safe state in HA alone cannot prove physical delivery.

## Passive power observations

Explicit compressor stops, zero electrical power and missing configured mode signals interrupt the observation. A binary restart between polls also breaks continuity. A change in positive frequency need not imply a restart. Without a compressor sensor the observer can still learn electricity use under the existing policy. Standby and cycling may be present. Neither a positive wattage nor a valve position alone proves compressor operation.

At least three separate intervals must be represented among the nearest matches. The initial five-minute median counts as part of each interval. Earlier examples remain stored. A single example or a cluster of overlapping commands cannot establish a forecast. An unpaired recovery can still report measured energy and comfort. The model never drives an output or estimates savings from an alternative command.

## Optional balance scale

Open the heat deficit calibration section. Leave the scale at 1 for a correctly reported reading. If the device reports ten times the physical value, enter 0.1. Check the saved reading before setting limits. Clear both existing limits when changing scale or sensor. Use the corrected unit for calibration. The HA source stays unchanged.

The legacy default keeps its original response history. Changing scale uses separate storage. Resetting to 1 after the source is fixed keeps a separate profile from the original uncorrected readings. Source firmware changes cannot be detected automatically. Restore the original options together with the original code on downgrade. Older versions ignore scaling.

## Verification

Run the Python suite, Node panel tests and the isolated Core probes in tests/probes. The guarded receiver probe uses simulated HA services. Verify both 0.5 and 0.1 degree steps. The direct upgrade and rollback baseline is beta.4. No changes to PI, economic scheduling or the passive building model.

Synthetic browser examples in [Swedish](sv390.png) and [English](en1100.png).
