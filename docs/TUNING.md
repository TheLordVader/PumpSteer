---
layout: default
title: Tuning Guide
nav_order: 6
---

# 🔧 Tuning Guide
{: .no_toc }

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
- TOC
{:toc}
</details>

---

PumpSteer works out of the box with default settings for most Swedish detached houses.
This guide helps you get better results by matching the settings to your specific home.

---

## Start here: Saving Level

The **Saving Level** slider (`number.pumpsteer_saving_level`) is the single most
important setting. It controls both how hard PumpSteer brakes during expensive
electricity slots and how much indoor temperature is allowed to drop.

**Start at level 3** (the default) and observe for a week. Then:

- If the house feels too cold during expensive periods → lower to 2
- If you want more savings and the temperature drop is acceptable → raise to 4
- If you want pure comfort with no price logic → set to 0

{: .note }
At level 0, all price braking and preheat logic is completely disabled. PumpSteer
becomes a pure PI temperature controller. This is a good starting point for initial
setup and fault isolation.

---

## Brake Ramp Time (House Inertia)

The **Brake Ramp Time** slider (`number.pumpsteer_brake_ramp_time`) should match how
quickly your home responds to changes in heating.

### How to find your home's inertia

A simple test: set the heat pump to minimum output and observe how long it takes before
indoor temperature starts falling noticeably. A slow drop = high inertia.

| Home type | Typical value |
|---|---|
| Apartment or lightweight wooden house | 0.5–1.5 |
| Standard Swedish detached house | 2.0–3.0 *(default: 2.0)* |
| Larger house, mixed construction | 3.0–5.0 |
| Heavy stone or concrete construction | 5.0–10.0 |

### What this slider actually controls

Ramp time determines two things:

1. **How quickly the brake engages and releases** — higher value = smoother transitions
2. **How early pre-brake starts** — a higher inertia house starts the ramp earlier
   so the brake is fully engaged when the expensive slot begins

A ramp that is too short can cause abrupt fake-temperature steps that wear the
compressor. A ramp that is too long delays the brake and reduces savings.

---

## PI Controller (Advanced)

The PI controller defaults (`KP = 2.4`, `KI = 0.035`) work well for most homes.
Only adjust these if you observe specific problems:

### Symptom: Indoor temperature oscillates (overshoots and corrects repeatedly)

**Cause:** KP is too high relative to your home's thermal mass.

**Fix:** Lower `PID_KP` in `settings.py`, e.g. from 2.4 to 1.8. Requires full restart.

### Symptom: Indoor temperature takes a very long time to reach target after a brake

**Cause:** KI is too low, or the integral was reset unexpectedly.

**Fix:** Slightly raise `PID_KI`, e.g. from 0.035 to 0.050. The integral accumulates
slowly by design to avoid windup. Give it a full heating cycle before judging.

### Symptom: Temperature consistently sits 0.5–1 °C below target even with no braking

**Cause:** Normal during initial operation. The integral builds up over several hours.

**Fix:** Wait at least 12 hours. The integral term accumulates slowly and will correct
steady-state errors over time. If the problem persists after 24 hours, raise KI slightly.

### Symptom: The fake temperature is always at the maximum or minimum

**Cause:** `PID_OUTPUT_CLAMP` may be too high, or there is a large sustained error.

**Fix:** Check that your target temperature is realistic. If indoor is far below target
for non-PI reasons (e.g. a cold snap after a long brake), the integral will ramp up
naturally — this is correct behavior, not windup.

{: .important }
The PI integral is **frozen** (not reset) during braking. This is intentional: when
the brake releases, the PI immediately knows how much heating was needed before, so
it resumes at the right output level without lag. Do not interpret a non-zero integral
during braking as a problem.

---

## Brake Strength

`BRAKE_DELTA_C` (default 10 °C) controls how far the fake temperature is raised above
real outdoor temperature during full braking.

At `BRAKE_DELTA_C = 10`:
- If it is −5 °C outside, the heat pump sees +5 °C
- Most heat pumps will significantly reduce heating output at this signal

If your heat pump does not respond sufficiently to braking, increase to 12–15 °C.
If braking causes the indoor temperature to drop faster than the comfort floor allows,
the brake will release automatically — so raising this value is generally safe.

{: .warning }
Very high values (above 15 °C) combined with high aggressiveness may cause the
comfort floor to trigger frequently, producing rapid brake cycling. Prefer raising the
aggressiveness level before increasing brake delta.

---

## Price Classification Thresholds

By default, prices are classified relative to today's spread:

- Below P30 → `cheap`
- P30 to P80 → `normal`
- Above P80 → `expensive`

Ignoring the absolute-cheap override, this corresponds roughly to 30% cheap, 50% normal and 20% expensive slots.

If you want to brake less frequently (fewer hours classified as expensive), raise
`PRICE_PERCENTILE_EXPENSIVE` toward 90. If you want to brake more often, lower it toward 70.

If electricity is universally cheap (e.g. below `ABSOLUTE_CHEAP_LIMIT = 0.50 SEK/kWh`),
all slots are classified as cheap regardless of percentile — no braking occurs.

---

## Forecast and Preheat

Preheat boost (`switch.pumpsteer_preheat_boost`) is an overlay on the ordinary PI
comfort loop. It can activate when:

1. An expensive period is inside the lookahead window
2. ThermalOutlook says preheating is worthwhile, or the cold-forecast fallback is used
   because ThermalOutlook is unavailable
3. Thermal headroom remains
4. The Preheat Boost switch is on

When ThermalOutlook is available, `preheat_strength` scales the boost. PumpSteer can
preheat slightly above the normal target: saving levels 1–5 allow 0.3 / 0.5 / 0.7 /
1.0 / 1.5 °C of headroom. The boost tapers linearly above target and reaches zero at
the headroom ceiling.

If preheat never triggers but you expect it to:

- Check that the weather entity is correctly configured and returning a forecast
- Check `sensor.pumpsteer_thermal_outlook` → `preheat_worthwhile` and `preheat_strength`
- Verify tomorrow/lookahead prices are available from `tomorrow` or `raw_tomorrow`
- Check `preheat_headroom_factor`; 0.0 means the thermal ceiling has been reached
- Confirm `switch.pumpsteer_preheat_boost` is on

If preheat triggers too often or during warm weather:

- Inspect ThermalOutlook's `warming_trend`, `day_max_temp` and `preheat_strength`
- Verify the configured weather entity represents the home's actual local conditions
- Check the saving level: higher levels intentionally allow more preheat headroom

---

## Price data and Recorder

The active P30/P80 control thresholds are computed from **today's available price
list** and cached for the calendar day. PumpSteer does not require recorded price
history from Home Assistant Recorder for the current daily classification strategy.

The integration still declares Recorder as a dependency, but Recorder history is not
what drives today's P30/P80 thresholds.

If safe mode reports missing price data, check that:

- the configured price entity exists and is available
- today's prices are present in `today` or `raw_today`
- tomorrow prices, when used for lookahead, are present in `tomorrow` or `raw_tomorrow`
- list entries are plain numbers or objects containing a numeric `value` / `price`

## Optional heat pump observations

In **Configure**, select the sources your installation provides. The sidebar
shows reported pump values. The control sensor’s `heatpump_advice` attribute
contains the values, their HA receipt times and a passive suggestion. Enabling
adaptive price control separately allows qualified observations to influence
the bounded adjustment described below.

| Source | How PumpSteer uses it |
| --- | --- |
| Supply, calculated supply target and return | In °C. Supply minus target shows how far the current supply is from its target. Supply minus return can inform comparisons of earlier PI heating periods. A flow measurement would also be needed to calculate delivered heat in kW. |
| Exclusive space heating | A binary signal that is on only during space heating. Select a source that excludes domestic hot water and defrost. |
| Compressor and diverter valve | Alternatively, select both entities and enter the valve’s exact HA **state** for space heating, such as `off` if that is the documented position. A running compressor can report `on`, positive Hz or 0–100% above zero. Use this pair only when its combined states also exclude defrost on your pump. A mapped valve in another position blocks the suggestion. |
| Auxiliary heat | On/off or 0–100%. During confirmed space heating, active auxiliary heat can reduce extra price-driven preheat. |
| Pump balance | Displayed in the source’s native unit. With calibration, a growing deficit can ease price braking. |

**Calibrating a balance sensor.** Check the unit and sign in the pump documentation.
Enter the signed value where relief should start and the value where relief
should reach its maximum. Both must have the same sign, with the full threshold
farther from zero. For example, on a *synthetic* sensor reporting `DM` where a more
negative value means a larger debt, start `-100` and full `-200` put `-150`
halfway through the range. These numbers illustrate the calculation. Choose
thresholds for the actual installation. The form records the unit reported by
the selected entity when calibration is saved. A unit change suspends deficit
adjustments. Clear the old calibration before assigning it to another sensor.
A unitless or uncalibrated balance can still be displayed.

**Report timing.** An ordinary HA report can carry an unchanged value. PumpSteer
uses `last_reported` as its receipt time. If the device supplies
`measurement_time` (an aware ISO timestamp or epoch seconds), that timestamp
takes precedence for comparisons. Only device times appear in
`measurement_time_epoch`. A malformed, future or expired device timestamp
disqualifies the reading even if HA has just received it. Restored reports also
stay out of decisions.

A held valve position, binary status or compressor reading remains usable for
less than one hour after its report. Each mode signal follows its own cadence.
A valve that stays in the heating position can therefore remain valid across
a compressor start or speed change. A missing, unavailable or conflicting mode
signal interrupts qualification.

Water, auxiliary and balance readings must also belong to the current heating
interval and be less than one hour old. PumpSteer uses the latest HA change in
the participating mode signals as the earliest eligible sample time. For a
compressor reporting Hz or %, a speed change therefore requires fresh samples
before they can influence a decision. A pair of water temperatures must be
within five minutes of each other. A pair can support at most one hour’s
training start. After startup or reconfiguration, each contributing source must
report again. Other room and price controls continue when a pump observation
cannot qualify.

## Experimental adaptive price control

The **Adapt Base price control** option is off by default. Base continues to choose
the mode, PI output, ramps, comfort limits and output transport. Once enabled, the
option can move the current price signal toward PI by **at most 1 °C and 25% of
its actual offset**. Both limits also apply to the half-degree values sent to Ohmigo,
using the independently rounded PI and Base values. If a half-degree step is too
large, Ohmigo receives the same setpoint as under Base. A custom GOS template or downstream
device can apply its own conversion. The sidebar explains an applied
change in the existing decision card.

* **Preheat** at or above target can use a smaller boost when a cheaper half hour
  remains before pre-braking, when qualified auxiliary heat is active, or when
  previous PI hours predict a continued rise. The PI-hour comparison can use
  qualified supply minus return. Earlier cold recoveries reduce price-based deferral.
* **Expensive slots** below target can use less braking. The distance from target
  is scaled by Base's own comfort band. A qualified, locally calibrated heat
  deficit may increase the relief within the same cap.
* **Recovery** after an observed expensive brake can ease the residual price offset
  below target. Once the ramp reaches zero the signal is pure PI.
* **Learning** follows a price brake into uninterrupted normal operation. The
  same output must accept both the brake and a normal release command.
  Ohmigo uses its half-degree setpoint, GOS uses the temperature passed to the
  accepted service template, and sensor-only operation uses its displayed
  tenth of a degree. The learner records the first confirmed room deficit
  30–60 minutes after release. Every contributing indoor sensor must have
  reported during that half-hour. Later
  temperatures describe a different stage of recovery. The median of the last
  five recent outcomes (up to seven days) sets maximum relief from 12.5% to 25%.
  Completed outcomes survive restart in the same control context. Upgrading
  from the polling-time learner starts a new history because its stored outcomes
  lack indoor report evidence.
* **PI-hour experience** uses room changes between real reports during ordinary
  PI. Each configured output must first receive ordinary PI on its own write
  schedule. The controller observes the weighted temperature at its control
  tick and uses the oldest contributing receipt to confirm all rooms have reported.
  Around the one-hour mark it accepts a report received since the preceding
  tick, or waits for the next real report. It scales the observed change to an
  hourly rate. A window spanning two whole hours starts again at the new
  observation because it averages several forecast hours. Confirmations of an
  unchanged temperature can establish a zero rise. Predictions must be scored
  on at least two later, separate windows and beat a zero-rise baseline.
  Water-assisted predictions also have to beat the room-only forecast on
  paired windows. This comparison starts again after restart.
* **Sensor selection** follows Base, including its configured report ages,
  remaining valid rooms and backup outdoor sensor. Base can keep using a valid
  temperature between reports. Changing the contributing sources interrupts
  the current learning episode. Panel, notification and savings-display edits
  preserve experience. Missing pump telemetry leaves room-based adaptation available.
* **Outputs** keep the Base ramp on restart. Adaptation waits for the configured
  transports to be ready. Changing the Ohmigo number, GOS service or payload
  preserves the normal write schedule. The new destination must accept a Base
  write before adjustments resume. A failed write requires a successful Base retry. Relay
  Guard can wait between scheduled writes after confirming the relay is on. Each
  ACTIVE command still requires its own validated temperature write. Transport
  acceptance and the physical receiver's reported temperature are separate checks.
* **Return to Base** by switching off the option in the integration's settings.
  Base resumes on the next control update, with its PI and ramps intact.
  The receiver follows on the next eligible output interval. Disabling works even
  if a configured sensor is currently unavailable. To roll back the
  installed software, restore the saved pre-install integration and configuration.
