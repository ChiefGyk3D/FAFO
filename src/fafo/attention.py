"""NEEDS ATTENTION: what a human should look at, derived from one snapshot.

Pure: one function over data already collected. No I/O, no clock of its own, no polling. Every
line carries ids, kinds, numbers and a short reason, never prompt text; everything shown passes
through sanitize_text and a length cap.

What each rule can honestly say (the snapshot decides):
- stuck: the snapshot records when a session process started, not when it became busy, and no
  per-session progress signal exists besides the CPU activity word. So a session is listed when it
  is busy, its CPU time is flat (activity idle) and the session is older than the limit. The line
  says so ("busy start not recorded"). Unknown activity is never listed.
- waiting: a session whose state is waiting (input needed) for at least the limit, process-backed
  or not (a cloud task has pid 0). The snapshot has no waiting-since time, so the session's age
  stands in for it and the line says so ("wait start not recorded"). The line carries the session name and the age only, never prompt text.
- runaway: a process or session at or above the CPU limit.
- orphan: a shell older than the limit whose only child in the snapshot is a bare sleep.
- source: status down or stale, or the last good read is older than 3x the source's interval
  (measured against the snapshot time, so a dead collector is the snapshot banner's job).
- runner: a runner row that is unknown or down.
- quota: a window at or above the limit.
- pace: a window used up at pace_limit times its budget or more (see pace.py).
- no-issue: a busy local Claude session in a repo whose CPU time is moving, with no issue or PR
  found (a brief line or the branch name; see links.py). Other agents are never judged.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .model import Snapshot
from .pace import WINDOW_SECONDS, compute_pace, iter_windows, pace_text, safe_str
from .pace import _num as pace_num
from .redact import sanitize_text

DEFAULT_INTERVAL_S = 2.0  # a source the policy does not know (the collector default)
SEV_CRIT = "crit"
SEV_WARN = "warn"
_SEV_RANK = {SEV_CRIT: 0, SEV_WARN: 1}
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_FLAT_META = frozenset({"as_of", "stale"})
_CAP_NAME = 32
_CAP_KIND = 32
_CAP_REASON = 24


@dataclass(frozen=True)
class AttentionPolicy:
    """Thresholds and cap. intervals: (source name, interval_s) pairs from the config."""

    enabled: bool = True
    busy_minutes: float = 30.0
    cpu_pct: float = 85.0
    orphan_minutes: float = 60.0
    waiting_minutes: float = 30.0
    stale_factor: float = 3.0
    quota_pct: float = 90.0
    pace_limit: float = 1.5  # quota pace (used / elapsed share) that is listed; 0 turns the rule off
    max_lines: int = 8
    intervals: tuple[tuple[str, float], ...] = ()


@dataclass
class AttentionItem:
    severity: str  # "crit" | "warn"
    kind: str  # stuck | waiting | runaway | orphan | source | runner | quota | pace | no-issue
    text: str
    age: float = 0.0  # seconds, for ordering within a severity (older first)


def _s(value: object, cap: int) -> str:
    return sanitize_text(safe_str(value), cap)


_num = pace_num  # total: a huge integer is not a number (no OverflowError)


def _exe(cmd: object) -> str:
    words = cmd.split(None, 1) if isinstance(cmd, str) else []
    return words[0].rsplit("/", 1)[-1] if words else ""


def _dur(seconds: float) -> str:
    n = max(0, int(_num(seconds) or 0))
    if n < 60:
        return f"{n}s"
    if n < 3600:
        return f"{n // 60}m"
    if n < 86400:
        return f"{n // 3600}h"
    return f"{n // 86400}d"


def _dur_hm(seconds: float) -> str:
    """Like _dur but keeps minutes under a day: 4h25m."""
    n = max(0, int(_num(seconds) or 0))
    if n < 3600 or n >= 86400:
        return _dur(n)
    h, m = divmod(n // 60, 60)
    return f"{h}h{m:02d}m" if m else f"{h}h"


def _waiting(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    for s in snap.sessions:
        if s.state != "waiting":
            continue
        started = _num(s.started)
        if started is None or started <= 0:
            continue
        up = now - started
        if up < pol.waiting_minutes * 60:
            continue
        who = _s(s.name, _CAP_NAME) or _s(s.agent, _CAP_KIND)
        # A cloud task (pid 0) carries its creation time; a local session its process start.
        basis = "since created, " if s.pid <= 0 else ""
        yield AttentionItem(
            SEV_WARN, "waiting",
            f"{who} waiting for input {_dur_hm(up)} ({basis}wait start not recorded)",
            up,
        )


def _stuck(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    for s in snap.sessions:
        if s.pid <= 0 or s.state != "busy" or s.activity != "idle":
            continue
        started = _num(s.started)
        if started is None or started <= 0:
            continue
        up = now - started
        if up < pol.busy_minutes * 60:
            continue
        who = _s(s.name, _CAP_NAME) or _s(s.agent, _CAP_KIND)
        yield AttentionItem(
            SEV_WARN, "stuck",
            f"session {who} pid {s.pid} busy, cpu flat, up {_dur(up)} (busy start not recorded)",
            up,
        )


def _runaway(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    for s in snap.sessions:
        cpu = _num(s.cpu)
        if s.pid > 0 and cpu is not None and cpu >= pol.cpu_pct:
            yield AttentionItem(
                SEV_WARN, "runaway",
                f"runaway {_s(s.agent, _CAP_KIND)} session pid {s.pid} cpu {cpu:.0f}%",
                max(0.0, now - (_num(s.started) or now)),
            )
    for p in snap.procs:
        cpu = _num(p.cpu)
        if cpu is not None and cpu >= pol.cpu_pct:
            kind = _s(_exe(p.cmd), _CAP_KIND) or _s(p.agent, _CAP_KIND) or "process"
            yield AttentionItem(
                SEV_WARN, "runaway", f"runaway {kind} pid {p.pid} cpu {cpu:.0f}%",
                max(0.0, now - (_num(p.started) or now)),
            )


def _orphans(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    children: dict[int, list] = {}
    for p in snap.procs:
        children.setdefault(p.ppid, []).append(p)
    for p in snap.procs:
        if _exe(p.cmd) not in _SHELLS:
            continue
        started = _num(p.started)
        if started is None or now - started < pol.orphan_minutes * 60:
            continue
        kids = children.get(p.pid, [])
        if len(kids) == 1 and _exe(kids[0].cmd) == "sleep":
            yield AttentionItem(
                SEV_WARN, "orphan",
                f"{_s(_exe(p.cmd), _CAP_KIND)} pid {p.pid} up {_dur(now - started)}, "
                f"only child is a bare sleep (pid {kids[0].pid})",
                now - started,
            )


def _sources(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    intervals = dict(pol.intervals)
    for h in snap.health:
        name = _s(h.name, _CAP_NAME)
        last = _num(h.last_ok)
        age = max(0.0, snap.taken - last) if last is not None and last > 0 else None
        seen = f"last ok {_dur(age)} before the snapshot" if age is not None else "never ok"
        if h.status == "down":
            yield AttentionItem(SEV_CRIT, "source", f"source {name} down, {seen}", age or 0.0)
        elif h.status == "stale":
            yield AttentionItem(SEV_WARN, "source", f"source {name} stale, {seen}", age or 0.0)
        elif h.status == "ok" and age is not None:
            every = _num(intervals.get(h.name)) or DEFAULT_INTERVAL_S
            if age > pol.stale_factor * every:
                yield AttentionItem(
                    SEV_WARN, "source",
                    f"source {name} stale, {seen} (limit {_dur(pol.stale_factor * every)})", age,
                )


def _runners(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    for r in snap.runners:
        if r.state in ("down", "unknown"):
            sev = SEV_CRIT if r.state == "down" else SEV_WARN
            yield AttentionItem(sev, "runner", f"runner {_s(r.name, _CAP_NAME)} {_s(r.state, 16)}")


def _windows(val: object) -> Iterable[tuple[str, float, bool]]:
    """(window name, percent used, stale) for both quota row shapes."""
    if not isinstance(val, dict):
        return
    flat_stale = val.get("stale") is True or _num(val.get("stale")) == 1.0
    for k in sorted(val, key=safe_str)[:8]:
        w = val[k]
        if isinstance(w, dict) and "used_pct" in w:
            pct = _num(w.get("used_pct"))
            if pct is not None:
                yield _s(k, 16), pct, w.get("stale") is True
        elif (
            _num(w) is not None
            and not isinstance(w, bool)
            and safe_str(k) not in _FLAT_META
            and not safe_str(k).endswith("_resets_in_s")
        ):
            yield _s(k, 16), float(w), flat_stale


def _quota(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    for key in sorted(snap.quota, key=safe_str)[:32]:
        for win, pct, stale in _windows(snap.quota[key]):
            if pct >= pol.quota_pct:
                sev = SEV_CRIT if pct >= 100 else SEV_WARN
                note = " (stale reading)" if stale else ""
                yield AttentionItem(sev, "quota", f"quota {_s(key, 32)} {win} {pct:.0f}% used{note}")


def _pace(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    """A window burning at pace_limit times its budget or more, with its projected exhaustion."""
    if pol.pace_limit <= 0:
        return
    for key, win, used, left, stale in iter_windows(snap.quota):
        p = None if stale else compute_pace(used, left, WINDOW_SECONDS.get(win))
        if p is not None and p.ratio >= pol.pace_limit:
            yield AttentionItem(
                SEV_WARN, "pace", f"quota {_s(key, 32)} {_s(win, 16)} {pace_text(p)}"
            )


def _no_issue(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    """Active work with no issue or PR linked. Only a local Claude session in a repo can be judged
    (other agents have no brief or branch FAFO reads), and only while its CPU time is moving."""
    for s in snap.sessions:
        if s.agent != "claude" or s.pid <= 0 or s.state != "busy" or s.activity != "active":
            continue
        if s.project_source == "folder" or s.issue or s.pr:
            continue
        started = _num(s.started)
        up = now - started if started is not None and started > 0 else 0.0
        who = _s(s.name, _CAP_NAME) or _s(s.agent, _CAP_KIND)
        yield AttentionItem(SEV_WARN, "no-issue", f"{who} active with no issue linked", up)


def compute_attention(snap: Snapshot, now: float, policy: AttentionPolicy) -> list[AttentionItem]:
    """Every item, ordered by severity (crit first), then age (older first), then text. The
    caller applies the line cap."""
    if not policy.enabled or _num(now) is None:
        return []
    items: list[AttentionItem] = []
    for rule in (_stuck, _waiting, _runaway, _orphans, _sources, _runners, _quota, _pace, _no_issue):
        items.extend(rule(snap, now, policy))
    items.sort(key=lambda i: (_SEV_RANK.get(i.severity, 9), -i.age, i.text))
    return items
