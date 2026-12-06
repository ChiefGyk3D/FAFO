"""Token counts per session and per day, against optional caps (#195).

COUNTS ONLY. A Claude transcript line of type "assistant" (message.role "assistant" when a role is
present) that carries a `usage` object gives four integers (input,
output, cache read, cache creation) and a UTC day. Those integers, the session id the snapshot
already holds and the day are all this module keeps. It never stores or renders prompt text, a
path or any message content; a transcript line is parsed in memory, three fields are read from it,
and the rest is dropped.

Reading is bounded and fails closed to "no data": the file is opened through the transcript
reader's descriptor chain (no symlink after the projects directory, owned by this user, a regular
file), the first read of a long file starts at most MAX_INITIAL bytes from its end, a tick reads at
most `max_bytes_per_tick` bytes from at most `max_files_per_tick` files, and a file whose
(device, inode, size, mtime) has not changed is not read again. A file that only grew is read from
where the last tick stopped; a shrink, an older mtime, or a change of mtime or ctime with no growth
(an in-place rewrite) throws the file's state away and reads it again. Repeated lines of one assistant
message (the transcript writes one per streamed block) are counted once, the last one winning. A file
with more than MAX_KEYS distinct message ids keeps its exact id set and adds every further id to the
totals unchecked: the figure can only read high, never silently low, and the line is marked inexact
and gets one critical attention line, cap or no cap. The marker is kept per (provider, session id).
When the file is rewritten or replaced the marker and that session's retained rows go together, so an
inflated figure does not outlive the file that produced it; a marker with no live row is pruned. A scan stops starting new lookups at
TICK_DEADLINE_S, and a lookup that finds no transcript spends the same file budget as a read. The
deadline is a soft limit, checked between lookups and not inside one: a single blocking filesystem
call cannot be interrupted, and a worker thread would add more surface than it removes.

Day totals live in a small ring beside the snapshot (usage_days.json): one row per (UTC day,
provider, session id) with four integers, written through history.py's safe write path (owner-only
0600, temp file and rename relative to a directory descriptor) and read through its bounded reader.
A ring file with duplicate rows reads as one row per key, the larger value in each field.
The write throttle uses the monotonic clock; the wall clock only picks the UTC day. A line's day must
be a real calendar day inside the retention window (plus one day ahead), else the file's day is used.
Timestamps are read with a bounded ISO 8601 grammar (uppercase T, optional fraction, Z or a numeric
offset, 40 characters at most) and converted to UTC before the day is taken. Ring rows outside the
window are dropped on load and on every scan.
A row only ever grows (max per field), so a restart that re-reads a shorter tail cannot lower it.
At most KEEP_DAYS days and MAX_ROWS rows are kept, oldest first out.

What a cap counts: input + output + cache creation tokens. Cache reads are shown but not counted,
because a long session re-reads its cache on every turn and would drown the figure. A spend
estimate exists only when the user supplies a price table (USD per million tokens) in the config;
no price is built in and nothing is fetched.

All numbers go through total helpers: a bool, a string, a float, a negative or a huge integer is
read as 0, and nothing in here raises into a caller.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

from . import transcript as _tr
from .attention import SEV_CRIT, SEV_WARN, AttentionItem
from .history import MAX_BYTES, _ParentRefused, _read_bytes, _write
from .redact import sanitize_text

_log = logging.getLogger(__name__)

USAGE_NAME = "usage_days.json"
VERSION = 1
MAX_TOKENS = 10**12  # one field of one message; larger is hostile and reads as 0
MAX_SUM = 10**15
MAX_ROWS = 6000
KEEP_DAYS = 14
MAX_INITIAL = 8 * 1024 * 1024  # first read of a long file starts this far from its end
MAX_CHUNK = 2 * 1024 * 1024  # bytes read from one file in one tick
MAX_LINE = 512 * 1024
MAX_KEYS = 20000  # message ids remembered per file for the one-count rule
MAX_DAYS_PER_FILE = 64
MAX_FILES_CACHED = 256
MAX_SESSIONS = 64
MAX_HIGH = 1024  # sessions whose accounted running total is remembered (and written)
MAX_SESSION_LINES = 5
MAX_PROVIDERS = 8
MAX_CAPPED = 256
MAX_LIMIT_ITEMS = 32
WRITE_INTERVAL_S = 10.0
TICK_DEADLINE_S = 0.5  # discovery plus reads of one scan, on the monotonic clock
MIN_TICK_BYTES = 1024 * 1024  # a tick must be able to hold one maximal line
MAX_TICK_BYTES = 64 * 1024 * 1024
PROVIDER_CLAUDE = "claude"
PROVIDER_CODEX = "codex"

_NAME = re.compile(r"[A-Za-z0-9_.-]{1,32}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")  # ASCII digits only: the days compare as text
# ISO 8601 with an uppercase T, optional fraction, then Z or a numeric offset. Nothing else.
_STAMP = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{1,9})?"
    r"(?:Z|([+-])([0-9]{2}):?([0-9]{2}))"
)
MAX_STAMP = 40
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)

Tokens = tuple[int, int, int, int]  # input, output, cache read, cache creation
Prices = tuple[float, float, float, float]  # USD per million tokens, same order
_ZERO: Tokens = (0, 0, 0, 0)


def _mono() -> float:
    return time.monotonic()  # a seam for the tests: deadlines and the write throttle


# -- total helpers ---------------------------------------------------------------------------


def _int(v: object) -> int:
    """A token count: an int in 0..MAX_TOKENS, else 0. A bool, float, string or huge int is 0."""
    if type(v) is not int:
        return 0
    return v if 0 <= v <= MAX_TOKENS else 0


def _finite(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        out = float(v)
    except (OverflowError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _add(a: Tokens, b: Tokens) -> Tokens:
    return (
        min(MAX_SUM, a[0] + b[0]), min(MAX_SUM, a[1] + b[1]),
        min(MAX_SUM, a[2] + b[2]), min(MAX_SUM, a[3] + b[3]),
    )


def _sub(a: Tokens, b: Tokens) -> Tokens:
    return (max(0, a[0] - b[0]), max(0, a[1] - b[1]), max(0, a[2] - b[2]), max(0, a[3] - b[3]))


def _max(a: Tokens, b: Tokens) -> Tokens:
    return (max(a[0], b[0]), max(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def counted(t: Tokens) -> int:
    """The figure a cap is compared with: input + output + cache creation."""
    return min(MAX_SUM, t[0] + t[1] + t[3])


def tok_text(n: int) -> str:
    """A token count for display: 512, 1.3k, 2.0M, 1.5B."""
    return _tok(n)


def _tok(n: int) -> str:
    n = max(0, n)
    for div, unit in ((10**9, "B"), (10**6, "M"), (10**3, "k")):
        if n >= div:
            return f"{n / div:.1f}{unit}"
    return str(n)


def _valid_day(text: object) -> str | None:
    """text when it is a real calendar day written YYYY-MM-DD, else None (9999-99-99, 02-30)."""
    if type(text) is not str or _DAY.fullmatch(text) is None:
        return None
    try:
        date(int(text[:4]), int(text[5:7]), int(text[8:]))
    except ValueError:
        return None
    return text


def _stamp_day(ts: object) -> str | None:
    """The UTC day of an ISO 8601 timestamp in the bounded grammar above, else None."""
    if type(ts) is not str or len(ts) > MAX_STAMP:
        return None
    m = _STAMP.fullmatch(ts)
    if m is None:
        return None
    y, mo, d, h, mi, s = (int(m.group(i)) for i in range(1, 7))
    try:
        off = timedelta(0)
        if m.group(7):
            oh, om = int(m.group(8)), int(m.group(9))
            if oh > 23 or om > 59:
                return None
            off = timedelta(hours=oh, minutes=om) * (1 if m.group(7) == "+" else -1)
        local = datetime(y, mo, d, h, mi, s, tzinfo=timezone(off))
        return local.astimezone(UTC).strftime("%Y-%m-%d")
    except (ValueError, OverflowError):
        return None


def _window(now: object) -> tuple[str, str] | None:
    """The days a row may carry: KEEP_DAYS back to one day ahead of now (UTC), or None."""
    t = _finite(now)
    if t is None:
        return None
    lo, hi = _day_of(t - KEEP_DAYS * 86400), _day_of(t + 86400)
    return (lo, hi) if lo is not None and hi is not None else None


def _day_of(epoch: object) -> str | None:
    """The UTC day of a clock value, or None when it is not a usable time."""
    t = _finite(epoch)
    if t is None or not 0 < t < 4e9:
        return None
    return time.strftime("%Y-%m-%d", time.gmtime(t))


# -- config ----------------------------------------------------------------------------------


class UsageConfigError(ValueError):
    """An invalid [usage] table. The text never includes the offending value."""


@dataclass(frozen=True)
class ProviderCap:
    day_cap: int = 0  # tokens per UTC day; 0 = no cap
    session_cap: int = 0  # tokens per session; 0 = no cap
    prices: Prices | None = None  # None = no spend estimate


@dataclass(frozen=True)
class UsagePolicy:
    enabled: bool = True
    cap_warn_pct: float = 80.0
    max_files_per_tick: int = 8
    max_bytes_per_tick: int = 4 * 1024 * 1024
    providers: tuple[tuple[str, ProviderCap], ...] = ()

    def cap(self, provider: str) -> ProviderCap:
        for name, cap in self.providers:
            if name == provider:
                return cap
        return ProviderCap()


_OPTION_KEYS = {"enabled", "cap_warn_pct", "max_files_per_tick", "max_bytes_per_tick"}
_PROVIDER_KEYS = {
    "day_cap", "session_cap", "price_input", "price_output", "price_cache_read",
    "price_cache_creation",
}
_PRICE_ORDER = ("price_input", "price_output", "price_cache_read", "price_cache_creation")
MAX_CAP = 10**12
MAX_PRICE = 100000.0


def _bad(name: str, what: str) -> UsageConfigError:
    return UsageConfigError(f"{name} {what}")


def _in_range(v: object, low: float, high: float, integer: bool) -> bool:
    if integer:
        return type(v) is int and low <= v <= high
    return type(v) in (int, float) and _finite(v) is not None and low <= v <= high


def _price(data: dict, key: str, name: str) -> float:
    v = data.get(key, 0.0)
    if not _in_range(v, 0.0, MAX_PRICE, False):
        raise _bad(f"usage.{name}.{key}", f"must be a number from 0 to {MAX_PRICE:g} USD per million tokens")
    return float(v)


def _parse_provider(name: str, data: object) -> ProviderCap:
    if not isinstance(data, dict):
        raise _bad(f"usage.{name}", "must be a table")
    for k in data:
        if k not in _PROVIDER_KEYS:
            raise _bad(f"usage.{name}", f"unknown key '{k}'")
    day_cap, session_cap = data.get("day_cap", 0), data.get("session_cap", 0)
    for key, v in (("day_cap", day_cap), ("session_cap", session_cap)):
        if not _in_range(v, 0, MAX_CAP, True):
            raise _bad(f"usage.{name}.{key}", f"must be a whole number from 0 to {MAX_CAP} tokens (0 = no cap)")
    p = [_price(data, k, name) for k in _PRICE_ORDER]
    prices = (p[0], p[1], p[2], p[3]) if any(k in data for k in _PRICE_ORDER) else None
    return ProviderCap(day_cap, session_cap, prices)


def parse_usage(data: object) -> UsagePolicy:
    """The [usage] table. Raises UsageConfigError, nothing else, for any bad value."""
    if data is None:
        return UsagePolicy()
    if not isinstance(data, dict):
        raise _bad("usage", "must be a table")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise _bad("usage.enabled", "must be true or false")
    warn = data.get("cap_warn_pct", 80)
    if not _in_range(warn, 1, 100, False):
        raise _bad("usage.cap_warn_pct", "must be a number from 1 to 100 percent")
    files = data.get("max_files_per_tick", 8)
    if not _in_range(files, 1, 64, True):
        raise _bad("usage.max_files_per_tick", "must be a whole number from 1 to 64")
    nbytes = data.get("max_bytes_per_tick", 4 * 1024 * 1024)
    if not _in_range(nbytes, MIN_TICK_BYTES, MAX_TICK_BYTES, True):
        raise _bad("usage.max_bytes_per_tick", f"must be a whole number from {MIN_TICK_BYTES} to {MAX_TICK_BYTES} bytes")
    providers: list[tuple[str, ProviderCap]] = []
    for k, v in data.items():
        if k in _OPTION_KEYS:
            continue
        if not isinstance(k, str) or _NAME.fullmatch(k) is None:
            raise _bad("usage", "has a provider table with an invalid name")
        if len(providers) >= MAX_PROVIDERS:
            raise _bad("usage", f"has more than {MAX_PROVIDERS} provider tables")
        providers.append((k, _parse_provider(k, v)))
    providers.sort(key=lambda p: p[0])
    return UsagePolicy(enabled, float(warn), files, nbytes, tuple(providers))


# -- reading one transcript ------------------------------------------------------------------


def _parse_line(
    raw: bytes, fallback_day: str, window: tuple[str, str] | None = None
) -> tuple[bytes | None, str, Tokens] | None:
    """(one-count key or None, UTC day, tokens) for a line with a usage object, else None. Only
    the usage integers, the ids that make the key and the timestamp's date are read."""
    if len(raw) > MAX_LINE or b'"usage"' not in raw:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if type(doc) is not dict:
        return None
    msg = doc.get("message")
    if type(msg) is not dict or doc.get("type") != "assistant":
        return None
    if "role" in msg and msg["role"] != "assistant":
        return None  # only an assistant record carries counts this module may read
    usage = msg.get("usage")
    if type(usage) is not dict:
        return None
    tokens = (
        _int(usage.get("input_tokens")), _int(usage.get("output_tokens")),
        _int(usage.get("cache_read_input_tokens")), _int(usage.get("cache_creation_input_tokens")),
    )
    ts = doc.get("timestamp")
    day = _stamp_day(ts)
    if day is None or (window is not None and not window[0] <= day <= window[1]):
        day = fallback_day  # not a real day, or outside the retention window: the file's day
    mid, rid = msg.get("id"), doc.get("requestId")
    key = None
    if type(mid) is str and 0 < len(mid) <= 200:
        rid = rid if type(rid) is str and len(rid) <= 200 else ""
        key = hashlib.blake2b(f"{mid}\0{rid}".encode(errors="replace"), digest_size=8).digest()
    return key, day, tokens


class _File:
    """What is known of one transcript. Integers, a signature and a bounded key map; no text."""

    def __init__(self) -> None:
        self.tick = 0
        self.last: tuple[int, int, int] | None = None  # size, mtime_ns, ctime_ns last seen
        self.reset = False  # the state was thrown away (rewrite, rotation): read by the meter
        self.clear(None)

    def clear(self, ident: tuple[int, int] | None) -> None:
        self.ident = ident
        self.sig: tuple[int, int, int, int, int] | None = None
        self.offset: int | None = None
        self.skip_first = False
        self.total: Tokens = _ZERO
        self.days: dict[str, Tokens] = {}
        self.keys: OrderedDict[bytes, tuple[str, Tokens]] = OrderedDict()
        self.capped = False  # more distinct message ids than MAX_KEYS: new ids are not counted

    def add(self, key: bytes | None, day: str, t: Tokens) -> None:
        if key is not None:
            old = self.keys.get(key)
            if old is not None:  # a repeat of one message: the later line replaces the earlier
                self.total = _sub(self.total, old[1])
                if old[0] in self.days:
                    self.days[old[0]] = _sub(self.days[old[0]], old[1])
                self.keys.move_to_end(key)
            elif len(self.keys) >= MAX_KEYS:
                # Past the id limit: keep the exact set as it is and add every further id to the
                # totals unchecked. A repeat of such an id counts again, so the figure can only be
                # high, never silently low; the file is marked inexact.
                self.capped = True
            else:
                self.keys[key] = (day, t)
        self.total = _add(self.total, t)
        if day in self.days or len(self.days) < MAX_DAYS_PER_FILE:
            self.days[day] = _add(self.days.get(day, _ZERO), t)


def _advance(
    st: _File, chain: _tr._Chain, budget: int, window: tuple[str, str] | None = None
) -> tuple[int, bool]:
    """Read what is new in the open file, at most `budget` bytes. (bytes read, changed).

    The file is only trusted to have been appended to: any shrink, any older mtime, and any change
    of mtime or ctime with no growth (an in-place rewrite) throws the file's state away and reads
    it again from the capped tail."""
    fst = chain.st
    sig = (fst.st_dev, fst.st_ino, fst.st_size, fst.st_mtime_ns, fst.st_ctime_ns)
    if st.sig == sig:
        return 0, False
    size = fst.st_size
    stamps = (fst.st_mtime_ns, fst.st_ctime_ns)
    prev, st.last = st.last, (size, *stamps)
    rewritten = prev is not None and (
        size < prev[0] or stamps[0] < prev[1] or (size == prev[0] and stamps != prev[1:])
    )
    if rewritten or st.ident != (fst.st_dev, fst.st_ino) or st.offset is None or size < st.offset:
        st.reset = st.reset or st.ident is not None  # a new generation of the file
        st.clear((fst.st_dev, fst.st_ino))
        st.offset = max(0, size - MAX_INITIAL)
        st.skip_first = st.offset > 0
    start = st.offset
    left = size - start
    if left <= 0:
        st.sig = sig
        return 0, False
    if budget < min(MAX_LINE + 1, left):
        return 0, False  # not enough budget to hold one line: next tick
    try:
        data = os.pread(chain.fd, min(budget, MAX_CHUNK, left), start)
    except OSError:
        return 0, False
    if not data:
        return 0, False
    read = len(data)
    at_eof = start + read >= size
    if st.skip_first:  # the first line of a tail read, or the rest of a line past the cap
        nl = data.find(b"\n")
        if nl < 0:
            st.offset = start + read
            st.sig = sig if at_eof else None
            return read, False
        st.offset = start + nl + 1
        data = data[nl + 1:]
        st.skip_first = False
    changed = False
    end = data.rfind(b"\n")
    if end < 0:
        if len(data) >= MAX_LINE:  # one line past the cap: drop it, up to its newline
            st.offset += len(data)
            st.skip_first = True
    else:
        fallback = _day_of(fst.st_mtime) or "1970-01-01"
        for raw in data[:end].split(b"\n"):
            parsed = _parse_line(raw, fallback, window)
            if parsed is not None:
                st.add(*parsed)
                changed = True
        st.offset += end + 1
    st.sig = sig if at_eof else None
    return read, changed


# -- the ring --------------------------------------------------------------------------------

Row = tuple[str, str, str, Tokens]  # day, provider, session id, tokens


def _valid_row(row: object) -> Row | None:
    if type(row) is not list or len(row) != 7:
        return None
    day, prov, sid = row[0], row[1], row[2]
    if not (_valid_day(day) is not None and type(prov) is str and _NAME.fullmatch(prov)
            and type(sid) is str and _ID.fullmatch(sid)):
        return None
    n = row[3:]
    if any(type(x) is not int or not 0 <= x <= MAX_SUM for x in n):
        return None
    return day, prov, sid, (n[0], n[1], n[2], n[3])


@dataclass(frozen=True)
class UsageData:
    rows: tuple[Row, ...] = ()
    # (provider, session id) pairs whose transcript had more distinct message ids than MAX_KEYS: the
    # figure is inexact (it can read high, never low)
    capped: frozenset[tuple[str, str]] = frozenset()
    # (provider, session id, highest running total already accounted) for providers that report a
    # running total (Codex); a rise is only counted above this
    high: tuple[tuple[str, str, Tokens], ...] = ()


def _valid_mark(item: object) -> tuple[str, str] | None:
    """A marker as (provider, session id). The old shape, a bare id, means provider claude."""
    if type(item) is str:
        item = [PROVIDER_CLAUDE, item]
    if type(item) is not list or len(item) != 2:
        return None
    prov, sid = item
    if type(prov) is str and _NAME.fullmatch(prov) and type(sid) is str and _ID.fullmatch(sid):
        return prov, sid
    return None


def _valid_high(item: object) -> tuple[str, str, Tokens] | None:
    if type(item) is not list or len(item) != 6:
        return None
    prov, sid, n = item[0], item[1], item[2:]
    if not (type(prov) is str and _NAME.fullmatch(prov) and type(sid) is str and _ID.fullmatch(sid)):
        return None
    if any(type(x) is not int or not 0 <= x <= MAX_TOKENS for x in n):
        return None
    return prov, sid, (n[0], n[1], n[2], n[3])


def read_usage(path: Path, now: object = None) -> UsageData:
    """Rows of the ring file; empty for a missing or unusable file. With a clock, rows outside the
    retention window (KEEP_DAYS back, one day ahead) are dropped too. Never raises."""
    try:
        data = _read_bytes(Path(path))
        if data is None:
            return UsageData()
        doc = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError, OSError):
        return UsageData()
    if type(doc) is not dict or doc.get("v") != VERSION or type(doc.get("rows")) is not list:
        return UsageData()
    rows = [r for r in map(_valid_row, doc["rows"][:MAX_ROWS * 2]) if r is not None]
    win = _window(now) if now is not None else None
    if win is not None:
        rows = [r for r in rows if win[0] <= r[0] <= win[1]]
    merged: dict[Key, Tokens] = {}
    for day, prov, sid, t in rows:  # one row per (day, provider, session): the larger value wins
        k = (day, prov, sid)
        merged[k] = _max(merged[k], t) if k in merged else t
    out = tuple((d, p, s, t) for (d, p, s), t in merged.items())[:MAX_ROWS]
    live = {(p, s) for _d, p, s, _t in out}
    raw_capped = doc.get("capped")
    capped = frozenset(
        m for m in map(_valid_mark, raw_capped[:MAX_CAPPED] if type(raw_capped) is list else ())
        if m is not None and m in live
    )
    raw_high = doc.get("high")
    high: dict[tuple[str, str], Tokens] = {}
    for item in raw_high[:MAX_HIGH * 2] if type(raw_high) is list else ():
        h = _valid_high(item)
        if h is not None:
            k = (h[0], h[1])
            high[k] = _max(high[k], h[2]) if k in high else h[2]
    keep = tuple((p, s, t) for (p, s), t in high.items())[-MAX_HIGH:]
    return UsageData(out, capped, keep)


def usage_path(snapshot_path: Path) -> Path:
    return Path(snapshot_path).with_name(USAGE_NAME)


Key = tuple[str, str, str]  # day, provider, session id


def _encode(
    rows: dict[Key, Tokens],
    capped: set[tuple[str, str]] | frozenset[tuple[str, str]] = frozenset(),
    high: dict[tuple[str, str], Tokens] | None = None,
) -> bytes:
    out = [[d, p, s, *t] for (d, p, s), t in sorted(rows.items())]
    live = [list(m) for m in sorted({(p, s) for _d, p, s in rows} & set(capped))[:MAX_CAPPED]]
    doc: dict[str, object] = {"v": VERSION, "rows": out}
    if live:
        doc["capped"] = live
    if high:
        doc["high"] = [[p, s, *t] for (p, s), t in list(high.items())[-MAX_HIGH:]]
    return json.dumps(doc, separators=(",", ":"), allow_nan=False).encode()


class UsageMeter:
    """Reads transcripts under a budget and keeps the day ring. One per collector."""

    def __init__(self, path: Path, policy: UsagePolicy) -> None:
        self._path = Path(path)
        self._policy = policy
        self._files: OrderedDict[str, _File] = OrderedDict()
        self._rows: dict[Key, Tokens] | None = None
        self._capped: set[tuple[str, str]] = set()
        self._dirty = False
        self._last_write: float | None = None  # monotonic clock; None = never written
        self._seq = 0
        self._warned = False
        # (provider, session id) -> the highest running total already accounted (Codex), oldest
        # first; persisted in the ring file, so a restart adds only growth above it.
        self._high: OrderedDict[tuple[str, str], Tokens] = OrderedDict()

    def data(self) -> UsageData:
        rows = self._rows or {}
        return UsageData(tuple((d, p, s, t) for (d, p, s), t in rows.items()), frozenset(self._capped))

    def scan(self, provider: str, projects: Path, session_ids: Iterable[object], now: float) -> None:
        """One tick. Never raises."""
        try:
            self._scan(provider, Path(projects), session_ids, now)
        except Exception as exc:  # noqa: BLE001 - optional feature; class name only, never a value
            if not self._warned:
                self._warned = True
                _log.warning("usage: scan skipped (%s)", type(exc).__name__)

    def _scan(self, provider: str, projects: Path, session_ids: Iterable[object], now: float) -> None:
        pol = self._policy
        today = _day_of(now)
        if not pol.enabled or today is None or _NAME.fullmatch(provider) is None:
            return
        rows = self._load(now)
        sids: list[str] = []
        for s in session_ids:
            if type(s) is str and _ID.fullmatch(s) and s not in sids:
                sids.append(s)
            if len(sids) >= MAX_SESSIONS:
                break
        self._seq += 1
        sids.sort(key=lambda s: self._files[s].tick if s in self._files else -1)
        budget, files_left = pol.max_bytes_per_tick, pol.max_files_per_tick
        deadline = _mono() + TICK_DEADLINE_S
        window = _window(now)
        for sid in sids:
            if files_left <= 0 or budget < 1 or _mono() >= deadline:
                break
            files_left -= 1  # a lookup that finds nothing costs the same as a read
            st = self._files.setdefault(sid, _File())
            self._files.move_to_end(sid)
            while len(self._files) > MAX_FILES_CACHED:
                self._files.popitem(last=False)
            st.tick = self._seq  # tried: a missing session goes to the back of the line too
            chain = _tr._locate_cached(sid, projects, now)
            if chain is None:
                continue
            try:
                used, changed = _advance(st, chain, budget, window)
            finally:
                chain.close()
            budget -= used
            mark = (provider, sid)
            if st.reset:  # the marker belongs to the file generation that earned it
                st.reset = False
                if mark in self._capped:
                    # The retained rows were derived from the inexact generation: drop them with
                    # the marker, so no inflated figure outlives the file that produced it.
                    for key in [k for k in rows if k[1] == provider and k[2] == sid]:
                        del rows[key]
                    self._capped.discard(mark)
                    self._dirty = True
            if st.capped and mark not in self._capped:
                self._capped.add(mark)
                self._dirty = True
            if changed:
                for day, t in st.days.items():
                    key = (day, provider, sid)
                    old = rows.get(key, _ZERO)
                    new = _max(old, t)
                    if new != old:
                        rows[key] = new
                        self._dirty = True
        self._finish(rows, now)

    def _load(self, now: float) -> dict[Key, Tokens]:
        if self._rows is None:
            ring = read_usage(self._path, now)
            self._rows = {(d, p, s): t for d, p, s, t in ring.rows}
            self._capped = set(ring.capped)
            self._high = OrderedDict(((p, s), t) for p, s, t in ring.high)
        return self._rows

    def _finish(self, rows: dict[Key, Tokens], now: float) -> None:
        self._trim(rows, now, self._capped)
        mono = _mono()  # the throttle never reads the wall clock, which can step either way
        last = self._last_write
        if self._dirty and (last is None or mono < last or mono - last >= WRITE_INTERVAL_S):
            self._last_write = mono  # a failing write is throttled like a good one
            self._flush(rows, now)

    def record(self, provider: str, totals: Iterable[object], now: float) -> None:
        """One tick for a provider that reports a running total per session (Codex): each item is
        (session id, (input, output, cache read, cache creation)). Counts only. The first total
        seen for a session is a baseline and counts for nothing; a day's row is the rise since the
        total first seen that day (or since the baseline), and a row only ever grows (a total that
        goes down is not believed). Never raises."""
        try:
            self._record(provider, totals, now)
        except Exception as exc:  # noqa: BLE001 - optional feature; class name only, never a value
            if not self._warned:
                self._warned = True
                _log.warning("usage: record skipped (%s)", type(exc).__name__)

    def _record(self, provider: str, totals: Iterable[object], now: float) -> None:
        pol = self._policy
        today = _day_of(now)
        if not pol.enabled or today is None or _NAME.fullmatch(provider) is None:
            return
        rows = self._load(now)
        for n, item in enumerate(totals):
            if n >= MAX_SESSIONS:
                break
            if type(item) is not tuple or len(item) != 2:
                continue
            sid, tok = item
            if type(sid) is not str or _ID.fullmatch(sid) is None:
                continue
            if type(tok) is not tuple or len(tok) != 4 or any(
                type(v) is not int or not 0 <= v <= MAX_TOKENS for v in tok
            ):
                continue
            key = (provider, sid)
            seen = self._high.pop(key, None)
            # The first total seen is a baseline: a session's lifetime total is not today's usage,
            # only growth above what was already accounted is. (Tokens spent before this process
            # first saw it are lost, never invented.) The high-water is kept in the ring file, so a
            # restart that first sees a lower total (an older duplicate rollout) and later the old
            # total again adds nothing for the return.
            top = tok if seen is None else _max(seen, tok)
            self._high[key] = top  # re-inserted: most recently seen goes last
            while len(self._high) > MAX_HIGH:
                self._high.popitem(last=False)
            if seen is None or top != seen:
                self._dirty = True
            if seen is None:
                continue
            rkey = (today, provider, sid)
            prev = rows.get(rkey, _ZERO)
            new = _add(prev, _sub(top, seen))
            if new != prev:
                rows[rkey] = new
        self._finish(rows, now)

    @staticmethod
    def _trim(rows: dict[Key, Tokens], now: float, capped: set[tuple[str, str]] | None = None) -> None:
        win = _window(now)
        if win is not None:  # both bounds: an old row and a row dated ahead of the clock go
            for key in [k for k in rows if not win[0] <= k[0] <= win[1]]:
                del rows[key]
        if len(rows) > MAX_ROWS:
            for key in sorted(rows)[: len(rows) - MAX_ROWS]:
                del rows[key]
        if capped:  # a marker without a live row would be inherited by a reused session id
            capped.intersection_update({(p, s) for _d, p, s in rows})

    def _flush(self, rows: dict[Key, Tokens], now: float) -> None:
        try:
            payload = _encode(rows, self._capped, self._high)
            while len(payload) > MAX_BYTES and rows:
                for key in sorted(rows)[: max(1, len(rows) // 10)]:
                    del rows[key]
                payload = _encode(rows, self._capped, self._high)
            _write(self._path, payload)
            self._dirty = False
        except _ParentRefused:
            if not self._warned:
                self._warned = True
                _log.warning("usage: directory is not private to this user, not written")
        except (OSError, ValueError, TypeError, OverflowError, NotImplementedError):
            _log.warning("usage: write skipped (%d)", 1)


# -- the view --------------------------------------------------------------------------------


@dataclass
class UsageLine:
    label: str
    text: str
    level: str  # "" (no cap set), "ok", "warn" or "crit"


def _level(n: int, cap: int, warn: float) -> tuple[str, float | None]:
    if cap <= 0:
        return "", None
    pct = n * 100.0 / cap
    if not math.isfinite(pct):
        return "", None
    return ("crit" if pct >= 100 else "warn" if pct >= warn else "ok"), pct


def _cost(t: Tokens, prices: Prices | None) -> str:
    if prices is None:
        return ""
    total = sum(float(n) * p for n, p in zip(t, prices, strict=True)) / 1e6
    return f" est ${total:,.2f}" if math.isfinite(total) and total < 1e12 else ""


def _text(t: Tokens, cap: int, pct: float | None, prices: Prices | None, capped: bool = False) -> str:
    text = (
        f"{_tok(counted(t))} tok (in {_tok(t[0])}, out {_tok(t[1])}, "
        f"cache read {_tok(t[2])}, cache new {_tok(t[3])})"
    )
    if pct is not None:
        text += f" {pct:.0f}% of {_tok(cap)} cap"
    if capped:
        text += " [inexact: id limit reached, may count high]"
    return sanitize_text(text + _cost(t, prices), 160)


def build_usage(
    data: UsageData | None, policy: UsagePolicy, sessions: Iterable[tuple[object, object]], now: float
) -> tuple[list[UsageLine], list[AttentionItem]]:
    """USAGE lines and attention items. Both empty when there is no data. Never raises."""
    try:
        return _build_usage(data, policy, sessions, now)
    except Exception:  # noqa: BLE001 - optional block; nothing may escape or be partial
        return [], []


def _build_usage(
    data: UsageData | None, policy: UsagePolicy, sessions: Iterable[tuple[object, object]], now: float
) -> tuple[list[UsageLine], list[AttentionItem]]:
    today = _day_of(now)
    if data is None or not data.rows or not policy.enabled or today is None:
        return [], []
    warn = policy.cap_warn_pct
    day_tot: dict[str, Tokens] = {}
    day_capped: set[str] = set()  # providers with an inexact session that contributes today
    sessions = list(sessions)
    sess_tot: dict[tuple[str, str], Tokens] = {}
    for day, prov, sid, t in data.rows:
        if day == today:
            day_tot[prov] = _add(day_tot.get(prov, _ZERO), t)
            if (prov, sid) in data.capped:
                day_capped.add(prov)
        sess_tot[(prov, sid)] = _add(sess_tot.get((prov, sid), _ZERO), t)
    lines: list[UsageLine] = []
    attn: list[AttentionItem] = []

    def note(level: str, what: str, t: Tokens, cap: int, pct: float | None) -> None:
        if level in ("warn", "crit") and pct is not None:
            msg = f"usage {what} {pct:.0f}% of cap ({_tok(counted(t))}/{_tok(cap)} tok)"
            attn.append(AttentionItem(SEV_CRIT if level == "crit" else SEV_WARN, "usage",
                                      sanitize_text(msg, 120)))

    for prov in sorted(day_tot)[:MAX_PROVIDERS]:
        cap = policy.cap(prov)
        level, pct = _level(counted(day_tot[prov]), cap.day_cap, warn)
        lines.append(UsageLine(sanitize_text(f"{prov} today", 40),
                               _text(day_tot[prov], cap.day_cap, pct, cap.prices,
                                     prov in day_capped), level))
        note(level, f"{sanitize_text(prov, 32)} today", day_tot[prov], cap.day_cap, pct)
    picked: list[tuple[int, int, str, UsageLine]] = []
    seen: set[str] = set()
    for n, (sid, name) in enumerate(sessions):
        if n >= MAX_SESSIONS:
            break
        if type(sid) is not str or sid in seen:
            continue
        seen.add(sid)
        label = sanitize_text(name if type(name) is str and name else sid[:8], 24) or sid[:8]
        for (prov, rsid), t in sess_tot.items():
            if rsid != sid:
                continue
            cap = policy.cap(prov)
            level, pct = _level(counted(t), cap.session_cap, warn)
            note(level, f"session {label}", t, cap.session_cap, pct)
            line = UsageLine(sanitize_text(f"session {label}", 40),
                             _text(t, cap.session_cap, pct, cap.prices, (prov, sid) in data.capped), level)
            picked.append(({"crit": 0, "warn": 1}.get(level, 2), -counted(t), label, line))
    picked.sort(key=lambda p: p[:3])
    lines.extend(p[3] for p in picked[:MAX_SESSION_LINES])
    # Reaching the id limit is itself critical, with or without a cap: one line per (provider,
    # session), however many day and session lines carry the marker.
    names: dict[str, str] = {}
    for sid, name in sessions[:MAX_SESSIONS]:
        if type(sid) is str and sid not in names:
            names[sid] = sanitize_text(name if type(name) is str and name else sid[:8], 24) or sid[:8]
    for prov, sid in sorted(m for m in data.capped if m in sess_tot)[:MAX_LIMIT_ITEMS]:
        msg = f"usage {sanitize_text(prov, 32)} session {names.get(sid, sid[:8])} id limit reached, totals inexact"
        attn.append(AttentionItem(SEV_CRIT, "usage", sanitize_text(msg, 120)))
    return lines, attn
