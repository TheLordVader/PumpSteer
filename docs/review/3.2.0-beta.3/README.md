# PumpSteer 3.2.0-beta.3 candidate

Starting revision: `3ebd8984434dbe78149ffba9f08de61dac58fa00` (3.2.0-beta.2). This branch is for review.

## Upgrading

An explicit Base or HEPS choice takes precedence. For older entries without a choice, the controller can recover HEPS from its own last restored state and persist it before the first control cycle. Some older releases used the same entry schema with different defaults. If both the saved setting and restored evidence are missing, check the effective strategy before the upgrade and explicitly save HEPS if that is the intended strategy. New entries default to Base. Preheating and the three planning switches remain separate choices.

## Observations and limits

- Configure each physical heat source once. Group its room temperature, power and operating signals in that entry. Signals retain their own evidence. Only the strongest estimated contribution per physical source enters the combined gain. Two separately configured entries with different sensors cannot automatically be identified as the same appliance.
- Rename a source to retain its identity. A new source receives a fresh identity. Changing source kind starts the corresponding profile again. Complementary appliances receive no control commands.
- The panel shows each available reading, activity, residual heat and the basis of its profile. Typical duration is shown when a completed episode has been learned. The model score is an internal diagnostic. Weather advice and price-shift estimates do not establish realized savings.
- Solar planning is optional. Learning checks ground measurements against available forecast sunlight, using location, time and clouds. Missing or questionable information cannot establish the true sunlight entering the building. A weak reading without cloud evidence falls back to the existing time-of-day weighting.
- A separate tomorrow price entity is useful only when the main price entity does not provide both days. Check the heat pump’s measured deficit against its own display before configuring thresholds. The reported unit alone does not establish scaling.

## Verification

The 394-cycle Base replay matches beta.2 cycle for cycle. Against official v2.3.0 it retains the documented differences for extended startup grace, safe fallback, composed inputs and the daylight-saving transition. The candidate makes one hourly weather service request per cycle where upstream requests the same horizon twice. Both resulting control traces are still compared.

The screenshots use the candidate panel rendered in Chromium with synthetic states. The native Home Assistant settings flow is exercised separately by schema, submission and translation tests. Field behaviour and economic benefits require operating evidence.

[Swedish panel](panel-sv.png) · [English panel](panel-en.png)
