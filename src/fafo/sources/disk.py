"""Bounded, read-only filesystem accounting; file contents are never opened."""
from __future__ import annotations

import bisect
import errno
import os
import stat
import time
from pathlib import Path

MAX_DEPTH = 48
MAX_HISTORY_ENTRIES = 100
MAX_HISTORY_SAMPLES = 200

_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def scan_tree(path: Path, max_entries: int, max_seconds: float, *, _budget=None, _children=False, _max_children=10, _free_space=False) -> dict:
    """Count regular files once per inode, keeping only the current path open."""
    result = {"bytes": 0, "inexact": False, "unreadable": 0, "newest_mtime": None}
    budget = _budget if _budget is not None else {"visited": 0, "deadline": time.monotonic() + max_seconds}
    seen = set()
    children = []
    stopped = False

    def walk(fd, depth, target):
        nonlocal stopped
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    if budget["visited"] >= max_entries or time.monotonic() >= budget["deadline"]:
                        target["inexact"] = True
                        stopped = True
                        break
                    budget["visited"] += 1
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if st.st_dev != dev:
                            continue
                        if target["newest_mtime"] is None or st.st_mtime > target["newest_mtime"]:
                            target["newest_mtime"] = st.st_mtime
                        if stat.S_ISREG(st.st_mode):
                            key = (st.st_dev, st.st_ino)
                            if key not in seen:
                                seen.add(key)
                                target["bytes"] += st.st_size
                        elif stat.S_ISDIR(st.st_mode):
                            child = {"bytes": 0, "inexact": False, "unreadable": 0, "newest_mtime": st.st_mtime}
                            if depth >= MAX_DEPTH:
                                child["inexact"] = True
                            else:
                                sub = os.open(entry.name, _FLAGS, dir_fd=fd)
                                try:
                                    substat = os.fstat(sub)
                                    if (substat.st_dev, substat.st_ino) == (st.st_dev, st.st_ino):
                                        walk(sub, depth + 1, child)
                                finally:
                                    os.close(sub)
                            target["bytes"] += child["bytes"]
                            target["unreadable"] += child["unreadable"]
                            target["inexact"] |= child["inexact"]
                            target["newest_mtime"] = max(target["newest_mtime"], child["newest_mtime"])
                            if _children and depth == 0:
                                item = {"name": entry.name, **child}
                                bisect.insort(children, ((-child["bytes"], entry.name), item))
                                if len(children) > _max_children:
                                    children.pop()
                            if stopped:
                                break
                    except OSError:
                        target["unreadable"] += 1
                        target["inexact"] = True
        except OSError:
            target["unreadable"] += 1
            target["inexact"] = True

    try:
        root = os.open(path, _FLAGS)
        try:
            dev = os.fstat(root).st_dev
            if _free_space:
                try:
                    fs = os.statvfs(root)
                    result["free_bytes"] = fs.f_bavail * fs.f_frsize
                    result["free_pct"] = 100.0 * fs.f_bavail / fs.f_blocks if fs.f_blocks else None
                except OSError:
                    result["inexact"] = True
            walk(root, 0, result)
        finally:
            os.close(root)
    except OSError:
        result["unreadable"] += 1
        result["inexact"] = True
    if _free_space:
        result.setdefault("free_bytes", None)
        result.setdefault("free_pct", None)
    if _children:
        result["children"] = [item for _, item in children]
    return result


class DiskSource:
    """Read configured trees and retain only bounded numeric history in FAFO state."""

    name = "disk"

    def __init__(self, entries, state_path, *, max_entries_per_tree=5000000,
                 max_seconds_per_tree=180.0, max_children=10, free_space_warn_pct=10.0):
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
                samples = [r for r in rows[-20000:] if isinstance(r, list) and len(r) == 5
                           and isinstance(r[0], (int, float)) and not isinstance(r[0], bool)
                           and math.isfinite(r[0]) and 0 < r[0] <= now
                           and isinstance(r[1], str) and isinstance(r[2], str)
                           and isinstance(r[3], str) and type(r[4]) is int and r[4] >= 0]
        except (ValueError, TypeError, OverflowError, RecursionError):
            samples = []
        configured = {(e["name"], e["kind"], str(Path(os.path.expanduser(e["path"]))))
                      for e in self.entries}
        samples = [r for r in samples if tuple(r[1:4]) in configured]
        result = []
        present = 0
        for entry in self.entries:
            path = Path(os.path.expanduser(entry["path"]))
            try:
                os.lstat(path)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    result.append({"name": entry["name"], "kind": entry["kind"], "status": "absent"})
                    continue
            present += 1
            budget = {"visited": 0, "deadline": time.monotonic() + self.max_seconds}
            scan = scan_tree(path, self.max_entries, self.max_seconds, _budget=budget,
                             _children=entry["kind"] == "workspace-root",
                             _max_children=self.max_children, _free_space=True)
            children = scan.pop("children", [])
            name, kind = entry["name"], entry["kind"]
            identity = (name, kind, str(path))
            samples = [r for r in samples if r[1] != name or tuple(r[1:4]) == identity]
            old = sorted((r for r in samples if tuple(r[1:4]) == identity), key=lambda r: r[0])
            previous = old[-1] if old else None
            day = next((r for r in reversed(old) if r[0] <= now - 86400), None)
            row = {"name": name, "kind": kind, "status": "ok", **scan, "free_space_warn_pct": self.free_space_warn_pct,
                   "warn_bytes": entry.get("warn_bytes"),
                   "delta_since_last": scan["bytes"] - previous[4] if previous else None,
                   "delta_24h": scan["bytes"] - day[4] if day else None}
            if kind == "workspace-root":
                for child in children:
                    newest = child.pop("newest_mtime")
                    child["age_s"] = max(0.0, now - newest)
                row["children"] = sorted(children, key=lambda c: (-c["bytes"], c["name"]))[:self.max_children]
            if row["inexact"]:
                row["delta_since_last"] = row["delta_24h"] = None
                samples = [r for r in samples if tuple(r[1:4]) != identity]
            else:
                samples.append([now, name, kind, str(path), scan["bytes"]])
            result.append(row)
        if result:
            try:
                groups = {}
                for sample in samples:
                    groups.setdefault(tuple(sample[1:4]), []).append(sample)
                keys = sorted(groups, key=lambda k: max(r[0] for r in groups[k]), reverse=True)[:MAX_HISTORY_ENTRIES]
                samples = [r for key in keys for r in sorted(groups[key], key=lambda r: r[0])[-MAX_HISTORY_SAMPLES:]]
                payload = json.dumps({"v": 1, "samples": samples[-20000:]}, allow_nan=False).encode()
                if len(payload) <= 1024 * 1024:
                    _write(self.state_path, payload)
            except Exception as exc:  # noqa: BLE001
                ctx.log.warning("disk history skipped (%s)", type(exc).__name__)
        return SourceResult(quota={"disk": result} if result else {}, status=None if present else "absent")
