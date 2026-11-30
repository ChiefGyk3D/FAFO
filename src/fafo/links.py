"""Links from a session to its issue, pull request and git branch (#192). Read only.

Everything here is local and read only: no network call, no token, no GitHub API. Three sources:

- the git branch of the session's directory, read with one fixed `git symbolic-ref` call (an
  argument list, no shell, a minimal environment, a hard timeout and capped output, through the
  same runner attribution uses); it fails closed to "no branch";
- `issue: owner/repo#N` and `pr: owner/repo#N` lines in the human messages of the session
  transcript (the briefs), read from the same 64 KB tail the task label uses; only the matched
  reference is kept, never any other text;
- the number in a branch name such as `feat/192-links` (gives `#192`, with no repository).

A pull request is shown only when a brief names it: finding the PR of a branch needs the GitHub
API, which FAFO does not call. Every value that leaves this module is built from a strict
pattern (ASCII letters, digits and a few separators, bounded length, a number of at most seven
digits), so nothing from git or a transcript is passed on as free text.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from . import transcript
from .attribution import _DEFAULT_GIT, GIT_TIMEOUT_S, GitRunner

MAX_BRANCH = 100
MAX_TEXT = 50_000  # characters of one human message that are searched for brief lines
CACHE_MAX = 512
BRANCH_TTL_S = 30.0

_REPO = r"[A-Za-z0-9._-]{1,39}/[A-Za-z0-9._-]{1,100}"


def _line_re(key: str) -> re.Pattern[str]:
    return re.compile(
        rf"^[ \t]*{key}:[ \t]*({_REPO})?#(\d{{1,7}})(?![A-Za-z0-9])",
        re.IGNORECASE | re.MULTILINE | re.ASCII,
    )


_ISSUE_LINE = _line_re("issue")
_PR_LINE = _line_re("pr")
_BRANCH_OK = re.compile(r"[A-Za-z0-9._/][A-Za-z0-9._/-]{0,99}", re.ASCII)
_BRANCH_ISSUE = re.compile(
    r"(?:[A-Za-z]{1,20}/)?(?:(?:issue|gh)[-_]?)?(\d{1,6})(?:[-_/].*)?", re.ASCII | re.IGNORECASE
)


def _ref(pattern: re.Pattern[str], text: object) -> str:
    if type(text) is not str:
        return ""
    m = pattern.search(text[:MAX_TEXT])
    if m is None:
        return ""
    return f"{m.group(1) or ''}#{int(m.group(2))}"


def issue_from_text(text: str) -> str:
    """`owner/repo#N` or `#N` from an `issue:` line at the start of a line, else ""."""
    return _ref(_ISSUE_LINE, text)


def pr_from_text(text: str) -> str:
    """The same for a `pr:` line."""
    return _ref(_PR_LINE, text)


def issue_from_branch(branch: str) -> str:
    """`#N` from a branch such as `feat/192-links` or `issue-192`, else ""."""
    if type(branch) is not str or _BRANCH_OK.fullmatch(branch) is None:
        return ""
    m = _BRANCH_ISSUE.fullmatch(branch)
    return f"#{int(m.group(1))}" if m else ""


# -- branch ---------------------------------------------------------------------------------
_branch_cache: OrderedDict[tuple[int, str], tuple[float, str]] = OrderedDict()
_lock = threading.Lock()


def _usable_dir(path: object) -> bool:
    if type(path) is not str or not path or not os.path.isabs(path):
        return False
    try:
        return os.path.isdir(path)
    except (OSError, ValueError):
        return False


def branch_of(
    cwd: str | None, git: GitRunner | None = None, now: Callable[[], float] = time.monotonic
) -> str:
    """Current branch of a directory, or "" (not a repo, detached HEAD, a refusal, a timeout, or
    a name outside the safe pattern). One cached call per directory per BRANCH_TTL_S."""
    if not _usable_dir(cwd):
        return ""
    assert cwd is not None
    runner = git if git is not None else _DEFAULT_GIT
    key = (id(runner), cwd)
    t = now()
    with _lock:
        hit = _branch_cache.get(key)
        if hit is not None and 0 <= t - hit[0] < BRANCH_TTL_S:
            return hit[1]
    out = runner.run(["symbolic-ref", "--short", "-q", "HEAD"], cwd, GIT_TIMEOUT_S)
    name = out if type(out) is str and _BRANCH_OK.fullmatch(out) is not None else ""
    with _lock:
        _branch_cache[key] = (t, name)
        _branch_cache.move_to_end(key)
        while len(_branch_cache) > CACHE_MAX:
            _branch_cache.popitem(last=False)
    return name


# -- brief lines ----------------------------------------------------------------------------
# (projects dir, session id) -> (size, mtime_ns, issue, pr). A ref found once is kept when the
# brief later scrolls out of the tail.
_refs: OrderedDict[tuple[str, str], tuple[int, int, str, str]] = OrderedDict()


def clear_cache() -> None:
    with _lock:
        _branch_cache.clear()
        _refs.clear()


def _scan(data: bytes) -> tuple[str, str]:
    issue = pr = ""
    for doc in transcript._entries_newest_first(data):
        text = transcript._human_text(doc)
        if text is None:
            continue
        issue = issue or issue_from_text(text)
        pr = pr or pr_from_text(text)
        if issue and pr:
            break
    return issue, pr


def brief_refs(session_id: str, projects_dir: Path, now: float) -> tuple[str, str]:
    """(issue, pr) named by brief lines in the session transcript, "" for each not found. Never
    raises; any failure keeps what was found before."""
    try:
        return _brief_refs(session_id, Path(projects_dir), now)
    except Exception:  # noqa: BLE001 - links are optional; nothing may escape
        return "", ""


def _brief_refs(sid: str, projects: Path, now: float) -> tuple[str, str]:
    if type(sid) is not str or transcript._ID_RE.fullmatch(sid) is None:
        return "", ""
    key = (os.path.abspath(projects), sid)
    with _lock:
        prior = _refs.get(key)
    held = (prior[2], prior[3]) if prior else ("", "")
    chain = transcript._locate_cached(sid, projects, now)
    if chain is None:
        return held
    try:
        st = chain.st
        if prior is not None and prior[0] == st.st_size and prior[1] == st.st_mtime_ns:
            return held
        data = transcript._read_tail(chain)
        if data is None:
            return held
        issue, pr = _scan(data)
        issue, pr = issue or held[0], pr or held[1]
        with _lock:
            _refs[key] = (st.st_size, st.st_mtime_ns, issue, pr)
            _refs.move_to_end(key)
            while len(_refs) > CACHE_MAX:
                _refs.popitem(last=False)
        return issue, pr
    finally:
        chain.close()


def link_text(issue: str, pr: str) -> str:
    """`o/r#192 PR o/r#222`, `#192`, or "" for display."""
    parts = [issue] if issue else []
    if pr:
        parts.append(f"PR {pr}")
    return " ".join(parts)
