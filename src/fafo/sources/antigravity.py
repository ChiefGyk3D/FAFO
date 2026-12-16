"""Antigravity source: live `agy` processes and bounded local session discovery.

Observer-only: never mutates files or approves work. Bounded head/tail transcript
bytes are scanned in memory for allowlisted metadata keys only; prompt text,
thinking, and tool outputs are never extracted, stored, logged, or emitted.

Process collection uses `collect_procs` with `runs_cli(argv, "agy")` to emit `Proc`
rows with `agent="antigravity"` and redacted command lines.

Session discovery scans a configurable `brain_dir` (default
`~/.gemini/antigravity-cli/brain`) safely and with strict bounds:
- `brain_dir` (its final component) and every traversed directory and file
  component below it (`<uuid>`, `.system_generated`, `logs`, and the transcript
  file) are opened by descriptor with `O_NOFOLLOW` (and `O_NONBLOCK` for files)
  and verified on the descriptor (`fstat`: regular file or directory, owned by
  this user). Symlinks, FIFOs, devices and other users' files are refused.
- Within a bounded directory scan (`MAX_SCAN_ENTRIES`), candidate UUID folders
  are ranked by their transcript file's `mtime` (with live-process UUID matches
  prioritized and retained even past `recent_s`), and at most `max_dirs`
  (default 64) conversations are read, with at most `max_bytes` (default 65536)
  bytes read from each transcript file (`<uuid>/.system_generated/logs/transcript.jsonl`,
  falling back to `transcript_full.jsonl` only when `transcript.jsonl` is absent).
- Bounded head/tail transcript lines are scanned in memory for allowlisted
  metadata keys only (`created_at`/`timestamp`/`started_at`, `model`/`modelName`,
  and `workspace`/`cwd` basename, top-level or under `metadata`). Parsed line
  dicts are discarded immediately after extracting those metadata fields; prompt
  text, user messages, thinking, secrets and tool outputs are never extracted,
  stored, or emitted. Model names are never derived from the client name.
- When `brain_dir` is absent, process-only results are returned cleanly with
  status "ok" and no fabricated sessions.
"""

from __future__ import annotations

import errno
import json
import math
import os
import re
import stat
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from ..model import Session, Stamped
from ..proccache import ProcCache
from ..redact import mask_credentials, sanitize_text
from ..source import Ctx, SourceResult
from .codex import (
    VALUE_FLAGS,
    Lister,
    collect_procs,
    default_cache,
    default_lister,
    read_table,
    runs_cli,
)

NAME = "antigravity"
DEFAULT_BRAIN_DIR = Path("~/.gemini/antigravity-cli/brain")
DEFAULT_MAX_DIRS = 64
MAX_DIRS_LIMIT = 256
DEFAULT_MAX_BYTES = 65536
MIN_MAX_BYTES = 1024
MAX_BYTES_LIMIT = 1024 * 1024
MAX_PASS_BYTES = 4 * 1024 * 1024
DEFAULT_RECENT_S = 3600.0
DEFAULT_ACTIVE_S = 300.0
MAX_SCAN_ENTRIES = 4096
MAX_LINES_PER_FILE = 512
MAX_LINE_BYTES = 32 * 1024
MAX_JSON_DEPTH = 12
MAX_INT_DIGITS = 20
MAX_FUTURE_SKEW_S = 300.0
MAX_RAW_PATH = 4096
MAX_WORKSPACE_LEN = 64

_UUID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_MODEL = re.compile(r"[A-Za-z0-9._:/@+-]{1,64}", re.ASCII)
_TS = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_TRANSCRIPT_NAMES = ("transcript.jsonl", "transcript_full.jsonl")

_O_DIR = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_DIR_FLAGS = os.O_RDONLY | _O_DIR | _O_NOFOLLOW | _O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC


def is_antigravity(argv: tuple[str, ...]) -> bool:
    return runs_cli(argv, "agy")


def _euid() -> int:
    return os.geteuid()


def _close(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def _too_deep(line: bytes) -> bool:
    """Iterative bracket depth scan before any JSON parser sees the bytes."""
    depth = 0
    in_str = False
    esc = False
    for b in line:
        if in_str:
            if esc:
                esc = False
            elif b == 0x5C:
                esc = True
            elif b == 0x22:
                in_str = False
        elif b == 0x22:
            in_str = True
        elif b in (0x7B, 0x5B):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                return True
        elif b in (0x7D, 0x5D):
            depth -= 1
    return False


def _no_constant(_name: str) -> Any:
    raise ValueError("non-finite constant")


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


def _loads_line(raw: bytes) -> dict[str, Any] | None:
    if not raw or len(raw) > MAX_LINE_BYTES or _too_deep(raw):
        return None
    try:
        doc = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_no_constant,
            parse_int=_parse_int,
        )
    except (ValueError, RecursionError):
        return None
    return doc if type(doc) is dict else None


def _parse_ts(value: object) -> float | None:
    if type(value) is not str or len(value) > 40 or _TS.fullmatch(value) is None:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    ts = dt.timestamp()
    return ts if math.isfinite(ts) and ts > 0 else None


def _clean_model(value: object) -> str:
    if type(value) is not str or _MODEL.fullmatch(value) is None:
        return ""
    return sanitize_text(value, 64)


def _clean_workspace_basename(value: object) -> str:
    """Extract only the workspace basename, scrubbed and free of control chars or secrets."""
    if type(value) is not str or not 0 < len(value) <= MAX_RAW_PATH:
        return ""
    if any(unicodedata.category(c) in _BAD_CATEGORIES for c in value):
        return ""
    trimmed = value.rstrip("/")
    if not trimmed:
        return ""
    base = trimmed.rsplit("/", 1)[-1].strip()
    if not base or base in (".", ".."):
        return ""
    masked = mask_credentials(base)
    if "<redacted>" in masked:
        return ""
    return sanitize_text(masked, MAX_WORKSPACE_LEN)


def _extract_line_meta(raw: bytes, now: float) -> tuple[str, str, float | None]:
    """Parse one JSONL line for allowlisted metadata keys only, then discard the parsed dict."""
    doc = _loads_line(raw)
    if doc is None:
        return "", "", None
    try:
        started: float | None = None
        for key in ("created_at", "started_at", "timestamp"):
            ts = _parse_ts(doc.get(key))
            if ts is not None and ts <= now + MAX_FUTURE_SKEW_S:
                started = min(ts, now)
                break
        model = ""
        for key in ("model", "modelName"):
            m = _clean_model(doc.get(key))
            if m:
                model = m
        workspace = ""
        for key in ("workspace", "cwd"):
            ws = _clean_workspace_basename(doc.get(key))
            if ws:
                workspace = ws
        meta = doc.get("metadata")
        if type(meta) is dict:
            for key in ("model", "modelName"):
                m2 = _clean_model(meta.get(key))
                if m2:
                    model = m2
            for key in ("workspace", "cwd"):
                ws2 = _clean_workspace_basename(meta.get(key))
                if ws2:
                    workspace = ws2
        return model, workspace, started
    finally:
        doc.clear()
        del doc


def _extract_meta(data: bytes, now: float) -> tuple[str, str, float | None]:
    """Scan bounded head/tail lines in memory for allowlisted metadata keys only.

    Prompt, thinking, and tool-output fields are never extracted, stored, or emitted.
    """
    model = ""
    workspace = ""
    started: float | None = None
    lines = data.split(b"\n")
    for raw in lines[:MAX_LINES_PER_FILE]:
        if not raw:
            continue
        m, ws, ts = _extract_line_meta(raw, now)
        if started is None and ts is not None:
            started = ts
        if m:
            model = m
        if ws:
            workspace = ws
    return model, workspace, started


def _open_sub_dir(parent_fd: int, name: str, uid: int) -> int | None:
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            _close(fd)
            return None
        return fd
    except OSError:
        _close(fd)
        return None


def _stat_transcript_mtime_ns(root_fd: int, uuid_name: str, uid: int) -> int | None:
    """Safely stat the transcript file mtime_ns under root_fd/uuid_name without following links."""
    conv_fd = _open_sub_dir(root_fd, uuid_name, uid)
    if conv_fd is None:
        return None
    sys_fd: int | None = None
    logs_fd: int | None = None
    try:
        sys_fd = _open_sub_dir(conv_fd, ".system_generated", uid)
        if sys_fd is None:
            return None
        logs_fd = _open_sub_dir(sys_fd, "logs", uid)
        if logs_fd is None:
            return None
        for fname in _TRANSCRIPT_NAMES:
            try:
                st = os.stat(fname, dir_fd=logs_fd, follow_symlinks=False)
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    continue
                return None
            if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
                return None
            return int(st.st_mtime_ns)
        return None
    finally:
        for d in (logs_fd, sys_fd, conv_fd):
            if d is not None:
                _close(d)


def _open_transcript(logs_fd: int, uid: int) -> tuple[int, os.stat_result] | None:
    """Open transcript.jsonl (or transcript_full.jsonl only on ENOENT). Refuses links/non-regular."""
    for fname in _TRANSCRIPT_NAMES:
        try:
            fd = os.open(fname, _FILE_FLAGS, dir_fd=logs_fd)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                continue
            return None  # ELOOP / EACCES / etc.: fail closed, do not fall back
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
                _close(fd)
                return None
            return fd, st
        except OSError:
            _close(fd)
            return None
    return None


def _read_bounded(fd: int, size: int, limit: int) -> bytes:
    """Read at most `limit` bytes from a regular file (head + tail when larger than limit)."""
    if limit <= 0:
        return b""
    if size <= limit:
        buf = bytearray()
        while len(buf) < limit:
            chunk = os.read(fd, limit - len(buf))
            if not chunk:
                break
            buf += chunk
        return bytes(buf)
    head_want = limit // 2
    tail_want = limit - head_want
    head = bytearray()
    while len(head) < head_want:
        chunk = os.pread(fd, head_want - len(head), len(head))
        if not chunk:
            break
        head += chunk
    tail_start = max(len(head), size - tail_want)
    tail = bytearray()
    while len(tail) < tail_want:
        chunk = os.pread(fd, tail_want - len(tail), tail_start + len(tail))
        if not chunk:
            break
        tail += chunk
    # Drop any fragmented line at the end of head and start of tail.
    head_cut = head.rfind(b"\n")
    head_clean = bytes(head[: head_cut + 1]) if head_cut >= 0 else b""
    tail_cut = tail.find(b"\n")
    tail_clean = bytes(tail[tail_cut + 1 :]) if tail_cut >= 0 else b""
    return head_clean + tail_clean


def _live_uuids(entries: dict[int, Any]) -> dict[str, int]:
    """Map lowercased conversation UUID -> pid for live `agy` processes that name one in argv."""
    found: dict[str, int] = {}
    for pid in sorted(entries):
        entry = entries[pid]
        if entry.zombie or not is_antigravity(entry.argv):
            continue
        for tok in entry.argv[1:]:
            if isinstance(tok, str) and _UUID.fullmatch(tok) is not None:
                found.setdefault(tok.lower(), pid)
    return found


def scan_brain_sessions(
    brain_dir: Path | None,
    now: float,
    *,
    max_dirs: int = DEFAULT_MAX_DIRS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    recent_s: float = DEFAULT_RECENT_S,
    active_s: float = DEFAULT_ACTIVE_S,
    live_by_uuid: dict[str, int] | None = None,
) -> list[Session]:
    """Safely scan `brain_dir` for recent Antigravity sessions. Returns [] when absent."""
    if brain_dir is None or not math.isfinite(now):
        return []
    uid = _euid()
    cap_dirs = max(1, min(int(max_dirs), MAX_DIRS_LIMIT))
    cap_bytes = max(MIN_MAX_BYTES, min(int(max_bytes), MAX_BYTES_LIMIT))
    live = live_by_uuid or {}

    try:
        root_fd = os.open(os.fspath(Path(brain_dir).expanduser()), _DIR_FLAGS)
    except OSError:
        return []

    candidates: list[tuple[int, int, str]] = []
    try:
        root_st = os.fstat(root_fd)
        if not stat.S_ISDIR(root_st.st_mode) or root_st.st_uid != uid:
            return []
        try:
            with os.scandir(root_fd) as it:
                for idx, entry in enumerate(it):
                    if idx >= MAX_SCAN_ENTRIES:
                        break
                    name = entry.name
                    if _UUID.fullmatch(name) is None:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
                        continue
                    t_mtime_ns = _stat_transcript_mtime_ns(root_fd, name, uid)
                    if t_mtime_ns is None:
                        continue
                    is_live = 1 if name.lower() in live else 0
                    candidates.append((is_live, t_mtime_ns, name))
        except OSError:
            return []

        candidates.sort(key=lambda item: (-item[0], -item[1], item[2].lower()))
        sessions: list[Session] = []
        budget = min(MAX_PASS_BYTES, cap_dirs * cap_bytes)

        for _is_live, _mtime_ns, uuid_name in candidates[:cap_dirs]:
            conv_fd = _open_sub_dir(root_fd, uuid_name, uid)
            if conv_fd is None:
                continue
            sys_fd: int | None = None
            logs_fd: int | None = None
            t_fd: int | None = None
            try:
                sys_fd = _open_sub_dir(conv_fd, ".system_generated", uid)
                if sys_fd is None:
                    continue
                logs_fd = _open_sub_dir(sys_fd, "logs", uid)
                if logs_fd is None:
                    continue
                opened = _open_transcript(logs_fd, uid)
                if opened is None:
                    continue
                t_fd, t_st = opened
                mtime = float(t_st.st_mtime)
                uuid_lower = uuid_name.lower()
                matched_pid = live.get(uuid_lower, 0)
                if not math.isfinite(mtime) or (matched_pid == 0 and now - mtime > recent_s):
                    continue
                as_of = min(mtime, now)
                read_limit = min(cap_bytes, budget)
                raw = b""
                if read_limit > 0:
                    try:
                        raw = _read_bounded(t_fd, int(t_st.st_size), read_limit)
                    except OSError:
                        continue
                    budget = max(0, budget - len(raw))
                # Scan bounded bytes in memory for allowlisted metadata only; discard buffer at once.
                model, workspace, started_ts = _extract_meta(raw, now)
                del raw
                short_id = uuid_lower[:8]
                is_active = matched_pid > 0 or (0.0 <= now - as_of <= active_s)
                state = "active" if is_active else "idle"
                started = started_ts if started_ts is not None else as_of
                sessions.append(
                    Session(
                        pid=matched_pid,
                        agent=NAME,
                        session_id=short_id,
                        project=Stamped(workspace, as_of),
                        project_rule="adapter" if workspace else "none",
                        task="",
                        state=state,
                        branch="",
                        worktree="",
                        started=started,
                        cpu=0.0,
                        rss=0,
                        name=f"{NAME}-{short_id}",
                        address=uuid_lower,
                        project_source="folder" if workspace else "live",
                        activity="active" if is_active else "idle",
                        model=model,
                    )
                )
            finally:
                for d in (t_fd, logs_fd, sys_fd, conv_fd):
                    if d is not None:
                        _close(d)
    finally:
        _close(root_fd)

    sessions.sort(key=lambda s: (-s.project.as_of, s.address))
    return sessions


class AntigravitySource:
    name = NAME

    def __init__(
        self,
        brain_dir: Path | None = DEFAULT_BRAIN_DIR,
        lister: Lister | None = None,
        show_args: set[str] | None = None,
        *,
        cache: ProcCache | None = None,
        args_mode: str = "allowlist",
        value_flags: frozenset[str] | None = None,
        max_dirs: int = DEFAULT_MAX_DIRS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        recent_s: float = DEFAULT_RECENT_S,
        active_s: float = DEFAULT_ACTIVE_S,
    ) -> None:
        self.brain_dir = Path(brain_dir) if brain_dir is not None else None
        self._args_mode = args_mode
        self._value_flags = VALUE_FLAGS if value_flags is None else frozenset(value_flags)
        self._cache = default_cache(lister, cache)
        self._lister: Lister = lister if lister is not None else default_lister
        self._show_args = set(show_args or ())
        self._max_dirs = max(1, min(int(max_dirs), MAX_DIRS_LIMIT))
        self._max_bytes = max(MIN_MAX_BYTES, min(int(max_bytes), MAX_BYTES_LIMIT))
        self._recent_s = float(recent_s)
        self._active_s = float(active_s)

    def collect(self, ctx: Ctx) -> SourceResult:
        handles = list(self._lister())
        proc_res = collect_procs(
            lambda: handles,
            is_antigravity,
            NAME,
            self._show_args,
            self._cache,
            args_mode=self._args_mode,
            value_flags=self._value_flags,
        )
        table = read_table(lambda: handles)
        live = _live_uuids(table)
        sessions = scan_brain_sessions(
            self.brain_dir,
            float(ctx.clock()),
            max_dirs=self._max_dirs,
            max_bytes=self._max_bytes,
            recent_s=self._recent_s,
            active_s=self._active_s,
            live_by_uuid=live,
        )
        return SourceResult(procs=proc_res.procs, sessions=sessions, status="ok")
