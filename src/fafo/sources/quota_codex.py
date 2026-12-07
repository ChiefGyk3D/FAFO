"""Codex quota source: the 5-hour and weekly rate-limit windows from the newest rollout file.

Codex records its rate limits inside its session rollout files, which are the owner's private
conversations. This module therefore reads as little as it can and keeps only numbers:

* The configured `codex_home` path itself may be a symlink: it is the user's own configuration
  and is resolved once. Everything below it is opened without following links: `sessions` and
  every directory and file under it are opened with no-follow descriptors.
* The newest rollout files (at most MAX_ROLLOUTS) are chosen from directory entry names and
  `lstat` data alone (no file is opened to compare). A symlink, a directory named like a rollout
  and any non-regular file is never a candidate.
* Files are opened one at a time, newest first, until one has a rate-limit record (descriptor,
  no-follow, non-blocking so a FIFO cannot hang it),
  checked with `fstat` (regular file, owned by the user) and read from its last 64 KB only,
  plus one byte before that window: the lookbehind that tells whether the window starts a line.
* Lines are parsed from the end backwards. A line is parsed only when it contains the literal
  `"rate_limits"` and is under the line cap and the nesting cap (checked by an iterative scan
  before any JSON parser sees it). Only the timestamp and, per window, `window_minutes`,
  `used_percent` and `resets_at` are taken; every other value is dropped at once.
* Nothing from the file is logged or stored except those numbers. Log lines carry fixed reason
  words only.

Quota shape: `SourceResult.quota["codex"]` is a flat dict of numbers:
`{"5h": pct, "5h_resets_in_s": s, "wk": pct, "wk_resets_in_s": s, "as_of": epoch, "stale": 0|1}`.
A reading older than `stale_after_s` keeps its original `as_of` and gets `stale` 1; it is never
dropped. When the file is missing or unreadable the result is status "absent" and no quota.
"""

from __future__ import annotations

import atexit
import json
import logging
import math
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from .. import __version__
from ..source import Ctx, SourceResult

NAME = "codex_quota"
QUOTA_KEY = "codex"
DEFAULT_STALE_AFTER_S = 1800.0
TAIL_BYTES = 64 * 1024  # the only part of the file that is read
MAX_LINE_BYTES = 256 * 1024
MAX_JSON_DEPTH = 12  # a real record nests about five levels
MAX_WALK_ENTRIES = 20000  # directory entries looked at per pass
MAX_WALK_DEPTH = 5  # sessions/YYYY/MM/DD/file is 4
MAX_ROLLOUTS = 32  # newest rollout files tried, newest first, until one has a rate-limit record
MAX_WINDOW_MINUTES = 60 * 24 * 366
MAX_RESETS_AHEAD_S = 400 * 86400
MAX_FUTURE_SKEW_S = 300.0  # a record stamped further ahead than this is not trusted
_ROLLOUT = re.compile(r"rollout-[A-Za-z0-9._-]{1,200}\.jsonl")
_DIGITS = re.compile(r"[0-9]{1,6}")
_TS = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
_MARK = b'"rate_limits"'
_O_DIR = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_DIR_FLAGS = os.O_RDONLY | _O_DIR | _O_NOFOLLOW | _O_CLOEXEC
_LABELS = {300: "5h", 10080: "wk"}


def _euid() -> int:
    return os.geteuid()


def _no_constant(name: str) -> object:
    raise ValueError("constant")


def _too_deep(line: bytes) -> bool:
    """True when brackets nest deeper than MAX_JSON_DEPTH. Iterative; strings are skipped."""
    depth = 0
    in_str = False
    esc = False
    for b in line:
        if in_str:
            if esc:
                esc = False
            elif b == 0x5C:  # backslash
                esc = True
            elif b == 0x22:  # quote
                in_str = False
        elif b == 0x22:
            in_str = True
        elif b in (0x7B, 0x5B):  # { [
            depth += 1
            if depth > MAX_JSON_DEPTH:
                return True
        elif b in (0x7D, 0x5D):  # } ]
            depth -= 1
    return False


def _num(v: object) -> float | None:
    """A finite int or float (never a bool, never a huge int), else None."""
    if type(v) is int:
        return float(v) if -(2**53) < v < 2**53 else None
    if type(v) is float and math.isfinite(v):
        return v
    return None


def _window(w: object, now: float) -> tuple[str, float, float | None] | None:
    """(label, percent 0..100, resets_in_s or None) from one window object, else None."""
    if type(w) is not dict:
        return None
    mins = w.get("window_minutes")
    used = _num(w.get("used_percent"))
    if type(mins) is not int or not 0 < mins <= MAX_WINDOW_MINUTES or used is None:
        return None
    pct = min(100.0, max(0.0, used))
    left = None
    at = _num(w.get("resets_at"))
    if at is not None and 0 < at - now <= MAX_RESETS_AHEAD_S:
        left = float(int(at - now))
    return _LABELS.get(mins, f"{mins}m"), pct, left


def _stamp(v: object) -> float | None:
    if type(v) is not str or len(v) > 40 or _TS.fullmatch(v) is None:
        return None
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    ts = dt.timestamp()
    return ts if math.isfinite(ts) and ts > 0 else None


def parse_tail(data: bytes, now: float, *, partial_first: bool) -> tuple[float | None, dict] | None:
    """The newest usable rate-limit record in `data`: (record time or None, {label: (pct, left)}).

    Walks lines from the end. `partial_first`: the first line may start mid-line, so it is
    skipped. Returns None when no line carries a usable window. Never raises.
    """
    lines = data.split(b"\n")
    if partial_first and lines:
        lines = lines[1:]
    for raw in reversed(lines):
        if _MARK not in raw or len(raw) > MAX_LINE_BYTES or _too_deep(raw):
            continue
        try:
            doc = json.loads(raw, parse_constant=_no_constant)
        except (ValueError, RecursionError):
            continue
        found = _extract(doc, now)
        if found is not None:
            return found
    return None


def _extract(doc: object, now: float) -> tuple[float | None, dict] | None:
    if type(doc) is not dict:
        return None
    payload = doc.get("payload")
    if type(payload) is not dict:
        return None
    limits = payload.get("rate_limits")
    if type(limits) is not dict:
        return None
    wins: dict[str, tuple[float, float | None]] = {}
    for key in ("primary", "secondary"):
        got = _window(limits.get(key), now)
        if got is not None:
            wins[got[0]] = (got[1], got[2])
    if not wins:
        return None
    return _stamp(doc.get("timestamp")), wins


def _walk_newest(root_fd: int, limit: int = MAX_ROLLOUTS) -> list[tuple[tuple[str, ...], str]]:
    """Up to `limit` (directory names below root, file name) of the newest regular rollout files,
    newest first, by lstat only, in one walk bounded by MAX_WALK_ENTRIES.

    Directories are entered through descriptors with no-follow and every descriptor opened here
    is closed before returning. No rollout file is opened.
    """
    best: list[tuple[int, tuple[str, ...], str]] = []  # (mtime_ns, rel, name), newest first
    budget = MAX_WALK_ENTRIES
    # (fd, names below root, owned): the root descriptor belongs to the caller.
    stack: list[tuple[int, tuple[str, ...], bool]] = [(root_fd, (), False)]
    try:
        while stack:
            fd, rel, owned = stack.pop()
            try:
                with os.scandir(fd) as it:
                    for entry in it:
                        budget -= 1
                        if budget < 0:
                            break
                        name = entry.name
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            if len(rel) + 1 >= MAX_WALK_DEPTH or _DIGITS.fullmatch(name) is None:
                                continue
                            try:
                                sub = os.open(name, _DIR_FLAGS, dir_fd=fd)
                            except OSError:
                                continue
                            stack.append((sub, (*rel, name), True))
                        elif (
                            stat.S_ISREG(st.st_mode)
                            and _ROLLOUT.fullmatch(name) is not None
                            and (len(best) < limit or st.st_mtime_ns > best[-1][0])
                        ):
                            best.append((st.st_mtime_ns, rel, name))
                            best.sort(key=lambda c: c[0], reverse=True)
                            del best[limit:]
            except OSError:
                pass
            finally:
                if owned:
                    _close(fd)
            if budget < 0:
                break
    finally:
        for fd, _rel, owned in stack:
            if owned:
                _close(fd)
    return [(rel, name) for _mt, rel, name in best]


def _close(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def _open_dir_chain(root_fd: int, rel: tuple[str, ...]) -> int | None:
    """Reopen the directory below root, one no-follow step per name. Caller closes the result."""
    cur = os.dup(root_fd)
    for name in rel:
        try:
            nxt = os.open(name, _DIR_FLAGS, dir_fd=cur)
        except OSError:
            _close(cur)
            return None
        _close(cur)
        cur = nxt
    return cur


def _read_tail(dir_fd: int, name: str) -> tuple[bytes, bool, float] | None:
    """(last TAIL_BYTES bytes, started_mid_file, mtime) of one file, opened once, else None."""
    try:
        fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != _euid():
            return None
        # The read is the last TAIL_BYTES bytes plus exactly one byte before them. That byte is
        # the lookbehind: if it is a newline, the window starts a line and its first line is
        # whole, so it is kept; otherwise the first line is a fragment and is dropped. A whole
        # record longer than MAX_LINE_BYTES therefore cannot pass as a short first line.
        size = st.st_size
        start = max(0, size - TAIL_BYTES - 1)
        want = size - start
        buf = bytearray()
        while len(buf) < want:
            chunk = os.pread(fd, want - len(buf), start + len(buf))
            if not chunk:
                break
            buf += chunk
        if start == 0 or not buf:
            return bytes(buf), False, st.st_mtime
        return bytes(buf[1:]), buf[:1] != b"\n", st.st_mtime
    except OSError:
        return None
    finally:
        _close(fd)


def _unique(pairs):
    result = {}
    seen = set()
    for key, value in pairs:
        if key in seen:
            raise ValueError("duplicate key")
        seen.add(key)
        if key != "accountId":
            result[key] = value
    return result


def _resolve_executable(name, env):
    """Resolve once; replacement by the same file owner between check and exec is accepted."""
    if not isinstance(name, str) or not name or ("/" in name and not os.path.isabs(name)):
        return None
    candidate = name if os.path.isabs(name) else shutil.which(name, path=env.get("PATH", os.defpath))
    if not candidate:
        return None
    try:
        path = Path(candidate).resolve(strict=True)
        info = path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, _euid())
                or info.st_mode & 0o022 or not os.access(path, os.X_OK)):
            return None
        for parent in path.parents:
            info = parent.stat()
            if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
                return None
        return str(path)
    except OSError:
        return None


_reaper_lock = threading.Lock()
_reaper_children = set()
_reaper_failures = {}
_REAPER_DIAGNOSTIC_FAILURES = 3
_reaper_wake = threading.Event()
_reaper_thread = None
_REAPER_LIMIT = 16
_child_slots = threading.BoundedSemaphore(_REAPER_LIMIT)
_reserved_children = set()


def _release_child(child):
    if child in _reserved_children:
        _reserved_children.remove(child)
        _child_slots.release()


def _start_reaper_locked():
    global _reaper_thread
    try:
        _reaper_thread = threading.Thread(target=_reap_children, daemon=True)
        _reaper_thread.start()
        return True
    except Exception:  # noqa: BLE001 - retain children and reservations for retry
        _reaper_thread = None
        logging.getLogger(__name__).warning("codex_quota: reaper-unavailable")
        return False


def _reap_children():
    global _reaper_thread
    try:
        while True:
            _reaper_wake.wait(0.05)
            _reaper_wake.clear()
            with _reaper_lock:
                for child in tuple(_reaper_children):
                    try:
                        finished = child.poll() is not None
                    except Exception:  # noqa: BLE001 - retry without assuming the child was reaped
                        failures = _reaper_failures.get(child, 0) + 1
                        _reaper_failures[child] = failures
                        if failures == _REAPER_DIAGNOSTIC_FAILURES:
                            logging.getLogger(__name__).warning("codex_quota: reaper-poll-failed")
                        finished = False
                    if finished:
                        _reaper_children.discard(child)
                        _reaper_failures.pop(child, None)
                        _release_child(child)
                if not _reaper_children:
                    _reaper_thread = None
                    return
    finally:
        with _reaper_lock:
            if _reaper_thread is threading.current_thread():
                _reaper_thread = None
                if _reaper_children:
                    _start_reaper_locked()


def _handoff_child(child):
    with _reaper_lock:
        if child not in _reaper_children and len(_reaper_children) >= _REAPER_LIMIT:
            logging.getLogger(__name__).warning("codex_quota: reaper-saturated")
            return False
        _reaper_children.add(child)
        if _reaper_thread is None and not _start_reaper_locked():
            return False
    _reaper_wake.set()
    return True


def _cleanup_child(child):
    """Bound process group teardown and hand an unreaped child to a daemon."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(child.pid, sig)
        except Exception:  # noqa: BLE001, S110 - teardown must still hand off the child
            pass
        try:
            child.wait(timeout=0.5 if sig == signal.SIGTERM else 0.1)
        except Exception:  # noqa: BLE001, S112 - retry or hand off on any wait failure
            continue
        # Signal the group again even if the leader exited; descendants may remain.
    try:
        child.wait(timeout=0.1)
    except Exception:  # noqa: BLE001 - an exception does not prove the child was reaped
        _handoff_child(child)
    else:
        with _reaper_lock:
            _reaper_children.discard(child)
            _release_child(child)
    for pipe in (child.stdin, child.stdout):
        if pipe:
            try:
                pipe.close()
            except Exception:  # noqa: BLE001, S110 - continue closing other pipes
                pass


_spawn_gate = threading.Lock()
_spawn_generation = 0
_spawn_current = None
_spawn_abandoned = 0
_spawn_cooldown_until = 0.0
_SPAWN_COOLDOWN = 600.0
_SPAWN_LIMIT = 3


def _spawn_status(backoff=0):
    """Expire a stuck generation and report whether the abandoned-thread cap is full."""
    global _spawn_current, _spawn_abandoned, _spawn_cooldown_until
    with _spawn_gate:
        now = time.monotonic()
        if _spawn_current is not None and now >= _spawn_current["expires"]:
            _spawn_current["expired"] = True
            _spawn_abandoned += 1
            _spawn_current = None
            _spawn_cooldown_until = now + max(_SPAWN_COOLDOWN, backoff)
        return _spawn_abandoned >= _SPAWN_LIMIT

_active = set()
_active_lock = threading.Lock()


def _shutdown_children():
    with _active_lock:
        children = list(_active)
    for child in children:
        try:
            _cleanup_child(child)
        except Exception:  # noqa: BLE001 - isolate cleanup failures
            logging.getLogger(__name__).warning("codex_quota: child-cleanup-failed")
        finally:
            with _active_lock:
                _active.discard(child)


atexit.register(_shutdown_children)


def _live_read(executable, timeout, env, now):
    """One bounded exchange; discard all response fields except window numbers."""
    deadline = time.monotonic() + timeout
    proc = None
    spawned = threading.Event()
    spawn_lock = threading.Lock()
    spawn_state = {"abandoned": False, "expired": False}
    global _spawn_generation, _spawn_current

    def spawn():
        reserved = False
        try:
            if not _child_slots.acquire(blocking=False):
                logging.getLogger(__name__).warning("codex_quota: reaper-saturated")
                raise RuntimeError("reaper saturated")
            reserved = True
            child = subprocess.Popen([executable, "app-server"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                     bufsize=0, start_new_session=True)
            with _reaper_lock:
                _reserved_children.add(child)
            reserved = False
            with _active_lock:
                _active.add(child)
            with spawn_lock:
                if spawn_state["abandoned"]:
                    try:
                        _cleanup_child(child)
                    finally:
                        with _active_lock:
                            _active.discard(child)
                else:
                    spawn_state["child"] = child
        except Exception as exc:  # noqa: BLE001 - propagated to the refresher without logging details
            with spawn_lock:
                spawn_state["error"] = exc
        finally:
            if reserved:
                _child_slots.release()
            with _spawn_gate:
                global _spawn_current, _spawn_abandoned
                if spawn_state["expired"]:
                    _spawn_abandoned -= 1
                elif _spawn_current is spawn_state:
                    _spawn_current = None
            spawned.set()

    try:
        _spawn_status()
        with _reaper_lock:
            if _reaper_children and _reaper_thread is None:
                _start_reaper_locked()
        with _spawn_gate:
            if (_spawn_current is not None or _spawn_abandoned >= _SPAWN_LIMIT
                    or time.monotonic() < _spawn_cooldown_until):
                raise TimeoutError
            _spawn_generation += 1
            spawn_state.update(generation=_spawn_generation, expires=time.monotonic() + 3 * timeout)
            _spawn_current = spawn_state
        try:
            threading.Thread(target=spawn, daemon=True).start()
        except Exception:
            with _spawn_gate:
                if _spawn_current is spawn_state:
                    _spawn_current = None
            raise
        if not spawned.wait(max(0, deadline - time.monotonic())):
            with spawn_lock:
                spawn_state["abandoned"] = True
                proc = spawn_state.get("child")
            raise TimeoutError
        if "error" in spawn_state:
            raise spawn_state["error"]
        proc = spawn_state["child"]
        selector = selectors.DefaultSelector()
        selector.register(proc.stdout, selectors.EVENT_READ)
        os.set_blocking(proc.stdin.fileno(), False)
        total = 0
        lines = 0
        buf = b""

        def send(obj):
            data = (json.dumps(obj) + "\n").encode()
            with selectors.DefaultSelector() as writable:
                writable.register(proc.stdin, selectors.EVENT_WRITE)
                while data:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not writable.select(remaining):
                        raise TimeoutError
                    try:
                        data = data[os.write(proc.stdin.fileno(), data):]
                    except BlockingIOError:
                        continue

        def reply(wanted):
            nonlocal total, lines, buf
            while True:
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    lines += 1
                    if lines > 64 or _too_deep(raw):
                        raise ValueError("output limit")
                    doc = json.loads(raw, object_pairs_hook=_unique, parse_constant=_no_constant)
                    if type(doc) is not dict:
                        raise ValueError("response")
                    if type(doc.get("id")) is int and doc["id"] == wanted:
                        if "error" in doc or type(doc.get("result")) is not dict:
                            raise ValueError("response")
                        return doc["result"]
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError
                chunk = os.read(proc.stdout.fileno(), 8192)
                if not chunk:
                    raise ValueError("eof")
                total += len(chunk)
                if total > 65536:
                    raise ValueError("output limit")
                buf += chunk

        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "fafo", "version": __version__}}})
        reply(1)
        send({"method": "initialized"})
        send({"id": 2, "method": "account/rateLimits/read", "params": {"excludeResetCreditDetails": True}})
        result = reply(2)
        limits = result.get("rateLimits")
        if type(limits) is not dict:
            raise ValueError("limits")
        wins = {}
        for key in ("primary", "secondary"):
            win = limits.get(key)
            if win is None:
                continue
            if type(win) is not dict:
                raise ValueError("window")
            mins, used, reset = win.get("windowDurationMins"), _num(win.get("usedPercent")), _num(win.get("resetsAt"))
            if (type(mins) is not int or not 0 < mins <= MAX_WINDOW_MINUTES or used is None
                    or not 0 <= used <= 100 or reset is None or not now - MAX_RESETS_AHEAD_S <= reset <= now + MAX_RESETS_AHEAD_S):
                raise ValueError("window")
            label = _LABELS.get(mins, f"{mins}m")
            wins[label] = (used, max(0, int(reset - now)))
        if not wins:
            raise ValueError("empty")
        return wins
    finally:
        if proc is not None:
            try:
                _cleanup_child(proc)
            finally:
                with _active_lock:
                    _active.discard(proc)


class CodexQuotaSource:
    name = NAME

    def __init__(self, codex_home: Path, stale_after_s: float = DEFAULT_STALE_AFTER_S, *,
                 live=False, executable="codex", interval=300, timeout=10, env=None) -> None:
        self.codex_home = Path(codex_home).expanduser().resolve()
        self.stale_after_s = float(stale_after_s)
        self.live, self.executable, self.interval, self.timeout = live, executable, max(30, interval), timeout
        self._retry_delay = self.interval
        self._failures = 0
        source_env = os.environ if env is None else env
        self.env = {key: source_env[key] for key in ("PATH", "HOME") if key in source_env}
        self.env["CODEX_HOME"] = str(self.codex_home)
        self.executable = _resolve_executable(executable, source_env) if live else executable
        self._lock = threading.Lock()
        self._last_attempt = None
        self._reading = None
        self._running = False
        self._failed = False

    def _refresh(self, clock):
        try:
            now = clock()
            started = time.monotonic()
            if self.executable is None:
                raise FileNotFoundError
            wins = _live_read(self.executable, self.timeout, self.env, now)
            with self._lock:
                self._reading = (now, started, wins)
                self._failed = False
                self._failures = 0
                self._retry_delay = self.interval
        except Exception:  # noqa: BLE001
            with self._lock:
                self._failed = True
                self._failures += 1
                self._retry_delay = max(self.interval, min(900, self.interval * 2 ** min(self._failures - 1, 5)))
        finally:
            with self._lock:
                self._running = False

    def collect(self, ctx: Ctx) -> SourceResult:
        stuck = _spawn_status(self._retry_delay) if self.live else False
        if stuck:
            ctx.log.warning("codex_quota: live-spawn-stuck")
        if self.live:
            now = ctx.clock()
            monotonic_now = time.monotonic()
            with self._lock:
                if not self._running and (self._last_attempt is None or monotonic_now - self._last_attempt >= self._retry_delay):
                    self._last_attempt = monotonic_now
                    self._running = True
                    try:
                        threading.Thread(target=self._refresh, args=(ctx.clock,), daemon=True).start()
                    except Exception:  # noqa: BLE001 - fall back on thread creation failure
                        self._running = False
                        self._failed = True
                        self._failures += 1
                        self._retry_delay = max(self.interval, min(900, self.interval * 2 ** min(self._failures - 1, 5)))
                reading = self._reading
                failed = self._failed
            if (reading is not None and 0 <= now - reading[0] and
                    0 <= monotonic_now - reading[1] <= 2 * self.interval and not failed and not stuck):
                stamp, received, wins = reading
                age = monotonic_now - received
                quota = {"as_of": float(int(stamp)), "stale": int(age > self.stale_after_s), "live": 1}
                for label, (pct, left) in wins.items():
                    quota[label] = pct
                    quota[f"{label}_resets_in_s"] = max(0, left - int(age))
                return SourceResult(quota={QUOTA_KEY: quota})
            if failed:
                ctx.log.debug("codex_quota: live-unavailable")
        reason = self._read(ctx)
        if isinstance(reason, str):
            ctx.log.debug("codex_quota: %s", reason)  # a fixed reason word, never file content
            return SourceResult(status="absent")
        if self.live and QUOTA_KEY in reason.quota:
            quota = dict(reason.quota)
            quota[QUOTA_KEY] = {**quota[QUOTA_KEY], "stale": 1}
            quota[QUOTA_KEY].pop("live", None)
            from dataclasses import replace
            return replace(reason, quota=quota)
        return reason

    @staticmethod
    def _try_one(root: int, rel: tuple[str, ...], name: str, now: float):
        """(parsed, mtime, reason) for one candidate rollout; parsed is None when it has no record."""
        dir_fd = _open_dir_chain(root, rel)
        if dir_fd is None:
            return None, 0.0, "unreadable"
        try:
            got = _read_tail(dir_fd, name)
        finally:
            _close(dir_fd)
        if got is None:
            return None, 0.0, "unreadable"
        data, partial, mtime = got
        parsed = parse_tail(data, now, partial_first=partial)
        del data
        if parsed is None:
            return None, mtime, "no-rate-limits"
        return parsed, mtime, ""

    def _read(self, ctx: Ctx) -> SourceResult | str:
        now = ctx.clock()
        # codex_home itself is opened WITHOUT O_NOFOLLOW on purpose: it may be a symlink the owner set.
        # Everything below it (sessions, days, the rollout) is opened with _DIR_FLAGS or _read_tail.
        try:
            home_fd = os.open(self.codex_home, os.O_RDONLY | _O_DIR | _O_CLOEXEC)
        except OSError:
            return "no-codex-home"
        try:
            try:
                root = os.open("sessions", _DIR_FLAGS, dir_fd=home_fd)
            except OSError:
                return "no-sessions-dir"
        finally:
            _close(home_fd)
        try:
            newest = _walk_newest(root)
            if not newest:
                return "no-rollout"
            reason = "unreadable"
            for rel, name in newest:  # newest first; the first with a usable record wins
                parsed, mtime, reason = self._try_one(root, rel, name, now)
                if parsed is not None:
                    break
            else:
                return reason
        finally:
            _close(root)
        stamp, wins = parsed
        as_of = stamp if stamp is not None and stamp <= now + MAX_FUTURE_SKEW_S else mtime
        as_of = min(as_of, now)
        quota: dict[str, float] = {}
        for label, (pct, left) in wins.items():
            quota[label] = pct
            if left is not None:
                quota[f"{label}_resets_in_s"] = left
        quota["as_of"] = float(int(as_of))
        quota["stale"] = 1 if now - as_of > self.stale_after_s else 0
        return SourceResult(quota={QUOTA_KEY: quota})
