"""Bounded, read-only filesystem accounting; file contents are never opened."""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def scan_tree(path: Path, max_entries: int, max_seconds: float) -> dict:
    """Count regular file sizes once per inode, without following links or crossing devices."""
    result = {"bytes": 0, "inexact": False, "unreadable": 0}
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
