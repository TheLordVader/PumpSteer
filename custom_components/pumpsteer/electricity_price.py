import math
from typing import List, NamedTuple

from .settings import (
    ABSOLUTE_CHEAP_LIMIT,
    PRICE_PERCENTILE_CHEAP,
    PRICE_PERCENTILE_EXPENSIVE,
)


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
