"""Synthetic migration and exact controller replay against deployed 3.3.0-beta.3.

Run python -B tests/probes/rc_340.py PATH_TO_CLEAN_0177509
"""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[2]
DEPLOYED = "01775097013e20f5893d3e0bce0bda1e64e229bc"


async def snapshot(source, saved):
    sys.path[:0] = [str(source), str(ROOT / "tests")]
    import ha_test_stubs  # noqa: F401
    from homeassistant.helpers import restore_state
    from custom_components.pumpsteer import async_migrate_entry, sensor

    assert Path(sensor.__file__).resolve().is_relative_to(source)
    restore_state.ExtraStoredData = object
    entry = SimpleNamespace(
        entry_id=saved["id"] if saved else "test",
        version=1,
        minor_version=2,
        data=saved["data"] if saved else {"indoor_temp_entity": "sensor.room"},
        options=saved["options"]
        if saved
        else {
            "control_strategy": "heps",
            "aggressiveness": 3,
            "indoor_temp_weight_1": 60,
            "indoor_temp_weight_2": 30,
            "indoor_temp_weight_3": 10,
            "indoor_temp_entity_2": "sensor.b",
            "indoor_temp_entity_3": "sensor.c",
            "future_config": {"persist": True},
        },
        add_update_listener=lambda _: lambda: None,
    )
    hass = SimpleNamespace(
        is_running=False,
        bus=SimpleNamespace(async_listen_once=lambda *args: lambda: None),
    )
    assert await async_migrate_entry(hass, entry)
    s = sensor.PumpSteerSensor(hass, entry)
    m = s._thermal_model
    if saved is None:
        m.restore_k(0.021)
        m.restore_diagnostics(
            sample_count=90,
            learning_sessions=13,
            validated_sessions=4,
            prediction_mae=0.13,
            fit_rmse=0.08,
            clean_sessions=[[0.021, 120, 1, 0.56, 1, 0], [0.022, 100, 1, 0.45, 1, 0]],
            oos_errors=[[0.05, 0.2], [0.09, 0.18]],
            external_heat_rejections=3,
        )
        m.restore_braking_samples([[21, 3, -0.2], [20.9, 3, -0.25]])
        s._external_heat.restore_profiles(
            {
                "stove": {
                    "source_id": "stove",
                    "source_kind": "fireplace",
                    "episodes": 6,
                    "recovery_shortfall_c": 0.2,
                }
            }
        )
        s._recovery_snapshot = json.dumps(
            {"version": 2, "context": "room", "history": [[3600, 0.4]]}
        )
        s._experience_snapshot = json.dumps(
            {
                "version": 1,
                "context": "room",
                "hours": [[3600, [0.3, 1, None], 0.2, None, None]],
            }
        )
        s._brake_ramp = 0.42
        s._was_braking_last_cycle = True
    else:
        s.async_get_last_state = AsyncMock(return_value=None)
        s.async_get_last_extra_data = AsyncMock(
            return_value=SimpleNamespace(as_dict=lambda: saved["extra"])
        )
        await s.async_added_to_hass()
        assert m is s._thermal_model
        assert s._ohmigo_last_push is None and not s._confirmed_output_destinations
    assert m.clean_session_count == 2 and m.clean_oos_validated_sessions == 2
    assert m.pending_samples == 2 and m.validated_sessions == 4
    assert s._external_heat.profiles["stove"].episodes == 6
    return {
        "extra": s.extra_restore_state_data.as_dict(),
        "id": s.unique_id,
        "options": entry.options,
        "data": entry.data,
    }


def run(old):
    assert (
        subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=old, text=True
        ).strip()
        == DEPLOYED
    )
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=old)

    def worker(source, saved=None):
        return json.loads(
            subprocess.check_output(
                [sys.executable, "-B", __file__, "--snapshot", str(source)],
                input=json.dumps(saved),
                text=True,
            )
        )

    original = worker(old)
    upgraded = worker(ROOT, original)
    for field in ("id", "data", "options"):
        assert upgraded[field] == original[field], field
    for field, value in original["extra"].items():
        if field == "thermal_model":
            for key, metric in value.items():
                assert upgraded["extra"][field][key] == metric, key
        else:
            assert upgraded["extra"][field] == value, field
    assert worker(ROOT, upgraded) == upgraded
    assert worker(old, upgraded) == original
    print("PASS beta.3 -> RC -> RC -> beta.3, learning snapshots and configuration")
    for strategy in ("base", "heps"):

        def trace(source):
            return json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-B",
                        str(ROOT / "tests/probes/base_output_parity.py"),
                        "--worker",
                        str(source),
                        str(ROOT / "tests"),
                        "--fork-strategy",
                        strategy,
                    ]
                )
            )

        baseline = trace(old)
        candidate = trace(ROOT)
        assert len(candidate) == 394
        assert any(row["strategy"] == strategy for row in candidate)
        if strategy == "heps":
            assert any(
                row["heps"].get("heps_reason") == "economic_brake" for row in candidate
            )
        for before, after in zip(baseline, candidate, strict=True):
            assert before == after, (
                before["scenario"],
                before["minute"],
                [k for k in before if before[k] != after[k]],
            )
        print(
            "PASS",
            strategy,
            len(candidate),
            "cycles and",
            sum(len(row["calls"]) for row in candidate),
            "service calls",
        )


if __name__ == "__main__":
    if sys.argv[1] == "--snapshot":
        print(
            json.dumps(
                asyncio.run(snapshot(Path(sys.argv[2]), json.load(sys.stdin))),
                allow_nan=False,
            )
        )
    else:
        run(Path(sys.argv[1]).resolve())
