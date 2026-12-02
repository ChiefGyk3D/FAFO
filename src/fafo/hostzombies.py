"""Host-wide zombies (#225): kernel state Z for processes outside any AI session.

OFF by default (`[sources.host] zombies = true` turns it on). The AI sources only walk AI-tool
processes, so a zombie owned by a desktop app or a test wrapper is never listed. This reads one
bounded process table and keeps, per zombie, the pid, the parent's name and the start time.

Bounds: at most MAX_SCAN table rows are read (the rest are not looked at; `truncated` says so) and
at most MAX_KEPT zombies are kept. Names are cleaned with sanitize_text and capped, so a control
character or an escape sequence in a process name never reaches the snapshot. Never a command line.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

from .redact import sanitize_text

MAX_SCAN = 4096  # process table rows examined per collection
MAX_KEPT = 256  # zombies kept in the snapshot
NAME_CAP = 32
UNKNOWN_PARENT = "unknown"
PROC_ATTRS = ("pid", "ppid", "name", "status", "create_time")


def _int(v: object) -> int | None:
    return v if type(v) is int and v >= 0 else None


def _name(v: object) -> str:
    return (sanitize_text(v, NAME_CAP) if type(v) is str else "") or UNKNOWN_PARENT


def scan(rows: Iterable[Any]) -> dict[str, Any]:
    """rows: dicts with PROC_ATTRS keys (any may be missing or odd; a bad row is skipped).
    Returns {"scanned": n, "truncated": bool, "procs": [{"pid", "parent", "started"}]}."""
    names: dict[int, str] = {}
    zombies: list[tuple[int, int | None, float]] = []
    scanned = 0
    truncated = False
    for row in rows:
        if scanned >= MAX_SCAN:
            truncated = True
            break
        scanned += 1
        if not isinstance(row, dict):
            continue
        pid = _int(row.get("pid"))
        if pid is None:
            continue
        names[pid] = _name(row.get("name"))
        if row.get("status") == "zombie" and len(zombies) < MAX_KEPT:
            created = row.get("create_time")
            ok = type(created) in (int, float) and math.isfinite(created) and created > 0
            zombies.append((pid, _int(row.get("ppid")), float(created) if ok else 0.0))
    procs = [
        {"pid": pid, "parent": names.get(ppid, UNKNOWN_PARENT) if ppid is not None else UNKNOWN_PARENT,
         "started": started}
        for pid, ppid, started in zombies
    ]
    return {"scanned": scanned, "truncated": truncated, "procs": procs}
