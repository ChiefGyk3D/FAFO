"""Bounded, read-only filesystem accounting; file contents are never opened."""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def scan_tree(path: Path, max_entries: int, max_seconds: float) -> dict:
    """Count regular file sizes once per inode, without following links or crossing devices."""
    result = {"bytes": 0, "inexact": False, "unreadable": 0, "newest_mtime": None}
    deadline = time.monotonic() + max_seconds
    seen = set()
    stack = []
    try:
        root = os.open(path, _FLAGS)
        stack.append(root)
        dev = os.fstat(root).st_dev
        visited = 0
        while stack:
            fd = stack.pop()
            try:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if visited >= max_entries or time.monotonic() >= deadline:
                            result["inexact"] = True
                            break
                        visited += 1
                        try:
                            st = entry.stat(follow_symlinks=False)
                            if st.st_dev != dev:
                                continue
                            if result["newest_mtime"] is None or st.st_mtime > result["newest_mtime"]:
                                result["newest_mtime"] = st.st_mtime
                            if stat.S_ISREG(st.st_mode):
                                key = (st.st_dev, st.st_ino)
                                if key not in seen:
                                    seen.add(key)
                                    result["bytes"] += st.st_size
                            elif stat.S_ISDIR(st.st_mode):
                                sub = os.open(entry.name, _FLAGS, dir_fd=fd)
                                substat = os.fstat(sub)
                                if substat.st_dev == dev and (substat.st_dev, substat.st_ino) == (st.st_dev, st.st_ino):
                                    stack.append(sub)
                                else:
                                    os.close(sub)
                        except OSError:
                            result["unreadable"] += 1
                            result["inexact"] = True
                if result["inexact"] and (visited >= max_entries or time.monotonic() >= deadline):
                    break
            except OSError:
                result["unreadable"] += 1
                result["inexact"] = True
            finally:
                os.close(fd)
    except OSError:
        result["unreadable"] += 1
        result["inexact"] = True
    finally:
        for fd in stack:
            os.close(fd)
    return result


class DiskSource:
    """Read configured trees and retain only bounded numeric history in FAFO state."""

    name = "disk"

    def __init__(self, entries, state_path, *, max_entries_per_tree=100000,
                 max_seconds_per_tree=2.0, max_children=10, free_space_warn_pct=10.0):
        self.entries = entries
        self.state_path = Path(state_path)
        self.max_entries = max_entries_per_tree
        self.max_seconds = max_seconds_per_tree
        self.max_children = max_children
        self.free_space_warn_pct = free_space_warn_pct

    def collect(self, ctx):
        import json
        import math
        from ..history import _read_bytes, _write
        from ..source import SourceResult

        now = ctx.clock()
        samples = []
        try:
            raw = _read_bytes(self.state_path)
            doc = json.loads(raw) if raw else {}
            rows = doc.get("samples", []) if isinstance(doc, dict) else []
            if isinstance(rows, list):
                samples = [r for r in rows[-20000:] if isinstance(r, list) and len(r) == 4
                           and isinstance(r[0], (int, float)) and not isinstance(r[0], bool)
                           and math.isfinite(r[0]) and 0 < r[0] <= now
                           and isinstance(r[1], str) and isinstance(r[2], str)
                           and type(r[3]) is int and r[3] >= 0]
        except (ValueError, TypeError, OverflowError, RecursionError):
            samples = []
        result = []
        present = 0
        for entry in self.entries:
            path = Path(os.path.expanduser(entry["path"]))
            if not path.exists():
                result.append({"name": entry["name"], "kind": entry["kind"], "status": "absent"})
                continue
            present += 1
            scan = scan_tree(path, self.max_entries, self.max_seconds)
            try:
                fs = os.statvfs(path)
                free = fs.f_bavail * fs.f_frsize
                pct = 100.0 * fs.f_bavail / fs.f_blocks if fs.f_blocks else None
            except OSError:
                free, pct = None, None
                scan["inexact"] = True
            name, kind = entry["name"], entry["kind"]
            old = sorted((r for r in samples if r[1] == name and r[2] == kind), key=lambda r: r[0])
            previous = old[-1] if old else None
            day = next((r for r in reversed(old) if r[0] <= now - 86400), None)
            row = {"name": name, "kind": kind, "status": "ok", **scan, "free_bytes": free, "free_pct": pct,
                   "free_space_warn_pct": self.free_space_warn_pct,
                   "warn_bytes": entry.get("warn_bytes"),
                   "delta_since_last": scan["bytes"] - previous[3] if previous else None,
                   "delta_24h": scan["bytes"] - day[3] if day else None}
            if kind == "workspace-root":
                children = []
                deadline = time.monotonic() + self.max_seconds
                try:
                    with os.scandir(path) as it:
                        for i, child in enumerate(it):
                            if i >= self.max_entries or time.monotonic() >= deadline:
                                row["inexact"] = True
                                break
                            try:
                                if child.is_dir(follow_symlinks=False):
                                    st = child.stat(follow_symlinks=False)
                                    size = scan_tree(Path(child.path), self.max_entries, max(0.000001, deadline - time.monotonic()))
                                    newest = max(st.st_mtime, size.pop("newest_mtime") or st.st_mtime)
                                    children.append({"name": child.name, **size,
                                                     "age_s": max(0.0, now - newest)})
                            except OSError:
                                row["inexact"] = True
                    row["children"] = sorted(children, key=lambda c: (-c["bytes"], c["name"]))[:self.max_children]
                except OSError:
                    row["children"] = []
                    row["inexact"] = True
            result.append(row)
            if not row["inexact"]:
                samples.append([now, name, kind, scan["bytes"]])
        if result:
            try:
                payload = json.dumps({"v": 1, "samples": samples[-20000:]}, allow_nan=False).encode()
                if len(payload) <= 1024 * 1024:
                    _write(self.state_path, payload)
            except Exception as exc:  # noqa: BLE001
                ctx.log.warning("disk history skipped (%s)", type(exc).__name__)
        return SourceResult(quota={"disk": result} if result else {}, status=None if present else "absent")
