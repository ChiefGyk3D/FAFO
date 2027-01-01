"""Vendor-neutral API balance cache reader source.

Reads prepaid balance snapshots written externally to a local JSON cache file.
Zero credentials and zero external HTTP calls: FAFO never writes the cache and
never contacts any API provider.

Expected JSON schema:

    {"accounts": [
        {"provider": "moonshot", "currency": "USD", "available": 18.42,
         "cash": 13.42, "voucher": 5.00, "captured_at": 1800000000}
    ]}

Required account keys: `provider`, `currency` (1..8 ASCII uppercase letters),
`available` (finite number), `captured_at` (positive finite epoch seconds).
Optional account keys: `cash` (finite number, may be negative for overdraft),
`voucher` (>= 0), `spent` (>= 0), `budget` (>= 0). Unknown keys are refused.

The file is untrusted input. Both its parent directory (final component) and
the file itself are opened by descriptor with O_NOFOLLOW (and O_NONBLOCK for
the file). The file must be a regular file owned by the effective user with no
group or other permission bits (0600 or tighter) in a directory owned by the
effective user and not group or other writable. Size is capped at 64 KiB,
nesting at 6 levels, accounts at 64 entries, and JSON parsing rejects NaN,
Infinity, duplicate keys, and oversized integers.

A missing file returns status "absent". Any refusal, read failure, size
overflow, corrupt JSON, or schema error raises ApiBalanceError carrying one of
REASONS and nothing else (never file paths, content, or values).
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import re
import stat
from pathlib import Path

from .. import jsonsafe
from ..model import BalanceAccount, BalanceSummary
from ..redact import mask_credentials, sanitize_text
from ..source import Ctx, SourceResult

NAME = "api_balance"
MAX_BYTES = 64 * 1024
DEFAULT_STALE_AFTER_S = 1800.0
DEFAULT_WARN_BELOW = 5.0
DEFAULT_CRIT_BELOW = 1.0
DEFAULT_WARN_RUNWAY_HOURS = 8.0
DEFAULT_CRIT_RUNWAY_HOURS = 2.0
SKEW_S = 300.0
MAX_DEPTH = 6
MAX_ACCOUNTS = 64
MAX_INT_DIGITS = 20
MAX_EXACT = 2**53
MAX_AMOUNT = 1e12
MAX_PROVIDER_LEN = 32
MAX_RAW_PROVIDER_LEN = 128

_CURRENCY_RE = re.compile(r"[A-Z]{1,8}")
_PROVIDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
REQUIRED_KEYS = frozenset({"provider", "currency", "available", "captured_at"})
OPTIONAL_KEYS = frozenset({"cash", "voucher", "spent", "budget"})
ACCOUNT_KEYS = REQUIRED_KEYS | OPTIONAL_KEYS
REASONS = ("unreadable", "refused", "too_large", "corrupt", "schema")

_BAD_MODE_BITS = stat.S_IRWXG | stat.S_IRWXO
_DIR_BAD_BITS = stat.S_IWGRP | stat.S_IWOTH
_O_DIR = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_FILE_FLAGS = os.O_RDONLY | _O_NONBLOCK | _O_NOFOLLOW | _O_CLOEXEC
_DIR_FLAGS = os.O_RDONLY | _O_DIR | _O_NOFOLLOW | _O_CLOEXEC
_MISSING = (errno.ENOENT,)
_REFUSED_ERRNOS = (errno.ELOOP, errno.ENOTDIR)


class ApiBalanceError(Exception):
    """The balance cache cannot be used. The message is always one of REASONS."""

    def __init__(self, reason: str) -> None:
        if reason not in REASONS:
            raise ValueError("ApiBalanceError takes a reason word only")
        super().__init__(reason)


def _open_parent_no_symlinks(parent: Path, uid: int) -> int:
    """Walk every path component with O_NOFOLLOW and return the final parent dir_fd.

    Rejects symlinks at any ancestor component and rejects world-writable ancestors
    except sticky-bit system temp directories owned by root (or overflowuid 65534
    inside a rootless user namespace). Intermediate group-writable user-private-group
    directories are tolerated; the final parent directory must be owned by `uid` and
    not group or other writable.
    """
    parts = parent.parts
    if parent.is_absolute():
        start = "/"
        rest = parts[1:]
    else:
        start = "."
        rest = parts
    if any(p in ("", ".", "..") for p in rest):
        raise ApiBalanceError("refused")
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
                raise ApiBalanceError("refused")
        dst = os.fstat(cur)
        if dst.st_uid != uid or stat.S_IMODE(dst.st_mode) & _DIR_BAD_BITS:
            raise ApiBalanceError("refused")
        out = cur
        cur = -1
        return out
    except ApiBalanceError:
        raise
    except OSError as exc:
        if exc.errno in _MISSING:
            return -1
        if exc.errno in _REFUSED_ERRNOS:
            raise ApiBalanceError("refused") from None
        raise ApiBalanceError("unreadable") from None
    finally:
        if cur != -1:
            with contextlib.suppress(OSError):
                os.close(cur)


def _read_cache(path: Path) -> bytes | None:
    """Return file bytes, None when absent, or raise ApiBalanceError."""
    name = path.name
    if name in ("", ".", ".."):
        raise ApiBalanceError("refused")
    uid = os.geteuid()
    dfd = -1
    fd = -1
    try:
        dfd = _open_parent_no_symlinks(path.parent, uid)
        if dfd == -1:
            return None
        try:
            fd = os.open(name, _FILE_FLAGS, dir_fd=dfd)
        except OSError as exc:
            if exc.errno in _MISSING:
                return None
            if exc.errno in _REFUSED_ERRNOS:
                raise ApiBalanceError("refused") from None
            raise ApiBalanceError("unreadable") from None
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != uid
            or stat.S_IMODE(st.st_mode) & _BAD_MODE_BITS
        ):
            raise ApiBalanceError("refused")
        if st.st_size > MAX_BYTES:
            raise ApiBalanceError("too_large")
        chunks: list[bytes] = []
        total = 0
        try:
            while total <= MAX_BYTES:
                chunk = os.read(fd, MAX_BYTES + 1 - total)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
                total += len(chunk)
        except OSError:
            raise ApiBalanceError("unreadable") from None
        raise ApiBalanceError("too_large")
    finally:
        for d in (fd, dfd):
            if d != -1:
                with contextlib.suppress(OSError):
                    os.close(d)


def _too_deep(data: bytes) -> bool:
    """Nesting deeper than MAX_DEPTH, counted iteratively outside strings."""
    depth = 0
    in_str = False
    esc = False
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


def _no_constant(_name: str) -> object:
    raise ValueError("non-finite constant")


def _parse_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def _parse_int(text: str) -> int:
    if len(text) > MAX_INT_DIGITS:
        raise ValueError("huge integer")
    return int(text)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def _parse(data: bytes) -> object:
    if len(data) > MAX_BYTES:
        raise ApiBalanceError("too_large")
    if _too_deep(data):
        raise ApiBalanceError("corrupt")
    try:
        doc = json.loads(
            data.decode("utf-8"),
            parse_constant=_no_constant,
            parse_float=_parse_float,
            parse_int=_parse_int,
            object_pairs_hook=_unique_pairs,
        )
        jsonsafe.check_finite(doc)
        return doc
    except (ValueError, RecursionError):
        raise ApiBalanceError("corrupt") from None


def _num(value: object) -> float | None:
    """Exact int or finite float within safe bounds, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if abs(value) >= MAX_EXACT:
            return None
        f = float(value)
    elif isinstance(value, float):
        f = value
    else:
        return None
    if not math.isfinite(f) or abs(f) > MAX_AMOUNT:
        return None
    return f


def _opt_num(item: dict[str, object], key: str, *, allow_negative: bool = False) -> float | None:
    if key not in item or item[key] is None:
        return None
    val = _num(item[key])
    if val is None or (not allow_negative and val < 0.0):
        raise ApiBalanceError("schema")
    return val


def _validate_account(item: object, now: float, stale_after_s: float) -> BalanceAccount:
    if type(item) is not dict:
        raise ApiBalanceError("schema")
    keys = set(item)
    if not REQUIRED_KEYS <= keys or not keys <= ACCOUNT_KEYS:
        raise ApiBalanceError("schema")
    raw_provider = item["provider"]
    if type(raw_provider) is not str or not 0 < len(raw_provider) <= MAX_RAW_PROVIDER_LEN:
        raise ApiBalanceError("schema")
    if "<redacted>" in mask_credentials(raw_provider):
        raise ApiBalanceError("schema")
    provider = sanitize_text(raw_provider, MAX_RAW_PROVIDER_LEN).strip()
    if (
        not provider
        or len(provider) > MAX_PROVIDER_LEN
        or _PROVIDER_RE.fullmatch(provider) is None
        or mask_credentials(provider) != provider
    ):
        raise ApiBalanceError("schema")
    currency = item["currency"]
    if type(currency) is not str or _CURRENCY_RE.fullmatch(currency) is None:
        raise ApiBalanceError("schema")
    available = _num(item["available"])
    if available is None:
        raise ApiBalanceError("schema")
    cap = _num(item["captured_at"])
    if cap is None or not 0.0 < cap <= now + SKEW_S:
        raise ApiBalanceError("schema")
    cash = _opt_num(item, "cash", allow_negative=True)
    voucher = _opt_num(item, "voucher", allow_negative=False)
    spent = _opt_num(item, "spent", allow_negative=False)
    budget = _opt_num(item, "budget", allow_negative=False)
    return BalanceAccount(
        provider=provider,
        currency=currency,
        available=available,
        cash=cash,
        voucher=voucher,
        spent=spent,
        budget=budget,
        captured_at=min(cap, now),
        stale=(now - cap) > stale_after_s,
    )


def _validate(doc: object, now: float, stale_after_s: float) -> list[BalanceAccount]:
    if type(doc) is not dict or set(doc) != {"accounts"}:
        raise ApiBalanceError("schema")
    items = doc["accounts"]
    if type(items) is not list or len(items) > MAX_ACCOUNTS:
        raise ApiBalanceError("schema")
    out: list[BalanceAccount] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        acct = _validate_account(item, now, stale_after_s)
        key = (acct.provider.casefold(), acct.currency)
        if key in seen:
            raise ApiBalanceError("schema")
        seen.add(key)
        out.append(acct)
    return out


class ApiBalanceSource:
    name = NAME

    def __init__(
        self,
        path: Path,
        *,
        stale_after_s: float = DEFAULT_STALE_AFTER_S,
        warn_below: float = DEFAULT_WARN_BELOW,
        crit_below: float = DEFAULT_CRIT_BELOW,
        warn_runway_hours: float = DEFAULT_WARN_RUNWAY_HOURS,
        crit_runway_hours: float = DEFAULT_CRIT_RUNWAY_HOURS,
    ) -> None:
        self._path = Path(path)
        self.stale_after_s = float(stale_after_s)
        self.warn_below = float(warn_below)
        self.crit_below = float(crit_below)
        self.warn_runway_hours = float(warn_runway_hours)
        self.crit_runway_hours = float(crit_runway_hours)

    def collect(self, ctx: Ctx) -> SourceResult:
        now = float(ctx.clock())
        if not math.isfinite(now):
            raise ApiBalanceError("schema")
        try:
            data = _read_cache(self._path.expanduser())
            if data is None:
                return SourceResult(status="absent")
            accounts = _validate(_parse(data), now, self.stale_after_s)
        except ApiBalanceError as exc:
            ctx.log.debug("api_balance: cache refused (%s)", str(exc))
            raise ApiBalanceError(str(exc)) from None
        if not accounts:
            return SourceResult(status="absent")
        any_stale = any(acct.stale for acct in accounts)
        return SourceResult(
            status="stale" if any_stale else "ok",
            balances=BalanceSummary(
                accounts=accounts,
                warn_below=self.warn_below,
                crit_below=self.crit_below,
                stale_after_s=self.stale_after_s,
                warn_runway_hours=self.warn_runway_hours,
                crit_runway_hours=self.crit_runway_hours,
            ),
        )
