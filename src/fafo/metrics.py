"""Optional metrics export: the [metrics] config and the OpenMetrics text built from a snapshot.

OFF by default. The text carries counts, states and percentages only: never a prompt, a task, a
path, a branch, a process command line or a session name. Every label value is either one of a
fixed set or a short token that matches TOKEN_RE exactly; any other value drops its series.
Every number goes through the same total helpers the views use (a huge integer, NaN, infinity or
a bool is not a number and its sample is left out), so rendering cannot raise or emit invalid text.

This module does no I/O. The listeners are in metrics_server.py.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .balance_pace import BalanceKey, BalanceSample, balance_paces
from .config import _bad, _path_ok
from .model import Snapshot
from .pace import WINDOW_SECONDS, compute_pace, iter_windows, safe_str
from .pace import _num as _pace_num
from .usage import MAX_PROVIDERS, MAX_ROWS, MAX_SUM, UsageData, _day_of

TOKEN_RE = re.compile(r"[a-z0-9_-]{1,32}")
_CURRENCY_RE = re.compile(r"[A-Z]{1,8}")
SEVERITIES = ("crit", "warn")  # the fixed allowlist for fafo_attention_items
MAX_SERIES_PER_FAMILY = 64
MAX_BODY_BYTES = 256 * 1024
# Rows examined per family, taken before any iteration, so the work does not grow with a huge or
# hostile snapshot. Rows past a cap are counted in fafo_metrics_truncated, not examined.
MAX_SESSION_ROWS = 2000
MAX_RUNNER_ROWS = 256
MAX_HEALTH_ROWS = 256
MAX_USAGE_ROWS = MAX_ROWS  # usage rows (day, provider, session) the usage families examine
MAX_PROC_ROWS = 5000  # rows the attention rules see; fafo_procs still counts them all
CONTENT_TYPE = "application/openmetrics-text; version=1.0.0; charset=utf-8"
_MAX_COUNT = 10**12
_MAX_WINDOWS = 256
USAGE_KINDS = ("input", "output", "cache_read", "cache_creation")  # fixed allowlist, Tokens order

# [metrics] option -> (lowest, highest, unit). Every numeric option is a plain number in range.
METRICS_LIMITS = {
    "tcp_port": (1024, 65535, "port"),
    "max_connections": (1, 32, "connections"),
    "timeout_s": (0.2, 30.0, "seconds"),
}
_METRICS_KEYS = frozenset({"enabled", "socket", "tcp", "token_file", *METRICS_LIMITS})


@dataclass(frozen=True)
class MetricsCfg:
    """Validated [metrics]. A Config carries None when nothing is enabled. There is no bind
    address option: TCP listens on 127.0.0.1 and nowhere else."""

    enabled: bool = False
    socket: bool = True
    tcp: bool = False
    tcp_port: int = 0
    token_file: Path | None = None
    max_connections: int = 4
    timeout_s: float = 2.0


def parse_metrics(data: object) -> MetricsCfg | None:
    """None (off) for a missing table or enabled = false. Anything hostile raises ConfigError
    only, and the error never carries the offending value."""
    if data is None:
        return None
    if not isinstance(data, dict):
        raise _bad("metrics", "must be a table")
    for k in data:
        if k not in _METRICS_KEYS:
            raise _bad("metrics", f"unknown key '{safe_str(k)[:40]}'")
    flags: dict[str, bool] = {}
    for key, default in (("enabled", False), ("socket", True), ("tcp", False)):
        v = data.get(key, default)
        if not isinstance(v, bool):
            raise _bad(f"metrics.{key}", "must be true or false")
        flags[key] = v
    values: dict[str, Any] = {}
    for key, (low, high, unit) in METRICS_LIMITS.items():
        if key not in data:
            continue
        v = data[key]
        whole = key != "timeout_s"
        ok = type(v) is int if whole else type(v) in (int, float)
        if ok and isinstance(v, float) and not math.isfinite(v):
            ok = False
        if not ok or not low <= v <= high:
            raise _bad(f"metrics.{key}", f"must be a number from {low} to {high} {unit}")
        values[key] = v if whole else float(v)
    token_file: Path | None = None
    if "token_file" in data:
        raw = data["token_file"]
        if not _path_ok(raw) or not str(raw).startswith("/"):
            raise _bad("metrics.token_file", "must be an absolute path")
        token_file = Path(raw)
    if flags["tcp"]:
        if "tcp_port" not in values:
            raise _bad("metrics.tcp_port", "is required when tcp is on")
        if token_file is None:
            raise _bad("metrics.token_file", "is required when tcp is on")
    if not flags["enabled"]:
        return None
    if not flags["socket"] and not flags["tcp"]:
        raise _bad("metrics", "enabled with neither socket nor tcp")
    return MetricsCfg(token_file=token_file, **flags, **values)


# -- rendering --------------------------------------------------------------------------------


def _label(value: object) -> str | None:
    """The value when it is a short token from the strict alphabet, else None (series dropped)."""
    if isinstance(value, str) and TOKEN_RE.fullmatch(value):
        return value
    return None


def _number(value: object, low: float | None = None, high: float | None = None) -> str | None:
    """Text for one sample value, or None. Total: never raises, never NaN, infinity or a bool."""
    n = _pace_num(value)
    if n is None:
        return None
    if low is not None:
        n = max(low, n)
    if high is not None:
        n = min(high, n)
    if not math.isfinite(n):
        return None
    if n == int(n) and abs(n) < 1e15:
        return str(int(n))
    return repr(round(n, 3))


class _Out:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def family(self, name: str, help_: str, samples: Iterable[tuple[str, str]]) -> None:
        """One gauge family. samples: (label text with braces or "", value text)."""
        self.lines.append(f"# TYPE {name} gauge")
        self.lines.append(f"# HELP {name} {help_}")
        for n, (labels, value) in enumerate(samples):
            if n >= MAX_SERIES_PER_FAMILY:
                break
            self.lines.append(f"{name}{labels} {value}")


def _pairs(**kv: str) -> str:
    return "{" + ",".join(f'{k}="{v}"' for k, v in kv.items()) + "}"


def _counts(values: Iterable[object]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        lab = _label(v)
        if lab is None:
            continue
        if lab not in out and len(out) >= MAX_SERIES_PER_FAMILY:
            continue
        out[lab] = min(_MAX_COUNT, out.get(lab, 0) + 1)
    return out


def _usage_today(usage: object, now: object, cap: int) -> tuple[list[tuple[str, str]], list[tuple[str, str]], int]:
    """(token samples, inexact samples, rows left unexamined) for today's usage. Counts only: the
    session id is used to match the inexact marker and never leaves this function. Total."""
    try:
        today = _day_of(now)
        rows = usage.rows if isinstance(usage, UsageData) else None
        if today is None or not isinstance(rows, (tuple, list)):
            return [], [], 0
        cut = max(0, len(rows) - cap)
        marks = usage.capped if isinstance(usage.capped, (frozenset, set)) else frozenset()
        totals: dict[str, list[int | None]] = {}
        inexact: set[str] = set()
        for row in rows[:cap]:
            if type(row) is not tuple or len(row) != 4:
                continue
            day, prov, sid, toks = row
            if day != today or type(prov) is not str or type(sid) is not str:
                continue
            lab = _label(prov)
            if lab is None or type(toks) is not tuple or len(toks) != len(USAGE_KINDS):
                continue
            if lab not in totals and len(totals) >= MAX_PROVIDERS:
                continue
            acc = totals.setdefault(lab, [None] * len(USAGE_KINDS))
            for i, v in enumerate(toks):
                if type(v) is int and 0 <= v <= MAX_SUM:
                    acc[i] = min(MAX_SUM, (acc[i] or 0) + v)
            if (prov, sid) in marks:
                inexact.add(lab)
        tokens = [
            (_pairs(provider=p, kind=k), str(v))
            for p in sorted(totals) for k, v in zip(USAGE_KINDS, totals[p]) if v is not None
        ]
        flags = [(_pairs(provider=p), "1" if p in inexact else "0") for p in sorted(totals)]
        return tokens, flags, cut
    except Exception:  # noqa: BLE001 - a hostile usage object means no usage series
        return [], [], 0


def render_metrics(
    snap: Snapshot,
    now: object,
    views: object | None = None,
    usage: object | None = None,
    balance_history: Mapping[BalanceKey, Sequence[BalanceSample]] | None = None,
) -> str:
    """OpenMetrics text for one snapshot. `views` (build_views output) adds the attention counts;
    `usage` (the collector's frozen UsageData) adds today's token totals per provider and whether
    each is inexact. Total over hostile snapshot content."""
    out = _Out()
    cut = 0

    def rows(value: object, cap: int) -> list:
        nonlocal cut
        if not isinstance(value, list):
            return []
        cut += max(0, len(value) - cap)
        return value[:cap]

    sessions = rows(snap.sessions, MAX_SESSION_ROWS)
    out.family(
        "fafo_sessions", "Agent sessions by state.",
        [(_pairs(state=k), str(v)) for k, v in sorted(_counts(
            getattr(s, "state", None) for s in sessions).items())],
    )
    procs = snap.procs if isinstance(snap.procs, list) else []
    cut += max(0, len(procs) - MAX_PROC_ROWS)  # fafo_procs below stays the total count
    out.family("fafo_procs", "Processes tracked.", [("", str(min(len(procs), _MAX_COUNT)))])
    host = snap.host if isinstance(snap.host, dict) else {}
    cpu = _number(host.get("cpu_percent"), 0.0)
    out.family("fafo_cpu_percent", "Host CPU use in percent.", [("", cpu)] if cpu is not None else [])

    used: list[tuple[str, str]] = []
    pace: list[tuple[str, str]] = []
    pace_low: list[tuple[str, str]] = []
    pace_high: list[tuple[str, str]] = []
    try:
        windows = list(iter_windows(snap.quota))[:_MAX_WINDOWS]
    except Exception:  # noqa: BLE001 - a hostile quota shape means no quota series
        windows = []
    for prov, win, pct, resets, stale in windows:
        p, w = _label(prov), _label(win)
        val = _number(pct, 0.0, 100.0)
        if p is None or w is None or val is None:
            continue
        used.append((_pairs(provider=p, window=w), val))
        length = WINDOW_SECONDS.get(win)
        if length is not None and not stale:
            res = compute_pace(pct, resets, length)
            ratio = _number(res.ratio, 0.0, 99.9) if res is not None else None
            if ratio is not None:
                pace.append((_pairs(provider=p, window=w), ratio))
                lo = _number(res.low, 0.0, 99.9)
                hi = _number(res.high, 0.0, 99.9)
                if lo is not None and hi is not None:
                    pace_low.append((_pairs(provider=p, window=w), lo))
                    pace_high.append((_pairs(provider=p, window=w), hi))
    out.family("fafo_quota_used_percent", "Quota window used, percent.", used)
    out.family("fafo_quota_pace_ratio", "Quota used divided by window time elapsed.", pace)
    out.family("fafo_quota_pace_ratio_low", "Low end of the pace ratio: used percent minus half a point (rounding).", pace_low)
    out.family("fafo_quota_pace_ratio_high", "High end of the pace ratio: used percent plus half a point (rounding).", pace_high)

    sev = {s: 0 for s in SEVERITIES}
    items = getattr(views, "attention", None)
    if isinstance(items, list):
        for it in items:
            s = getattr(it, "severity", None)
            if s in sev:
                sev[s] += 1
    out.family(
        "fafo_attention_items", "NEEDS ATTENTION lines shown, by severity.",
        [(_pairs(severity=k), str(v)) for k, v in sev.items()] if isinstance(items, list) else [],
    )
    runners = rows(snap.runners, MAX_RUNNER_ROWS)
    out.family(
        "fafo_runners", "CI runners by state.",
        [(_pairs(state=k), str(v)) for k, v in sorted(_counts(
            getattr(r, "state", None) for r in runners).items())],
    )
    now_n = _pace_num(now)
    ages: list[tuple[str, str]] = []
    health_rows = rows(snap.health, MAX_HEALTH_ROWS)
    for h in health_rows:
        name = _label(getattr(h, "name", None))
        last = _pace_num(getattr(h, "last_ok", None))
        if name is None or last is None or last <= 0 or now_n is None:
            continue
        age = _number(max(0.0, now_n - last), 0.0)
        if age is not None:
            ages.append((_pairs(source=name), age))
    out.family("fafo_source_age_seconds", "Seconds since each source last answered.", ages)
    tok_samples, inexact_samples, usage_cut = _usage_today(usage, now, MAX_USAGE_ROWS)
    cut += usage_cut
    out.family(
        "fafo_usage_tokens", "Tokens used today (UTC) by provider and kind.", tok_samples)
    out.family(
        "fafo_usage_inexact",
        "1 when a session counted in today's provider total hit the message id limit.",
        inexact_samples,
    )
    disk = rows(snap.quota.get("disk"), 100) if isinstance(snap.quota, dict) else []
    disk_bytes, disk_inexact, disk_free, disk_growth = [], [], [], []
    for row in disk:
        if not isinstance(row, dict) or row.get("status") != "ok":
            continue
        name, kind = _label(row.get("name")), _label(row.get("kind"))
        if name is None:
            continue
        value = _number(row.get("bytes"), 0.0)
        if kind is not None and value is not None:
            disk_bytes.append((_pairs(name=name, kind=kind), value))
        if type(row.get("inexact")) is bool:
            disk_inexact.append((_pairs(name=name), "1" if row["inexact"] else "0"))
        value = _number(row.get("free_bytes"), 0.0)
        if value is not None:
            disk_free.append((_pairs(name=name), value))
        value = _number(row.get("delta_24h"))
        if value is not None:
            disk_growth.append((_pairs(name=name), value))
    out.family("fafo_disk_bytes", "Bytes in each disk entry.", disk_bytes)
    out.family("fafo_disk_inexact", "1 when disk accounting is inexact.", disk_inexact)
    out.family("fafo_disk_free_bytes", "Available bytes on the filesystem.", disk_free)
    out.family("fafo_disk_growth_bytes_24h", "Change in bytes over 24 hours.", disk_growth)
    bal_samples: list[tuple[str, str]] = []
    bal_stale: list[tuple[str, str]] = []
    bal_burn: list[tuple[str, str]] = []
    bal_runway: list[tuple[str, str]] = []
    bal_source_unhealthy = any(
        getattr(h, "name", None) == "api_balance"
        and (getattr(h, "status", None) == "down" or bool(getattr(h, "error", "")))
        for h in health_rows
    )
    balances = getattr(snap, "balances", None)
    bal_accounts = getattr(balances, "accounts", None) if balances is not None else None
    bal_stale_after = _pace_num(getattr(balances, "stale_after_s", 1800.0)) if balances else 1800.0
    if bal_stale_after is None or bal_stale_after <= 0:
        bal_stale_after = 1800.0
    paces = (
        balance_paces(balances, balance_history, now_n)
        if balances is not None and now_n is not None and not bal_source_unhealthy
        else {}
    )
    if isinstance(bal_accounts, list):
        cut += max(0, len(bal_accounts) - MAX_SERIES_PER_FAMILY)
        for acct in bal_accounts[:MAX_SERIES_PER_FAMILY]:
            raw_prov = getattr(acct, "provider", None)
            prov = _label(raw_prov.lower()) if isinstance(raw_prov, str) else None
            raw_cur = getattr(acct, "currency", None)
            cur = raw_cur if isinstance(raw_cur, str) and _CURRENCY_RE.fullmatch(raw_cur) else None
            val = _number(getattr(acct, "available", None))
            if prov is None or cur is None or val is None:
                continue
            cap = _pace_num(getattr(acct, "captured_at", None))
            aged_out = (
                cap is not None
                and cap > 0
                and now_n is not None
                and (now_n - cap) > bal_stale_after
            )
            is_stale = bal_source_unhealthy or aged_out or getattr(acct, "stale", False) is True
            labels = _pairs(provider=prov, currency=cur)
            bal_stale.append((labels, "1" if is_stale else "0"))
            if not is_stale:
                bal_samples.append((labels, val))
                pace = paces.get((prov, cur))
                if pace is not None:
                    b_val = _number(pace.burn_per_hour, 0.0)
                    r_val = _number(pace.runway_hours, 0.0)
                    if b_val is not None:
                        bal_burn.append((labels, b_val))
                    if r_val is not None:
                        bal_runway.append((labels, r_val))
    if bal_samples or bal_stale:
        out.family(
            "fafo_api_balance_available",
            "Available prepaid API balance by provider and currency (fresh readings only).",
            bal_samples,
        )
        out.family(
            "fafo_api_balance_stale",
            "1 when the prepaid API balance cache reading is stale.",
            bal_stale,
        )
    if bal_burn:
        out.family(
            "fafo_api_balance_burn_per_hour",
            "Measured prepaid API balance burn rate per hour (fresh readings only).",
            bal_burn,
        )
    if bal_runway:
        out.family(
            "fafo_api_balance_runway_hours",
            "Projected hours until prepaid API balance exhaustion at current burn rate (fresh readings only).",
            bal_runway,
        )
    taken = _number(snap.taken, 0.0)
    out.family(
        "fafo_snapshot_timestamp_seconds", "Collector snapshot time, epoch seconds.",
        [("", taken)] if taken is not None else [],
    )
    out.family(
        "fafo_metrics_truncated", "Rows left unexamined because a family hit its row cap.",
        [("", str(min(cut, _MAX_COUNT)))],
    )
    out.lines.append("# EOF")
    return "\n".join(out.lines) + "\n"


__all__ = ["CONTENT_TYPE", "MAX_BODY_BYTES", "MetricsCfg", "parse_metrics", "render_metrics"]
