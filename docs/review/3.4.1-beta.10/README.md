# Temperature provenance review · 3.4.1-beta.10

Base 64426cba0c9226353e0c91b25f99619fe5bdb386. No change to config entries,
stored models, PI, HEPS, thresholds or the weather cache.

Ordinary HA sources keep the existing last_reported policy. HA receipt alone
cannot prove a new measurement. An optional temperature_reported_at attribute
is an ISO 8601 string with UTC offset on the same state as the temperature.
It must represent the original report for that temperature. A publisher must
preserve it across replay, advance it only on a genuine report, reject reordered
reports and keep clocks synchronized. Do not copy generic activity times.
A malformed, null or future timestamp invalidates the reading. Omitting the
attribute entirely opts back into normal HA receipt semantics. No registry
lookup, polling or new configuration is needed.

Review utils.temperature_reading and temperature_inputs.read_inputs together.
A replay ages out at the existing cutoff even with a fresh HA timestamp.
Single-source legacy entries without a steady-state cutoff apply the standard
age limits to explicitly timed readings only. The five-minute startup guard
still requires a post-start report during that interval. External heat detection
requires a new report after HA startup. Check zone confirmations and the relay
guard with unchanged temperatures, metadata changes and reversed timestamps.

With one source missing, the overview shows current weights and the source
list explains exclusions. Passive response tracking reports incomplete indoor
coverage instead of repeating an earlier pump status. This reason describes
the observation pause and makes no claim about compressor operation.

Run pytest tests, node --test tests/test_panel.mjs and scripts/check_version.py
with --tag v3.4.1-beta.10. Focus on test_temperature_composition.py,
test_response_members.py and test_ohmigo_watchdog_safety.py. Compare ordinary
input traces with beta.9. Separately test an HA producer that persists the
pair through restart and replay. No site-specific producer is bundled.
