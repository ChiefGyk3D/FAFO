"""JSONL call ledger: entries today, newest entry age, and calls in flight.

Off by default. `ledger_path` is required when the source is enabled and has no default. The file
is one JSON object per line. Only these keys are ever read from a row: type, call_id, ts and job.
Every other key is ignored, so prompt text in a row cannot reach the output.

Row rules. `ts` is an ISO-style timestamp string (naive values are local time). A row whose ts
does not parse, or lies more than SKEW_S seconds in the future, is invalid. `type` is "call_start"
or "call_end" for in-flight matching; other types still count when their ts is valid. A start or
end row needs a call_id of 1 to 128 characters, or it is invalid. `job` is shown cleaned and capped
at MAX_JOB characters, and masked for credentials.

Bounds. The last MAX_TAIL_LINES lines are read, from at most MAX_TAIL_BYTES at the end of the file.
A line longer than MAX_LINE bytes is invalid and is never parsed. Nothing read is logged.

File handling. A missing file means nothing is recorded (status ok, zero counts). A file that is a
symlink, not a regular file, not owned by this user, or world writable is refused (group write
is accepted only when the checks listed in filemodes pass: a private group and no extended ACL,
Linux only; `strict_file_modes = true` refuses any group-writable file): the source reports
absent with no ledger. The file is opened no-follow and judged on the descriptor.
"""

from __future__ import annotations

import json
import math
import os
import stat
from datetime import datetime

from fafo.filemodes import write_mode_reason
from fafo.model import InflightCall, LedgerSummary
from fafo.redact import masked_text
from fafo.source import Ctx, SourceResult

MAX_TAIL_LINES = 2000
MAX_TAIL_BYTES = 1024 * 1024
MAX_LINE = 4096
MAX_JOB = 40
MAX_CALL_ID = 128
MAX_TS = 64
MAX_INFLIGHT = 32
SKEW_S = 60.0
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_START, _END = "call_start", "call_end"


def _refuse_nan(_name: str):
    raise ValueError("non-finite number")


def _epoch(value: object) -> float | None:
    """Epoch seconds of an ISO-style string, or None when it does not parse."""
    if type(value) is not str or not value or len(value) > MAX_TS:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.astimezone()  # naive means local time
        ts = dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return ts if math.isfinite(ts) else None


def _call_id(value: object) -> str | None:
    if type(value) is not str or not 1 <= len(value) <= MAX_CALL_ID:
        return None
    return value


class Refused(OSError):
    """A refused ledger; `reason` is one fixed word, never a name, path or id."""

    def __init__(self, reason: str) -> None:
        super().__init__("refused")
        self.reason = reason


def _open_ledger(path: str, strict: bool = False) -> int | None:
    """Descriptor of a regular file owned by this user and not world writable; None when missing.
    Group write is accepted only when the checks listed in filemodes pass (a private group, no
    extended ACL, Linux only); `strict_file_modes` (the `strict` argument) refuses any group
    write. Raises Refused (a fixed reason word) for a symlink, a directory, a bad owner or mode,
    or a group check that fails."""
    try:
        fd = os.open(path, _OPEN_FLAGS)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("type")
        if st.st_uid != os.geteuid():
            raise Refused("owner")
        reason = write_mode_reason(st, strict, fd=fd)
        if reason is not None:
            raise Refused(reason)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _tail(fd: int) -> list[bytes]:
    """The last MAX_TAIL_LINES lines of at most MAX_TAIL_BYTES bytes at the end of the file."""
    size = os.fstat(fd).st_size
    start = max(0, size - MAX_TAIL_BYTES)
    os.lseek(fd, start, os.SEEK_SET)
    chunks: list[bytes] = []
    want = size - start
    while want > 0:
        chunk = os.read(fd, min(want, 65536))
        if not chunk:
            break
        chunks.append(chunk)
        want -= len(chunk)
    data = b"".join(chunks)
    if start > 0:
        data = data.partition(b"\n")[2]  # the first line may be cut mid-way
    return data.splitlines()[-MAX_TAIL_LINES:]


def _row(raw: bytes) -> dict | None:
    """The row as a dict, or None when it is too long, not UTF-8, not JSON, or not an object."""
    if len(raw) > MAX_LINE:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_refuse_nan)
    except (ValueError, RecursionError):
        return None
    return doc if type(doc) is dict else None


class LedgerSource:
    name = "ledger"

    def __init__(self, ledger_path: str, strict_file_modes: bool = False) -> None:
        self.ledger_path = ledger_path
        self.strict_file_modes = strict_file_modes

    def collect(self, ctx: Ctx) -> SourceResult:
        now = ctx.clock()
        try:
            fd = _open_ledger(self.ledger_path, self.strict_file_modes)
        except OSError as exc:
            reason = exc.reason if isinstance(exc, Refused) else "open"
            ctx.log.warning("ledger: refused (%s)", reason)
            return SourceResult(status="absent")
        if fd is None:
            return SourceResult(ledger=LedgerSummary())
        try:
            lines = _tail(fd)
        except OSError:
            return SourceResult(status="absent")
        finally:
            os.close(fd)
        return SourceResult(ledger=_summarize(lines, now))


def _summarize(lines: list[bytes], now: float) -> LedgerSummary:
    today = datetime.fromtimestamp(now).astimezone().date()
    ended: set[str] = set()
    starts: dict[str, tuple[float, str]] = {}
    entries = 0
    newest: float | None = None
    invalid = 0
    for raw in lines:
        doc = _row(raw)
        if doc is None:
            invalid += 1
            continue
        ts = _epoch(doc.get("ts"))
        if ts is None or ts > now + SKEW_S:
            invalid += 1
            continue
        kind = doc.get("type")
        if type(kind) is not str:
            invalid += 1
            continue
        call = None
        if kind in (_START, _END):
            call = _call_id(doc.get("call_id"))
            if call is None:
                invalid += 1  # a malformed call row counts nowhere, not even as an entry
                continue
        if newest is None or ts > newest:
            newest = ts  # rows up to SKEW_S ahead are valid, so they set the newest too
        if datetime.fromtimestamp(ts).astimezone().date() == today:
            entries += 1
        if kind == _END:
            ended.add(call)
        elif kind == _START and datetime.fromtimestamp(ts).astimezone().date() == today:
            job = doc.get("job")
            starts[call] = (ts, masked_text(job, MAX_JOB, MAX_LINE) if type(job) is str else "")
    open_calls = [(ts, job) for call, (ts, job) in starts.items() if call not in ended]
    open_calls.sort(key=lambda t: t[0])
    inflight = [
        InflightCall(job=job, age=max(0.0, now - ts)) for ts, job in open_calls[:MAX_INFLIGHT]
    ]
    return LedgerSummary(
        entries_today=entries,
        newest_age=max(0.0, now - newest) if newest is not None else None,
        in_flight=len(open_calls),
        inflight=inflight,
        invalid=invalid,
    )
