# 3.4.1-beta.12 · Fireplace detection during heat spread

Review against 4feff140812255a15c50cf4e09cf8a2344f817eb.

## Change

The detector uses the room temperature relative to the weighted indoor
temperature. That difference can increase when heat arrives from another
room, or when the indoor reference cools around a cooling stove.

While a distinct fireplace episode is already tracked, require a local
rise of at least 1 °C in the preceding 30 minutes as well as the existing
firing criteria. This condition also applies during another stove's
afterheat. A room that fails the condition does not open an episode, so
it cannot contribute a spurious gain or train a profile. For a relight,
the existing new local increase and excess tests must also be supported
by at least 0.5 °C of local rise. A sudden report can provide the evidence
directly for a relight. The room history remains bounded and the additional
lookback is used only when qualifying a competing start or a relight.

Profiles, recovery tracking and the stored format are preserved. Previously
learned profiles cannot be retrospectively labelled from historical room
temperatures. A long reporting interval or a small secondary fire may delay
or prevent confirmation. Temperatures alone cannot discriminate every
combination of coincident firing and heat transport.

## Verification

- Two targeted regressions fail on beta.11 and pass with this change.
  A secondary room warmed by another stove cannot train a new profile.
  A one-step 0.1 °C increase during cooling cannot restart an episode.
- Existing concurrent fireplace, restart, sensor-loss, comfort and
  output tests pass. The independent-second-fire test now includes a
  distinct local pulse, in both source orders.
- A private Recorder replay from a confirmed single-fire evening gave
  one primary and one false secondary training episode on beta.11.
  This candidate kept the primary episode and produced no secondary
  detection or profile update. The input is a held sequence of recorded
  temperatures and omits unavailable report events. It reproduces
  the attribution failure without reproducing every production timestamp.
- An open-loop replay of 1,480 polls ran the controller with recorded
  temperatures and prices, plus the archived planner intent. It ran the
  actual detector, PI, HEPS ramp and output path. Base and passive HEPS
  control traces matched in full. Active HEPS had identical mode, price
  contribution and PI terms. The rounded output differed by at most
  0.1 °C due to the changed replacement contribution.
- Existing HEPS and PI handoff logic is retained. The replay holds measured
  room conditions fixed. A different command cannot change its future
  temperatures, energy or financial outcome. Assess any handoff change
  separately over the entire heat and recovery period.
- Python 3.12, 3.13 and 3.14 each passed 1,471 tests. Panel 33 passed.
  Ruff lint and formatting passed. The isolated Core 2026.12.2 safety
  probe passed on both versions with real service callbacks and a
  simulated receiver.

Local review candidate. GitHub CI and independent review remain pending.
