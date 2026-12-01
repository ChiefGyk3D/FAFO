"""Codex sessions source (#228): model, effort, task, tokens and context fill from rollout files.

Codex writes one JSON-lines rollout file per session under `<codex_home>/sessions/YYYY/MM/DD/`.
They are the owner's private conversations, so this module reads as little as it can and keeps
numbers, a few fixed-shape words and one short label:

* `codex_home` itself may be a symlink the user set. Everything below it is opened without
  following links: every directory by descriptor, every file with no-follow and non-blocking
  flags (a FIFO cannot hang the open), then checked on the descriptor (regular file, owned by this
  user, at most MAX_FILE_BYTES). Nothing is written, changed or deleted, and the file mode is
  never touched.
* The newest `max_files_per_tick` rollouts are picked by directory entry names and `lstat` only.
  A file whose (device, inode, size, mtime) has not changed is not read again. A file that only
  grew is read from where the last tick stopped; a shrink, a new inode or an older mtime throws
  its state away. The first read takes the first line (`session_meta`), the HEAD_SCAN bytes after
  it (the model is named early) and the last TAIL_BYTES; a file smaller than both is read whole.
  A pass reads at most `max_bytes_per_tick` bytes in all.
* A line is parsed only when it is complete (ends in a newline), is at most MAX_LINE bytes, nests
  at most quota_codex.MAX_JSON_DEPTH levels (an iterative scan before any parser sees it), and parses as strict
  JSON: a duplicate key or a NaN or Infinity constant refuses the line. Numbers must be real
  integers in range. A half-written last line is left for the next tick.
* Only these are kept: the session id, the folder, a repository NAME from the git remote, the
  model and effort words, token counts, the context window, the task start time and state, and one
  task label of at most 80 characters (mode `activity`: the last tool name and a minimal object;
  `prompt`: the start of the last message you typed, credential-masked, the same masking as the
  Claude labels; `off`: none). The rest of every line is dropped at once.
* Nothing from a file is logged: not a path, not text, not an id. Log lines carry fixed reason
  words only.

Matching: `RolloutReader.assign` ties the live Codex processes of one pass to rollouts, one rollout
per process. A process with a codex-here hook record gets the rollout of that session id only when
exactly one rollout carrying it passes the same checks as a folder match and is not already taken; with two or more
such rollouts, or none, it keeps a plain row. The rest are paired by folder: a rollout must have the process folder, a recent mtime (`recent_s`) and not
be older than the process start; among the candidates the pairs are taken smallest gap first, the
gap being the distance between the process start and the rollout's first-line time (ties by
process order, then rollout name). When another pair for the same process or the same rollout is
within AMBIG_S of a chosen pair's gap, the choice is a guess and both stay plain rows.
`usage_totals` lists only rollouts with the same recent mtime.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import threading
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .. import transcript as _tr
from ..attribution import _name_from_remote
from ..redact import masked_text
from ..source import Ctx, SourceResult
from .quota_codex import (
    _DIR_FLAGS,
    _O_CLOEXEC,
    _O_DIR,
    _O_NOFOLLOW,
    _O_NONBLOCK,
    _close,
    _open_dir_chain,
    _stamp,
    _too_deep,
    _walk_newest,
)

NAME = "codex_sessions"
DEFAULT_MAX_FILES = 8
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_RECENT_S = 3600.0
MAX_FILES_LIMIT = 64  # also the bound of the per-file state kept
MAX_CACHED = MAX_FILES_LIMIT
MAX_FILE_BYTES = 4 * 1024**3  # a larger file is refused unread
TAIL_BYTES = 512 * 1024  # the first read of a long file starts this far from its end
MAX_LINE = 256 * 1024
HEAD_BLOCK = 8192
HEAD_SCAN = 256 * 1024  # of a long file, the bytes after the first line are read once too: the model is named early
MAX_TOKENS = 10**12
MAX_WINDOW = 10**9
MAX_EPOCH_S = 4e9
MAX_CWD = 4096
MAX_USAGE_SESSIONS = 64
START_SLACK_S = 5.0  # a rollout may be last written a little before the process start is read
# A Codex rollout is created right after its process starts. A same-folder rollout whose first-line
# time is further from the process start than this (or has no time at all) belongs to another
# session and is never a candidate, so a long-running process cannot take a later session's rollout.
MAX_START_GAP_S = 120.0
AMBIG_S = 2.0  # two pairs this close in gap cannot be told apart: neither is believed
MAX_LABEL = 80
PROMPT_READ_CHARS = 8192  # the prompt is cut before any masking pass sees it
MAX_ARGS_CHARS = 8192

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_MODEL = re.compile(r"[A-Za-z0-9._:/@+-]{1,64}", re.ASCII)
_EFFORT = re.compile(r"[A-Za-z0-9._-]{1,16}", re.ASCII)
_MARKS = (
    b'"session_meta"', b'"turn_context"', b'"task_started"', b'"task_complete"', b'"token_count"',
    b'"user_message"', b'"function_call"', b'"custom_tool_call"',
)

Tokens = tuple[int, int, int, int]  # input (uncached), output, cache read, cache creation


def _euid() -> int:
    return os.geteuid()


class _Dupe(ValueError):
    pass


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in items:
        if k in out:
            raise _Dupe(k)
        out[k] = v
    return out


def _no_constant(name: str) -> Any:
    raise ValueError(name)


def _loads(raw: bytes) -> object:
    """One strict JSON value from a line, or None. Never raises."""
    if len(raw) > MAX_LINE or _too_deep(raw):
        return None
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_no_constant)
    except (ValueError, RecursionError):  # includes UnicodeDecodeError, duplicate keys, NaN
        return None


def _int(v: object) -> int | None:
    """A token count: an int in 0..MAX_TOKENS, else None. A bool, float, string or huge int is None."""
    if type(v) is not int or not 0 <= v <= MAX_TOKENS:
        return None
    return v


# Control, format, surrogate, private and unassigned characters, and line and paragraph separators.
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def _clean_cwd(v: object) -> str:
    """An absolute folder name with no control, format or separator character, else ""."""
    if type(v) is not str or not 0 < len(v) <= MAX_CWD or not v.startswith("/"):
        return ""
    if any(unicodedata.category(c) in _BAD_CATEGORIES for c in v):
        return ""
    return v


def _word(v: object, rx: re.Pattern[str]) -> str:
    return v if type(v) is str and rx.fullmatch(v) is not None else ""


def _epoch(v: object) -> float | None:
    if type(v) is not int or not 0 < v < MAX_EPOCH_S:
        return None
    return float(v)


def _line_time(doc: dict) -> float | None:
    return _stamp(doc.get("timestamp"))


def _tool_label(payload: dict) -> str:
    """`name` or `name: first word`, from a tool call. Never more than the rules allow."""
    name = payload.get("name")
    if type(name) is not str or _tr._NAME_RE.fullmatch(name) is None:
        return ""
    obj = ""
    args = payload.get("arguments")
    if type(args) is str and len(args) <= MAX_ARGS_CHARS:
        doc = _loads(args.encode("utf-8", "replace"))
        if type(doc) is dict:
            cmd = doc.get("command", doc.get("cmd"))
            first = cmd[0] if type(cmd) is list and cmd else cmd
            words = first.split(None, 1) if type(first) is str else []
            word = _tr._basename(words[0]) if words else ""
            obj = word if _tr._WORD_RE.fullmatch(word) else ""
    if obj:
        obj = masked_text(obj, 200)
    return f"{name}: {obj}" if obj else name


@dataclass
class _F:
    """What is kept of one rollout file."""

    ident: tuple[int, int] = (0, 0)
    size: int = -1
    mtime_ns: int = 0  # of the last fully caught up read
    mtime: float = 0.0  # of the file now, in seconds
    offset: int = 0  # start of the first byte not yet consumed as a complete line
    head_end: int = 0
    sid: str = ""
    cwd: str = ""
    repo: str = ""
    bad: bool = False  # no usable session_meta: never matched
    created: float | None = None  # the first line's time: when the session began
    model: str = ""
    effort: str = ""
    inp: int | None = None  # running totals, only ever raised
    cached: int = 0
    out: int | None = None
    last_ctx: int | None = None
    window: int | None = None
    task_started: float | None = None
    busy: bool | None = None
    act: str = ""
    act_ts: float | None = None
    prompt: str = ""


@dataclass(frozen=True)
class CodexInfo:
    """One rollout as shown. All text is cleaned and capped; numbers are checked."""

    key: str
    session_id: str
    cwd: str
    repo: str
    model: str
    effort: str
    tokens: int | None
    ctx_pct: float | None
    task_started: float | None
    state: str  # busy, idle or unknown
    task: str
    mtime: float = 0.0
    created: float | None = field(default=None, compare=False)
    parts: Tokens | None = field(default=None, compare=False)
    act: str = field(default="", compare=False)
    act_ts: float | None = field(default=None, compare=False)


def _read_at(fd: int, start: int, want: int) -> bytes:
    buf = bytearray()
    while len(buf) < want:
        chunk = os.pread(fd, want - len(buf), start + len(buf))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


def _first_line(fd: int, size: int, budget: int) -> tuple[bytes, int]:
    """(bytes read, index of the first newline or -1): read in small blocks, at most MAX_LINE + 1
    bytes and at most `budget` bytes, and stop at the first newline."""
    buf = bytearray()
    cap = min(MAX_LINE + 1, budget)
    while len(buf) < cap and len(buf) < size:
        chunk = os.pread(fd, min(HEAD_BLOCK, cap - len(buf)), len(buf))
        if not chunk:
            break
        buf += chunk
        nl = buf.find(b"\n")
        if nl >= 0:
            return bytes(buf), nl
    return bytes(buf), -1


class RolloutReader:
    """Bounded, read-only cache of the newest rollouts under one Codex home. Thread-safe."""

    def __init__(
        self,
        codex_home: Path,
        *,
        task_labels: str = "activity",
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        recent_s: float = DEFAULT_RECENT_S,
    ) -> None:
        self.codex_home = Path(codex_home)
        self.task_labels = task_labels if task_labels in _tr.MODES else "off"
        self._max_files = max(1, min(int(max_files), MAX_FILES_LIMIT))
        self._max_bytes = max(MAX_LINE + 1, int(max_bytes))  # a pass must hold one maximal line
        self._recent_s = float(recent_s)
        self._files: dict[tuple[tuple[str, ...], str], _F] = {}
        self._lock = threading.Lock()
        self._infos: dict[str, CodexInfo] = {}

    # -- refresh --------------------------------------------------------------------------

    def refresh(self, now: float) -> str:
        """One bounded pass. "" when it ran, else a fixed reason word. Never raises."""
        try:
            return self._refresh(now)
        except Exception:  # noqa: BLE001 - optional feature; nothing may escape or be partial
            return "error"

    def _refresh(self, now: float) -> str:
        # codex_home is opened WITHOUT O_NOFOLLOW on purpose: it may be a symlink the user set.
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
            limit = min(self._max_files, MAX_CACHED)
            newest = _walk_newest(root, limit)
            budget = self._max_bytes
            seen: set[tuple[tuple[str, ...], str]] = set()
            for rel, name in newest[:limit]:
                key = (rel, name)
                seen.add(key)
                dir_fd = _open_dir_chain(root, rel)
                if dir_fd is None:
                    self._files.pop(key, None)
                    continue
                try:
                    budget -= self._update(dir_fd, key, name, budget)
                finally:
                    _close(dir_fd)
        finally:
            _close(root)
        for key in [k for k in self._files if k not in seen]:
            del self._files[key]
        infos: dict[str, CodexInfo] = {}
        for key, f in self._files.items():
            if f.bad or not f.sid:
                continue
            ik = "/".join((*key[0], key[1]))
            infos[ik] = self._info(ik, f)
        with self._lock:
            self._infos = infos
        return ""

    def _update(self, dir_fd: int, key: tuple[tuple[str, ...], str], name: str, budget: int) -> int:
        """Read what is new in one file; returns the bytes read."""
        try:
            fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC, dir_fd=dir_fd)
        except OSError:
            self._files.pop(key, None)
            return 0
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != _euid() or st.st_size > MAX_FILE_BYTES:
                self._files.pop(key, None)
                return 0
            ident = (st.st_dev, st.st_ino)
            f = self._files.get(key)
            if f is not None and f.ident == ident and f.size == st.st_size and f.mtime_ns == st.st_mtime_ns:
                return 0  # unchanged: not read again
            if f is None or f.ident != ident or st.st_size < f.offset or st.st_mtime_ns < f.mtime_ns:
                f = self._files[key] = _F(ident=ident)  # new, replaced or rewritten: start over
            f.mtime = st.st_mtime
            if budget < 1:
                return 0
            try:
                return self._read(fd, f, st, budget)
            except OSError:
                self._files.pop(key, None)
                return 0
        finally:
            _close(fd)

    def _read(self, fd: int, f: _F, st: os.stat_result, budget: int) -> int:
        """Read what is new in one file within `budget` bytes in all (every read below is capped by
        what is left); returns the bytes read. A file the budget could not finish is not marked
        unchanged, so the next pass carries on."""
        used = 0
        size = st.st_size
        if f.head_end == 0:
            head, nl = _first_line(fd, size, budget)
            used += len(head)
            if nl < 0 and len(head) < min(MAX_LINE + 1, size):
                return used  # the budget ran out inside the first line: try again next pass
            if nl < 0:
                f.bad = True
            else:
                self._meta(f, head[:nl])
            f.head_end = f.offset = nl + 1 if nl >= 0 else size
        if f.bad:  # no usable first line: never matched, never read further
            f.size, f.mtime_ns = size, st.st_mtime_ns
            return used
        pos = f.offset
        skip = size - pos > TAIL_BYTES  # a long gap: only the tail matters
        if skip:
            pos = size - TAIL_BYTES
            if f.offset == f.head_end:  # first read of a long file: its early lines too
                n = min(HEAD_SCAN, pos - f.head_end)
                if n > budget - used - 2:
                    return used  # not enough left for the early lines and a tail byte: next pass
                used += self._early(fd, f, n, st.st_mtime)
        left = budget - used - (1 if skip else 0)  # the lookbehind byte counts too
        want = min(size - pos, left)
        if size - pos <= 0:
            f.size, f.mtime_ns = size, st.st_mtime_ns
            return used
        if want <= 0:
            return used  # the budget is spent: the rest waits for the next pass
        if skip:  # one byte of lookbehind tells whether the window starts a line
            raw = _read_at(fd, pos - 1, want + 1)
            used += len(raw)
            if raw[:1] == b"\n":
                data, base = raw[1:], pos
            else:
                cut = raw.find(b"\n", 1)
                data, base = (b"", pos - 1 + len(raw)) if cut < 0 else (raw[cut + 1:], pos - 1 + cut + 1)
        else:
            data = _read_at(fd, pos, want)
            used += len(data)
            base = pos
        end = data.rfind(b"\n")
        consumed = end + 1
        partial = len(data) - consumed  # an unfinished last line
        if partial > MAX_LINE:
            consumed = len(data)  # already past the line cap: skip it, do not wait for its end
        if end >= 0:
            for raw_line in data[:end].split(b"\n"):
                self._apply(f, raw_line, st.st_mtime)
        f.offset = base + consumed
        if want >= size - pos:  # read up to the end: unchanged files are skipped from now on
            f.size, f.mtime_ns = size, st.st_mtime_ns
        return used

    def _early(self, fd: int, f: _F, n: int, mtime: float) -> int:
        """Apply the complete lines of the n bytes after the first line; returns the bytes read."""
        if n <= 0:
            return 0
        data = _read_at(fd, f.head_end, n)
        end = data.rfind(b"\n")
        if end >= 0:
            for raw_line in data[:end].split(b"\n"):
                self._apply(f, raw_line, mtime)
        return len(data)

    # -- one line -------------------------------------------------------------------------

    @staticmethod
    def _meta(f: _F, raw: bytes) -> None:
        doc = _loads(raw)
        payload = doc.get("payload") if type(doc) is dict else None
        if type(doc) is not dict or doc.get("type") != "session_meta" or type(payload) is not dict:
            f.bad = True
            return
        sid = payload.get("id")
        if type(sid) is not str or _UUID.fullmatch(sid) is None:
            f.bad = True
            return
        f.sid = sid.lower()
        f.created = _line_time(doc)
        f.cwd = _clean_cwd(payload.get("cwd"))
        git = payload.get("git")
        url = git.get("repository_url") if type(git) is dict else None
        f.repo = (_name_from_remote(url) or "") if type(url) is str and len(url) <= 2048 else ""

    def _apply(self, f: _F, raw: bytes, mtime: float) -> None:
        if not raw or not any(m in raw for m in _MARKS):
            return
        doc = _loads(raw)
        if type(doc) is not dict:
            return
        payload = doc.get("payload")
        if type(payload) is not dict:
            return
        kind, sub = doc.get("type"), payload.get("type")
        if kind == "turn_context":
            f.model = _word(payload.get("model"), _MODEL) or f.model
            f.effort = _word(payload.get("effort"), _EFFORT) or f.effort
        elif kind == "event_msg":
            if sub == "task_started":
                f.busy = True
                f.task_started = _epoch(payload.get("started_at")) or _line_time(doc) or f.task_started
                f.window = self._window(payload.get("model_context_window")) or f.window
            elif sub == "task_complete":
                f.busy = False
            elif sub == "token_count":
                self._tokens(f, payload.get("info"))
            elif sub == "user_message" and self.task_labels == "prompt":
                msg = payload.get("message")
                if type(msg) is str:
                    f.prompt = _tr.prompt_label(msg[:PROMPT_READ_CHARS]) or f.prompt
        elif (
            kind == "response_item"
            and sub in ("function_call", "custom_tool_call")
            and self.task_labels == "activity"
        ):
            label = _tool_label(payload)
            if label:
                f.act, f.act_ts = label, _line_time(doc) or mtime

    @staticmethod
    def _window(v: object) -> int | None:
        return v if type(v) is int and 0 < v <= MAX_WINDOW else None

    def _tokens(self, f: _F, info: object) -> None:
        if type(info) is not dict:
            return
        total, last = info.get("total_token_usage"), info.get("last_token_usage")
        win = self._window(info.get("model_context_window"))
        if win is not None:
            f.window = win
        if type(total) is dict:
            i, o, c = _int(total.get("input_tokens")), _int(total.get("output_tokens")), _int(total.get("cached_input_tokens"))
            # A total that goes down is not believed: the figures only ever rise. Input and output
            # are compared one by one, so a rise in one cannot hide a fall in the other.
            if (
                i is not None and o is not None
                and i >= (f.inp or 0) and o >= (f.out or 0)
                and i + o >= (f.inp or 0) + (f.out or 0)
            ):
                f.inp, f.out, f.cached = i, o, min(c or 0, i)
        if type(last) is dict:
            li, lo = _int(last.get("input_tokens")), _int(last.get("output_tokens"))
            if li is not None and lo is not None:
                f.last_ctx = li + lo

    # -- views ----------------------------------------------------------------------------

    def _info(self, key: str, f: _F) -> CodexInfo:
        have = f.inp is not None and f.out is not None
        pct = None
        if f.last_ctx is not None and f.window:
            pct = min(100.0, 100.0 * f.last_ctx / f.window)
        parts: Tokens | None = None
        if have:
            inp, out = f.inp or 0, f.out or 0
            parts = (max(0, inp - f.cached), out, f.cached, 0)
        return CodexInfo(
            key=key, session_id=f.sid, cwd=f.cwd, repo=f.repo, model=f.model, effort=f.effort,
            tokens=(f.inp or 0) + (f.out or 0) if have else None,
            ctx_pct=pct if pct is not None and math.isfinite(pct) else None,
            task_started=f.task_started,
            state="unknown" if f.busy is None else "busy" if f.busy else "idle",
            task=f.prompt, mtime=f.mtime, created=f.created, parts=parts, act=f.act, act_ts=f.act_ts,
        )

    def match(
        self, session_id: str | None, cwd: str | None, started: float, now: float, taken: set[str]
    ) -> CodexInfo | None:
        """The rollout of one live process, or None (a plain process row). Never raises. A rollout
        key in `taken` is skipped. Several processes of one pass go through `assign` instead, so
        they are paired together."""
        return self.assign([(0, session_id, cwd, started)], now, taken).get(0)

    def assign(
        self,
        reqs: Sequence[tuple[int, str | None, str | None, float]],
        now: float,
        taken: Iterable[str] = (),
    ) -> dict[int, CodexInfo]:
        """Pair the processes of one pass with rollouts. Each request is (id, hook session id or
        None, process folder or None, process start); the result maps a request id to its
        rollout, and leaves out a process with no sure match (it keeps its plain row). Never
        raises."""
        try:
            return self._assign(reqs, now, set(taken))
        except Exception:  # noqa: BLE001 - a missing label must never cost the process row
            return {}

    def _assign(
        self, reqs: Sequence[tuple[int, str | None, str | None, float]], now: float, used: set[str]
    ) -> dict[int, CodexInfo]:
        with self._lock:
            infos = sorted(self._infos.values(), key=lambda i: i.key)
        out: dict[int, CodexInfo] = {}
        by_folder: list[tuple[int, str, float]] = []
        for rid, sid, cwd, started in reqs:  # a hook record names its rollout, but is still checked
            if type(sid) is str and _UUID.fullmatch(sid):
                want = sid.lower()
                if math.isfinite(started) and math.isfinite(now):
                    # The same tests as a folder match (created time known and near the process
                    # start, written recently, not before the start). Two plausible claimants of one
                    # id are a guess, never settled by mtime, and a copy already taken counts too.
                    cands = [
                        i for i in infos
                        if i.session_id == want and i.created is not None
                        and 0 <= now - i.mtime <= self._recent_s and i.mtime >= started - START_SLACK_S
                        and abs(i.created - started) <= MAX_START_GAP_S
                    ]
                    if len(cands) == 1 and cands[0].key not in used:
                        used.add(cands[0].key)
                        out[rid] = self._label(cands[0], now)
                continue
            folder = _clean_cwd(cwd)
            if folder and math.isfinite(started) and math.isfinite(now):
                by_folder.append((rid, folder, started))
        pairs: list[tuple[float, int, str, CodexInfo]] = []  # (gap, request id, rollout key, rollout)
        for rid, folder, started in by_folder:
            for i in infos:
                if (
                    i.cwd == folder and i.key not in used and i.created is not None
                    and 0 <= now - i.mtime <= self._recent_s and i.mtime >= started - START_SLACK_S
                    and abs(i.created - started) <= MAX_START_GAP_S
                ):
                    pairs.append((abs(i.created - started), rid, i.key, i))
        pairs.sort(key=lambda p: (p[0], p[1], p[2]))
        gaps_of_req: dict[int, list[tuple[float, str]]] = {}
        gaps_of_key: dict[str, list[tuple[float, int]]] = {}
        for gap, rid, key, _info in pairs:
            gaps_of_req.setdefault(rid, []).append((gap, key))
            gaps_of_key.setdefault(key, []).append((gap, rid))
        # A near tie is a guess, and everything that takes part in one is out: a process or rollout
        # in an ambiguous pair is never assigned, so it cannot leave a false "remainder" match.
        out_r: set[int] = set()
        out_k: set[str] = set()
        for gap, rid, key, _info in pairs:
            if any(abs(g - gap) <= AMBIG_S for g, k in gaps_of_req[rid] if k != key) or any(
                abs(g - gap) <= AMBIG_S for g, r in gaps_of_key[key] if r != rid
            ):
                out_r.add(rid)
                out_k.add(key)
        done_r: set[int] = set()
        done_k: set[str] = set()
        for gap, rid, key, info in pairs:
            if rid in out_r or key in out_k or rid in done_r or key in done_k:
                continue
            done_r.add(rid)
            done_k.add(key)
            out[rid] = self._label(info, now)
        return out

    def _label(self, info: CodexInfo, now: float) -> CodexInfo:
        mode = self.task_labels
        if mode == "activity" and info.act:
            suffix = _tr._age_suffix(now - (info.act_ts or info.mtime))
            return replace(info, task=_tr._final(info.act, MAX_LABEL - len(suffix)) + suffix)
        if mode == "prompt" and info.task:
            return replace(info, task=_tr._final(info.task, MAX_LABEL))
        return replace(info, task="")

    def usage_totals(self, now: float) -> list[tuple[str, Tokens]]:
        """(session id, running token counts) for the newest sessions written recently (the same
        `recent_s` window as the match; an old rollout is not usage of today). Counts only."""
        with self._lock:
            infos = sorted(
                (i for i in self._infos.values() if 0 <= now - i.mtime <= self._recent_s),
                key=lambda i: -i.mtime,
            )
        out: list[tuple[str, Tokens]] = []
        seen: set[str] = set()
        for i in infos:
            if i.parts is not None and i.session_id not in seen:
                seen.add(i.session_id)
                out.append((i.session_id, i.parts))
            if len(out) >= MAX_USAGE_SESSIONS:
                break
        return out


class CodexSessionsSource:
    """Keeps the rollout cache fresh at its own interval. It returns no rows itself: the Codex
    source asks the reader (`reader`) about the processes it finds."""

    name = NAME

    def __init__(self, reader: RolloutReader) -> None:
        self.reader = reader

    def collect(self, ctx: Ctx) -> SourceResult:
        reason = self.reader.refresh(ctx.clock())
        if reason:
            ctx.log.debug("codex_sessions: %s", reason)  # a fixed reason word, never file content
            return SourceResult(status="absent")
        return SourceResult()

    def usage_totals(self, now: float) -> list[tuple[str, Tokens]]:
        return self.reader.usage_totals(now)
