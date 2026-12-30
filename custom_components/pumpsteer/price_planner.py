"""HEPS-v4 pure economic price planner for PumpSteer.

Pure Python (no Home Assistant I/O).  Computes:
- Future-only, weather-weighted reference cost ``c_ref_future``
- Conservative, time-bounded reachable contiguous recovery window (120 min
  fitting completely within ``now + 8 h``)
- Proportional economic braking and price-aware recovery hold
- Time-budgeted, arbitrage-gated preheating (when ``preheat_enabled=True``)
- 24-hour ``heat_plan`` rows shared directly with the sidebar UI
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .electricity_price import PRICE_CHEAP, PRICE_EXPENSIVE, PRICE_NORMAL

HEPS_ETA_COP: float = 0.88
HEPS_GAIN_BY_AGGRESSIVENESS: tuple[float, ...] = (0.0, 0.60, 0.80, 1.00, 1.25, 1.50)
HEPS_RECOVERY_WINDOW_MINUTES: float = 120.0
HEPS_RECOVERY_HORIZON_MINUTES: float = 480.0
HEPS_REFERENCE_HORIZON_MINUTES: float = 1440.0
HEPS_MIN_BLOCK_MINUTES: float = 30.0
HEPS_MIN_START_REMAINING_MINUTES: float = 25.0
HEPS_PREHEAT_MAX_MINUTES: float = 360.0
HEPS_PREHEAT_MIN_MINUTES: float = 60.0
HEPS_PREHEAT_HORIZON_MIN_MINUTES: float = 360.0
HEPS_PREHEAT_HORIZON_MAX_MINUTES: float = 720.0
HEPS_BASE_CURRENCY_FLOOR: float = 0.30
HEPS_SPIKE_OVERRIDE_RATIO: float = 0.25
HEPS_BRAKE_SPAN: float = 0.45
HEPS_PREHEAT_SPAN: float = 0.35
HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2: float = 0.8


def _solar_angles(
    dt_utc: datetime, latitude: float, longitude: float
) -> tuple[float, float]:
    """Return (sin_elevation, cos_azimuth_south) in UTC using NOAA equations."""
    utc = dt_utc.astimezone(timezone.utc) if dt_utc.tzinfo is not None else dt_utc
    doy = utc.timetuple().tm_yday
    hour_utc = utc.hour + utc.minute / 60.0 + utc.second / 3600.0
    gamma = (2.0 * math.pi / 365.0) * (doy - 1.0 + (hour_utc - 12.0) / 24.0)
    eot = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2.0 * gamma)
        - 0.040849 * math.sin(2.0 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2.0 * gamma)
        + 0.000907 * math.sin(2.0 * gamma)
        - 0.002697 * math.cos(3.0 * gamma)
        + 0.00148 * math.sin(3.0 * gamma)
    )
    tst = (hour_utc * 60.0 + eot + 4.0 * longitude) % 1440.0
    ha = math.radians(tst / 4.0 - 180.0)
    lat_r = math.radians(latitude)
    sin_el = max(
        -1.0,
        min(
            1.0,
            math.sin(lat_r) * math.sin(decl)
            + math.cos(lat_r) * math.cos(decl) * math.cos(ha),
        ),
    )
    return sin_el, max(0.0, math.cos(ha))


def estimate_solar_wm2(
    dt_utc: datetime,
    latitude: float,
    longitude: float,
    cloud_coverage: Optional[float] = None,
) -> float:
    """Estimate horizontal global solar irradiance (W/m2) from NOAA elevation + Kasten-Czeplak."""
    sin_el, _ = _solar_angles(dt_utc, latitude, longitude)
    if sin_el <= math.sin(math.radians(2.0)):
        return 0.0
    clear_ghi = 950.0 * (sin_el**1.15)
    if cloud_coverage is not None and math.isfinite(cloud_coverage):
        cloud_frac = max(0.0, min(1.0, float(cloud_coverage) / 100.0))
    else:
        cloud_frac = 0.80
    transmittance = max(0.15, 1.0 - 0.75 * (cloud_frac**3.4))
    return round(clear_ghi * transmittance, 1)


def effective_window_solar_wm2(
    ghi_wm2: Optional[float],
    dt_utc: datetime,
    latitude: float,
    longitude: float,
    *,
    cloud_coverage: Optional[float] = None,
) -> float:
    """Convert horizontal GHI to effective south-window solar irradiance (W/m2)."""
    if ghi_wm2 is None or not math.isfinite(ghi_wm2) or ghi_wm2 <= 0.0:
        return 0.0
    sin_el, south_cos = _solar_angles(dt_utc, latitude, longitude)
    if sin_el <= math.sin(math.radians(2.0)):
        return 0.0
    clear_ghi = max(10.0, 950.0 * (sin_el**1.15))
    kt = max(0.0, min(1.0, float(ghi_wm2) / clear_ghi))
    direct_frac = min(0.85, max(0.0, (kt - 0.15) / 0.70))
    if cloud_coverage is not None and math.isfinite(cloud_coverage):
        cloud_frac = max(0.0, min(1.0, float(cloud_coverage) / 100.0))
        direct_frac = min(direct_frac, max(0.0, 1.0 - cloud_frac))
    cos_el = math.sqrt(max(0.0, 1.0 - sin_el * sin_el))
    beam_proj = min(4.0, (cos_el / max(0.18, sin_el)) * south_cos)
    direct_win = float(ghi_wm2) * direct_frac * beam_proj
    diffuse_win = float(ghi_wm2) * (1.0 - direct_frac) * 0.6
    return round(min(900.0, max(float(ghi_wm2) * 0.6, direct_win + diffuse_win)), 1)


@dataclass(frozen=True)
class PriceInterval:
    """One qualified UTC price interval with optional forecast outdoor temp & solar."""

    start: datetime
    end: datetime
    price: float
    outdoor_temp: Optional[float] = None
    solar_wm2: Optional[float] = None

    @property
    def duration_minutes(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds() / 60.0)


@dataclass(frozen=True)
class RecoveryWindow:
    """Cheapest contiguous reachable future window within the recovery horizon."""

    start: datetime
    end: datetime
    mean_price: float
    effective_price: float
    duration_minutes: float


@dataclass(frozen=True)
class HEPSDecision:
    """Economic intent returned by ``plan_heps_step``."""

    action: str  # "normal" | "braking" | "preheating"
    desired_strength: float  # [-1.0, 1.0]; >0 brake, <0 preheat, 0 normal
    reason: str
    reference_price: float
    recovery_window: Optional[RecoveryWindow]
    profitable_minutes: float
    scheduled_block_minutes: float = 0.0
    preheat_block_price: Optional[float] = None
    preheat_block_minutes: float = 0.0
    preheat_block_start: Optional[datetime] = None
    preheat_block_end: Optional[datetime] = None
    preheat_shift_efficiency: Optional[float] = None


def blocks_overlap(
    start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime
) -> bool:
    """Return True if two half-open intervals [start, end) overlap."""
    return start_a < end_b and start_b < end_a


def shifted_cost(price: float, efficiency: float) -> float:
    """Sign-safe shifted energy cost: efficiency penalty applies only for price > 0."""
    eff = max(0.05, min(1.0, float(efficiency)))
    return price + ((1.0 / eff) - 1.0) * max(0.0, price)


def tau_from_inertia(house_inertia: float) -> float:
    """Map user house_inertia (0.5..10.0) to thermal time constant tau in hours."""
    return max(15.0, min(100.0, 20.0 * float(house_inertia)))


def clip_intervals_from_now(
    intervals: list[PriceInterval],
    now: datetime,
    *,
    max_horizon_minutes: float = HEPS_REFERENCE_HORIZON_MINUTES,
) -> list[PriceInterval]:
    """Clip intervals to ``[now, now + max_horizon_minutes]`` in real time."""
    if not intervals:
        return []
    now = now.astimezone(timezone.utc)
    horizon_end = now + timedelta(minutes=max_horizon_minutes)
    clipped: list[PriceInterval] = []
    for iv in intervals:
        if iv.end <= now or iv.start >= horizon_end:
            continue
        if iv.start >= now and iv.end <= horizon_end and iv.end > iv.start:
            clipped.append(iv)
            continue
        start = max(iv.start, now)
        end = min(iv.end, horizon_end)
        if end > start:
            clipped.append(
                PriceInterval(
                    start=start,
                    end=end,
                    price=iv.price,
                    outdoor_temp=iv.outdoor_temp,
                    solar_wm2=iv.solar_wm2,
                )
            )
    return clipped


def _find_recovery_window(
    future_intervals: list[PriceInterval],
    now: datetime,
    tau_hours: float,
    *,
    window_minutes: float = HEPS_RECOVERY_WINDOW_MINUTES,
    horizon_minutes: float = HEPS_RECOVERY_HORIZON_MINUTES,
) -> Optional[RecoveryWindow]:
    """Find cheapest contiguous future window fitting completely within ``now + horizon_minutes``."""
    if not future_intervals:
        return None
    horizon_end = now + timedelta(minutes=horizon_minutes)
    now_ts = now.timestamp()
    # Extract candidate primitives once; zero datetime/timedelta allocs inside inner O(N^2) loop
    cand_starts: list[datetime] = []
    cand_starts_ts: list[float] = []
    cand_durs: list[float] = []
    cand_prices: list[float] = []
    for iv in future_intervals:
        if iv.start >= horizon_end:
            break
        end = iv.end if iv.end <= horizon_end else horizon_end
        if end > iv.start:
            cand_starts.append(iv.start)
            cand_starts_ts.append(iv.start.timestamp())
            cand_durs.append((end - iv.start).total_seconds() / 60.0)
            cand_prices.append(iv.price)
    n = len(cand_starts)
    if n == 0:
        return None

    win_delta = timedelta(minutes=window_minutes)
    best_eff: Optional[float] = None
    best_meta: Optional[tuple[int, int, float, float, float, float]] = None
    for start_idx in range(n):
        win_start = cand_starts[start_idx]
        if win_start + win_delta > horizon_end:
            break

        acc_min = 0.0
        weighted_price = 0.0
        prev_end_ts = cand_starts_ts[start_idx]
        valid = True
        last_j = start_idx
        last_take = 0.0
        for j in range(start_idx, n):
            s_ts = cand_starts_ts[j]
            # Require contiguous intervals (allow <= 1s rounding)
            if s_ts - prev_end_ts > 1.0:
                valid = False
                break
            need = window_minutes - acc_min
            d_j = cand_durs[j]
            take = d_j if d_j < need else need
            weighted_price += cand_prices[j] * take
            acc_min += take
            prev_end_ts = s_ts + take * 60.0
            last_j = j
            last_take = take
            if acc_min >= window_minutes - 1e-6:
                break
        if not valid or acc_min < window_minutes - 1e-6:
            continue

        mean_price = weighted_price / acc_min
        mid_dt_hours = max(
            0.0, ((cand_starts_ts[start_idx] - now_ts) / 3600.0) + (acc_min / 120.0)
        )
        eff_price = (
            mean_price * math.exp(mid_dt_hours / tau_hours)
            if mean_price > 0.0
            else mean_price
        )
        if best_eff is None or eff_price < best_eff:
            best_eff = eff_price
            best_meta = (start_idx, last_j, last_take, mean_price, eff_price, acc_min)

    if best_meta is None:
        return None
    s_i, l_j, l_take, m_p, e_p, a_m = best_meta
    return RecoveryWindow(
        start=cand_starts[s_i],
        end=cand_starts[l_j] + timedelta(minutes=l_take),
        mean_price=m_p,
        effective_price=e_p,
        duration_minutes=a_m,
    )


def _effective_outdoor(
    outdoor_temp: Optional[float],
    solar_wm2: Optional[float],
    fallback_outdoor: Optional[float],
    solar_gain_c_per_100wm2: float,
    *,
    external_heat_gain_c: float = 0.0,
) -> Optional[float]:
    base_out = outdoor_temp if outdoor_temp is not None else fallback_outdoor
    if base_out is None:
        return None
    solar_c = 0.0
    if solar_wm2 is not None and math.isfinite(solar_wm2) and solar_wm2 > 0.0:
        solar_c = min(
            8.0, max(0.0, min(2.5, solar_gain_c_per_100wm2)) * (solar_wm2 / 100.0)
        )
    return base_out + min(8.0, solar_c + max(0.0, external_heat_gain_c))


HeatCurves = tuple[tuple[float, float], ...]


def _gain_at(hours: float, curves: HeatCurves) -> float:
    """Keep the original decay per source, never lend a long tail to a short fire."""
    return min(
        6.0,
        sum(
            gain * math.exp(-hours / max(0.5, remaining))
            for gain, remaining in curves
            if gain > 0 and remaining > 0 and hours <= 2.5 * remaining
        ),
    )


def _decaying_external_gain(
    iv: PriceInterval,
    now: datetime,
    external_heat_gain_c: float,
    external_heat_remaining_hours: float,
    curves: HeatCurves = (),
) -> float:
    if not curves and external_heat_gain_c <= 0:
        return 0.0
    mid = iv.start + (iv.end - iv.start) / 2
    return _gain_at(
        max(0.0, (mid - now).total_seconds() / 3600),
        curves or ((external_heat_gain_c, external_heat_remaining_hours),),
    )


def _compute_reference_price(
    intervals: list[PriceInterval],
    target_temp: float,
    use_weather: bool,
    *,
    now: Optional[datetime] = None,
    fallback_outdoor: Optional[float] = None,
    solar_gain_c_per_100wm2: float = HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2,
    external_heat_gain_c: float = 0.0,
    external_heat_remaining_hours: float = 0.0,
    heat_curves: HeatCurves = (),
) -> float:
    """Duration- and solar-/external-heat-adjusted net demand-weighted future reference price."""
    if not intervals:
        return 0.0
    ref_now = now if now is not None else intervals[0].start
    has_ext = external_heat_gain_c > 0.0 and (
        bool(heat_curves) or external_heat_remaining_hours > 0.0
    )
    any_solar = solar_gain_c_per_100wm2 > 0.0 and any(
        iv.solar_wm2 is not None for iv in intervals
    )
    weather_temps = (
        [iv.outdoor_temp for iv in intervals if iv.outdoor_temp is not None]
        if use_weather
        else []
    )
    # Keep one temperature basis across the full horizon whenever any weather,
    # solar, or external-heat temperature adjustment applies.
    temp_fallback = (
        fallback_outdoor
        if fallback_outdoor is not None
        else (sum(weather_temps) / len(weather_temps) if weather_temps else None)
    )
    total_w = 0.0
    total_wp = 0.0
    for iv in intervals:
        dur = iv.duration_minutes
        if dur <= 0.0:
            continue
        ext_g = (
            _decaying_external_gain(
                iv,
                ref_now,
                external_heat_gain_c,
                external_heat_remaining_hours,
                heat_curves,
            )
            if has_ext
            else 0.0
        )
        eff_solar = solar_gain_c_per_100wm2 > 0.0 and iv.solar_wm2 is not None
        if not has_ext and not any_solar:
            out_t = (
                iv.outdoor_temp
                if (use_weather and iv.outdoor_temp is not None)
                else (temp_fallback if weather_temps else None)
            )
            demand_w = max(1.0, target_temp - out_t) if out_t is not None else 1.0
        else:
            # Use one temperature basis even after the local heat curve ends.
            eff_out = _effective_outdoor(
                iv.outdoor_temp if use_weather else None,
                iv.solar_wm2 if eff_solar else None,
                temp_fallback,
                solar_gain_c_per_100wm2,
                external_heat_gain_c=ext_g,
            )
            demand_w = max(0.5, target_temp - eff_out) if eff_out is not None else 1.0
        w = dur * demand_w
        total_w += w
        total_wp += w * iv.price
    if total_w <= 0.0:
        return intervals[0].price
    return total_wp / total_w


def _profitable_brake_minutes(
    intervals: list[PriceInterval],
    recovery_shifted_cost: float,
    min_brake_price: Optional[float] = None,
) -> float:
    """Contiguous minutes from slot 0 where price > recovery_shifted_cost."""
    total = 0.0
    prev_end = intervals[0].start
    for iv in intervals:
        if (iv.start - prev_end).total_seconds() > 1.0:
            break
        if min_brake_price is not None and iv.price < min_brake_price:
            break
        if iv.price <= 0.0 or iv.price <= recovery_shifted_cost:
            break
        total += iv.duration_minutes
        prev_end = iv.end
    return total


def _evaluate_preheat(
    intervals: list[PriceInterval],
    now: datetime,
    c_ref_future: float,
    scale: float,
    agg_gain: float,
    tau_hours: float,
    *,
    target_temp: float,
    outdoor_now: float,
    use_weather: bool,
    aggressiveness: int = 3,
    preheat_used: Optional[tuple[datetime, datetime, float]] = None,
    solar_gain_c_per_100wm2: float = HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2,
    external_heat_gain_c: float = 0.0,
    external_heat_remaining_hours: float = 0.0,
    heat_origin: datetime | None = None,
    heat_curves: HeatCurves = (),
    min_brake_price: Optional[float] = None,
) -> Optional[tuple[float, float, float, datetime, datetime, float]]:
    """Select the highest-value upcoming expensive block for arbitrage-gated preheat.

    Uses realistic storage/COP decay, forecast uncertainty discounting, weather-weighted
    demand, and an absolute currency margin so excl-tax price feeds never trigger
    unprofitable preheating on tiny spreads.
    """
    c0 = intervals[0].price
    if c0 >= c_ref_future:
        return None

    look_minutes = max(
        HEPS_PREHEAT_HORIZON_MIN_MINUTES,
        min(HEPS_PREHEAT_HORIZON_MAX_MINUTES, 0.30 * tau_hours * 60.0),
    )
    look_end = now + timedelta(minutes=look_minutes)
    exp_threshold = shifted_cost(c_ref_future, HEPS_ETA_COP)
    solar_gain_factor = max(0.0, min(2.5, solar_gain_c_per_100wm2))

    # Collect ALL contiguous expensive blocks >= HEPS_MIN_BLOCK_MINUTES within horizon
    blocks: list[list[PriceInterval]] = []
    cur_run: list[PriceInterval] = []
    cur_min = 0.0
    prev_end: Optional[datetime] = None

    for iv in intervals[1:]:
        if iv.start >= look_end:
            break
        contiguous = prev_end is None or (iv.start - prev_end).total_seconds() <= 1.0
        has_solar_surplus = False
        ext_g = _decaying_external_gain(
            iv,
            heat_origin or now,
            external_heat_gain_c,
            external_heat_remaining_hours,
            heat_curves,
        )
        if (
            iv.solar_wm2 is not None and iv.solar_wm2 > 0.0 and solar_gain_factor > 0.0
        ) or ext_g > 0.0:
            iv_eff_out = _effective_outdoor(
                iv.outdoor_temp if use_weather else None,
                iv.solar_wm2 if solar_gain_factor > 0.0 else None,
                outdoor_now,
                solar_gain_factor,
                external_heat_gain_c=ext_g,
            )
            if iv_eff_out is not None and iv_eff_out >= target_temp:
                has_solar_surplus = True
        is_exp = (
            (min_brake_price is None or iv.price >= min_brake_price)
            and iv.price > 0.0
            and iv.price > exp_threshold
            and not has_solar_surplus
        )
        if is_exp and contiguous:
            cur_run.append(iv)
            cur_min += iv.duration_minutes
        else:
            if cur_min >= HEPS_MIN_BLOCK_MINUTES:
                blocks.append(cur_run)
            cur_run = [iv] if is_exp else []
            cur_min = iv.duration_minutes if is_exp else 0.0
        prev_end = iv.end

    if cur_min >= HEPS_MIN_BLOCK_MINUTES:
        blocks.append(cur_run)
    if not blocks:
        return None

    # Score every candidate block by net arbitrage value (duration-weighted)
    scored_blocks: list[
        tuple[
            float, list[PriceInterval], datetime, datetime, float, float, float, float
        ]
    ] = []
    for cand in blocks:
        b_start = cand[0].start
        b_end = cand[-1].end
        b_min = sum(iv.duration_minutes for iv in cand)
        b_mean = sum(iv.price * iv.duration_minutes for iv in cand) / b_min
        mid_dt_h = max(
            0.0, ((b_start - now).total_seconds() / 3600.0) + (b_min / 120.0)
        )
        uncertainty = max(
            0.82, 1.0 - 0.01 * mid_dt_h - (0.05 if not use_weather else 0.0)
        )
        eff = HEPS_ETA_COP * math.exp(-mid_dt_h / tau_hours) * uncertainty
        arb = b_mean - shifted_cost(c0, eff)
        if arb <= 0.0:
            continue
        following = [iv for iv in intervals if iv.start >= b_end]
        later = _find_recovery_window(following, b_end, tau_hours)
        if later and later.start == b_end and later.mean_price <= c0:
            continue
        if not later and following:
            visible = sum(iv.duration_minutes for iv in following)
            if sum(iv.price * iv.duration_minutes for iv in following) <= c0 * visible:
                continue
        if later:
            arb = min(
                arb,
                shifted_cost(later.effective_price, HEPS_ETA_COP)
                - shifted_cost(c0, eff),
            )
            if arb <= 0.0:
                continue
        # Score by net arbitrage × block duration so a large peak beats a brief blip
        score = arb * min(b_min, 360.0)
        scored_blocks.append((score, cand, b_start, b_end, b_min, b_mean, eff, arb))

    if not scored_blocks:
        return None
    scored_blocks.sort(key=lambda item: item[0], reverse=True)

    exhausted_result: Optional[
        tuple[float, float, float, datetime, datetime, float]
    ] = None
    for (
        _,
        block,
        block_start,
        block_end,
        block_minutes,
        block_mean,
        eff,
        arb,
    ) in scored_blocks:
        # Weather- and solar-adjusted heating need ratio during the expensive block
        block_need_ratio = 1.0
        if use_weather or solar_gain_factor > 0.0:
            eff_outs = [
                _effective_outdoor(
                    iv.outdoor_temp if use_weather else None,
                    iv.solar_wm2 if solar_gain_factor > 0.0 else None,
                    outdoor_now,
                    solar_gain_factor,
                )
                for iv in block
            ]
            valid_eo = [v for v in eff_outs if v is not None]
            if valid_eo:
                mean_block_eff_out = sum(valid_eo) / len(valid_eo)
                base_need = max(1.0, target_temp - outdoor_now)
                net_block_need = max(0.0, target_temp - mean_block_eff_out)
                block_need_ratio = max(0.0, min(1.25, net_block_need / base_need))
                if block_need_ratio <= 0.05:
                    continue

        # Scaled time budget based on block length and learned house inertia (60-360 min).
        tau_scale = max(0.75, min(1.15, 0.70 + tau_hours / 200.0))
        budget_minutes = max(
            HEPS_PREHEAT_MIN_MINUTES,
            min(HEPS_PREHEAT_MAX_MINUTES, block_minutes * tau_scale),
        )
        spent_minutes = (
            max(0.0, float(preheat_used[2]))
            if preheat_used is not None
            and blocks_overlap(block_start, block_end, preheat_used[0], preheat_used[1])
            else 0.0
        )
        remaining_budget = budget_minutes - spent_minutes
        if remaining_budget <= 1e-6:
            if exhausted_result is None:
                exhausted_result = (
                    0.0,
                    block_mean,
                    block_minutes,
                    block_start,
                    block_end,
                    eff,
                )
            continue

        pre_intervals = [iv for iv in intervals if iv.end <= block_start]
        if not pre_intervals:
            continue

        scored: list[tuple[float, int, int, float]] = []
        for idx, iv in enumerate(pre_intervals):
            dt_to_block = max(0.0, (block_start - iv.start).total_seconds() / 3600.0)
            eff_pre = shifted_cost(iv.price, math.exp(-dt_to_block / tau_hours))
            scored.append((eff_pre, -idx, idx, iv.duration_minutes))
        scored.sort()

        chosen_indices: set[int] = set()
        acc_min = 0.0
        for _, _, idx, dur in scored:
            if acc_min >= remaining_budget - 1e-6:
                break
            chosen_indices.add(idx)
            acc_min += dur

        if 0 not in chosen_indices:
            continue

        arb_ratio = arb / scale
        demand_factor = (
            min(1.0, max(0.25, (target_temp - outdoor_now) / 15.0))
            if use_weather
            else 0.7
        )
        strength = min(
            1.0,
            (arb_ratio / HEPS_PREHEAT_SPAN) * agg_gain * (0.5 + 0.5 * demand_factor),
        )
        return (
            min(1.0, strength * block_need_ratio),
            block_mean,
            block_minutes,
            block_start,
            block_end,
            eff,
        )

    return exhausted_result


def plan_heps_step(
    intervals: list[PriceInterval],
    now: datetime,
    *,
    target_temp: float,
    outdoor_now: float,
    summer_threshold: float,
    house_inertia: float,
    aggressiveness: int,
    min_brake_price: Optional[float] = None,
    price_scale: float = 1.0,
    preheat_enabled: bool = False,
    weather_available: bool = True,
    preheat_on_missing_forecast: bool = False,
    preheat_used: Optional[tuple[datetime, datetime, float]] = None,
    currently_braking: bool = False,
    tau_hours_override: Optional[float] = None,
    solar_gain_c_per_100wm2: float = HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2,
    external_heat_active: bool = False,
    external_heat_gain_c: float = 0.0,
    external_heat_remaining_hours: float = 0.0,
    preheat_headroom_c: float | None = None,
    heat_origin: datetime | None = None,
    heat_curves: HeatCurves = (),
) -> HEPSDecision:
    """Compute one HEPS-v4 economic intent from qualified future intervals."""
    # Intervals are already UTC. A local day can span 23 or 25 hours,
    # but every economic horizon is a duration in elapsed minutes.
    now = now.astimezone(timezone.utc)
    clipped = clip_intervals_from_now(intervals, now)
    if not clipped:
        return HEPSDecision("normal", 0.0, "no_prices", 0.0, None, 0.0)

    agg = max(0, min(5, int(aggressiveness)))
    c_ref_future = _compute_reference_price(
        clipped,
        target_temp,
        weather_available,
        now=heat_origin or now,
        fallback_outdoor=outdoor_now,
        solar_gain_c_per_100wm2=solar_gain_c_per_100wm2,
        external_heat_gain_c=external_heat_gain_c,
        external_heat_remaining_hours=external_heat_remaining_hours,
        heat_curves=heat_curves,
    )
    if agg <= 0 or outdoor_now >= summer_threshold:
        return HEPSDecision("normal", 0.0, "disabled", c_ref_future, None, 0.0)

    tau_prior = tau_from_inertia(house_inertia)
    if (
        tau_hours_override is not None
        and math.isfinite(tau_hours_override)
        and tau_hours_override > 0.0
    ):
        tau_preheat = max(12.0, min(150.0, float(tau_hours_override)))
        tau_brake = max(35.0, tau_preheat)
    else:
        tau_preheat = tau_prior
        tau_brake = tau_prior
    agg_gain = HEPS_GAIN_BY_AGGRESSIVENESS[agg]
    currency_floor = HEPS_BASE_CURRENCY_FLOOR / max(price_scale, 1e-6)
    c0 = clipped[0].price
    scale = max(abs(c_ref_future), abs(c0), currency_floor)

    future_after_now = clipped[1:]
    recovery = _find_recovery_window(future_after_now, now, tau_brake)

    prof_min_if_normal = 0.0
    sched_min_if_normal = 0.0
    if c0 <= 0.0:
        reason_if_normal = "non_positive_price"
    elif min_brake_price is not None and c0 < min_brake_price:
        reason_if_normal = "below_brake_price"
    elif recovery is None:
        reason_if_normal = "no_recovery_window"
    else:
        rec_cost = shifted_cost(recovery.effective_price, HEPS_ETA_COP)
        brake_save = c0 - rec_cost
        if brake_save > 0.0:
            horizon_end = now + timedelta(minutes=HEPS_REFERENCE_HORIZON_MINUTES)
            unclipped_from_now = [
                iv for iv in intervals if iv.end > now and iv.start < horizon_end
            ]
            remaining_prof_min = _profitable_brake_minutes(
                clipped, rec_cost, min_brake_price
            )
            scheduled_prof_min = _profitable_brake_minutes(
                unclipped_from_now, rec_cost, min_brake_price
            )
            gain_ratio = brake_save / scale
            can_start = (
                remaining_prof_min >= HEPS_MIN_BLOCK_MINUTES
                or (
                    scheduled_prof_min >= HEPS_MIN_BLOCK_MINUTES
                    and remaining_prof_min >= HEPS_MIN_START_REMAINING_MINUTES
                )
                or gain_ratio >= HEPS_SPIKE_OVERRIDE_RATIO
            )
            can_continue = currently_braking and remaining_prof_min > 0.0
            if can_start or can_continue:
                strength = min(1.0, (gain_ratio / HEPS_BRAKE_SPAN) * agg_gain)
                reason = "recovery_hold" if c0 <= c_ref_future else "economic_brake"
                return HEPSDecision(
                    action="braking",
                    desired_strength=strength,
                    reason=reason,
                    reference_price=c_ref_future,
                    recovery_window=recovery,
                    profitable_minutes=round(remaining_prof_min, 2),
                    scheduled_block_minutes=round(scheduled_prof_min, 2),
                )
            reason_if_normal = "short_spike"
            prof_min_if_normal = round(remaining_prof_min, 2)
            sched_min_if_normal = round(scheduled_prof_min, 2)
        else:
            reason_if_normal = "below_margin"

    ext_suppresses_preheat = bool(
        external_heat_active
        or (
            not preheat_headroom_c
            and external_heat_gain_c >= 1.5
            and external_heat_remaining_hours >= 0.5
        )
    )
    allow_preheat = (
        preheat_enabled
        and (weather_available or preheat_on_missing_forecast)
        and outdoor_now < summer_threshold - 2.0
        and not ext_suppresses_preheat
    )
    if allow_preheat:
        pre = _evaluate_preheat(
            clipped,
            now,
            c_ref_future,
            scale,
            agg_gain,
            tau_preheat,
            min_brake_price=min_brake_price,
            target_temp=target_temp,
            outdoor_now=outdoor_now,
            use_weather=weather_available,
            aggressiveness=agg,
            preheat_used=preheat_used,
            solar_gain_c_per_100wm2=solar_gain_c_per_100wm2,
            external_heat_gain_c=external_heat_gain_c,
            external_heat_remaining_hours=external_heat_remaining_hours,
            heat_curves=heat_curves,
            heat_origin=heat_origin,
        )
        if pre is not None:
            strength, block_mean, block_min, block_start, block_end, shift_eff = pre
            min_abs_arb = max(0.05, 0.35 - 0.03 * agg) / max(price_scale, 1e-6)
            est_arb = block_mean - shifted_cost(c0, shift_eff)
            low_arb = strength > 0 and est_arb < min_abs_arb
            if low_arb:
                strength = 0.0
                reason_if_normal = "below_margin"
            elif strength > 0 and preheat_headroom_c and external_heat_gain_c > 0:
                # Proxy for remaining usable room warmth over the actual peak.
                # Cap the saturated price request, independent of price spread.
                curves = heat_curves or (
                    (external_heat_gain_c, external_heat_remaining_hours),
                )
                mean_gain = (
                    sum(
                        iv.duration_minutes
                        * _decaying_external_gain(
                            iv,
                            heat_origin or now,
                            external_heat_gain_c,
                            external_heat_remaining_hours,
                            curves,
                        )
                        for iv in clipped
                        if iv.start >= block_start and iv.end <= block_end
                    )
                    / block_min
                )
                strength = min(strength, max(0.0, 1.0 - mean_gain / preheat_headroom_c))
                if not strength:
                    return HEPSDecision(
                        "normal",
                        0.0,
                        "external_heat_active",
                        c_ref_future,
                        recovery,
                        0.0,
                    )
            if strength <= 0.0:
                if not low_arb:
                    reason_if_normal = "preheat_budget_reached"
            else:
                return HEPSDecision(
                    action="preheating",
                    desired_strength=-strength,
                    reason="economic_preheat",
                    reference_price=c_ref_future,
                    recovery_window=recovery,
                    profitable_minutes=0.0,
                    preheat_block_price=block_mean,
                    preheat_block_minutes=block_min,
                    preheat_block_start=block_start,
                    preheat_block_end=block_end,
                    preheat_shift_efficiency=shift_eff,
                )
    elif preheat_enabled and ext_suppresses_preheat and c0 < c_ref_future:
        reason_if_normal = "external_heat_active"

    return HEPSDecision(
        action="normal",
        desired_strength=0.0,
        reason=reason_if_normal,
        reference_price=c_ref_future,
        recovery_window=recovery,
        profitable_minutes=prof_min_if_normal,
        scheduled_block_minutes=sched_min_if_normal,
    )


@dataclass(frozen=True)
class EconomicIntent:
    """Unified economic policy output shared by Base and HEPS strategies.

    Both policies express their intent through one contract (`action`,
    `desired_strength`, `reference_price`, `reason`, `block`) so ramp
    application, comfort limits, and capacity protection live in one place.
    """

    policy: str  # "base" | "heps"
    action: str  # "normal" | "braking" | "preheating"
    desired_strength: float  # +1 braking, 0 normal, -1 preheating
    reference_price: Optional[float]
    reason: str
    block_start: Optional[datetime] = None
    block_end: Optional[datetime] = None
    decision: Any = None


def plan_economic_step(
    policy: str,
    *,
    intervals: Sequence[PriceInterval] = (),
    now: Optional[datetime] = None,
    base_category: Optional[str] = None,
    base_reference: Optional[float] = None,
    price_now: Optional[float] = None,
    min_brake_price: Optional[float] = None,
    **heps_kwargs: Any,
) -> EconomicIntent:
    """Single entry point returning an EconomicIntent for Base or HEPS."""
    if policy == "heps" and now is not None:
        dec = plan_heps_step(
            intervals, now, min_brake_price=min_brake_price, **heps_kwargs
        )
        return EconomicIntent(
            policy="heps",
            action=dec.action,
            desired_strength=dec.desired_strength,
            reference_price=dec.reference_price,
            reason=dec.reason,
            block_start=dec.preheat_block_start
            or (dec.recovery_window.start if dec.recovery_window else None),
            block_end=dec.preheat_block_end
            or (dec.recovery_window.end if dec.recovery_window else None),
            decision=dec,
        )
    # Base P30/P80 policy mapped cleanly onto the same contract
    cat_norm = base_category.lower() if isinstance(base_category, str) else ""
    if cat_norm == "expensive" and (
        min_brake_price is None
        or (price_now is not None and price_now >= min_brake_price)
    ):
        return EconomicIntent(
            policy="base",
            action="braking",
            desired_strength=1.0,
            reference_price=base_reference,
            reason="base_expensive",
        )
    if cat_norm == "cheap":
        return EconomicIntent(
            policy="base",
            action="preheating",
            desired_strength=-1.0,
            reference_price=base_reference,
            reason="base_cheap",
        )
    return EconomicIntent(
        policy="base",
        action="normal",
        desired_strength=0.0,
        reference_price=base_reference,
        reason="base_normal",
    )


def build_heps_price_plan(
    intervals: list[PriceInterval],
    now: datetime,
    *,
    target_temp: float,
    outdoor_now: float,
    summer_threshold: float,
    house_inertia: float,
    aggressiveness: int,
    min_brake_price: Optional[float] = None,
    price_scale: float = 1.0,
    preheat_enabled: bool = False,
    weather_available: bool = True,
    preheat_on_missing_forecast: bool = False,
    preheat_used: Optional[tuple[datetime, datetime, float]] = None,
    hours: int = 24,
    tau_hours_override: Optional[float] = None,
    currently_braking: bool = False,
    solar_gain_c_per_100wm2: float = HEPS_DEFAULT_SOLAR_GAIN_C_PER_100WM2,
    external_heat_active: bool = False,
    external_heat_gain_c: float = 0.0,
    external_heat_remaining_hours: float = 0.0,
    preheat_headroom_c: float | None = None,
    supplied_now: bool = False,
    heat_curves: HeatCurves = (),
) -> list[dict[str, Any]]:
    """Build the 24h planned price/heat schedule directly from ``plan_heps_step``."""
    now = now.astimezone(timezone.utc)
    future_all = [iv for iv in intervals if iv.end > now]
    clipped = clip_intervals_from_now(future_all, now, max_horizon_minutes=hours * 60.0)
    if not clipped:
        return []

    plan: list[dict[str, Any]] = []
    tracked = preheat_used
    prev_braking = currently_braking
    for idx, iv in enumerate(clipped):
        step_now = iv.start
        if tracked is not None and step_now >= tracked[1]:
            tracked = None
        step_outdoor = iv.outdoor_temp if iv.outdoor_temp is not None else outdoor_now
        dt_h = max(0.0, (step_now - now).total_seconds() / 3600.0)
        curves = heat_curves or ((external_heat_gain_c, external_heat_remaining_hours),)
        # Each future evaluation shares the original observation time.
        ext_rem = max(0.0, external_heat_remaining_hours - dt_h)
        ext_act = external_heat_active and dt_h <= min(
            1.5, external_heat_remaining_hours
        )
        ext_gain = _gain_at(dt_h, curves)
        decision = plan_heps_step(
            future_all[idx:],
            step_now,
            target_temp=target_temp,
            outdoor_now=step_outdoor,
            summer_threshold=summer_threshold,
            house_inertia=house_inertia,
            aggressiveness=aggressiveness,
            price_scale=price_scale,
            preheat_enabled=preheat_enabled,
            weather_available=weather_available,
            preheat_on_missing_forecast=preheat_on_missing_forecast,
            preheat_used=tracked,
            currently_braking=prev_braking,
            min_brake_price=min_brake_price,
            tau_hours_override=tau_hours_override,
            solar_gain_c_per_100wm2=solar_gain_c_per_100wm2,
            external_heat_active=ext_act or (idx == 0 and supplied_now),
            external_heat_gain_c=ext_gain,
            external_heat_remaining_hours=ext_rem,
            heat_curves=curves,
            heat_origin=now,
            preheat_headroom_c=preheat_headroom_c,
        )
        prev_braking = decision.action == "braking"
        if (
            decision.action == "preheating"
            and decision.preheat_block_start is not None
            and decision.preheat_block_end is not None
        ):
            if tracked is not None and blocks_overlap(
                tracked[0],
                tracked[1],
                decision.preheat_block_start,
                decision.preheat_block_end,
            ):
                tracked = (
                    decision.preheat_block_start,
                    decision.preheat_block_end,
                    tracked[2] + iv.duration_minutes,
                )
            else:
                tracked = (
                    decision.preheat_block_start,
                    decision.preheat_block_end,
                    iv.duration_minutes,
                )
        # Visual price category derived relative to future reference
        ref = decision.reference_price
        if iv.price <= 0.0 or (ref > 0.0 and iv.price < ref * 0.88):
            category = PRICE_CHEAP
        elif decision.action == "braking" and decision.reason == "economic_brake":
            category = PRICE_EXPENSIVE
        else:
            category = PRICE_NORMAL

        plan.append(
            {
                "start": iv.start.isoformat(),
                "end": iv.end.isoformat(),
                "price": round(iv.price, 4),
                "category": category,
                "planned_action": (
                    "recovery_hold"
                    if decision.reason == "recovery_hold"
                    else decision.action
                ),
                "planned_strength": round(abs(decision.desired_strength), 3),
                "reason": decision.reason,
                "reference_price": round(decision.reference_price, 4),
                "recovery_price": (
                    round(decision.recovery_window.mean_price, 4)
                    if decision.recovery_window is not None
                    else None
                ),
            }
        )
    return plan
