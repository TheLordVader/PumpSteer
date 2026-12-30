"""Replay two independent integrations through async_update and synthetic receivers.

Run with an isolated checkout of the official upstream v2.3.0 tag:
    python -B tests/probes/base_output_parity.py --reference PATH

Optional --profile JSON replaces generic helper values, indoor weights and source
age limits for a local run. Only numeric settings are needed. --traces DIR saves
the two JSON results for inspection. All sensors, prices and times are synthetic.
"""

import argparse
import asyncio
import json
import logging
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

REFERENCE = "1011e5de6ab737f8c0832af501b4ddf1b157635b"
ROOT = Path(__file__).resolve().parents[2]
START = datetime(2026, 2, 10, 8, tzinfo=UTC)
TEMPLATE = "{{ {'value': fake_temp | round(2)} }}"
DEFAULT = {
    "target_temperature": 20,
    "summer_threshold": 17,
    "aggressiveness": 3,
    "house_inertia": 2,
    "weights": [3, 2, 1],
    "indoor_age": 360,
    "outdoor_age": 120,
}
TEMP_IDS = (
    "sensor.room",
    "sensor.room_2",
    "sensor.room_3",
    "sensor.out",
    "sensor.backup",
)
ALL_MODES = {
    "safe_mode",
    "braking",
    "normal",
    "brake_hold",
    "pre_braking",
    "preheating",
    "precool",
    "summer_mode",
    "holiday",
}


def price_day(peaks=()):
    prices = [1.0] * 96
    for first, last in peaks:
        prices[first:last] = [8.0] * (last - first)
    return prices


def stamped_prices(start, values):
    return [
        {
            "start": (start + timedelta(minutes=15 * i)).isoformat(),
            "end": (start + timedelta(minutes=15 * (i + 1))).isoformat(),
            "value": value,
        }
        for i, value in enumerate(values)
    ]


def scenarios():
    yield (
        "grace_boundary",
        price_day(),
        [(m, {"old_reports": True}) for m in (0, 4, 5, 6)],
    )
    yield (
        "grace_extended_sources",
        price_day(),
        [(m, {"old_reports": True}) for m in (0, 4, 5, 6)],
    )
    # 08:00 UTC is slot 32. Two quarter-hours are needed for a qualified peak.
    peaks = price_day([(33, 35), (36, 38)])
    yield "price_cycle", peaks, [(m, {}) for m in range(121)]
    yield (
        "preheating",
        price_day([(40, 44)]),
        [
            (m, {"forecast": [-5] * 8, "room_offset": -0.5})
            for m in (0, 1, 5, 20, 60, 90, 100, 105, 110, 115, 120, 125, 180, 185)
        ],
    )
    # Real forecast ingestion and ThermalOutlook use the hourly service response.
    yield (
        "weather_service",
        price_day([(40, 44)]),
        [
            (m, {"hourly": temps, "room_offset": -0.5})
            for m, temps in (
                (0, [-5] * 24),
                (5, [-5] * 24),
                (10, [5, 3, 0] + [-6] * 21),
                (15, [-3, 4, 13] + [26] * 21),
                (20, []),
                (25, [-5] * 24),
            )
        ],
    )
    yield (
        "summer_precool_holiday",
        price_day(),
        [
            (0, {}),
            (5, {"holiday": True}),
            (10, {"holiday": True, "forecast": [30] * 8}),
            (15, {"forecast": [30] * 8}),
            (20, {"out": 30}),
            (25, {}),
            (30, {"level": 0}),
        ],
    )
    hot = price_day([(32, 40)])
    yield (
        "comfort",
        hot,
        [(m, {"room_offset": 0.59 if m < 20 or m > 45 else -2}) for m in range(56)],
    )
    yield (
        "safe_fallback",
        hot,
        [
            (0, {}),
            (5, {"out": None}),
            (10, {}),
            (11, {}),
            (15, {"partial_room": True}),
            (20, {"rooms_lost": True}),
            (25, {"out": None, "backup": None}),
            (30, {"no_prices": True}),
            (35, {}),
            (40, {"old_reports": True}),
            (45, {}),
            (50, {"broken_prices": True}),
            (55, {}),
            (60, {"push": False}),
            (65, {}),
            (70, {"helper_missing": True}),
            (75, {}),
        ],
    )
    for name, gap in (("short_restart", 2), ("long_restart", 91)):
        yield (
            name,
            hot,
            [(m, {}) for m in range(11)]
            + [
                (10 + gap, {"restart": True}),
                (11 + gap, {}),
                (15 + gap, {}),
                (20 + gap, {}),
            ],
        )
    # Repeated values create exact P30=1, P80=2 and stable adjacent boundaries.
    bounds = [1.0] * 40 + [2.0] * 42 + [2.01] * 14
    for slot, value in (
        (32, 0.99),
        (33, 1.0),
        (34, 1.01),
        (35, 1.99),
        (36, 2.0),
        (37, 2.01),
        (38, 2.01),
    ):
        bounds[slot] = value
    yield "price_thresholds", bounds, [(m, {}) for m in range(0, 106, 5)]
    yield (
        "composed_sources",
        price_day(),
        [
            (0, {"rooms": [17, 19, 22]}),
            (5, {"rooms": [None, 19, 22]}),
            (10, {"rooms": [17, None, 22]}),
            (15, {"rooms": [17, 19, 22]}),
            (20, {"rooms": [17, 19, 22], "out": None}),
            (25, {"rooms": [17, 19, 22]}),
            (30, {"rooms": [17, 19, 22]}),
        ],
    )
    yield (
        "pi_limits",
        price_day(),
        [
            (m, {"level": 0, "room_offset": offset, "out": out})
            for m, offset, out in (
                (0, -5, -35),
                (5, -5, -35),
                (10, 5, 10),
                (20, 5, 10),
                (100, -0.5, 0),
            )
        ],
    )
    # For the repeated clock hour, generate absolute samples then display them
    # in the same local zone HA uses. Include the 299/300-second write boundary.
    zone = ZoneInfo("Europe/Stockholm")
    fold_day = [1.0] * 100
    fold_day[12:16] = [8.0] * 4
    stamp = datetime(2026, 10, 24, 22, tzinfo=UTC)
    fold_slots = stamped_prices(stamp, fold_day)
    fold_slots.sort(
        key=lambda row: (
            datetime.fromisoformat(row["start"]).astimezone(zone).strftime("%H:%M")
        )
    )
    yield (
        "dst_fold",
        fold_slots,
        [
            (m, {"time": (stamp + timedelta(minutes=m)).astimezone(zone)})
            for m in (170, 174 + 59 / 60, 175, 179, 180, 184, 185, 190, 195, 240)
        ],
    )
    day = datetime(2026, 2, 10, tzinfo=UTC)
    before = stamped_prices(day, price_day())
    after = stamped_prices(day + timedelta(days=1), price_day([(0, 4)]))
    yield (
        "midnight_rollover",
        before,
        [
            (m, {"time": day + timedelta(minutes=m), "tomorrow": after})
            for m in (1430, 1435, 1439, 1440, 1441, 1445, 1455, 1460)
        ],
    )
    sustained = price_day([(32, 36), (41, 45)])
    for restart_type in ("live_reload", "ready_start"):
        for gap in (2, 120):
            yield (
                f"{restart_type}_{gap}m",
                sustained,
                [(m, {}) for m in range(17)]
                + [(16 + gap, {restart_type: True}), (21 + gap, {}), (26 + gap, {})],
            )
    yield "fault", price_day(), [(0, {}), (5, {"forecast_error": True}), (10, {})]


class Template:
    """Fake HA template boundary for the single configured GOS payload."""

    def __init__(self, expression, hass):
        assert expression == TEMPLATE

    def async_render(self, variables):
        return {"value": round(variables["fake_temp"], 2)}


async def simulate(source, stubs, profile, restores):
    sys.path[:0] = [str(source), str(stubs)]
    import ha_test_stubs  # noqa: F401
    from homeassistant.helpers import entity_registry, restore_state, template

    from custom_components.pumpsteer import ohmigo
    from custom_components.pumpsteer import sensor as mod

    assert Path(mod.__file__).resolve().is_relative_to(source)
    template.Template = Template
    restore_state.ExtraStoredData = object
    logging.disable(logging.CRITICAL)
    all_rows = []
    for scenario in scenarios():
        all_rows.extend(
            await replay(
                mod,
                ohmigo,
                entity_registry,
                profile,
                restores,
                *scenario,
                forecast_calls=1 if source == ROOT or "strategy" in profile else 2,
            )
        )
    return all_rows


async def replay(
    mod,
    ohmigo,
    entity_registry,
    profile,
    restores,
    name,
    prices,
    steps,
    *,
    forecast_calls,
):
    clock = START
    mod.dt_util.now = lambda: clock
    mod.dt_util.utcnow = lambda: clock.astimezone(UTC)
    mod.dt_util.as_utc = lambda value: value.astimezone(UTC)
    all_rows = []
    states = {}
    calls = []
    options = {
        "electricity_price_entity": "sensor.price",
        "indoor_temp_entity": TEMP_IDS[0],
        "indoor_temp_entity_2": TEMP_IDS[1],
        "indoor_temp_entity_3": TEMP_IDS[2],
        "real_outdoor_entity": TEMP_IDS[3],
        "outdoor_temp_entity_2": TEMP_IDS[4],
        "temperature_report_max_age_minutes": profile["indoor_age"],
        "outdoor_temperature_report_max_age_minutes": profile["outdoor_age"],
        "ohmigo_entity": "number.receiver",
        "ohmigo_interval_minutes": 5,
        "modbus_service": "synthetic.receive",
        "modbus_interval_minutes": 5,
        "modbus_payload_template": TEMPLATE,
        "adaptive_control_enabled": False,
        "adaptive_braking_enabled": False,
        "thermal_intelligence_enabled": False,
    }
    if "strategy" in profile:
        options["control_strategy"] = profile["strategy"]
    if name == "grace_boundary":
        for key in (
            "indoor_temp_entity_2",
            "indoor_temp_entity_3",
            "outdoor_temp_entity_2",
            "temperature_report_max_age_minutes",
            "outdoor_temperature_report_max_age_minutes",
        ):
            options.pop(key)
    if name == "weather_service":
        options["weather_entity"] = "weather.synthetic"
    for i, weight in enumerate(profile["weights"], 1):
        options[f"indoor_temp_weight_{i}"] = weight
    entry = SimpleNamespace(
        entry_id=name,
        data={},
        options=options,
        add_update_listener=lambda callback: lambda: None,
    )

    def put(entity, value, attributes=None, reported=None):
        states[entity] = SimpleNamespace(
            state=str(value) if value is not None else "unavailable",
            attributes=attributes or {},
            last_reported=reported or clock,
            last_updated=reported or clock,
            last_changed=reported or clock,
        )

    def lookup(platform, domain, unique):
        entity = platform + "." + unique.removeprefix(name + "_")
        return entity if entity in states else None

    entity_registry.async_get = lambda hass: SimpleNamespace(async_get_entity_id=lookup)

    weather_requests = []

    async def receive(domain, service, data, blocking=False, **kwargs):
        if domain == "weather":
            assert service == "get_forecasts" and data == {"type": "hourly"}
            assert blocking and kwargs == {
                "return_response": True,
                "target": {"entity_id": "weather.synthetic"},
            }
            weather_requests.append(clock)
            start = clock.replace(minute=0, second=0)
            return {
                "weather.synthetic": {
                    "forecast": [
                        {
                            "datetime": (start + timedelta(hours=i)).isoformat(),
                            "temperature": t,
                            "wind_speed": 2.0,
                        }
                        for i, t in enumerate(inputs["hourly"])
                    ]
                }
            }

        assert (domain, service) in {
            ("number", "set_value"),
            ("synthetic", "receive"),
        }
        calls.append([clock.isoformat(), domain, service, dict(data), blocking])
        if domain == "number":
            put(data["entity_id"], data["value"], states[data["entity_id"]].attributes)

    hass = SimpleNamespace(
        states=SimpleNamespace(get=states.get),
        is_running=False,
        data={"pumpsteer": {name: {}}},
        services=SimpleNamespace(async_call=receive),
        bus=SimpleNamespace(async_listen_once=lambda *args: lambda: None),
    )

    def report_during_startup():
        nonlocal clock
        clock += timedelta(seconds=1)
        for entity in (*TEMP_IDS, "sensor.price"):
            previous = states[entity]
            put(entity, previous.state, dict(previous.attributes))

    async def new_sensor(saved=None):
        s = mod.PumpSteerSensor(hass, entry)

        async def last_extra():
            if inputs.get("live_reload"):
                # Models reports arriving while HA awaits restore data. Their
                # timestamps strictly follow the reload gate.
                report_during_startup()
            return SimpleNamespace(as_dict=lambda: saved[0]) if saved else None

        async def last_state():
            return saved[1] if saved else None

        s.async_get_last_extra_data = last_extra
        s.async_get_last_state = last_state
        s.async_write_ha_state = lambda: None
        if "weather_entity" not in options:
            s._forecast_temps = forecast
        await s.async_added_to_hass()
        return s

    async def forecast():
        if inputs.get("forecast_error"):
            raise RuntimeError("synthetic forecast failure")
        return inputs.get("forecast")

    first = steps[0][1].get("time", START)
    clock = (first.astimezone(UTC) - timedelta(seconds=1)).astimezone(first.tzinfo)
    inputs = {}
    sensor = await new_sensor()
    hass.is_running = True
    await sensor._handle_ha_started(SimpleNamespace(time_fired=clock))
    assert not calls
    for minute, inputs in steps:
        clock = inputs.get("time", START + timedelta(minutes=minute))
        calls.clear()
        weather_requests.clear()
        if any(inputs.get(k) for k in ("restart", "live_reload", "ready_start")):
            # Candidate and reference receive the exact same serialized, synthetic
            # v2.3.0 HA state and extra_restore_state_data on every restart.
            if name not in restores:
                restores[name] = json.loads(
                    json.dumps(
                        {
                            "extra": sensor.extra_restore_state_data.as_dict()
                            if sensor.extra_restore_state_data
                            else {},
                            "state": str(sensor.state),
                            "attributes": sensor.extra_state_attributes,
                        }
                    )
                )
            previous = restores[name]
            saved = (
                previous["extra"],
                SimpleNamespace(
                    state=previous["state"], attributes=previous["attributes"]
                ),
            )
            await sensor.async_will_remove_from_hass()
            if inputs.get("live_reload"):
                sensor = await new_sensor(saved)
            else:
                ohmigo._modbus_last_push_by_entry.clear()  # new HA process
                hass.is_running = False
                sensor = await new_sensor(saved)
                hass.is_running = True
                fired = clock
                if inputs.get("ready_start"):
                    report_during_startup()
                await sensor._handle_ha_started(SimpleNamespace(time_fired=fired))
        else:
            indoor = profile["target_temperature"] + inputs.get("room_offset", 0.59)
            report = clock - timedelta(days=1) if inputs.get("old_reports") else clock
            for i, entity in enumerate(TEMP_IDS[:3]):
                temp = inputs.get("rooms", [indoor] * 3)[i]
                if inputs.get("rooms_lost") or (inputs.get("partial_room") and i == 0):
                    temp = None
                put(entity, temp, {"unit_of_measurement": "°C"}, report)
            for entity, value in zip(
                TEMP_IDS[3:], [inputs.get("out", 1.9), inputs.get("backup", -2.1)]
            ):
                put(entity, value, {"unit_of_measurement": "°C"}, report)
            put(
                "number.receiver",
                0,
                {"unit_of_measurement": "°C", "min": -60, "max": 60, "step": 0.5},
            )
            day = list(prices)
            if inputs.get("broken_prices"):
                day[0] = None
            put(
                "sensor.price",
                1,
                {
                    "today": [] if inputs.get("no_prices") else day,
                    **(
                        {"raw_today": stamped_prices(START.replace(hour=0), day)}
                        if "hourly" in inputs
                        else {}
                    ),
                    "tomorrow": inputs.get("tomorrow", []),
                    "unit_of_measurement": "SEK/kWh",
                },
            )
            for key in (
                "target_temperature",
                "summer_threshold",
                "house_inertia",
                "aggressiveness",
            ):
                put(
                    "number." + key,
                    (
                        None
                        if inputs.get("helper_missing")
                        else inputs.get("level", profile[key])
                        if key == "aggressiveness"
                        else profile[key]
                    ),
                )
            for key, on in (
                ("ohmigo_enabled", inputs.get("push", True)),
                ("preheat_enabled", True),
                ("holiday_mode", inputs.get("holiday", False)),
            ):
                put("switch." + key, "on" if on else "off")
            await sensor.async_update()
        if "hourly" in inputs:
            assert (
                weather_requests == [clock] * forecast_calls
            )  # Candidate reuses the 24-hour response.
            assert sensor._forecast_available_last is bool(inputs["hourly"])
        attrs = sensor.extra_state_attributes
        all_rows.append(
            {
                "scenario": name,
                "minute": minute,
                "time": clock.isoformat(),
                "mode": attrs.get("mode"),
                "status": attrs.get("status"),
                "state": sensor.state,
                "indoor": attrs.get("indoor_temperature"),
                "outdoor": attrs.get("outdoor_temperature"),
                "target": attrs.get("target_temperature"),
                "price": attrs.get("price_category"),
                "brake": attrs.get("brake_factor"),
                "controller": attrs.get("controller_state"),
                "pi_i": attrs.get("pi_i_term"),
                "ramp": sensor._memory.brake_ramp
                if hasattr(sensor, "_memory")
                else sensor._brake_ramp,
                "calls": list(calls),
            }
        )
        if "strategy" in profile:
            all_rows[-1].update(
                strategy=attrs.get("control_strategy"),
                heps={k: v for k, v in attrs.items() if k.startswith("heps_")},
            )
    return all_rows


def trace_deltas(base, candidate):
    """Key every permitted difference by zero-based cycle and physical time."""
    if len(base) != 394 or len(candidate) != 394:
        raise ValueError("expected 394 cycles on each side")
    for index, (left, right) in enumerate(zip(base, candidate, strict=True)):
        if left.keys() != right.keys() or any(
            left[k] != right[k] for k in ("scenario", "minute", "time")
        ):
            raise ValueError(f"trace schema or identity mismatch at {index}")
        fields = {k: [left[k], right[k]] for k in left if left[k] != right[k]}
        if fields:
            yield [index, left["scenario"], left["minute"], left["time"], fields]


def matches_reference(base, candidate):
    """Compare the default replay to independently reviewed v2.3.0 deltas."""
    fixture = Path(__file__).with_name("base_output_deltas.jsonl")
    expected = [json.loads(line) for line in fixture.read_text().splitlines()]
    actual = list(trace_deltas(base, candidate))
    if actual != expected:
        for i in range(max(len(actual), len(expected))):
            if actual[i : i + 1] != expected[i : i + 1]:
                print("Expected", expected[i : i + 1], "observed", actual[i : i + 1])
                break
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--traces", type=Path)
    parser.add_argument("--worker", nargs=2, type=Path, metavar=("SOURCE", "STUBS"))
    parser.add_argument("--restores", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--reference", type=Path)
    parser.add_argument(
        "--fork-strategy", choices=("base", "heps"), help=argparse.SUPPRESS
    )
    args = parser.parse_args()
    profile = DEFAULT.copy()
    if args.profile:
        supplied = json.loads(args.profile.read_text())
        if supplied.keys() - DEFAULT.keys():
            raise ValueError("unknown numeric profile key")
        profile.update(supplied)
    if args.worker:
        if args.fork_strategy:
            profile.update(strategy=args.fork_strategy, weights=[60, 30, 10])
        restores = (
            json.loads(args.restores.read_text())
            if args.restores and args.restores.exists()
            else {}
        )
        result = asyncio.run(simulate(*args.worker, profile, restores))
        if args.restores and not args.restores.exists():
            args.restores.write_text(json.dumps(restores))
        print(json.dumps(result))
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        if args.reference is None:
            parser.error("--reference is required")
        reference = args.reference.resolve()
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=reference, text=True
        ).strip()
        if (
            revision != REFERENCE
            or subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=reference, text=True
            ).strip()
        ):
            parser.error("reference must be a clean checkout of official v2.3.0")
        restore_path = Path(tmp) / "synthetic-restores.json"
        traces = []
        for name, source in (("upstream", reference), ("candidate", ROOT)):
            cmd = [
                sys.executable,
                "-B",
                str(Path(__file__).resolve()),
                "--worker",
                str(source),
                str(ROOT / "tests"),
                "--restores",
                str(restore_path),
            ]
            if args.profile:
                cmd.extend(["--profile", str(args.profile.resolve())])
            rows = json.loads(subprocess.check_output(cmd, cwd=tmp))
            traces.append(rows)
            if args.traces:
                args.traces.mkdir(parents=True, exist_ok=True)
                (args.traces / (name + ".json")).write_text(json.dumps(rows, indent=2))
        base, candidate = traces
        differences = Counter()
        examples = {}
        for left, right in zip(base, candidate, strict=True):
            for key in left:
                if left[key] != right[key]:
                    ident = (left["scenario"], key)
                    differences[ident] += 1
                    examples.setdefault(ident, (left["minute"], left[key], right[key]))
        print(
            "Reference",
            REFERENCE,
            "cycles",
            len(base),
            "calls",
            dict(Counter(c[1] for row in base for c in row["calls"])),
        )
        for ident, count in differences.items():
            print(*ident, count, "first", *examples[ident])
        print("Mismatching fields across all cycles", sum(differences.values()))
        expected_output_differences = {
            "grace_extended_sources": 1,
            "safe_fallback": 10,
            "composed_sources": 5,
            # Cold baseline at 0/5 min and integral recovery at 100 min.
            "pi_limits": 3,
            "dst_fold": 5,
        }
        receiver_differences = Counter()
        for left, right in zip(base, candidate, strict=True):

            def receiver_values(row):
                return [
                    call[3]["value"] for call in row["calls"] if call[1] == "number"
                ]

            if receiver_values(left) != receiver_values(right):
                receiver_differences[left["scenario"]] += 1
        print(
            "Differing rounded receiver commands by scenario",
            dict(receiver_differences),
        )
        # Default CI pins all deltas, including F6 at index 393, minute 10.
        # Custom input profiles change absolute values. Keep the receiver and
        # scenario checks for those exploratory runs, outside the fixed oracle.
        if profile == DEFAULT:
            return (
                not matches_reference(base, candidate)
                or receiver_differences != expected_output_differences
            )
        print("Custom profile: exploratory comparison, no default value checks")
        unexpected = [
            (index, scenario, minute, stamp, set(fields))
            for index, scenario, minute, stamp, fields in trace_deltas(base, candidate)
            if scenario not in expected_output_differences
        ]
        return receiver_differences != expected_output_differences or unexpected != [
            (393, "fault", 10, "2026-02-10T08:10:00+00:00", {"state", "pi_i", "calls"})
        ]


if __name__ == "__main__":
    sys.exit(main())
