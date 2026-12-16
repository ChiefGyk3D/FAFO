"""Antigravity quota source: usage windows from `agy usage --json` or a JSON cache file.

Supports two modes:
1. Cache mode (`usage_cache` configured): reads a JSON file written externally. Both
   its parent directory (final component) and the file itself are opened by descriptor
   with `O_NOFOLLOW` (and `O_NONBLOCK` for the file). The file must be a regular file
   owned by the effective user with no group or other permission bits (in a directory
   owned by this user and not group or other writable), and is capped at 256 KiB.
   Missing cache files return status "absent"; valid cache files older than
   `stale_after_s` return status "stale" with their observed usage preserved.
2. Live CLI mode (`usage_cache` not set): resolves the `agy` binary safely (regular
   executable owned by root or this user, not group/other writable, safe parent
   directories), runs `[binary, "usage", "--json"]` with no shell, an allowlisted
   environment, stdin closed, bounded timeout (default 5 s), bounded stdout
   (256 KiB), and process-group teardown on timeout or overflow.

Output is parsed strictly (depth cap before parsing, duplicate-key rejection,
non-finite constant rejection, integer digit cap, and `jsonsafe.check_finite`).
`remaining_fraction` must be a finite number in `[0.0, 1.0]` and is converted to
`used_pct = round((1.0 - remaining_fraction) * 100.0, 2)` (clamped `0..100`).
Both Gemini (`gemini-5h`, `gemini-weekly`) and third-party (`3p-5h`, `3p-weekly`)
buckets are mapped and their `reset_time` preserved.

Live failures (including timeout) and unreadable/invalid caches return explicit
`SourceResult(status="down")` with empty `quota={}`, never fabricating 0% usage.
`status="stale"` is reserved for stale cached readings. Logs carry fixed reason
words only.
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import jsonsafe
from ..redact import sanitize_text
from ..source import Ctx, SourceResult

NAME = "antigravity_quota"
QUOTA_KEY = "antigravity"
DEFAULT_BINARY = "agy"
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_STALE_AFTER_S = 1800.0
MAX_BYTES = 256 * 1024
MAX_JSON_DEPTH = 16
MAX_GROUPS = 16
MAX_BUCKETS = 32
MAX_INT_DIGITS = 20
MAX_FUTURE_SKEW_S = 300.0
MAX_RESET_HORIZON_S = 30 * 86400.0

BUCKET_KEYS: dict[str, str] = {
    "gemini-5h": "gemini_5h",
    "gemini-weekly": "gemini_weekly",
    "3p-5h": "3p_5h",
    "3p-weekly": "3p_weekly",
}

REASONS = (
    "missing_binary",
    "timeout",
    "exit_nonzero",
    "too_large",
    "unreadable",
    "refused",
    "corrupt",
    "schema",
)

_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "USER",
    "LANG",
)
_TS = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
_BAD_MODE_BITS = stat.S_IRWXG | stat.S_IRWXO
_DIR_BAD_BITS = stat.S_IWGRP | stat.S_IWOTH
_O_DIR = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_FILE_FLAGS = os.O_RDONLY | _O_NONBLOCK | _O_NOFOLLOW | _O_CLOEXEC
_DIR_FLAGS = os.O_RDONLY | _O_DIR | _O_NOFOLLOW | _O_CLOEXEC
_MISSING = (errno.ENOENT,)

Runner = Callable[[list[str], float, Mapping[str, str]], tuple[int, bytes]]


class AntigravityQuotaError(Exception):
    """Fixed-reason quota failure. Message is always one of REASONS."""

    def __init__(self, reason: str) -> None:
        if reason not in REASONS:
            raise ValueError("AntigravityQuotaError takes a reason word only")
        super().__init__(reason)


def _euid() -> int:
    return os.geteuid()


def _too_deep(data: bytes) -> bool:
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
            if depth > MAX_JSON_DEPTH:
                return True
        elif b in (0x5D, 0x7D):
            depth -= 1
    return False


def _no_constant(_name: str) -> Any:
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


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def _parse_strict_json(data: bytes) -> object:
    if len(data) > MAX_BYTES:
        raise AntigravityQuotaError("too_large")
    if _too_deep(data):
        raise AntigravityQuotaError("corrupt")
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
        raise AntigravityQuotaError("corrupt") from None


def _num_fraction(value: object) -> float | None:
    """Finite float in [0.0, 1.0], rejecting bools and non-numbers."""
    t = type(value)
    if t is int:
        f = float(value)  # type: ignore[arg-type]
    elif t is float:
        f = value  # type: ignore[assignment]
    else:
        return None
    if not math.isfinite(f) or not 0.0 <= f <= 1.0:
        return None
    return f


def _parse_reset_time(value: object, now: float) -> tuple[str | None, int | None]:
    if value is None:
        return None, None
    if type(value) is not str or len(value) > 40 or _TS.fullmatch(value) is None:
        raise AntigravityQuotaError("schema")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise AntigravityQuotaError("schema") from None
    if dt.tzinfo is None:
        raise AntigravityQuotaError("schema")
    ts = dt.timestamp()
    if not math.isfinite(ts) or not 0.0 < ts <= now + MAX_RESET_HORIZON_S:
        raise AntigravityQuotaError("schema")
    left = int(ts - now) if ts > now else None
    return sanitize_text(value, 40), left


def parse_usage_json(
    data: bytes, now: float, *, as_of: float | None = None, stale: bool = False
) -> dict[str, Any]:
    """Parse and validate `agy usage --json` bytes into FAFO's nested quota dict shape."""
    doc = _parse_strict_json(data)
    if type(doc) is not dict:
        raise AntigravityQuotaError("schema")
    if doc.get("status") != "SUCCESS":
        raise AntigravityQuotaError("schema")
    command = doc.get("command")
    if type(command) is not dict or command.get("name") != "usage":
        raise AntigravityQuotaError("schema")
    payload = command.get("data")
    if type(payload) is not dict:
        raise AntigravityQuotaError("schema")
    groups = payload.get("groups")
    if type(groups) is not list or not 1 <= len(groups) <= MAX_GROUPS:
        raise AntigravityQuotaError("schema")

    stamp = now if as_of is None else min(as_of, now)
    windows: dict[str, Any] = {}
    for group in groups:
        if type(group) is not dict:
            raise AntigravityQuotaError("schema")
        buckets = group.get("buckets")
        if type(buckets) is not list or len(buckets) > MAX_BUCKETS:
            raise AntigravityQuotaError("schema")
        for bucket in buckets:
            if type(bucket) is not dict:
                raise AntigravityQuotaError("schema")
            bid = bucket.get("id")
            if type(bid) is not str:
                raise AntigravityQuotaError("schema")
            key = BUCKET_KEYS.get(bid)
            if key is None:
                continue
            if key in windows:
                raise AntigravityQuotaError("schema")
            rem = _num_fraction(bucket.get("remaining_fraction"))
            if rem is None:
                raise AntigravityQuotaError("schema")
            used_pct = min(100.0, max(0.0, round((1.0 - rem) * 100.0, 2)))
            reset_time, resets_in_s = _parse_reset_time(bucket.get("reset_time"), now)
            windows[key] = {
                "used_pct": used_pct,
                "resets_in_s": resets_in_s,
                "reset_time": reset_time,
                "as_of": stamp,
                "stale": bool(stale),
            }
    if not windows:
        raise AntigravityQuotaError("schema")
    if stale:
        windows["stale"] = 1
    return windows


def _read_cache(path: Path) -> tuple[bytes, float] | None:
    """Return (bytes, mtime) for a safe regular cache file, None if absent, else raise."""
    name = path.name
    if name in ("", ".", ".."):
        raise AntigravityQuotaError("refused")
    uid = _euid()
    dfd = -1
    fd = -1
    try:
        try:
            dfd = os.open(os.fspath(path.parent), _DIR_FLAGS)
            dst = os.fstat(dfd)
            if dst.st_uid != uid or stat.S_IMODE(dst.st_mode) & _DIR_BAD_BITS:
                raise AntigravityQuotaError("refused")
            fd = os.open(name, _FILE_FLAGS, dir_fd=dfd)
        except OSError as exc:
            if exc.errno in _MISSING:
                return None
            raise AntigravityQuotaError("unreadable") from None
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != uid
            or stat.S_IMODE(st.st_mode) & _BAD_MODE_BITS
        ):
            raise AntigravityQuotaError("refused")
        if st.st_size > MAX_BYTES:
            raise AntigravityQuotaError("too_large")
        chunks: list[bytes] = []
        total = 0
        try:
            while total <= MAX_BYTES:
                chunk = os.read(fd, MAX_BYTES + 1 - total)
                if not chunk:
                    return b"".join(chunks), float(st.st_mtime)
                chunks.append(chunk)
                total += len(chunk)
        except OSError:
            raise AntigravityQuotaError("unreadable") from None
        raise AntigravityQuotaError("too_large")
    finally:
        for d in (fd, dfd):
            if d != -1:
                with contextlib.suppress(OSError):
                    os.close(d)


def _resolve_binary(name: str, env: Mapping[str, str]) -> str | None:
    """Resolve binary safely: regular executable owned by root/euid, safe parents."""
    if not isinstance(name, str) or not name or ("/" in name and not os.path.isabs(name)):
        return None
    candidate = name if os.path.isabs(name) else shutil.which(name, path=env.get("PATH", os.defpath))
    if not candidate:
        return None
    uid = _euid()
    try:
        path = Path(candidate).resolve(strict=True)
        info = path.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in (0, uid)
            or info.st_mode & 0o022
            or not os.access(path, os.X_OK)
        ):
            return None
        for parent in path.parents:
            pinfo = parent.stat()
            if pinfo.st_mode & 0o022 and not (pinfo.st_uid == 0 and pinfo.st_mode & stat.S_ISVTX):
                return None
        return str(path)
    except OSError:
        return None


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    for sig, wait_s in ((signal.SIGTERM, 0.3), (signal.SIGKILL, 0.1)):
        with contextlib.suppress(OSError, ProcessLookupError):
            os.killpg(proc.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=wait_s)
            return
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=0.1)


def _run_subprocess(argv: list[str], timeout_s: float, env: Mapping[str, str]) -> tuple[int, bytes]:
    """Run argv with no shell, closed stdin, allowlisted env, bounded timeout and stdout."""
    deadline = time.monotonic() + timeout_s
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=dict(env),
            cwd="/",
            start_new_session=True,
        )
    except OSError:
        raise AntigravityQuotaError("unreadable") from None

    assert proc.stdout is not None
    chunks: list[bytes] = []
    total = 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    _kill_group(proc)
                    raise AntigravityQuotaError("timeout")
                chunk = os.read(proc.stdout.fileno(), min(8192, MAX_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > MAX_BYTES:
                    _kill_group(proc)
                    raise AntigravityQuotaError("too_large")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _kill_group(proc)
            raise AntigravityQuotaError("timeout")
        try:
            code = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            raise AntigravityQuotaError("timeout") from None
        return code, b"".join(chunks)
    except AntigravityQuotaError:
        raise
    except OSError:
        _kill_group(proc)
        raise AntigravityQuotaError("unreadable") from None
    finally:
        with contextlib.suppress(OSError):
            proc.stdout.close()
        if proc.poll() is None:
            _kill_group(proc)


def _scrub_env(source_env: Mapping[str, str]) -> dict[str, str]:
    clean = {k: source_env[k] for k in _ENV_ALLOWLIST if k in source_env}
    clean["LC_ALL"] = "C"
    return clean


class AntigravityQuotaSource:
    name = NAME

    def __init__(
        self,
        *,
        usage_cache: Path | None = None,
        binary: str = DEFAULT_BINARY,
        stale_after_s: float = DEFAULT_STALE_AFTER_S,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        env: Mapping[str, str] | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.usage_cache = Path(usage_cache) if usage_cache is not None else None
        self.binary = binary
        self.stale_after_s = float(stale_after_s)
        self.timeout_s = float(timeout_s)
        source_env = os.environ if env is None else env
        self._env = _scrub_env(source_env)
        self._runner = runner
        self.last_reason = ""

    def _fail(self, ctx: Ctx, reason: str, *, status: str = "down") -> SourceResult:
        self.last_reason = reason
        ctx.log.debug("antigravity_quota: %s", reason)
        return SourceResult(status=status)  # type: ignore[arg-type]

    def collect(self, ctx: Ctx) -> SourceResult:
        now = float(ctx.clock())
        if not math.isfinite(now):
            return self._fail(ctx, "schema")

        if self.usage_cache is not None:
            try:
                got = _read_cache(self.usage_cache.expanduser())
            except AntigravityQuotaError as exc:
                return self._fail(ctx, str(exc))
            if got is None:
                self.last_reason = "absent"
                ctx.log.debug("antigravity_quota: absent")
                return SourceResult(status="absent")
            raw, mtime = got
            if not math.isfinite(mtime) or mtime > now + MAX_FUTURE_SKEW_S:
                return self._fail(ctx, "schema")
            as_of = min(mtime, now)
            is_stale = now - as_of > self.stale_after_s
            try:
                windows = parse_usage_json(raw, now, as_of=as_of, stale=is_stale)
            except AntigravityQuotaError as exc:
                return self._fail(ctx, str(exc))
            self.last_reason = "stale" if is_stale else ""
            return SourceResult(
                status="stale" if is_stale else "ok",
                quota={QUOTA_KEY: windows},
            )

        if not math.isfinite(self.timeout_s) or self.timeout_s <= 0:
            return self._fail(ctx, "schema")

        if self._runner is not None:
            argv = [self.binary, "usage", "--json"]
            try:
                code, raw = self._runner(argv, self.timeout_s, self._env)
            except TimeoutError:
                return self._fail(ctx, "timeout")
            except AntigravityQuotaError as exc:
                return self._fail(ctx, str(exc))
            except OSError:
                return self._fail(ctx, "unreadable")
        else:
            resolved = _resolve_binary(self.binary, self._env)
            if resolved is None:
                return self._fail(ctx, "missing_binary")
            try:
                code, raw = _run_subprocess([resolved, "usage", "--json"], self.timeout_s, self._env)
            except AntigravityQuotaError as exc:
                return self._fail(ctx, str(exc))

        if code != 0:
            return self._fail(ctx, "exit_nonzero")
        try:
            windows = parse_usage_json(raw, now, as_of=now, stale=False)
        except AntigravityQuotaError as exc:
            return self._fail(ctx, str(exc))
        self.last_reason = ""
        return SourceResult(status="ok", quota={QUOTA_KEY: windows})
