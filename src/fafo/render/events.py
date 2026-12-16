"""`fafo events`: a quiet change monitor that prints one line per meaningful change.

Meaningful changes, each compared with the previous read of the snapshot:

- a session appears (a key not seen before);
- a session goes idle (its activity moves from active to idle);
- a source goes down, or recovers from down;
- a quota value crosses 60 or 85 percent upward (the highest crossed level is shown).

The first read is a baseline and prints nothing. An unchanged snapshot prints nothing.

Output is display only. It is built from fixed labels, counts and sanitized names, never from
prompt text, command lines or config values. The monitor reads the snapshot only through
store.read_snapshot (owner, mode and size checked), sleeps a bounded interval between reads and
never prints more than RATE_MAX_LINES lines in any RATE_WINDOW_S seconds. Memory is bounded: the
state kept between reads is one entry per snapshot row (the store already caps rows), and the
events from one read are capped at MAX_EVENTS.

Pure part: state_of, diff, RateCap and format_event take no I/O. The loop, run, takes its clock,
sleep, reader and output as arguments, so tests fake all of them.
"""

from __future__ import annotations

import argparse
import math
import os
import time
from collections import deque
from collections.abc import Callable
from typing import IO, Any, NamedTuple

from ..model import Snapshot
from ..pace import FLAT_QUOTA_METADATA, quota_keys, safe_str
from ..pace import _num as pace_num
from ..redact import sanitize_text
from ..store import read_snapshot
from .view import QUOTA_CRIT_PCT, QUOTA_WARN_PCT

EXIT_OK = 0
RATE_MAX_LINES = 6  # hard cap: lines printed in any window of RATE_WINDOW_S seconds
RATE_WINDOW_S = 60.0
INTERVAL_MIN = 1.0
INTERVAL_MAX = 300.0
INTERVAL_DEFAULT = 5.0
QUOTA_THRESHOLDS = (QUOTA_WARN_PCT, QUOTA_CRIT_PCT)  # percent: the one shared pair, see view.quota_level
MAX_EVENTS = 64  # events kept from one read; the rest are counted, not stored
LABEL_MAX = 32
TEXT_MAX = 120
KNOWN_AGENTS = frozenset({"claude", "codex", "gemini", "antigravity", "copilot", "ollama"})


class Event(NamedTuple):
    kind: str  # appeared, idle, down, recovered, quota, suppressed
    subject: str  # sanitized label
    number: float  # quota: the percent now; suppressed: how many were not shown
    limit: float  # quota: the threshold crossed


class State(NamedTuple):
    sessions: dict  # "agent:id" -> (agent, activity)
    health: dict  # source name -> status
    quota: dict  # quota key -> percent (numbers only)


class Diff(NamedTuple):
    events: list
    overflow: int


def _label(text: object, cap: int = LABEL_MAX) -> str:
    return sanitize_text(safe_str(text), cap)


def _agent_label(agent: str) -> str:
    return agent if agent in KNOWN_AGENTS else "other"


def _number(value: object) -> float | None:
    return pace_num(value) if type(value) in (int, float) else None


def state_of(snap: Snapshot) -> State:
    sessions = {f"{s.agent}:{s.session_id or s.pid}": (s.agent, s.activity) for s in snap.sessions}
    health = {h.name: h.status for h in snap.health}
    quota: dict[str, float] = {}
    for provider in quota_keys(snap.quota):
        value = snap.quota[provider]
        # The collector writes provider -> window -> value; a top-level number is kept as is.
        number = _number(value)
        if number is not None:
            quota[safe_str(provider)] = number
        elif isinstance(value, dict):
            for window, nested in value.items():
                if safe_str(window) in FLAT_QUOTA_METADATA or safe_str(window).endswith("_resets_in_s"):
                    continue
                number = _number(nested)
                if number is not None:
                    quota[f"{safe_str(provider)}/{safe_str(window)}"] = number
    return State(sessions, health, quota)


def diff(prev: State | None, cur: State) -> Diff:
    """Changes from `prev` to `cur`. No previous state means a baseline: nothing is reported."""
    if prev is None:
        return Diff([], 0)
    found: list[Event] = []
    overflow = 0

    def add(event: Event) -> None:
        nonlocal overflow
        if len(found) < MAX_EVENTS:
            found.append(event)
        else:
            overflow += 1

    for key, (agent, activity) in cur.sessions.items():
        was = prev.sessions.get(key)
        if was is None:
            add(Event("appeared", _agent_label(agent), 0.0, 0.0))
        elif was[1] == "active" and activity == "idle":
            add(Event("idle", _agent_label(agent), 0.0, 0.0))
    for name, status in cur.health.items():
        was_status = prev.health.get(name)
        if status == "down" and was_status != "down":
            add(Event("down", _label(name), 0.0, 0.0))
        elif status == "ok" and was_status == "down":  # stale or absent is not healthy: silent
            add(Event("recovered", _label(name), 0.0, 0.0))
    for key, percent in cur.quota.items():
        was_percent = prev.quota.get(key, 0.0)  # a key first seen counts up from zero
        crossed = [t for t in QUOTA_THRESHOLDS if was_percent < t <= percent]
        if crossed:
            add(Event("quota", _label(key), percent, max(crossed)))
    return Diff(found, overflow)


def carry(prev: State | None, cur: State) -> State:
    """The state to remember after a read. A source that was down stays down in memory while
    it reads stale, absent or not at all, so its return to ok is still seen as a recovery."""
    if prev is None:
        return cur
    health = dict(cur.health)
    for name, was in prev.health.items():
        if was == "down" and health.get(name) not in ("ok", "down"):
            health[name] = "down"
    return State(cur.sessions, health, cur.quota)


class RateCap:
    """At most `max_lines` grants in any `window` seconds. A clock that moves backwards keeps
    the cap closed until the clock catches up, so it can never burst past the limit."""

    def __init__(self, max_lines: int = RATE_MAX_LINES, window: float = RATE_WINDOW_S) -> None:
        self.max_lines = max_lines
        self.window = window
        self._stamps: deque[float] = deque(maxlen=max_lines)

    def offer(self, now: float) -> bool:
        while self._stamps and now - self._stamps[0] >= self.window:
            self._stamps.popleft()
        if len(self._stamps) >= self.max_lines:
            return False
        self._stamps.append(now)
        return True


_TEXT = {
    "appeared": "session appeared: {s}",
    "idle": "session idle: {s}",
    "down": "source down: {s}",
    "recovered": "source recovered: {s}",
}


def format_event(event: Event, when: float) -> str:
    """One output line: a clock stamp, then fixed text with sanitized labels."""
    try:
        stamp = time.strftime("%H:%M:%S", time.localtime(when))
    except (OverflowError, OSError, ValueError):
        stamp = "--:--:--"
    if event.kind == "quota":
        text = f"quota {event.subject} crossed {event.limit:g}% (now {event.number:g}%)"
    elif event.kind == "suppressed":
        text = f"{int(event.number)} more changes not shown (rate cap)"
    else:
        text = _TEXT[event.kind].format(s=event.subject)
    return f"{stamp} {sanitize_text(text, TEXT_MAX)}"


def interval_arg(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("interval must be a number of seconds") from None
    if not math.isfinite(value) or not INTERVAL_MIN <= value <= INTERVAL_MAX:
        raise argparse.ArgumentTypeError(
            f"interval must be {INTERVAL_MIN:g} to {INTERVAL_MAX:g} seconds"
        )
    return value


def _silence_stdout(out: Any) -> None:
    """After a closed pipe, point the stream's descriptor at the null device so the interpreter
    does not print a second error while flushing at exit. Streams without a descriptor skip it."""
    try:
        fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(fd, out.fileno())
        finally:
            os.close(fd)
    except (OSError, ValueError, AttributeError):
        pass


def run(
    path: Any,
    *,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], Any],
    out: IO[str],
    cap: RateCap | None = None,
    ticks: int | None = None,
    reader: Callable[[Any], Snapshot | None] | None = None,
) -> int:
    """Read, diff, print, sleep; repeat until SIGINT, a closed pipe, or `ticks` reads (tests)."""
    take = reader if reader is not None else read_snapshot
    gate = cap if cap is not None else RateCap()
    pause = min(max(interval, INTERVAL_MIN), INTERVAL_MAX)
    prev: State | None = None
    suppressed = 0
    reads = 0
    try:
        while ticks is None or reads < ticks:
            reads += 1
            snap = take(path)
            if snap is not None:
                now = clock()
                cur = state_of(snap)
                result = diff(prev, cur)
                prev = carry(prev, cur)
                for event in result.events:
                    if gate.offer(now):
                        out.write(format_event(event, now) + "\n")
                        out.flush()
                    else:
                        suppressed += 1
                suppressed += result.overflow
                if suppressed and gate.offer(now):
                    notice = Event("suppressed", "", float(suppressed), 0.0)
                    out.write(format_event(notice, now) + "\n")
                    out.flush()
                    suppressed = 0
            sleep(pause)
    except KeyboardInterrupt:
        return EXIT_OK
    except BrokenPipeError:
        _silence_stdout(out)
        return EXIT_OK
    return EXIT_OK
