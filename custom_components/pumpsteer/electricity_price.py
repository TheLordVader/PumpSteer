import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, NamedTuple, Optional

from .settings import (
    ABSOLUTE_CHEAP_LIMIT,
    PEAK_FILTER_MIN_DURATION_MINUTES,
    PRICE_LOOKAHEAD_HOURS,
    PRICE_PERCENTILE_CHEAP,
    PRICE_PERCENTILE_EXPENSIVE,
)
from .utils import compute_price_slot_index, detect_price_interval_minutes

PRICE_CHEAP = "cheap"
PRICE_NORMAL = "normal"
PRICE_EXPENSIVE = "expensive"


def _percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    sorted_v = sorted(values)
    if p <= 0:
        return float(sorted_v[0])
    if p >= 100:
        return float(sorted_v[-1])
    k = (len(sorted_v) - 1) * (p / 100)
    lo = int(k)
    hi = min(lo + 1, len(sorted_v) - 1)
    return float(sorted_v[lo] + (sorted_v[hi] - sorted_v[lo]) * (k - lo))


def classify_price(price: float, p30: float, p80: float) -> str:
    if p80 < ABSOLUTE_CHEAP_LIMIT:
        return PRICE_CHEAP
    if price <= p30 or price <= ABSOLUTE_CHEAP_LIMIT:
        return PRICE_CHEAP
    if price <= p80:
        return PRICE_NORMAL
    return PRICE_EXPENSIVE


def classify_price_list(prices: List[float], p30: float, p80: float) -> List[str]:
    """Classify a list of prices."""
    return [classify_price(p, p30, p80) for p in prices]


def compute_price_thresholds(
    history_prices: List[float],
    fallback_prices: List[float],
) -> tuple[float, float]:
    """
    Compute P30 and P80 thresholds.
    Uses history_prices if enough samples exist, otherwise falls back to today's prices.
    """
    from .settings import MIN_SAMPLES_FOR_CLASSIFICATION

    prices = (
        history_prices
        if len(history_prices) >= MIN_SAMPLES_FOR_CLASSIFICATION
        else fallback_prices
    )
    if not prices:
        return 0.0, 0.0
    p30 = _percentile(prices, PRICE_PERCENTILE_CHEAP)
    p80 = _percentile(prices, PRICE_PERCENTILE_EXPENSIVE)
    return p30, p80


class PriceThresholds(NamedTuple):
    """Thresholds stay fixed per local day and source, including the midnight grace."""

    date: str | None = None
    entity_id: str | None = None
    p30: float = 0.0
    p80: float = 0.0

    def updated(self, now, entity_id, today_prices):
        date = now.date().isoformat()
        if (
            not today_prices
            or (self.date == date and self.entity_id == entity_id)
            or (now.hour == 0 and now.minute < 15)
        ):
            return self
        p30, p80 = compute_price_thresholds([], today_prices)
        return PriceThresholds(
            date,
            entity_id,
            p30 if math.isfinite(p30) else 0.0,
            p80 if math.isfinite(p80) else 0.0,
        )


def filter_short_peaks(
    categories: List[str],
    interval_minutes: int,
    min_duration_minutes: int = 30,
) -> List[str]:
    """Replace expensive spikes shorter than min_duration with surrounding category."""

    if not categories or interval_minutes <= 0:
        return list(categories)

    min_slots = max(1, math.ceil(min_duration_minutes / interval_minutes))
    if min_slots <= 1:
        return list(categories)

    result = list(categories)
    index = 0
    total = len(categories)

    while index < total:
        if categories[index] != PRICE_EXPENSIVE:
            index += 1
            continue

        start = index
        while index < total and categories[index] == PRICE_EXPENSIVE:
            index += 1
        end = index - 1
        run_len = end - start + 1

        if run_len < min_slots:
            left = categories[start - 1] if start > 0 else PRICE_NORMAL
            right = categories[end + 1] if end + 1 < total else PRICE_NORMAL
            replacement = left if left != PRICE_EXPENSIVE else right
            for i in range(start, end + 1):
                result[i] = replacement

    return result


def extract_price(item: Any) -> Optional[float]:
    """Extract a numeric electricity price without accepting booleans."""
    if item is None or isinstance(item, bool):
        return None
    if isinstance(item, dict):
        for key in ("value", "price"):
            if key in item:
                return extract_price(item[key])
        return None
    if isinstance(item, (float, int)):
        return float(item)
    if isinstance(item, str):
        stripped = item.strip()
        if not stripped or stripped.lower() in ("unknown", "unavailable"):
            return None
        try:
            return float(stripped)
        except ValueError:
            return None
    return None


def parse_price_day(items: List[Any]) -> Optional[List[float]]:
    """Parse a day atomically so invalid slots cannot shift later prices."""
    prices: List[float] = []
    for item in items:
        value = extract_price(item)
        if value is None or not math.isfinite(value):
            return None
        prices.append(value)
    return prices


def sort_by_utc_start(items: List[Any]) -> List[Any]:
    """Sort fully timestamped, timezone-aware slots by their UTC start.

    Anything else is returned unchanged so the slot validator can reject it.
    Each price keeps its own timestamp, so sorting never moves a price
    to another slot.
    """
    keyed = []
    for item in items:
        if not isinstance(item, dict) or "start" not in item:
            return items
        try:
            start = datetime.fromisoformat(str(item["start"]))
        except (TypeError, ValueError):
            return items
        if start.utcoffset() is None:
            return items
        keyed.append((start.astimezone(timezone.utc), item))
    keyed.sort(key=lambda pair: pair[0])
    return [item for _, item in keyed]


def has_slot_timestamps(items: Any) -> bool:
    """True when every entry carries an explicit slot start time."""
    return (
        isinstance(items, list)
        and bool(items)
        and all(isinstance(item, dict) and "start" in item for item in items)
    )


def prefer_timestamped_prices(values: Any, detailed: Any) -> List[Any]:
    """Prefer explicit slot identity without rejecting numeric-only sensors."""
    if isinstance(detailed, list) and any(
        isinstance(item, dict) and ("start" in item or "end" in item)
        for item in detailed
    ):
        return detailed
    if isinstance(values, list):
        return values
    return detailed if isinstance(detailed, list) else []


def price_day_matches_slots(
    items: List[Any], day: datetime, interval_minutes: int
) -> bool:
    """Require a complete day and check explicit timestamps when supplied."""
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    if start.utcoffset() is not None:
        # Count elapsed slots, including 23/25-hour DST days.
        start = start.astimezone(timezone.utc)
        end = end.astimezone(timezone.utc)
    interval = timedelta(minutes=interval_minutes)
    if interval * len(items) != end - start:
        return False
    # Mixed timestamped and timestamp-free entries cannot be verified safely.
    has_timestamps = any(
        isinstance(item, dict) and ("start" in item or "end" in item) for item in items
    )
    for index, item in enumerate(items):
        if not has_timestamps:
            continue
        if not isinstance(item, dict) or "start" not in item or "end" not in item:
            return False
        try:
            slot_start = datetime.fromisoformat(str(item.get("start")))
            slot_end = datetime.fromisoformat(str(item.get("end")))
        except (TypeError, ValueError):
            return False
        if slot_start != start + interval * index or slot_end != start + interval * (
            index + 1
        ):
            return False
    return True


def build_heps_intervals(prices: List[float], now: datetime, interval_minutes: int):
    """Both days already match every elapsed slot, including DST folds."""
    from .price_planner import PriceInterval

    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if start.utcoffset() is None:
        start = start.replace(tzinfo=timezone.utc)
    else:
        start = start.astimezone(timezone.utc)
    step = timedelta(minutes=interval_minutes)
    intervals = []
    for price in prices:
        end = start + step
        intervals.append(PriceInterval(start, end, price))
        start = end
    return intervals


def build_price_plan(
    prices: List[float],
    categories: List[str],
    interval_minutes: int,
    current_slot: int,
    now: datetime,
    hours: int = 24,
) -> List[Dict[str, Any]]:
    """Upcoming price slots for display. Not used by control logic."""
    if not prices or len(categories) != len(prices):
        return []
    interval = max(1, interval_minutes)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = min(len(prices), current_slot + math.ceil(hours * 60 / interval))
    plan = []
    for i in range(max(0, current_slot), end):
        start = datetime.fromtimestamp(
            midnight.timestamp() + i * interval * 60, tz=timezone.utc
        )
        plan.append(
            {
                "start": start.isoformat(),
                "price": round(prices[i], 4),
                "category": categories[i],
            }
        )
    return plan


def minutes_until_expensive(
    categories: List[str],
    current_slot: int,
    interval_minutes: int,
    now: datetime,
) -> Optional[float]:
    lookahead_slots = max(
        1,
        math.ceil((PRICE_LOOKAHEAD_HOURS * 60) / max(interval_minutes, 1)),
    )
    for index in range(1, min(len(categories) - current_slot, lookahead_slots + 1)):
        if categories[current_slot + index] == PRICE_EXPENSIVE:
            return float(index * interval_minutes - now.minute % interval_minutes)
    return None


def compute_block_key(
    intervals: List[Any],
    price_unit: Optional[str],
    start: float,
    end: float,
    hold_seconds: float = 1800.0,
) -> Optional[list[Any]]:
    """Bind active minutes to continuous absolute slots, prices and units."""
    # Yesterday may disappear from the feed at midnight. Keep a digest
    # of the remaining block at each reachable restart boundary.
    cursor = end
    digest = hashlib.sha256(json.dumps(price_unit).encode())
    suffixes = {}
    for iv in reversed(intervals):
        left, right = iv.start.timestamp(), iv.end.timestamp()
        if left >= end:
            continue
        if right != cursor or left >= right:
            return None
        digest.update(json.dumps([left, right, iv.price]).encode())
        if left <= start + hold_seconds:
            suffixes[str(left)] = digest.hexdigest()
        if left <= start:
            return [end, suffixes]
        cursor = left
    return None


@dataclass(frozen=True)
class PriceSnapshot:
    """Validated price snapshot derived from one atomic read of each HA source."""

    prices: List[float] = field(default_factory=list)
    categories: List[str] = field(default_factory=list)
    interval_minutes: int = 60
    current_slot: int = 0
    current_price: Optional[float] = None
    current_price_unit: Optional[str] = None
    price_reference: Optional[float] = None
    heps_intervals: List[Any] = field(default_factory=list)
    response_price_slot: Optional[tuple[float, float]] = None
    thresholds: PriceThresholds = field(default_factory=PriceThresholds)
    thresholds_changed: bool = False
    issue: Optional[str] = None
    issue_message: Optional[str] = None
    rollover_used: bool = False


def resolve_price_snapshot(
    today: Dict[str, Any],
    tomorrow: Dict[str, Any],
    today_entity_id: str,
    tomorrow_entity_id: str,
    now: datetime,
    thresholds: PriceThresholds,
    *,
    build_intervals: bool = False,
) -> PriceSnapshot:
    """Validate and classify today/tomorrow prices from pre-sampled HA attributes."""
    today_attr, today_raw_attr = today.get("today"), today.get("raw_today")
    tomorrow_attr, tomorrow_raw_attr = (
        tomorrow.get("tomorrow"),
        tomorrow.get("raw_tomorrow"),
    )
    fallback_tomorrow_attr = today.get("tomorrow")
    fallback_tomorrow_raw_attr = today.get("raw_tomorrow")
    raw_today = prefer_timestamped_prices(today_attr, today_raw_attr)
    if isinstance(tomorrow_attr, list) or isinstance(tomorrow_raw_attr, list):
        raw_tomorrow = prefer_timestamped_prices(tomorrow_attr, tomorrow_raw_attr)
    else:
        raw_tomorrow = prefer_timestamped_prices(
            fallback_tomorrow_attr, fallback_tomorrow_raw_attr
        )

    # Nord Pool sorts the repeated DST hour by local wall-clock time, which
    # interleaves +02:00 and +01:00 slots. Order by real (UTC) start so a
    # correct 25-hour day validates; gaps and duplicates are still rejected.
    raw_today = sort_by_utc_start(raw_today)
    raw_tomorrow = sort_by_utc_start(raw_tomorrow)

    if not raw_today and not raw_tomorrow:
        if (
            today_attr is None
            and today_raw_attr is None
            and tomorrow_attr is None
            and tomorrow_raw_attr is None
            and fallback_tomorrow_attr is None
            and fallback_tomorrow_raw_attr is None
        ):
            return PriceSnapshot(
                thresholds=thresholds,
                issue="missing_price_attributes",
                issue_message=(
                    "PumpSteer price fetch failed: no price list attributes found "
                    f"(today='{today_entity_id}', tomorrow='{tomorrow_entity_id}', "
                    "checked today/raw_today/tomorrow/raw_tomorrow)"
                ),
            )
        unsupported_types = []
        for label, value in (
            ("today", today_attr),
            ("raw_today", today_raw_attr),
            ("tomorrow", tomorrow_attr),
            ("raw_tomorrow", tomorrow_raw_attr),
            ("fallback_tomorrow", fallback_tomorrow_attr),
            ("fallback_raw_tomorrow", fallback_tomorrow_raw_attr),
        ):
            if value is not None and not isinstance(value, list):
                unsupported_types.append(f"{label}={type(value).__name__}")
        return PriceSnapshot(
            thresholds=thresholds,
            issue="unsupported_price_format",
            issue_message=(
                "PumpSteer price fetch failed: unsupported price sensor format "
                f"(today='{today_entity_id}', tomorrow='{tomorrow_entity_id}', "
                f"details={unsupported_types or ['no list entries']})"
            ),
        )

    interval_minutes = detect_price_interval_minutes(raw_today)
    today_prices = parse_price_day(raw_today)
    rollover_used = False
    if (
        today_prices
        and has_slot_timestamps(raw_today)
        and has_slot_timestamps(raw_tomorrow)
        and not price_day_matches_slots(raw_today, now, interval_minutes)
    ):
        rollover_interval = detect_price_interval_minutes(raw_tomorrow)
        rollover_prices = parse_price_day(raw_tomorrow)
        if rollover_prices and price_day_matches_slots(
            raw_tomorrow, now, rollover_interval
        ):
            rollover_used = True
            raw_today, raw_tomorrow = raw_tomorrow, []
            interval_minutes = rollover_interval
            today_prices = rollover_prices
    if not today_prices or not price_day_matches_slots(
        raw_today, now, interval_minutes
    ):
        return PriceSnapshot(
            thresholds=thresholds,
            issue="invalid_today_prices",
            issue_message=(
                "PumpSteer price parsing failed: today's price list has missing, "
                f"invalid or misaligned slots (today='{today_entity_id}'); "
                "cannot safely map prices to time slots"
            ),
        )

    tomorrow_prices = parse_price_day(raw_tomorrow)
    if tomorrow_prices and not price_day_matches_slots(
        raw_tomorrow, now + timedelta(days=1), interval_minutes
    ):
        tomorrow_prices = None

    issue = None
    issue_message = None
    if tomorrow_prices is None:
        issue = "invalid_tomorrow_prices"
        issue_message = (
            "PumpSteer ignoring tomorrow's price list because it has missing, "
            f"invalid or misaligned slots (tomorrow='{tomorrow_entity_id}'); "
            "using today's prices only"
        )

    prices = today_prices + (tomorrow_prices or [])
    price_reference = sum(today_prices) / len(today_prices)
    heps_intervals = (
        build_heps_intervals(prices, now, interval_minutes) if build_intervals else []
    )
    updated_thresholds = thresholds.updated(now, today_entity_id, today_prices)
    thresholds_changed = updated_thresholds is not thresholds
    categories = classify_price_list(
        prices, updated_thresholds.p30, updated_thresholds.p80
    )
    categories = filter_short_peaks(
        categories,
        interval_minutes,
        PEAK_FILTER_MIN_DURATION_MINUTES,
    )
    current_slot = compute_price_slot_index(now, interval_minutes, len(prices))

    current_price = None
    response_price_slot = None
    if 0 <= current_slot < len(prices):
        current_price = prices[current_slot]
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = midnight.timestamp() + current_slot * interval_minutes * 60
        response_price_slot = (start, start + interval_minutes * 60)

    unit = today.get("unit_of_measurement")
    current_price_unit = (
        unit.strip() if isinstance(unit, str) and unit.strip() else None
    )

    return PriceSnapshot(
        prices=prices,
        categories=categories,
        interval_minutes=interval_minutes,
        current_slot=current_slot,
        current_price=current_price,
        current_price_unit=current_price_unit,
        price_reference=price_reference,
        heps_intervals=heps_intervals,
        response_price_slot=response_price_slot,
        thresholds=updated_thresholds,
        thresholds_changed=thresholds_changed,
        issue=issue,
        issue_message=issue_message,
        rollover_used=rollover_used,
    )
