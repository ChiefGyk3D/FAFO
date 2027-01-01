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
- zombie: processes whose kernel state is Z, one line per owning session (or all unowned together)
  with the count and the oldest age. Reason code z-state.
- host zombie (#225, kind zombie, reason z-state-host): one line for zombies outside every AI session,
  read from host.zombies (the host source option `zombies`, off by default): count, the parent names
  (at most 3, cleaned and capped) with their counts, the oldest age. A zombie a session line already
  lists is not counted again. No data in the snapshot, no line.
- dead: a process running at least dead_minutes at cpu >= dead_cpu_pct whose owning session shows no
  tool call for that long. The only last-activity data in the snapshot is the task label's age suffix
  ("(75m ago)", capped at 99 minutes), so a session without that suffix is never flagged. Reason code
  cpu-no-tool-calls. The cpu is the one reading in the snapshot, not a history.
  A process that runaway or orphan lists is not listed again by zombie or dead.
- source: status down or stale, or the last good read is older than 3x the source's interval
  (measured against the snapshot time, so a dead collector is the snapshot banner's job).
- runner: a runner row that is unknown or down.
- quota: a window at or above the limit.
- pace: a window used up at pace_limit times its budget or more (see pace.py).
- no-issue: a busy local Claude session whose cwd is in a repo (project source live) and whose CPU time is moving, with no issue or PR
  found (a brief line or the branch name; see links.py). Other agents are never judged.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from .balance_pace import BalanceKey, BalanceSample, balance_paces, format_burn_text
from .model import Snapshot
from .pace import (
    FLAT_QUOTA_METADATA,
    WINDOW_SECONDS,
    compute_pace,
    iter_windows,
    pace_text,
    quota_keys,
    safe_str,
)
from .pace import _num as pace_num
from .redact import sanitize_text

DEFAULT_INTERVAL_S = 2.0  # a source the policy does not know (the collector default)
SEV_CRIT = "crit"
SEV_WARN = "warn"
_SEV_RANK = {SEV_CRIT: 0, SEV_WARN: 1}
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})

_CAP_NAME = 32
_CAP_KIND = 32
_CAP_REASON = 24
_MAX_PARENTS_NAMED = 3
_MAX_HOST_ZOMBIES = 256  # rows read from the snapshot, whatever it carries


@dataclass(frozen=True)
class AttentionPolicy:
    """Thresholds and cap. intervals: (source name, interval_s) pairs from the config."""

    enabled: bool = True
    busy_minutes: float = 30.0
    cpu_pct: float = 85.0
    orphan_minutes: float = 60.0
    dead_minutes: float = 60.0  # looks alive, is not: run and silent (no tool call) this long
    dead_cpu_pct: float = 50.0  # ... at or above this cpu
    waiting_minutes: float = 30.0
    stale_factor: float = 3.0
    quota_pct: float = 90.0
    pace_limit: float = 1.5  # quota pace (used / elapsed share) that is listed; 0 turns the rule off
    max_lines: int = 8
    no_issue: bool = True  # list active work with no issue or PR linked (links.py)
    intervals: tuple[tuple[str, float], ...] = ()


@dataclass
class AttentionItem:
    severity: str  # "crit" | "warn"
    kind: str  # stuck | waiting | runaway | orphan | zombie | dead | source | runner | quota | pace | no-issue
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


def _orphan_hits(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[tuple]:
    """(shell, its only child, shell start) for each orphan shell: one definition, two readers."""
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
            yield p, kids[0], started


def _orphans(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    for p, kid, started in _orphan_hits(snap, now, pol):
        yield AttentionItem(
            SEV_WARN, "orphan",
            f"{_s(_exe(p.cmd), _CAP_KIND)} pid {p.pid} up {_dur(now - started)}, "
            f"only child is a bare sleep (pid {kid.pid})",
            now - started,
        )


def _claimed(snap: Snapshot, now: float, pol: AttentionPolicy) -> set[int]:
    """Pids that runaway or orphan already list: one line per process."""
    out = {
        p.pid for p in snap.procs
        if (c := _num(p.cpu)) is not None and c >= pol.cpu_pct
    }
    out.update(p.pid for p, _kid, _st in _orphan_hits(snap, now, pol))
    return out


def _owner_name(sessions: dict[int, object], pid: object) -> str:
    s = sessions.get(pid) if isinstance(pid, int) else None
    if s is None:
        return f"pid {_s(pid, 20)}"
    return _s(s.name, _CAP_NAME) or _s(s.agent, _CAP_KIND)


def _zombies(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    """Kernel state Z, grouped per owning session (or all unowned together): count and oldest."""
    claimed = _claimed(snap, now, pol)
    sessions = {s.pid: s for s in snap.sessions}
    groups: dict[object, list[float]] = {}
    for p in snap.procs:
        if p.zombie is not True or p.pid in claimed:
            continue
        started = _num(p.started)
        age = max(0.0, now - started) if started is not None and started > 0 else 0.0
        groups.setdefault(p.session_pid if isinstance(p.session_pid, int) else None, []).append(age)
    for owner, ages in groups.items():
        n = len(ages)
        who = "unowned" if owner is None else f"under {_owner_name(sessions, owner)}"
        yield AttentionItem(
            SEV_WARN, "zombie",
            f"zombie {n} proc{'' if n == 1 else 's'} {who}, oldest {_dur_hm(max(ages))} "
            "(reason z-state)",
            max(ages),
        )


def _host_zombies(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    """Zombies outside every AI session (host source option zombies): one line, parents named."""
    data = snap.host.get("zombies") if isinstance(snap.host, dict) else None
    rows = data.get("procs") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return
    listed = {p.pid for p in snap.procs if p.zombie is True}
    counts: dict[str, int] = {}
    ages: list[float] = []
    n = 0
    for r in rows[:_MAX_HOST_ZOMBIES]:
        if not isinstance(r, dict) or not isinstance(r.get("pid"), int) or r["pid"] in listed:
            continue
        n += 1
        parent = _s(r.get("parent"), _CAP_NAME) or "unknown"
        counts[parent] = counts.get(parent, 0) + 1
        started = _num(r.get("started"))
        ages.append(max(0.0, now - started) if started is not None and started > 0 else 0.0)
    if n == 0:
        return
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    named = ", ".join(f"{name} {c}" for name, c in top[:_MAX_PARENTS_NAMED])
    more = len(top) - _MAX_PARENTS_NAMED
    if more > 0:
        named += f", +{more} more"
    yield AttentionItem(
        SEV_WARN, "zombie",
        f"zombie {n} proc{'' if n == 1 else 's'} outside AI sessions, parents {named}, "
        f"oldest {_dur_hm(max(ages))} (reason z-state-host)",
        max(ages),
    )


_TOOL_AGE = re.compile(r"\((>?)([0-9]{1,3})m ago\)\Z")


def _tool_age_min(task: object) -> float | None:
    """Minutes since the session's last tool call, from the task label's age suffix ("(75m ago)",
    or "(>99m ago)", at least 99). The label only carries a suffix once the call is over two minutes
    old, so no suffix, no label or a label from another mode means: not known."""
    m = _TOOL_AGE.search(task[-64:]) if isinstance(task, str) else None
    return float(m.group(2)) if m else None


def _dead(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    """Looks alive, is not: a process running and burning cpu while its owning session shows no tool
    call for the whole time. A session without last-activity data is never flagged."""
    claimed = _claimed(snap, now, pol)
    sessions = {s.pid: s for s in snap.sessions}
    for p in snap.procs:
        cpu, started = _num(p.cpu), _num(p.started)
        if p.pid in claimed or p.zombie is True or cpu is None or started is None:
            continue
        up = now - started
        if cpu < pol.dead_cpu_pct or up < pol.dead_minutes * 60:
            continue
        owner = sessions.get(p.session_pid) if isinstance(p.session_pid, int) else None
        silent = _tool_age_min(owner.task) if owner is not None else None
        if silent is None or silent < pol.dead_minutes:
            continue
        kind = _s(_exe(p.cmd), _CAP_KIND) or _s(p.agent, _CAP_KIND) or "process"
        yield AttentionItem(
            SEV_WARN, "dead",
            f"{kind} pid {p.pid} cpu {cpu:.0f}% for {_dur(up)}, session {_owner_name(sessions, p.session_pid)} "
            f"no tool call for {int(silent)}m+ (reason cpu-no-tool-calls)",
            up,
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
            and safe_str(k) not in FLAT_QUOTA_METADATA
            and not safe_str(k).endswith("_resets_in_s")
        ):
            yield _s(k, 16), float(w), flat_stale


def _quota(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    for key in quota_keys(snap.quota)[:32]:
        for win, pct, stale in _windows(snap.quota[key]):
            if pct >= pol.quota_pct:
                sev = SEV_CRIT if pct >= 100 else SEV_WARN
                note = " (stale reading)" if stale else ""
                yield AttentionItem(sev, "quota", f"quota {_s(key, 32)} {win} {pct:.0f}% used{note}")


def _pace(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    """A window burning at pace_limit times its budget or more, with its projected exhaustion.
    The LOW end of the rounding range must reach the limit, so rounding noise raises no alarm."""
    if pol.pace_limit <= 0:
        return
    for key, win, used, left, stale in iter_windows(snap.quota):
        p = None if stale else compute_pace(used, left, WINDOW_SECONDS.get(win))
        if p is not None and p.low >= pol.pace_limit:
            yield AttentionItem(
                SEV_WARN, "pace", f"quota {_s(key, 32)} {_s(win, 16)} {pace_text(p)}"
            )


def _no_issue(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    """Active work with no issue or PR linked. Only a local Claude session whose cwd is in a repo
    can be judged: project_source live. Last, activity and folder mean no repo was found in the
    cwd. Other agents have no brief or branch FAFO reads. Only while CPU time is moving."""
    if not pol.no_issue:
        return
    for s in snap.sessions:
        if s.agent != "claude" or s.pid <= 0 or s.state != "busy" or s.activity != "active":
            continue
        if s.project_source != "live" or s.issue or s.pr:  # last/activity/folder: no repo in the cwd
            continue
        started = _num(s.started)
        up = now - started if started is not None and started > 0 else 0.0
        who = _s(s.name, _CAP_NAME) or _s(s.agent, _CAP_KIND)
        yield AttentionItem(SEV_WARN, "no-issue", f"{who} active with no issue linked", up)


def _balances(
    snap: Snapshot,
    now: float,
    pol: AttentionPolicy,
    balance_history: Mapping[BalanceKey, Sequence[BalanceSample]] | None = None,
) -> Iterable[AttentionItem]:
    """Low prepaid API balance and runway exhaustion alerts, using thresholds on api_balance."""
    summary = snap.balances
    if summary is None or not isinstance(summary.accounts, list):
        return
    warn = _num(summary.warn_below)
    crit = _num(summary.crit_below)
    warn_runway = _num(getattr(summary, "warn_runway_hours", 8.0))
    crit_runway = _num(getattr(summary, "crit_runway_hours", 2.0))
    stale_after = _num(getattr(summary, "stale_after_s", 1800.0))
    if stale_after is None or stale_after <= 0:
        stale_after = 1800.0
    paces = balance_paces(summary, balance_history, now)
    for acct in summary.accounts[:64]:
        avail = _num(acct.available)
        if avail is None:
            continue
        cap = _num(acct.captured_at)
        is_stale = (acct.stale is True) or (
            cap is not None and cap > 0 and (now - cap) > stale_after
        )
        age = max(0.0, now - cap) if cap is not None and cap > 0 else 0.0
        sev: str | None = None
        if crit is not None and crit > 0 and avail <= crit:
            sev = SEV_CRIT
        elif warn is not None and warn > 0 and avail <= warn:
            sev = SEV_WARN
        prov = _s(acct.provider, _CAP_NAME)
        cur = _s(acct.currency, 8) or "USD"
        if sev is not None:
            amount = (
                f"-${abs(avail):,.2f}"
                if cur == "USD" and avail < 0
                else (f"${avail:,.2f}" if cur == "USD" else f"{cur} {avail:,.2f}")
            )
            note = " (stale reading)" if is_stale else ""
            yield AttentionItem(sev, "balance", f"balance {prov} low ({amount}){note}", age)
        elif is_stale:
            yield AttentionItem(
                SEV_WARN, "balance", f"balance {prov} stale reading ({_dur(age)} old)", age
            )
        if not is_stale and sev != SEV_CRIT:
            pace = paces.get((safe_str(acct.provider).lower(), cur))
            if pace is not None:
                runway_sev: str | None = None
                if crit_runway is not None and crit_runway > 0 and pace.runway_hours <= crit_runway:
                    runway_sev = SEV_CRIT
                elif (
                    warn_runway is not None and warn_runway > 0 and pace.runway_hours <= warn_runway
                ):
                    runway_sev = SEV_WARN
                if runway_sev is not None:
                    yield AttentionItem(
                        runway_sev,
                        "balance",
                        f"balance {prov} {format_burn_text(pace, cur)}",
                        age,
                    )


def _disk(snap: Snapshot, now: float, pol: AttentionPolicy) -> Iterable[AttentionItem]:
    rows = snap.quota.get("disk") if isinstance(snap.quota, dict) else None
    if not isinstance(rows, list):
        return
    for row in rows[:100]:
        if not isinstance(row, dict) or row.get("status") != "ok":
            continue
        name = _s(row.get("name", ""), 64)
        size, warn = _num(row.get("bytes")), _num(row.get("warn_bytes"))
        free, threshold = _num(row.get("free_pct")), _num(row.get("free_space_warn_pct"))
        if size is not None and warn is not None and size >= 0 and warn >= 0 and size > warn:
            yield AttentionItem(SEV_WARN, "disk", f"disk {name} exceeds size warning")
        if free is not None and threshold is not None and 0 <= free < threshold <= 100:
            yield AttentionItem(SEV_WARN, "disk", f"disk {name} free space {free:.0f}%")


def compute_attention(
    snap: Snapshot,
    now: float,
    policy: AttentionPolicy,
    *,
    balance_history: Mapping[BalanceKey, Sequence[BalanceSample]] | None = None,
) -> list[AttentionItem]:
    """Every item, ordered by severity (crit first), then age (older first), then text. The
    caller applies the line cap."""
    if not policy.enabled or _num(now) is None:
        return []
    items: list[AttentionItem] = []
    for rule in (
        _stuck,
        _waiting,
        _runaway,
        _orphans,
        _zombies,
        _host_zombies,
        _dead,
        _sources,
        _runners,
        _quota,
        _pace,
        _disk,
        _no_issue,
    ):
        items.extend(rule(snap, now, policy))
    items.extend(_balances(snap, now, policy, balance_history=balance_history))
    items.sort(key=lambda i: (_SEV_RANK.get(i.severity, 9), -i.age, i.text))
    return items
