"""Quota pace and burn forecast: one pure function over a window the quota sources already report.

PACE = used percent divided by elapsed percent of the window. 1.0 is on budget; above 1.0 the
window is being used up faster than time passes. The projection assumes the burn so far continues:
the window runs out at (100 - used) / (used / elapsed) seconds from now. It is reported only when
that comes before the window resets.

What the snapshot knows is the used percent and the seconds left to the reset (`resets_in_s`).
The window length comes from the window's name (a name this module does not know has no pace), so
elapsed = length - resets_in_s. No pace is given when:
- the reset time is missing, zero or in the past (nothing to measure against);
- more time is left than the window is long (inconsistent: the name or the clock is wrong);
- less than MIN_ELAPSED_FRAC of the window has elapsed (a few percent of a small window gives a
  ratio that swings wildly; zero elapsed would divide by zero);
- the used percent is missing, not a plain finite number, or the reading is stale.
A percent over 100 counts as 100 and one under 0 as 0, as the sources already clamp.

No I/O and no clock: the same inputs always give the same text.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

FIVE_HOUR_S = 5 * 3600.0
WEEK_S = 7 * 86400.0
# Window name (nested names and flat labels) -> length in seconds.
WINDOW_SECONDS = {
    "five_hour": FIVE_HOUR_S,
    "5h": FIVE_HOUR_S,
    "weekly": WEEK_S,
    "wk": WEEK_S,
    "gemini_5h": FIVE_HOUR_S,
    "gemini_weekly": WEEK_S,
    "3p_5h": FIVE_HOUR_S,
    "3p_weekly": WEEK_S,
}
MIN_ELAPSED_FRAC = 0.02
# The sources report whole percent: a reading of N means somewhere in N +- this many points.
ROUND_HALF_PCT = 0.5
# The range is shown only when it is at least this wide at one decimal place.
MIN_RANGE_SHOWN = 0.2
MAX_RATIO_SHOWN = 99.9
FLAT_QUOTA_METADATA = frozenset({"as_of", "stale", "live"})
_MAX_PROVIDERS = 32
_MAX_WINDOWS = 8


@dataclass(frozen=True)
class PacePolicy:
    """[pace] in the config. pace_warn is the ratio at which NEEDS ATTENTION lists a window."""

    enabled: bool = True
    history_interval_s: float = 300.0
    history_max_samples: int = 2000
    pace_warn: float = 1.5


@dataclass(frozen=True)
class Pace:
    ratio: float
    out_in_s: float | None  # seconds until 100 percent; None = not before the reset; 0 = now
    # Ratio if the reported percent was rounded down or up by ROUND_HALF_PCT. The default (NaN,
    # replaced at construction) means the point ratio, so a Pace built from two values still works.
    low: float = math.nan
    high: float = math.nan

    def __post_init__(self) -> None:
        if math.isnan(self.low):
            object.__setattr__(self, "low", self.ratio)
        if math.isnan(self.high):
            object.__setattr__(self, "high", self.ratio)


def _num(value: object) -> float | None:
    """A finite float, or None. Total: an integer too large for a float (OverflowError) is not a
    number here, and neither is anything else that fails the conversion."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except (OverflowError, ValueError):
        return None
    return out if math.isfinite(out) else None


def safe_str(value: object) -> str:
    """str() that cannot raise on a number: an int of more than 128 bits (str of a huge int hits
    the interpreter's digit limit) is "?"."""
    if isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > 128:
        return "?"
    try:
        return str(value)
    except (ValueError, OverflowError, RecursionError):
        return "?"


def compute_pace(used_pct: object, resets_in_s: object, length_s: object) -> Pace | None:
    used = _num(used_pct)
    left = _num(resets_in_s)
    length = _num(length_s)
    if used is None or left is None or length is None or length <= 0 or left <= 0:
        return None
    if left > length:
        return None
    elapsed = length - left
    try:
        elapsed_frac = elapsed / length
        denom = 100.0 * elapsed_frac
        if not math.isfinite(elapsed_frac) or elapsed_frac < MIN_ELAPSED_FRAC:
            return None
        if not math.isfinite(denom) or denom <= 0.0:
            return None
        used = min(100.0, max(0.0, used))
        ratio = used / denom
        low = max(0.0, used - ROUND_HALF_PCT) / denom
        high = min(100.0, used + ROUND_HALF_PCT) / denom
        if not (math.isfinite(low) and math.isfinite(high)):
            low = high = ratio
    except (ArithmeticError, ValueError):
        return None
    if used >= 100.0:
        return Pace(ratio, 0.0, low, high)
    if used <= 0.0:
        return Pace(ratio, None, low, high)
    try:
        remaining = (100.0 - used) * elapsed / used  # no division by an underflowed rate
    except (ArithmeticError, ValueError):
        return Pace(ratio, None, low, high)
    return Pace(
        ratio, remaining if math.isfinite(remaining) and remaining < left else None, low, high
    )


def _span(seconds: float) -> str:
    n = max(int(seconds), 60)
    if n >= 86400:
        return f"{n // 86400}d{(n % 86400) // 3600:02d}h"
    if n >= 3600:
        return f"{n // 3600}h{(n % 3600) // 60:02d}m"
    return f"{n // 60}m"


def pace_text(p: Pace) -> str:
    """`pace 1.3x, out in 2d`; `pace 0.8x` when the window will not run out before it resets.
    Early in a window the rounding of the used percent matters, so a range follows the ratio
    (`pace 1.7x, 1.5-1.9x`) when it is at least MIN_RANGE_SHOWN wide at one decimal."""
    text = f"pace {min(p.ratio, MAX_RATIO_SHOWN):.1f}x"
    low = round(min(p.low, MAX_RATIO_SHOWN), 1)
    high = round(min(p.high, MAX_RATIO_SHOWN), 1)
    if round(high - low, 1) >= MIN_RANGE_SHOWN:
        text += f", {low:.1f}-{high:.1f}x"
    if p.out_in_s is None:
        return text
    return text + (", out now" if p.out_in_s <= 0 else f", out in {_span(p.out_in_s)}")


def window_pace_text(name: object, used_pct: object, resets_in_s: object, stale: bool) -> str:
    """The text for one window, "" when there is no pace or the reading is stale."""
    length = WINDOW_SECONDS.get(name) if isinstance(name, str) else None
    if stale or length is None:
        return ""
    p = compute_pace(used_pct, resets_in_s, length)
    return pace_text(p) if p is not None else ""


def quota_keys(quota: dict) -> list:
    """Provider keys, excluding reserved non-quota snapshot data."""
    return sorted((key for key in quota if key != "disk"), key=safe_str)


def iter_windows(quota: object) -> Iterable[tuple[str, str, object, object, bool]]:
    """(provider, window, used percent, seconds to reset, stale) over both quota row shapes:
    the nested {used_pct, resets_in_s, as_of, stale} windows and the flat Codex dict. Values are
    handed on as they are (untrusted); the callers' number checks decide."""
    if not isinstance(quota, dict):
        return
    for key in quota_keys(quota)[:_MAX_PROVIDERS]:
        val = quota[key]
        if not isinstance(val, dict):
            continue
        flat_stale = val.get("stale") is True or _num(val.get("stale")) == 1.0
        for k in sorted(val, key=safe_str)[:_MAX_WINDOWS]:
            w = val[k]
            if isinstance(w, dict) and "used_pct" in w:
                yield (
                    safe_str(key),
                    safe_str(k),
                    w.get("used_pct"),
                    w.get("resets_in_s"),
                    w.get("stale") is True,
                )
            elif (
                _num(w) is not None
                and safe_str(k) not in FLAT_QUOTA_METADATA
                and not safe_str(k).endswith("_resets_in_s")
            ):
                yield (
                    safe_str(key),
                    safe_str(k),
                    w,
                    val.get(f"{safe_str(k)}_resets_in_s"),
                    flat_stale,
                )
