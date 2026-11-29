"""Local model lease state: leases in flight per model, plus the tool's admit and busy counters.

Off by default. `state_path` is required when the source is enabled and has no default. The file
is a JSON object written by a local model tool that rations calls with leases. Only these keys
are ever read: `counters` (the integers admit, busy, retry and eviction) and `leases` (a list of
objects; per lease only `pid`, `expires` and `model`). Every other key is ignored. The file also
holds a key of prompt hashes. It is never looked up, stored or shown. The document is parsed as
a whole (the JSON parser has no way to skip a key), and everything but the two sections above is
dropped at once, before any value is examined.

Lease rules. A lease counts as in flight when `pid` is an int from 1 to 2**31-1 (not a bool),
`expires` is a finite number greater than the collection time, and `model` is a string of at most
MAX_MODEL_RAW characters that is not empty after cleaning. No process is looked at or signalled:
the check is on the numbers only. An expired lease is not in flight and not invalid. A row that is
not an object, misses a key, or has a wrong type is invalid and counted in `invalid`. Model names
are credential-masked and cut to MAX_MODEL characters; the busiest MAX_MODELS are kept and the
rest are counted. At most MAX_LEASES rows are examined; the rest are counted as invalid.

Counters. A missing counter reads as 0. A negative, non-int, bool or over-wide value reads as 0
and counts in `invalid`.

Bounds. At most MAX_BYTES are read; a larger file is refused. An integer wider than 63 bits never aborts the parse: it becomes a marker that is invalid where a
value is read and ignored elsewhere. Scalars read are checked with the iterative helpers in
fafo.jsonsafe. Nothing read is logged.

File handling. A missing file is absent. A file that is a symlink, not a regular file, not owned
by this user, or has any group or other permission bit is refused (absent). The file is opened
no-follow and non-blocking, and judged on the descriptor. `age` is the seconds since the file was
last written and `stale` is set when it exceeds `stale_after_s`; an idle tool writes rarely, so a
stale flag marks old data, not a fault.
"""

from __future__ import annotations

import json
import math
import os
import stat

from fafo.jsonsafe import check_finite
from fafo.model import LeaseSummary, ModelLeaseCount
from fafo.redact import masked_text
from fafo.source import Ctx, SourceResult

MAX_BYTES = 1024 * 1024
MAX_LEASES = 256
MAX_MODELS = 8
MAX_MODEL = 40
MAX_MODEL_RAW = 256
MAX_PID = 2**31 - 1
DEFAULT_STALE_AFTER_S = 600.0
COUNTERS = ("admit", "busy", "retry", "eviction")
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_INT_BITS = 63


def _refuse_nan(_name: str):
    raise ValueError("non-finite number")


_HUGE = object()  # stands for an integer too wide to be a plain value; never an int


def _parse_int(text: str):
    """Integer parse hook: a value past the 63-bit range (more than 19 digits) becomes the _HUGE
    sentinel, so a huge integer anywhere never aborts the parse (the interpreter limit on integer
    strings would). Where a value is read, the sentinel is an invalid type; elsewhere it is ignored."""
    if len(text) > 20:
        return _HUGE
    return int(text)


def _open_state(path: str) -> int | None:
    """Descriptor of a regular file owned by this user with no group or other bit; None when
    missing. Raises OSError when refused (a symlink, a directory, a bad owner or mode)."""
    try:
        fd = os.open(path, _OPEN_FLAGS)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) & 0o077
        ):
            raise OSError("refused")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read(fd: int) -> bytes:
    """The whole file, or OSError when it is longer than MAX_BYTES (never read past the cap)."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, min(65536, MAX_BYTES + 1 - total))
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > MAX_BYTES:
            raise OSError("too large")
        chunks.append(chunk)


def _plain_int(value: object) -> bool:
    return type(value) is int and value.bit_length() <= _INT_BITS


def _lease_model(row: object, now: float) -> str | None | bool:
    """The cleaned model name of a lease in flight; None when expired; False when invalid."""
    if type(row) is not dict:
        return False
    pid, expires, model = row.get("pid"), row.get("expires"), row.get("model")
    if type(pid) is not int or not 1 <= pid <= MAX_PID:
        return False
    if type(expires) not in (int, float):  # a bool is neither
        return False
    try:
        check_finite(expires)  # only the three fields used are checked; the rest of the row is ignored
    except ValueError:
        return False
    if type(model) is not str or not 1 <= len(model) <= MAX_MODEL_RAW:
        return False
    name = masked_text(model, MAX_MODEL, MAX_MODEL_RAW).strip()
    if not name:
        return False
    return name if expires > now else None


def _counter(value: object) -> int | None:
    return value if _plain_int(value) and value >= 0 else None


class LlmLeasesSource:
    name = "llm_leases"

    def __init__(self, state_path: str, stale_after_s: float = DEFAULT_STALE_AFTER_S) -> None:
        self.state_path = state_path
        self.stale_after_s = stale_after_s

    def collect(self, ctx: Ctx) -> SourceResult:
        now = ctx.clock()
        try:
            fd = _open_state(self.state_path)
        except OSError:
            ctx.log.warning("llm_leases: refused (not a regular file owned by this user with owner-only mode)")
            return SourceResult(status="absent")
        if fd is None:
            return SourceResult(status="absent")
        try:
            mtime = os.fstat(fd).st_mtime
            raw = _read(fd)
        except OSError:
            ctx.log.warning("llm_leases: unreadable or too large")
            return SourceResult(status="absent")
        finally:
            os.close(fd)
        try:
            doc = json.loads(raw.decode("utf-8"), parse_constant=_refuse_nan, parse_int=_parse_int)
        except (ValueError, RecursionError):
            ctx.log.warning("llm_leases: not a JSON document")
            return SourceResult(status="absent")
        del raw
        if type(doc) is not dict:
            return SourceResult(status="absent")
        counters, leases = doc.get("counters"), doc.get("leases")
        del doc  # nothing else in the document is looked at
        age = max(0.0, now - mtime) if math.isfinite(mtime) else None
        summary = _summarize(counters, leases, now)
        summary.age = age
        summary.stale = age is not None and age > self.stale_after_s
        return SourceResult(leases=summary)


def _summarize(counters: object, leases: object, now: float) -> LeaseSummary:
    invalid = 0
    values = dict.fromkeys(COUNTERS, 0)
    if type(counters) is dict:
        for key in COUNTERS:
            if key not in counters:
                continue
            got = _counter(counters[key])
            if got is None:
                invalid += 1
            else:
                values[key] = got
    else:
        invalid += 1
    by_model: dict[str, int] = {}
    in_flight = 0
    if type(leases) is list:
        for row in leases[:MAX_LEASES]:
            name = _lease_model(row, now)
            if name is False:
                invalid += 1
            elif name is not None:
                in_flight += 1
                by_model[name] = by_model.get(name, 0) + 1
        invalid += max(0, len(leases) - MAX_LEASES)
    else:
        invalid += 1
    ranked = sorted(by_model.items(), key=lambda kv: (-kv[1], kv[0]))
    return LeaseSummary(
        in_flight=in_flight,
        models=[ModelLeaseCount(model=m, count=n) for m, n in ranked[:MAX_MODELS]],
        models_hidden=max(0, len(ranked) - MAX_MODELS),
        invalid=invalid,
        **values,
    )
