"""A small bounded local history of quota samples, and the sparkline drawn from it.

The collector appends one sample per quota window, at most once per `history_interval_s`, to one
file beside the snapshot (quota_history.json). Each row is numbers and two short names only:

    [timestamp, provider, window, used percent, host load1 or null]

Never prompt text, paths or session data. The file holds no secret and is kept like the snapshot:
a regular file, owned by this user, mode 0600, never followed through a symlink, written to a temp
file in the same directory and renamed into place.

Bounds: at most `history_max_samples` rows and MAX_BYTES bytes; the oldest rows go first on every
write. A file that is oversized, not a regular owner-only file, unparsable or of another version
is discarded and rebuilt by the next write, and rows that fail validation are dropped one by one.
Nothing here raises into the caller: a failed read gives an empty history, a failed write is
counted in the log (a number, never a value) and skipped.

Clock: a sample dated after the current time (the clock stepped back) is dropped on write, so the
file never holds an order the clock contradicts.
"""

from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from .pace import WINDOW_SECONDS, PacePolicy, iter_windows
from .store import ensure_private_dir

_log = logging.getLogger(__name__)

HISTORY_NAME = "quota_history.json"
VERSION = 1
MAX_BYTES = 1024 * 1024
SPARK_SPAN_S = 86400.0
SPARK_BUCKETS = 12
SPARK_CHARS = "▁▂▃▄▅▆▇█"
SPARK_GAP = "·"
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,32}")
_MAX_LOAD = 1_000_000.0
_OPEN_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC

# (timestamp, provider, window, used percent, load1 or None)
Sample = tuple[float, str, str, float, float | None]


def _finite(v: object) -> float | None:
    """A finite float or None. Total: a huge int (OverflowError on conversion) is rejected."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        out = float(v)
    except (OverflowError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _row(row: object) -> Sample | None:
    if not isinstance(row, list) or len(row) != 5:
        return None
    ts, prov, win, used, load = row
    t, u = _finite(ts), _finite(used)
    if t is None or t <= 0 or u is None or not 0.0 <= u <= 100.0:
        return None
    if not (isinstance(prov, str) and _NAME.fullmatch(prov) and isinstance(win, str)
            and _NAME.fullmatch(win)):
        return None
    ld = None if load is None else _finite(load)
    if load is not None and (ld is None or not 0.0 <= ld <= _MAX_LOAD):
        return None
    return (t, prov, win, u, ld)


def _read_bytes(path: Path) -> bytes | None:
    """The file's bytes when it is a regular, owner-only file within the cap, else None."""
    try:
        fd = os.open(path, _OPEN_FLAGS)  # no-follow, non-blocking: a link or FIFO cannot hang us
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) & (stat.S_IRWXG | stat.S_IRWXO)
            or st.st_size > MAX_BYTES
        ):
            return None
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_BYTES:
            chunk = os.read(fd, min(65536, MAX_BYTES + 1 - total))
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            total += len(chunk)
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def _constant(name: str):
    raise ValueError("non-finite constant")


def load_samples(path: Path, max_rows: int) -> list[Sample]:
    """Valid rows, oldest first, at most max_rows (the newest). [] for any unusable file."""
    data = _read_bytes(Path(path))
    if data is None:
        return []
    try:
        doc = json.loads(data.decode("utf-8"), parse_constant=_constant)
    except (ValueError, RecursionError):  # includes decode and JSON errors
        return []
    if not isinstance(doc, dict) or doc.get("v") != VERSION or not isinstance(doc.get("samples"), list):
        return []
    rows = [r for r in map(_row, doc["samples"][-max(1, max_rows) * 2:]) if r is not None]
    rows.sort(key=lambda r: r[0])
    return rows[-max(1, max_rows):]


def _encode(rows: list[Sample]) -> bytes:
    out = [[round(t, 1), p, w, round(u, 1), None if ld is None else round(ld, 2)]
           for t, p, w, u, ld in rows]
    return json.dumps({"v": VERSION, "samples": out}, separators=(",", ":"), allow_nan=False).encode()


def _fit(rows: list[Sample]) -> bytes:
    payload = _encode(rows)
    while len(payload) > MAX_BYTES and rows:
        rows = rows[max(1, len(rows) // 10):]  # drop the oldest tenth and measure again
        payload = _encode(rows)
    return payload


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _euid() -> int:
    return os.geteuid()  # a seam for the tests


def _wall() -> float:
    return time.time()  # a seam for the tests


STALE_TMP_S = 3600.0
MAX_TMP_SCAN = 1000  # directory entries looked at per write
MAX_TMP_REMOVE = 8  # leftover temp files removed per write


class _ParentRefused(Exception):
    """The directory is not one this user alone controls. Carries no path."""


def _try_lease(fd: int) -> bool:
    """Take the writer lease on an open temp file without waiting. False when a live writer holds
    it (the kernel drops the lease when the holder dies, so a dead writer's file can be taken)."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _sweep_stale_tmp(dfd: int, name: str) -> None:
    """Remove leftover temp files of this ring (an abrupt death between create and rename). A
    candidate has the exact temp name pattern and is opened relative to the directory descriptor,
    never through a link and never blocking. It must be a regular file owned by this user, over
    STALE_TMP_S old, and its writer lease must be free (a live writer holds it, so age alone never
    makes a file sweepable). It is unlinked only when the name still points at the inode that was
    opened and leased. Bounded in entries scanned and removed."""
    pat = re.compile(rf"\.{re.escape(name)}\.\d{{1,10}}\.[0-9a-f]{{12}}\.tmp")
    cutoff = _wall() - STALE_TMP_S
    removed = 0
    # A fresh open also refreshes directory snapshots on overlay filesystems.
    scan_fd = os.open(".", _DIR_FLAGS, dir_fd=dfd)
    try:
        with os.scandir(scan_fd) as it:
            for n, entry in enumerate(it):
                if n >= MAX_TMP_SCAN or removed >= MAX_TMP_REMOVE:
                    break
                if not pat.fullmatch(entry.name):
                    continue
                try:
                    fd = os.open(
                        entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                        dir_fd=dfd,
                    )
                except OSError:
                    continue
                try:
                    st = os.fstat(fd)
                    if not (stat.S_ISREG(st.st_mode) and st.st_uid == _euid()
                            and st.st_mtime < cutoff):
                        continue
                    if not _try_lease(fd):
                        continue
                    cur = os.stat(entry.name, dir_fd=dfd, follow_symlinks=False)
                    if (cur.st_dev, cur.st_ino) != (st.st_dev, st.st_ino):
                        continue
                    os.unlink(entry.name, dir_fd=dfd)
                    removed += 1
                except OSError:
                    continue
                finally:
                    os.close(fd)
    finally:
        os.close(scan_fd)


def _write(path: Path, payload: bytes) -> None:
    """Write through one directory descriptor: the directory is opened once (no symlink as the last
    part), checked on that descriptor (owned by this user, no group or other write bit), and the
    temp file is created and renamed relative to it, so the check and the use cannot be separated."""
    ensure_private_dir(path.parent)
    try:
        dfd = os.open(path.parent, _DIR_FLAGS)
    except OSError:
        raise _ParentRefused from None
    tmp = f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    made = False
    try:
        st = os.fstat(dfd)
        if st.st_uid != _euid() or stat.S_IMODE(st.st_mode) & (stat.S_IWGRP | stat.S_IWOTH):
            raise _ParentRefused
        _sweep_stale_tmp(dfd, path.name)
        fd = os.open(
            tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            stat.S_IRUSR | stat.S_IWUSR, dir_fd=dfd,
        )
        made = True
        with os.fdopen(fd, "wb") as fh:
            if not _try_lease(fh.fileno()):  # the writer lease, held until the file is closed
                raise OSError("temp file lease unavailable")
            os.fchmod(fh.fileno(), stat.S_IRUSR | stat.S_IWUSR)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        made = False
    finally:
        if made:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
        os.close(dfd)


class HistoryRing:
    """Appends quota samples to the bounded file. One instance per collector."""

    def __init__(
        self, path: Path, policy: PacePolicy, clock: Callable[[], float] = time.time
    ) -> None:
        self._path = Path(path)
        self._policy = policy
        self._clock = clock
        self._last: float | None = None
        self._warned = False

    def record(self, quota: object, host: object) -> bool:
        """Write one sample per window when the interval has passed. True when a file was written.
        Never raises: everything runs inside one fail-closed boundary, logged without values."""
        try:
            return self._record(quota, host)
        except _ParentRefused:
            if not self._warned:
                self._warned = True
                _log.warning("quota history: directory is not private to this user, not written")
            return False
        except (OSError, ValueError, TypeError, OverflowError, ArithmeticError, RecursionError,
                KeyError, IndexError, AttributeError, NotImplementedError):  # no dir_fd support
            _log.warning("quota history: sample skipped (%d)", 1)
            return False
        except Exception as exc:  # noqa: BLE001 - the never-raises boundary; class name only, never BaseException
            _log.warning("quota history: sample skipped (%s)", type(exc).__name__)
            return False

    def _record(self, quota: object, host: object) -> bool:
        pol = self._policy
        if not pol.enabled:
            return False
        now = _finite(self._clock())
        if now is None or now <= 0:
            return False
        if self._last is not None and 0 <= now - self._last < pol.history_interval_s:
            return False
        rows = self._new_rows(quota, host, now)
        if not rows:
            return False
        self._last = now  # throttles a failing write the same as a good one
        keep = [s for s in load_samples(self._path, pol.history_max_samples) if s[0] <= now]
        if keep and now - keep[-1][0] < pol.history_interval_s:
            self._last = keep[-1][0]  # another run wrote lately (a restart): wait it out
            return False
        keep.extend(rows)
        keep = keep[-pol.history_max_samples:]
        _write(self._path, _fit(keep))
        return True

    @staticmethod
    def _new_rows(quota: object, host: object, now: float) -> list[Sample]:
        load = _finite(host.get("load1")) if isinstance(host, dict) else None
        if load is not None and not 0.0 <= load <= _MAX_LOAD:
            load = None
        out: list[Sample] = []
        for prov, win, used, _left, stale in iter_windows(quota):
            u = _finite(used)
            if stale or u is None or not (_NAME.fullmatch(prov) and _NAME.fullmatch(win)):
                continue
            out.append((now, prov, win, min(100.0, max(0.0, u)), load))
        return out


def sparks_from(samples: list[Sample], now: float) -> dict[str, str]:
    """provider -> a SPARK_BUCKETS character line of the last 24 hours of used percent, drawn from
    the provider's longest window (the weekly one when present). A provider with fewer than two
    samples in the span has no line. Empty buckets are SPARK_GAP. {} for a now that is not a finite
    number."""
    fnow = _finite(now)
    if fnow is None:
        return {}
    now = fnow
    start = now - SPARK_SPAN_S
    by: dict[tuple[str, str], list[tuple[float, float]]] = {}
    for t, prov, win, used, _ld in samples:
        if start <= t <= now:
            by.setdefault((prov, win), []).append((t, used))
    best: dict[str, tuple[str, list[tuple[float, float]]]] = {}
    for (prov, win), pts in sorted(by.items()):
        cur = best.get(prov)
        if cur is None or WINDOW_SECONDS.get(win, 0.0) > WINDOW_SECONDS.get(cur[0], 0.0):
            best[prov] = (win, pts)
    out: dict[str, str] = {}
    width = SPARK_SPAN_S / SPARK_BUCKETS
    for prov, (_win, pts) in best.items():
        if len(pts) < 2:
            continue
        cells = [SPARK_GAP] * SPARK_BUCKETS
        for t, used in sorted(pts):
            i = min(SPARK_BUCKETS - 1, int((t - start) / width))
            cells[i] = SPARK_CHARS[round(used / 100.0 * (len(SPARK_CHARS) - 1))]
        out[prov] = "".join(cells)
    return out


def read_sparks(path: Path, now: float, max_rows: int = 20000) -> Mapping[str, str]:
    """Sparklines from the history file; {} when it is missing or unusable. Never raises."""
    return sparks_from(load_samples(Path(path), max_rows), now)
