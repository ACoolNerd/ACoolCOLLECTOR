"""Fair Market Value engine.

IQR outlier removal (Tukey fences, Q1 - 1.5*IQR .. Q3 + 1.5*IQR) when there are >= 4 comps,
then an exponentially time-decayed weighted mean with a 30-day half-life:

    weight = exp(-0.693 * days_ago / 30.0)
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import numpy as np

HALF_LIFE_DAYS = 30.0
LN2 = 0.693
IQR_MIN_SAMPLES = 4


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    raise TypeError(f"Unsupported sold_at value: {value!r}")


def _empty() -> dict[str, Any]:
    return {
        "fmv_usd": None,
        "low_usd": None,
        "high_usd": None,
        "median_usd": None,
        "sample_size": 0,
        "outliers_removed": 0,
        "confidence": "none",
        "trend_30d_pct": None,
    }


def _r(x: float | None) -> float | None:
    return None if x is None else round(float(x), 2)


def calculate_fmv(sales: list[dict], now: datetime | None = None) -> dict[str, Any]:
    """Compute an IQR-cleaned, time-decayed Fair Market Value.

    Each sale dict needs ``price_usd`` (float) and ``sold_at`` (datetime or ISO string).
    ``sample_size`` is the number of comps used *after* outlier removal.
    """
    now = now or datetime.now(UTC)
    rows = [
        (float(s["price_usd"]), _as_datetime(s["sold_at"]))
        for s in sales
        if s.get("price_usd") is not None and float(s["price_usd"]) > 0
    ]
    if not rows:
        return _empty()

    prices = np.array([p for p, _ in rows], dtype=float)
    days_ago = np.array([max((now - t).total_seconds() / 86400.0, 0.0) for _, t in rows], dtype=float)

    keep = np.ones(len(prices), dtype=bool)
    if len(prices) >= IQR_MIN_SAMPLES:
        q1, q3 = np.percentile(prices, [25, 75])
        iqr = q3 - q1
        lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        keep = (prices >= lo) & (prices <= hi)

    kept_prices = prices[keep]
    kept_days = days_ago[keep]
    outliers_removed = int((~keep).sum())

    weights = np.exp(-LN2 * kept_days / HALF_LIFE_DAYS)
    fmv = float(np.average(kept_prices, weights=weights)) if weights.sum() > 0 else float(kept_prices.mean())

    n = len(kept_prices)
    freshest = float(kept_days.min())
    if n >= 10 and freshest <= 30:
        confidence = "high"
    elif n >= 4 and freshest <= 90:
        confidence = "medium"
    else:
        confidence = "low"

    recent = kept_prices[kept_days <= 30]
    prior = kept_prices[(kept_days > 30) & (kept_days <= 60)]
    trend = None
    if len(recent) and len(prior):
        prior_med = float(np.median(prior))
        if prior_med > 0:
            trend = (float(np.median(recent)) - prior_med) / prior_med * 100.0

    return {
        "fmv_usd": _r(fmv),
        "low_usd": _r(kept_prices.min()),
        "high_usd": _r(kept_prices.max()),
        "median_usd": _r(np.median(kept_prices)),
        "sample_size": n,
        "outliers_removed": outliers_removed,
        "confidence": confidence,
        "trend_30d_pct": _r(trend),
    }


def window_change_pct(sales: list[dict], window_days: int, now: datetime | None = None) -> dict[str, Any] | None:
    """Median price in the latest window vs the window before it. Used by market movers."""
    now = now or datetime.now(UTC)
    current, previous = [], []
    for s in sales:
        age = (now - _as_datetime(s["sold_at"])).total_seconds() / 86400.0
        if age <= window_days:
            current.append(float(s["price_usd"]))
        elif age <= window_days * 2:
            previous.append(float(s["price_usd"]))
    if not current or not previous:
        return None
    cur, prev = float(np.median(current)), float(np.median(previous))
    if prev <= 0:
        return None
    return {
        "current_median_usd": _r(cur),
        "previous_median_usd": _r(prev),
        "change_pct": _r((cur - prev) / prev * 100.0),
        "current_sales": len(current),
        "previous_sales": len(previous),
    }
