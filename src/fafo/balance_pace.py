"""Pure burn-rate and runway forecasting for prepaid API balances.

Computes hourly spend rate and projected time until exhaustion from chronological
`(captured_at, available)` samples. Persistence lives in `balance_history.py` and is
re-exported here so existing callers keep a single import surface.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .balance_history import (
    BALANCE_HISTORY_NAME,
    MAX_AMOUNT,
    MAX_BYTES,
    MAX_KEYS,
    MAX_SAMPLES_PER_KEY,
    VERSION,
    BalanceHistory,
    BalanceHistoryRing,
    BalanceKey,
    BalanceSample,
    _finite,
    read_balance_history,
)
from .model import BalanceSummary

MAX_BURN_PER_HOUR = 1e9
MIN_SPAN_S = 900.0  # 15 minutes minimum observation window
MIN_SPEND_DELTA = 0.05  # minimum positive spend in account currency
DEFAULT_WARN_RUNWAY_HOURS = 8.0
DEFAULT_CRIT_RUNWAY_HOURS = 2.0


@dataclass(frozen=True)
class BalancePace:
    """Measured spend rate and projected time until exhaustion."""

    burn_per_hour: float
    runway_hours: float


def compute_balance_pace(
    samples: Sequence[BalanceSample],
    current_available: float | None = None,
    *,
    min_span_s: float = MIN_SPAN_S,
    min_spend_delta: float = MIN_SPEND_DELTA,
) -> BalancePace | None:
    """Compute burn_per_hour and runway_hours from chronological (captured_at, available) samples.

    Refill / top-up segmentation: whenever `available` increases between consecutive samples,
    the burn window restarts from that post-top-up peak so deposits never create negative burn.
    """
    clean: list[BalanceSample] = []
    for item in samples:
        if len(item) != 2:
            continue
        ts, av = _finite(item[0]), _finite(item[1])
        if ts is None or ts <= 0 or av is None or abs(av) > MAX_AMOUNT:
            continue
        if clean and ts <= clean[-1][0]:
            continue
        clean.append((ts, av))
    if len(clean) < 2:
        return None
    start_idx = 0
    for i in range(1, len(clean)):
        if clean[i][1] > clean[i - 1][1]:
            start_idx = i
    seg = clean[start_idx:]
    if len(seg) < 2:
        return None
    span_s, spent = seg[-1][0] - seg[0][0], seg[0][1] - seg[-1][1]
    if span_s < min_span_s or spent < min_spend_delta:
        return None
    burn_per_hour = spent / (span_s / 3600.0)
    if not math.isfinite(burn_per_hour) or burn_per_hour <= 0 or burn_per_hour > MAX_BURN_PER_HOUR:
        return None
    avail = seg[-1][1] if current_available is None else _finite(current_available)
    if avail is None:
        return None
    runway_hours = max(0.0, avail / burn_per_hour)
    return BalancePace(burn_per_hour, runway_hours) if math.isfinite(runway_hours) else None


def balance_paces(
    summary: BalanceSummary | None,
    history: Mapping[BalanceKey, Sequence[BalanceSample]] | None,
    now: float,
) -> dict[BalanceKey, BalancePace]:
    """Compute BalancePace per fresh account key in `summary` using `history`."""
    fnow = _finite(now)
    if summary is None or not isinstance(summary.accounts, list) or not history or fnow is None:
        return {}
    stale_after = _finite(getattr(summary, "stale_after_s", 1800.0))
    stale_after = 1800.0 if stale_after is None or stale_after <= 0 else stale_after
    out: dict[BalanceKey, BalancePace] = {}
    for acct in summary.accounts[:MAX_KEYS]:
        prov, cur = getattr(acct, "provider", None), getattr(acct, "currency", None)
        if not isinstance(prov, str) or not isinstance(cur, str):
            continue
        cap = _finite(getattr(acct, "captured_at", None))
        avail = _finite(getattr(acct, "available", None))
        if avail is None:
            continue
        if cap is not None and cap > fnow:
            continue
        if (getattr(acct, "stale", False) is True) or (
            cap is not None and cap > 0 and (fnow - cap) > stale_after
        ):
            continue
        key: BalanceKey = (prov.lower(), cur)
        raw_samples = history.get(key)
        if not raw_samples:
            continue
        upper = min(fnow, cap) if cap is not None and cap > 0 else fnow
        samples = [s for s in raw_samples if s[0] <= upper]
        if cap is not None and cap > 0 and (not samples or cap > samples[-1][0]):
            samples.append((cap, avail))
        pace = compute_balance_pace(samples, current_available=avail)
        if pace is not None:
            out[key] = pace
    return out


def format_runway(hours: float) -> str:
    """Compact runway string: 'out now', 'out in ~45m', 'out in ~2h30m', 'out in ~15h', 'out in ~3d'."""
    h_val = _finite(hours)
    if h_val is None or h_val <= 0:
        return "out now"
    total_min = round(h_val * 60.0)
    if total_min <= 0:
        return "out now"
    if total_min < 60:
        return f"out in ~{total_min}m"
    if total_min < 24 * 60:
        h, m = divmod(total_min, 60)
        return f"out in ~{h}h" if (h >= 10 or m == 0) else f"out in ~{h}h{m:02d}m"
    days, rem = divmod(total_min, 24 * 60)
    rem_h = rem // 60
    return f"out in ~{days}d" if (days >= 10 or rem_h == 0) else f"out in ~{days}d{rem_h}h"


def format_burn_text(pace: BalancePace, currency: str) -> str:
    """Format burn rate and runway, e.g. 'burn $1.20/h, out in ~15h'."""
    rate = (
        f"${pace.burn_per_hour:,.2f}/h"
        if currency == "USD"
        else f"{currency} {pace.burn_per_hour:,.2f}/h"
    )
    return f"burn {rate}, {format_runway(pace.runway_hours)}"


__all__ = [
    "BALANCE_HISTORY_NAME",
    "DEFAULT_CRIT_RUNWAY_HOURS",
    "DEFAULT_WARN_RUNWAY_HOURS",
    "MAX_BYTES",
    "MAX_KEYS",
    "MAX_SAMPLES_PER_KEY",
    "MIN_SPAN_S",
    "MIN_SPEND_DELTA",
    "VERSION",
    "BalanceHistory",
    "BalanceHistoryRing",
    "BalanceKey",
    "BalancePace",
    "BalanceSample",
    "balance_paces",
    "compute_balance_pace",
    "format_burn_text",
    "format_runway",
    "read_balance_history",
]
