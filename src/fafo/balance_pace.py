"""Bounded local history and burn-rate / runway forecasting for prepaid API balances.

Records fresh `api_balance` readings (`captured_at`, `available`) per `(provider, currency)`
key in `balance_history.json` beside the snapshot. Numbers and short validated identifiers
only: never secrets, prompts, or paths. Any unreadable, refused, or corrupt history file
degrades gracefully to an empty history without breaking balance display or collector ticks.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import math
import os
import re
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import jsonsafe
from .history import _sweep_stale_tmp, _try_lease
from .model import BalanceSummary
from .store import ensure_private_dir

_log = logging.getLogger(__name__)

BALANCE_HISTORY_NAME = "balance_history.json"
VERSION = 1
MAX_BYTES = 64 * 1024
MAX_KEYS = 64
MAX_SAMPLES_PER_KEY = 96
MAX_DEPTH = 6
MAX_INT_DIGITS = 20
MAX_AMOUNT = 1e12
MAX_BURN_PER_HOUR = 1e9

MIN_SPAN_S = 900.0  # 15 minutes minimum observation window
MIN_SPEND_DELTA = 0.05  # minimum positive spend in account currency
DEFAULT_WARN_RUNWAY_HOURS = 8.0
DEFAULT_CRIT_RUNWAY_HOURS = 2.0

_PROVIDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
_CURRENCY_RE = re.compile(r"[A-Z]{1,8}")
_O_DIR = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_FILE_FLAGS = os.O_RDONLY | _O_NONBLOCK | _O_NOFOLLOW | _O_CLOEXEC
_DIR_FLAGS = os.O_RDONLY | _O_DIR | _O_NOFOLLOW | _O_CLOEXEC
_BAD_FILE_BITS = stat.S_IRWXG | stat.S_IRWXO
_BAD_DIR_BITS = stat.S_IWGRP | stat.S_IWOTH

BalanceSample = tuple[float, float]  # (captured_at, available)
BalanceKey = tuple[str, str]  # (provider_lower, currency)
BalanceHistory = dict[BalanceKey, tuple[BalanceSample, ...]]


@dataclass(frozen=True)
class BalancePace:
    """Measured spend rate and projected time until exhaustion."""

    burn_per_hour: float
    runway_hours: float


class _ParentRefused(Exception):
    """The parent directory is not private to this user. Carries no path."""


def _euid() -> int:
    return os.geteuid()


def _finite(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        out = float(v)
    except (OverflowError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _open_parent_no_symlinks(parent: Path, uid: int) -> int:
    """Walk every path component with O_NOFOLLOW; return final parent dir_fd or -1 if absent."""
    parts = parent.parts
    start, rest = ("/", parts[1:]) if parent.is_absolute() else (".", parts)
    if any(p in ("", ".", "..") for p in rest):
        raise _ParentRefused
    cur = -1
    try:
        cur = os.open(start, _DIR_FLAGS)
        for comp in rest:
            nxt = os.open(comp, _DIR_FLAGS, dir_fd=cur)
            os.close(cur)
            cur = nxt
            st = os.fstat(cur)
            if stat.S_IMODE(st.st_mode) & stat.S_IWOTH and not (
                st.st_uid in (0, 65534) and bool(st.st_mode & stat.S_ISVTX)
            ):
                raise _ParentRefused
        dst = os.fstat(cur)
        if dst.st_uid != uid or stat.S_IMODE(dst.st_mode) & _BAD_DIR_BITS:
            raise _ParentRefused
        out, cur = cur, -1
        return out
    except _ParentRefused:
        raise
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return -1
        raise _ParentRefused from None
    finally:
        if cur != -1:
            with contextlib.suppress(OSError):
                os.close(cur)


def _read_bytes(path: Path) -> bytes | None:
    """Read regular owner-only file within MAX_BYTES, or None on missing/refused/error."""
    name = path.name
    if name in ("", ".", ".."):
        return None
    uid = _euid()
    dfd = fd = -1
    try:
        try:
            dfd = _open_parent_no_symlinks(path.parent, uid)
        except _ParentRefused:
            return None
        if dfd == -1:
            return None
        fd = os.open(name, _FILE_FLAGS, dir_fd=dfd)
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != uid
            or stat.S_IMODE(st.st_mode) & _BAD_FILE_BITS
            or st.st_size > MAX_BYTES
        ):
            return None
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_BYTES:
            chunk = os.read(fd, min(16384, MAX_BYTES + 1 - total))
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            total += len(chunk)
        return None
    except OSError:
        return None
    finally:
        for d in (fd, dfd):
            if d != -1:
                with contextlib.suppress(OSError):
                    os.close(d)


def _parse_key(raw: object) -> BalanceKey | None:
    if type(raw) is not str or ":" not in raw:
        return None
    prov, sep, cur = raw.partition(":")
    if not sep or ":" in cur:
        return None
    if _PROVIDER_RE.fullmatch(prov) is None or _CURRENCY_RE.fullmatch(cur) is None:
        return None
    return (prov.lower(), cur)


def _parse_samples(raw: object) -> tuple[BalanceSample, ...]:
    if type(raw) is not list:
        return ()
    out: list[BalanceSample] = []
    for item in raw[-(MAX_SAMPLES_PER_KEY * 2) :]:
        if type(item) is not list or len(item) != 2:
            continue
        ts, avail = _finite(item[0]), _finite(item[1])
        if ts is None or ts <= 0 or avail is None or abs(avail) > MAX_AMOUNT:
            continue
        if out and ts <= out[-1][0]:
            continue
        out.append((ts, avail))
    return tuple(out[-MAX_SAMPLES_PER_KEY:])


def _too_deep(data: bytes) -> bool:
    depth = 0
    in_str = esc = False
    for b in data:
        if in_str:
            if esc:
                esc = False
            elif b == 0x5C:
                esc = True
            elif b == 0x22:
                in_str = False
        elif b == 0x22:
            in_str = True
        elif b in (0x5B, 0x7B):
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif b in (0x5D, 0x7D):
            depth -= 1
    return False


def _strict_loads(data: bytes) -> object:
    def _no_const(_name: str) -> object:
        raise ValueError("non-finite constant")

    def _pfloat(text: str) -> float:
        val = float(text)
        if not math.isfinite(val):
            raise ValueError("non-finite float")
        return val

    def _pint(text: str) -> int:
        if len(text) > MAX_INT_DIGITS:
            raise ValueError("huge integer")
        return int(text)

    def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError("duplicate key")
            out[k] = v
        return out

    doc = json.loads(
        data.decode("utf-8"),
        parse_constant=_no_const,
        parse_float=_pfloat,
        parse_int=_pint,
        object_pairs_hook=_unique,
    )
    jsonsafe.check_finite(doc)
    return doc


def read_balance_history(path: Path) -> BalanceHistory:
    """Load validated balance history from `path`. Returns {} on missing, refused, or corrupt."""
    data = _read_bytes(Path(path))
    if data is None or len(data) > MAX_BYTES or _too_deep(data):
        return {}
    try:
        doc = _strict_loads(data)
    except (ValueError, RecursionError):
        return {}
    if type(doc) is not dict or set(doc) != {"v", "series"} or doc["v"] != VERSION:
        return {}
    series = doc["series"]
    if type(series) is not dict or len(series) > MAX_KEYS:
        return {}
    out: BalanceHistory = {}
    for raw_key, raw_rows in series.items():
        key = _parse_key(raw_key)
        if key is None or key in out:
            continue
        rows = _parse_samples(raw_rows)
        if rows:
            out[key] = rows
    return out


def _encode(series: Mapping[BalanceKey, Sequence[BalanceSample]]) -> bytes:
    body = {
        f"{prov}:{cur}": [[round(ts, 1), round(avail, 6)] for ts, avail in rows]
        for (prov, cur), rows in sorted(series.items())
        if rows
    }
    return json.dumps(
        {"v": VERSION, "series": body}, separators=(",", ":"), allow_nan=False
    ).encode("ascii")


def _fit(series: dict[BalanceKey, list[BalanceSample]]) -> bytes:
    payload = _encode(series)
    while len(payload) > MAX_BYTES:
        longest = max(series, key=lambda k: len(series[k]), default=None)
        if longest is None or not series[longest]:
            break
        rows = series[longest]
        del rows[: max(1, len(rows) // 4)]
        if not rows:
            del series[longest]
        payload = _encode(series)
    return payload


def _check_dst_regular(dfd: int, name: str, uid: int) -> None:
    """Refuse to overwrite an existing symlink, FIFO, non-regular, or non-private destination."""
    try:
        dst = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if (
        not stat.S_ISREG(dst.st_mode)
        or dst.st_uid != uid
        or stat.S_IMODE(dst.st_mode) & _BAD_FILE_BITS
    ):
        raise _ParentRefused


def _write(path: Path, payload: bytes) -> None:
    ensure_private_dir(path.parent)
    uid = _euid()
    dfd = _open_parent_no_symlinks(path.parent, uid)
    if dfd == -1:
        raise _ParentRefused
    tmp = f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    made = False
    try:
        _check_dst_regular(dfd, path.name, uid)
        _sweep_stale_tmp(dfd, path.name)
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
            stat.S_IRUSR | stat.S_IWUSR,
            dir_fd=dfd,
        )
        made = True
        with os.fdopen(fd, "wb") as fh:
            if not _try_lease(fh.fileno()):
                raise OSError("temp file lease unavailable")
            os.fchmod(fh.fileno(), stat.S_IRUSR | stat.S_IWUSR)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        _check_dst_regular(dfd, path.name, uid)
        os.replace(tmp, path.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        made = False
    finally:
        if made:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=dfd)
        os.close(dfd)


class BalanceHistoryRing:
    """Appends fresh api_balance readings to balance_history.json. Never raises."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self._path = Path(path)
        self._clock = clock
        self._warned = False

    def record(self, balances: BalanceSummary | None) -> bool:
        try:
            return self._record(balances)
        except _ParentRefused:
            if not self._warned:
                self._warned = True
                _log.warning("balance history: directory is not private to this user, not written")
            return False
        except Exception as exc:  # noqa: BLE001 - never-raises boundary; class name only
            _log.warning("balance history: sample skipped (%s)", type(exc).__name__)
            return False

    def _record(self, balances: BalanceSummary | None) -> bool:
        if balances is None or not isinstance(balances.accounts, list) or not balances.accounts:
            return False
        now = _finite(self._clock())
        if now is None or now <= 0:
            return False
        stale_after = _finite(getattr(balances, "stale_after_s", 1800.0))
        stale_after = 1800.0 if stale_after is None or stale_after <= 0 else stale_after
        existing = read_balance_history(self._path)
        series: dict[BalanceKey, list[BalanceSample]] = {
            k: keep for k, rows in existing.items() if (keep := [s for s in rows if s[0] <= now])
        }
        changed = False
        for acct in balances.accounts[:MAX_KEYS]:
            if getattr(acct, "stale", False) is True:
                continue
            prov, cur = getattr(acct, "provider", None), getattr(acct, "currency", None)
            if (
                type(prov) is not str
                or type(cur) is not str
                or _PROVIDER_RE.fullmatch(prov) is None
                or _CURRENCY_RE.fullmatch(cur) is None
            ):
                continue
            cap, avail = (
                _finite(getattr(acct, "captured_at", None)),
                _finite(getattr(acct, "available", None)),
            )
            if (
                cap is None
                or cap <= 0
                or cap > now
                or (now - cap) > stale_after
                or avail is None
                or abs(avail) > MAX_AMOUNT
            ):
                continue
            key: BalanceKey = (prov.lower(), cur)
            if key not in series and len(series) >= MAX_KEYS:
                continue
            rows = series.setdefault(key, [])
            if rows and cap <= rows[-1][0]:
                continue
            rows.append((cap, avail))
            if len(rows) > MAX_SAMPLES_PER_KEY:
                del rows[:-MAX_SAMPLES_PER_KEY]
            changed = True
        if not changed:
            return False
        _write(self._path, _fit(series))
        return True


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
