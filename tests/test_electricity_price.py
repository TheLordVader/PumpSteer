"""Direct unit tests for electricity_price.py parsing, DST, rollover, and block keys."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.pumpsteer.electricity_price import (
    PRICE_EXPENSIVE,
    PRICE_NORMAL,
    PriceThresholds,
    build_heps_intervals,
    compute_block_key,
    extract_price,
    minutes_until_expensive,
    resolve_price_snapshot,
)

STOCKHOLM = ZoneInfo("Europe/Stockholm")


def _slots(day: datetime, interval: int = 15, offset: float = 0.0):
    start = datetime(day.year, day.month, day.day, tzinfo=STOCKHOLM)
    end = (start + timedelta(days=1)).astimezone(UTC)
    cur = start.astimezone(UTC)
    out = []
    while cur < end:
        nxt = cur + timedelta(minutes=interval)
        out.append(
            {
                "start": cur.astimezone(STOCKHOLM).isoformat(),
                "end": nxt.astimezone(STOCKHOLM).isoformat(),
                "value": round(offset + len(out) * 0.01, 4),
            }
        )
        cur = nxt
    return out


def test_extract_price_rejects_bool_and_non_numeric():
    assert extract_price(True) is None
    assert extract_price(False) is None
    assert extract_price("unavailable") is None
    assert extract_price({"value": 1.25}) == 1.25
    assert extract_price({"price": "2.5"}) == 2.5
    assert extract_price(" ") is None


def test_resolve_price_snapshot_handles_dst_25h_day_and_rollover():
    dst_day = datetime(2026, 10, 25, 0, 5, tzinfo=STOCKHOLM)
    # Interleave repeated hour slots as Nord Pool does.
    today = _slots(dst_day)
    assert len(today) == 100
    interleaved = list(reversed(today))
    snap = resolve_price_snapshot(
        {"raw_today": interleaved, "unit_of_measurement": "SEK/kWh"},
        {},
        "sensor.price",
        "sensor.price",
        dst_day,
        PriceThresholds(),
        build_intervals=True,
    )
    assert snap.issue is None
    assert len(snap.prices) == 100
    assert len(snap.heps_intervals) == 100
    assert snap.current_price_unit == "SEK/kWh"

    # Midnight rollover: yesterday still in today, today in tomorrow.
    yesterday = dst_day - timedelta(days=1)
    roll = resolve_price_snapshot(
        {"raw_today": _slots(yesterday), "raw_tomorrow": today},
        {"raw_today": _slots(yesterday), "raw_tomorrow": today},
        "sensor.price",
        "sensor.price",
        dst_day,
        PriceThresholds(),
    )
    assert roll.rollover_used is True
    assert len(roll.prices) == 100


def test_resolve_price_snapshot_rejects_malformed_and_missing():
    now = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
    empty = resolve_price_snapshot({}, {}, "s.a", "s.b", now, PriceThresholds())
    assert empty.prices == [] and empty.issue == "missing_price_attributes"

    bad = resolve_price_snapshot(
        {"today": [1.0, None, 2.0]}, {}, "s.a", "s.b", now, PriceThresholds()
    )
    assert bad.prices == [] and bad.issue == "invalid_today_prices"


def test_compute_block_key_and_minutes_until_expensive():
    now = datetime(2026, 12, 22, 0, 2, tzinfo=UTC)
    ivs = build_heps_intervals([2.0, 2.0, 1.0, 1.0], now, 15)
    key = compute_block_key(ivs, "SEK/kWh", now.timestamp(), ivs[1].end.timestamp())
    assert key is not None and key[0] == ivs[1].end.timestamp()
    assert len(key[1]) >= 1

    # Gap breaks block key continuity.
    gapped = [ivs[0], ivs[2]]
    assert (
        compute_block_key(gapped, "SEK/kWh", now.timestamp(), ivs[2].end.timestamp())
        is None
    )

    cats = [PRICE_NORMAL, PRICE_NORMAL, PRICE_EXPENSIVE]
    assert minutes_until_expensive(cats, 0, 15, now) == 28.0
