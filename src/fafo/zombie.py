"""Kernel process state Z (exited, not yet reaped), read the same way by every process source.

A zombie keeps its pid and parent but loses its command line, memory and working directory:
psutil then returns an empty command line or raises ZombieProcess for most readers. So a source
reads the state FIRST and builds a minimal row for a zombie instead of dropping it.
"""

from __future__ import annotations

import math
from typing import Any

from .redact import sanitize_text

PLACEHOLDER_NAME = "defunct"  # shown when even the process name cannot be read
_NAME_CAP = 32


def is_zombie(p: Any) -> bool:
    """True when the kernel process state is Z. Total: a handle with no status(), a vanished
    process or any odd reading is simply not a zombie."""
    try:
        return p.status() == "zombie"  # psutil.STATUS_ZOMBIE
    except Exception:  # noqa: BLE001 - the state is optional; nothing may escape
        return False


def zombie_name(p: Any) -> str:
    """The process name (comm) cleaned and capped, or a fixed placeholder when unreadable."""
    try:
        name = p.name()
    except Exception:  # noqa: BLE001 - a zombie often cannot be read
        return PLACEHOLDER_NAME
    return (sanitize_text(name, _NAME_CAP) if type(name) is str else "") or PLACEHOLDER_NAME


def safe_call(fn: Any, cast: Any, default: Any) -> Any:
    """cast(fn()) or default when either raises, or the value is a non-finite number (each optional
    accessor of a zombie is wrapped singly)."""
    try:
        out = cast(fn())
    except Exception:  # noqa: BLE001
        return default
    return default if isinstance(out, float) and not math.isfinite(out) else out
