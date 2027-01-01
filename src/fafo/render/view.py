"""Shared view model for every renderer (table, JSON, TUI, Claude pane).

Pure: build_views does no I/O and emits no terminal control codes. Every string
that came from a snapshot passes through sanitize_text and a length cap here, so
renderers can print the fields as they are. read_views is the one function that
touches the filesystem, through store.read_snapshot.
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..activity import clean_activity
from ..attention import AttentionItem, AttentionPolicy, compute_attention
from ..balance_pace import (
    BalanceKey,
    BalanceSample,
    balance_paces,
    format_burn_text,
    read_balance_history,
)
from ..config import DEFAULT_BORING_PROCS as DEFAULT_BORING
from ..history import read_sparks
from ..model import (
    DEFAULT_LLM_NAME,
    MAX_LLM_SERVERS,
    BalanceSummary,
    LlmServer,
    Proc,
    Runner,
    Session,
    Snapshot,
    SourceHealth,
    Stamped,
)
from ..pace import FLAT_QUOTA_METADATA, PacePolicy, quota_keys, safe_str, window_pace_text
from ..pace import _num as pace_num
from ..redact import sanitize_text
from ..store import read_snapshot
from ..usage import MAX_TOKENS, UsageData, UsageLine, UsagePolicy, build_usage, read_usage, tok_text

MAX_SESSIONS = 200
MAX_CHILDREN = (
    256  # rows kept per session for children and for expanded helpers; the rest are counted
)
MAX_GROUP_ROWS = 256
MAX_RUNNERS = 64
MAX_JOB_ROWS = 64
MAX_MODELS = 32
MAX_QUOTA = 32
MAX_HINT = 100  # characters of the down hint
MAX_HINT_SOURCES = 3  # names listed before "+N more"

# Quota levels. The one place the thresholds live: the TUI page, the table and the
# Claude pane all read the level this module computes. Constants in code, not user input.
QUOTA_WARN_PCT = 60.0  # at or above: warn
QUOTA_CRIT_PCT = 85.0  # at or above: crit
LEVEL_OK, LEVEL_WARN, LEVEL_CRIT = "ok", "warn", "crit"
_LEVEL_RANK = {LEVEL_OK: 0, LEVEL_WARN: 1, LEVEL_CRIT: 2}

HOT_CPU = 5.0  # percent: a boring process at or above this stays visible
# A session has an ISSUE when one of its processes reaches either limit (module constants, never
# user input). Only flagged sessions show child lines while the Sessions block is collapsed.
CHILD_CPU_ISSUE_PCT = 50.0  # percent of one core
CHILD_MEM_ISSUE_MB = 1024
MAX_ISSUE_CHILDREN = 8  # offending child rows kept per session; the flag counts the rest
MAX_HELPER_NAMES = 3
MAX_ATTACHED = 16  # rows per OTHER AI or CI block of one project; the summary counts them all

UNKNOWN = "?"
NO_COLLECTOR_TEXT = "collector not running"
UNKNOWN_SESSION_TEXT = "unknown session"
CLOUD_GROUP = "copilot cloud"

_STATE_RANK = {"busy": 0, "waiting": 1, "idle": 2}
_GROUP_ORDER = ("codex", "gemini", "antigravity", "other")

# Per-field caps (characters), applied after sanitizing.
_CAP_NAME = 64
_CAP_ID = 128
_CAP_PROJECT = 64
ACTIVITY_MARK = " (from activity)"
_CAP_TASK = 120
_CAP_CMD = 200
_CAP_SHORT = 64
_CAP_PATH = 128


def _s(value: object, cap: int) -> str:
    return sanitize_text(safe_str(value), cap)


_num = pace_num  # total: a huge integer is not a number (no OverflowError)


def age_text(seconds: float | None) -> str:
    """Compact age: 6s, 2m, 3h, 2d. None is unknown."""
    seconds = _num(seconds)
    if seconds is None:
        return UNKNOWN
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def down_hint(
    health: list[SourceHealth],
    now: float,
    cap: int = MAX_HINT,
    llms: Sequence[LlmServer] = (),
    runners: Sequence[Runner] = (),
) -> str:
    """One scrubbed line naming the sources that are down or unreachable, "" when none is.

    The one helper behind the table, the TUI, the pane and `fafo line`. It reads only fields
    already in the snapshot: a health status of "down", an Ollama server with reachable False
    (a partial outage leaves its health "stale"), a runner in state "down". The text reads
    "down: ollama, last ok 3m". Several sources are joined with "; " and the list ends in
    "+N more" past MAX_HINT_SOURCES. The result is at most `cap` characters.
    """
    ok_at = {h.name: h.last_ok for h in health}
    found: dict[str, float] = {h.name: h.last_ok for h in health if h.status == "down"}
    for srv in llms:
        if not srv.reachable:
            found.setdefault(srv.name, srv.last_ok if srv.last_ok > 0 else ok_at.get(srv.name, 0.0))
    if any(r.state == "down" for r in runners):
        found.setdefault("runners", ok_at.get("runners", 0.0))
    if not found or cap <= 0:
        return ""
    items = list(found.items())
    parts = [
        f"{_s(name, _CAP_SHORT)}, last ok {age_text(now - ok) if ok > 0 else UNKNOWN}"
        for name, ok in items[:MAX_HINT_SOURCES]
    ]
    text = "down: " + "; ".join(parts)
    if len(items) > MAX_HINT_SOURCES:
        text += f"; +{len(items) - MAX_HINT_SOURCES} more"
    if len(text) <= cap:
        return text
    return "..."[:cap] if cap <= 3 else text[: cap - 3] + "..."


def elapsed_text(seconds: float | None) -> str:
    """Run time: 42s, 5m10s, 1h12m. None or non-positive input is unknown."""
    seconds = _num(seconds)
    if seconds is None or seconds < 0:
        return UNKNOWN
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def size_text(n: float | None) -> str:
    n = _num(n)
    if n is None or n < 0:
        return UNKNOWN
    units = ("B", "K", "M", "G", "T")
    v = float(n)
    i = 0
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    return f"{v:.0f}{units[i]}" if v >= 10 or i == 0 else f"{v:.1f}{units[i]}"


def pct_text(v: object) -> str:
    n = _num(v)
    if n is None or n < 0:
        return UNKNOWN
    return f"{n:.0f}%"


def child_issue(cpu: object, rss: object) -> str:
    """The ONE issue rule: "" for a healthy process, else why it is flagged, such as
    `cpu 96%` or `mem 1.5G` (both, space separated). Unknown or invalid numbers never flag."""
    c, r = _num(cpu), _num(rss)
    parts = []
    if c is not None and c >= CHILD_CPU_ISSUE_PCT:
        parts.append(f"cpu {pct_text(c)}")
    if r is not None and r >= CHILD_MEM_ISSUE_MB * 1024 * 1024:
        parts.append(f"mem {size_text(r)}")
    return " ".join(parts)


def _metric(v: float, fmt: str) -> str:
    """Runner metrics: negative (unknown, -1.0) shows as ?."""
    n = _num(v)
    if n is None or n < 0:
        return UNKNOWN
    return fmt.format(n)


@dataclass
class SourceView:
    name: str
    status: str
    age: str


@dataclass
class HostView:
    load: str = ""
    cpu: str = ""
    mem: str = ""
    gpu: str = ""


@dataclass
class ProcNode:
    pid: int
    agent: str
    cmd: str
    cpu: str
    rss: str
    stale: bool = False
    age: str = ""
    activity: str = "unknown"  # active, idle or unknown (CPU time over recent samples)
    reason: str = ""  # child_issue text when this process is over a limit, else ""
    # Time since the process started; set for unattached rows only, "" unknown. It ticks every
    # second, so it stays out of equality: the TUI compares views to skip rebuilds.
    elapsed: str = field(default="", compare=False)
    # True when the process is another AI's (codex, gemini) owned by a session: it is listed in
    # its project's OTHER AI block, so the session's own process list leaves it out.
    other_ai: bool = False


@dataclass(frozen=True)
class HelperPolicy:
    """Which of a session's processes collapse into one summary row."""

    collapse: bool = True
    boring: frozenset[str] = frozenset(DEFAULT_BORING)
    # The NEEDS ATTENTION thresholds ride with this policy: every caller already passes it.
    attention: AttentionPolicy = field(default_factory=AttentionPolicy)
    pace: PacePolicy = field(default_factory=PacePolicy)  # the quota pace text; see pace.py
    usage: UsagePolicy = field(default_factory=UsagePolicy)  # token caps; see usage.py


def policy_from_config(cfg: object) -> HelperPolicy:
    """The policy for a loaded Config (its two helper options)."""
    attention = getattr(cfg, "attention", AttentionPolicy())
    intervals = tuple(
        (str(name), float(sc.interval_s)) for name, sc in getattr(cfg, "sources", {}).items()
    )
    pace = getattr(cfg, "pace", PacePolicy())
    return HelperPolicy(
        collapse=bool(getattr(cfg, "collapse_helpers", True)),
        boring=frozenset(getattr(cfg, "boring_procs", DEFAULT_BORING)),
        attention=replace(
            attention, intervals=intervals, pace_limit=pace.pace_warn if pace.enabled else 0.0
        ),
        pace=pace,
        usage=getattr(cfg, "usage", UsagePolicy()),
    )


def helper_summary(count: int, names: list[str]) -> str:
    """`+16 helpers (sleep x6, bash x4, cat x3)`; count is the exact number collapsed."""
    return f"+{count} helpers ({', '.join(names)})"


@dataclass
class SessionNode:
    name: str
    session_id: str
    address: str
    pid: int
    agent: str
    project: str
    project_rule: str
    task: str
    state: str
    branch: str
    worktree: str
    elapsed: str
    cpu: str
    rss: str
    is_current: bool = False
    stale: bool = False
    age: str = ""
    children: list[ProcNode] = field(default_factory=list)
    children_hidden: int = 0
    # Boring helper processes folded into one summary row (see HelperPolicy). `collapsed` is
    # the exact count; `helpers` keeps the rows for the TUI expand (capped, never exported).
    collapsed: int = 0
    collapsed_names: list[str] = field(default_factory=list)
    helpers: list[ProcNode] = field(default_factory=list)
    helpers_hidden: int = 0
    project_source: str = "live"
    activity: str = "unknown"
    link_issue: str = ""  # links.py: `owner/repo#N` or `#N`; "" when none was found
    link_pr: str = ""
    # Codex rollout facts (#228; additive, "" when unknown): `gpt-5 high`, `1.3M tok ctx 21%`.
    model: str = ""
    tokens: str = ""
    # Collapsed Sessions block (additive; the pane tolerates files without them):
    label: str = ""  # name for display; the pid is added in parentheses when two names match
    cpu_total: str = ""  # cpu of the session plus all its processes
    rss_total: str = ""  # memory of the session plus all its processes
    issue: str = ""  # `python 96%`: worst offending child (+N for more); "" = no issue
    issue_children: list[ProcNode] = field(default_factory=list)  # only the offenders
    # Processes of the session that are not listed while collapsed: `5 helpers`, or `+4 helpers`
    # when offenders are listed; "" when there is nothing hidden.
    helper_text: str = ""


@dataclass
class AttachedRow:
    """One row attached to a project that is not one of its sessions: another AI at work
    (kind ollama, codex, gemini, copilot) or a CI job (kind runner)."""

    kind: str
    text: str
    state: str = ""
    stale: bool = False


@dataclass
class ProjectGroup:
    """One project's sessions in display order. `pids` lists the shown sessions (see
    project_sessions); counts and `summary` cover every session of the project. The project
    has three blocks: MAIN (its sessions, labeled with `main`, the session's own AI), OTHER AI
    (`other_ai`, capped rows; `other_ai_summary` counts them all) and CI (`ci`, `ci_summary`).
    A block with no rows has an empty summary and is never drawn."""

    name: str
    summary: str  # `7 sessions: 2 busy, 4 idle, 1 unknown`
    total: int
    key: str = (
        ""  # stable id of the project (a hash of the full name); `name` is capped for display
    )
    issue: bool = False  # any session of the project has an issue
    busy: int = 0
    pids: list[int] = field(default_factory=list)
    hidden: int = 0  # sessions of this project past the display cap
    main: str = ""  # the agent of the own session (else the first session): `claude`
    other_ai: list[AttachedRow] = field(default_factory=list)
    other_ai_summary: str = ""  # `ollama 1 busy, codex 2 procs`; "" when nothing is attached
    other_ai_hidden: int = 0  # attached rows past the cap
    ci: list[AttachedRow] = field(default_factory=list)
    ci_summary: str = ""  # `2 jobs running`
    ci_hidden: int = 0


@dataclass
class Group:
    name: str
    procs: list[ProcNode] = field(default_factory=list)
    sessions: list[SessionNode] = field(default_factory=list)
    hidden: int = 0


@dataclass
class ModelView:
    name: str
    vram: str
    context: str
    expires: str
    mru: bool = False


@dataclass
class InflightView:
    model: str
    session: str


@dataclass
class LlmView:
    models: list[ModelView] = field(default_factory=list)
    models_hidden: int = 0
    queue: int = 0
    inflight: list[InflightView] = field(default_factory=list)
    gpu: str = ""
    stale: bool = False
    name: str = DEFAULT_LLM_NAME
    label: bool = False  # show the server name: several servers, or one with a custom name
    age: str = ""  # age of this server's last good poll (the snapshot's age when unknown)


@dataclass
class RunnerView:
    name: str
    state: str
    repo: str
    workflow: str
    job: str
    step: str
    elapsed: str
    load: str
    mem: str
    disk: str
    stale: bool = False
    jobs: int | None = None  # second-alias facts; shown only when known (see runner_facts)
    image: str = ""
    mode: str = ""  # "local": a local runner whose state is inferred from load
    # Key of the project whose CI block lists this runner's job ("" when it cannot be tied to
    # one); the renderers then point to that CI block instead of repeating the job.
    project_key: str = ""
    # Name of that project; the renderers show `job under <project> CI` instead of repeating
    # the job fields (repo, workflow, job, step), and keep the machine facts (state, load, mem, disk).
    project: str = ""


def runner_pointer(r: RunnerView) -> str:
    """The text that stands in for a runner's job fields when its job is in a project's CI block."""
    return f"job under {r.project} CI"


@dataclass
class JobRowView:
    state: str
    age: str
    kind: str
    phase: str
    title: str


@dataclass
class JobsView:
    running: int
    done: int
    failed: int
    invalid: int
    unread: int
    rows: list[JobRowView] = field(default_factory=list)
    hidden: int = 0


@dataclass
class QuotaWindowView:
    name: str
    text: str
    level: str = ""  # "ok" | "warn" | "crit", or "" when the percent is unknown
    stale: bool = False


@dataclass
class QuotaLine:
    name: str
    text: str
    stale: bool = False  # any window in the row is stale: the page dims it
    level: str = ""  # the worst window level in the row, "" when no window has a known percent
    windows: list[QuotaWindowView] = field(default_factory=list)
    spark: str = ""  # last 24 hours of used percent from the history file; "" = none


@dataclass
class BalanceLine:
    provider: str
    currency: str
    available: float
    text: str
    level: str = ""  # "ok" | "warn" | "crit"
    stale: bool = False
    age: str = ""
    burn_per_hour: float | None = None
    runway_hours: float | None = None


@dataclass
class TotalsView:
    """Counts for the table's TOTAL line, summed over the snapshot (never over the screen)."""

    claude_procs: int = 0
    claude_cpu: str = UNKNOWN
    codex_active: int = 0
    codex_idle: int = 0
    ollama_loaded: int = 0
    ollama_inflight: int = 0
    gemini_procs: int = 0


@dataclass
class Banner:
    text: str
    session: SessionNode | None = None


@dataclass
class Views:
    status: str  # "ok" | "stale" | "no-collector"
    age_s: float | None
    message: str = ""
    hint: str = ""  # down_hint of the snapshot; "" when no source is down
    health: list[SourceView] = field(default_factory=list)
    host: HostView = field(default_factory=HostView)
    sessions: list[SessionNode] = field(default_factory=list)
    sessions_hidden: int = 0
    projects: list[ProjectGroup] = field(default_factory=list)  # collapsed Sessions block order
    unattached: list[Group] = field(default_factory=list)
    llm: LlmView | None = None  # the first server, kept for older readers
    llms: list[LlmView] = field(default_factory=list)
    llms_hidden: int = 0
    runners: list[RunnerView] = field(default_factory=list)
    runners_hidden: int = 0
    quota: list[QuotaLine] = field(default_factory=list)
    balances: list[BalanceLine] = field(default_factory=list)
    banner: Banner | None = None
    jobs: JobsView | None = None
    totals: TotalsView | None = None  # None without a snapshot
    leases: str = ""  # one display line; empty unless the llm_leases source is ok and reported
    # NEEDS ATTENTION lines (already sanitized, capped at the policy's max_lines), most urgent
    # first; empty means the block is left out. attention_hidden counts the lines past the cap.
    attention: list[AttentionItem] = field(default_factory=list)
    attention_hidden: int = 0
    # USAGE lines (token counts against caps; see usage.py): empty means the block is left out.
    usage: list[UsageLine] = field(default_factory=list)
    disk: list[list[str]] = field(default_factory=list)


def _snapshot_status(
    snap: Snapshot | None, now: float, stale_after_s: float, dead_after_s: float
) -> tuple[str, float | None]:
    now, taken = _num(now), _num(snap.taken) if snap is not None else None
    if snap is None or now is None or taken is None:
        return "no-collector", None
    age = now - taken
    if age > dead_after_s:
        return "no-collector", age
    if age > stale_after_s:
        return "stale", age
    return "ok", age


def snapshot_status(
    snap: Snapshot | None,
    now: float,
    stale_after_s: float = 15.0,
    dead_after_s: float = 60.0,
) -> tuple[str, float | None]:
    """Public: ("ok" | "stale" | "no-collector", age in seconds or None)."""
    return _snapshot_status(snap, now, stale_after_s, dead_after_s)


def _host_view(host: dict) -> HostView:
    v = HostView()
    load = _num(host.get("load1"))
    if load is not None:
        v.load = f"{load:.1f}"
    cpu = _num(host.get("cpu_percent"))
    if cpu is not None:
        v.cpu = f"{cpu:.0f}%"
    mem = _num(host.get("mem_percent"))
    if mem is not None:
        v.mem = f"{mem:.0f}%"
    gpus = host.get("gpus")
    if isinstance(gpus, list):
        utils = [u for g in gpus if isinstance(g, dict) and (u := _num(g.get("util"))) is not None]
        if utils:
            v.gpu = f"{max(utils):.0f}%"
    return v


PLACEHOLDER = "<arg>"


def tidy_cmd(cmd: str) -> str:
    """A masked command line without its `<arg>` placeholders: `codex <arg> <arg>` shows as
    `codex`, `codex exec <arg>` as `codex exec`. Display only: it removes text, never adds any,
    so a word the masker hid stays hidden. The first word (the program) is always kept."""
    words = cmd.split(" ")
    if len(words) < 2:
        return cmd
    return " ".join([words[0], *(w for w in words[1:] if w != PLACEHOLDER)])


_OTHER_AI_AGENTS = ("codex", "gemini", "antigravity")


def _owned_node(p: Proc, all_stale: bool, snap_age: str) -> ProcNode:
    """A process owned by a session; another AI's process is marked for the OTHER AI block."""
    node = _proc_node(p, all_stale, snap_age)
    node.other_ai = p.agent in _OTHER_AI_AGENTS
    return node


def _proc_node(p: Proc, all_stale: bool, snap_age: str, now: float | None = None) -> ProcNode:
    elapsed = ""
    if now is not None and p.started > 0:
        text = elapsed_text(now - p.started)  # a start in the future or non-finite is unknown
        elapsed = "" if text == UNKNOWN else text
    return ProcNode(
        pid=p.pid,
        agent=_s(p.agent, _CAP_SHORT),
        cmd=tidy_cmd(_s(p.cmd, _CAP_CMD)),
        cpu=pct_text(p.cpu),
        rss=size_text(p.rss),
        stale=all_stale,
        age=snap_age if all_stale else "",
        activity=clean_activity(p.activity),
        reason=child_issue(p.cpu, p.rss),
        elapsed=elapsed,
    )


def project_label(value: str, source: str, cap: int = _CAP_PROJECT) -> str:
    """Project name for display, at most cap characters; a trailing `~` marks a last-known repo
    of an idle session (the name is cut to cap - 1 first so the marker always fits)."""
    if source == "last":
        return _s(value, cap - 1) + "~"
    if source == "activity":  # attributed from the session's recent tool calls, not its folder
        return _s(value, max(cap - len(ACTIVITY_MARK), 1)) + ACTIVITY_MARK
    return _s(value, cap)


def model_text(model: object, effort: object) -> str:
    """`model effort`, either part optional; "" when neither is known."""
    return _s(f"{_s(model, 40)} {_s(effort, 16)}".strip(), 48)


def tokens_text(tokens: object, ctx_pct: object) -> str:
    """`1.3M tok ctx 21%`, either part optional; "" when neither is known. A negative, huge or
    non-numeric value reads as unknown."""
    parts = []
    n = tokens if type(tokens) is int and 0 <= tokens <= MAX_TOKENS else None
    if n is not None:
        parts.append(f"{tok_text(n)} tok")
    pct = _num(ctx_pct)
    if pct is not None and 0 <= pct <= 100:
        parts.append(f"ctx {pct:.0f}%")
    return " ".join(parts)


def _session_node(
    s: Session, now: float, stale_after_s: float, all_stale: bool, snap_age: str
) -> SessionNode:
    field_age = now - s.project.as_of
    stale = all_stale or field_age > stale_after_s
    started = s.started if s.started > 0 else None
    turn = _num(s.task_started)
    if s.state == "busy" and turn is not None and 0 < turn <= now:
        started = turn  # a busy Codex session counts from the start of its current turn
    return SessionNode(
        name=_s(s.name, _CAP_NAME),
        session_id=_s(s.session_id, _CAP_ID),
        address=_s(s.address or s.session_id, _CAP_ID),
        pid=s.pid,
        agent=_s(s.agent, _CAP_SHORT),
        project=project_label(s.project.value, s.project_source),
        project_rule=_s(s.project_rule, _CAP_SHORT),
        project_source=_s(s.project_source, _CAP_SHORT),
        task=_s(s.task, _CAP_TASK),
        state=_s(s.state, _CAP_SHORT),
        branch=_s(s.branch, _CAP_SHORT),
        worktree=_s(s.worktree, _CAP_PATH),
        elapsed=elapsed_text(now - started if started is not None else None),
        cpu=pct_text(s.cpu),
        rss=size_text(s.rss),
        stale=stale,
        age=(age_text(field_age) if field_age > stale_after_s else snap_age) if stale else "",
        activity=clean_activity(s.activity),
        link_issue=_s(s.issue, _CAP_SHORT),
        link_pr=_s(s.pr, _CAP_SHORT),
        model=model_text(s.model, s.effort),
        tokens=tokens_text(s.tokens, s.context_pct),
    )


def _exe(cmd: str) -> str:
    """Basename of the first word of a command line ("" for an empty one)."""
    words = cmd.split(None, 1)
    return words[0].rsplit("/", 1)[-1] if words else ""


def _split_helpers(procs: list[Proc], policy: HelperPolicy) -> tuple[list[Proc], list[Proc]]:
    """(visible, collapsed). A process collapses only when its program is boring, it is under
    HOT_CPU with a known cpu figure, and nothing visible hangs below it (ancestors of a
    visible process stay visible, so a boring wrapper never hides the real work under it)."""
    if not policy.collapse:
        return procs, []
    by_pid = {p.pid: p for p in procs}
    keep: set[int] = set()
    for p in procs:
        cpu = _num(p.cpu)
        if (
            _exe(p.cmd) not in policy.boring
            or cpu is None
            or cpu >= HOT_CPU
            or child_issue(p.cpu, p.rss)
        ):
            keep.add(p.pid)
    for pid in list(keep):
        cur = by_pid[pid].ppid
        for _ in range(len(procs)):  # bounded walk: a ppid cycle cannot loop forever
            parent = by_pid.get(cur)
            if parent is None or parent.pid in keep:
                break
            keep.add(parent.pid)
            cur = parent.ppid
    return [p for p in procs if p.pid in keep], [p for p in procs if p.pid not in keep]


def _sort_key(n: SessionNode) -> tuple:
    return (
        not n.is_current,
        _STATE_RANK.get(n.state, 3),
        n.project.lower(),
        n.name.lower(),
        n.pid,
    )


_SUMMARY_STATES = ("busy", "waiting", "idle")


def _state_word(state: str) -> str:
    word = state.strip().lower()
    return word if word in _SUMMARY_STATES else "unknown"


def _project_summary(nodes: list[SessionNode]) -> str:
    """`7 sessions: 2 busy, 4 idle, 1 unknown`; a lone session reads `1 session: idle`."""
    counts = Counter(_state_word(n.state) for n in nodes)
    total = len(nodes)
    if total == 1:
        return f"1 session: {next(iter(counts))}"
    parts = [f"{counts[w]} {w}" for w in (*_SUMMARY_STATES, "unknown") if counts[w]]
    return f"{total} sessions: {', '.join(parts)}"


def _known(v: object) -> float:
    n = _num(v)
    return n if n is not None and n >= 0 else 0.0


def _session_totals(s: Session, procs: list[Proc]) -> tuple[str, str]:
    """cpu and memory of the session process plus every process it owns (known values only)."""
    cpu_ok = [n for v in (s.cpu, *(p.cpu for p in procs)) if (n := _num(v)) is not None and n >= 0]
    rss_ok = [n for v in (s.rss, *(p.rss for p in procs)) if (n := _num(v)) is not None and n >= 0]
    cpu = pct_text(sum(cpu_ok)) if cpu_ok else UNKNOWN
    rss = size_text(sum(rss_ok)) if rss_ok else UNKNOWN
    return cpu, rss


def _offenders(procs: list[Proc]) -> list[Proc]:
    bad = [p for p in procs if child_issue(p.cpu, p.rss)]
    return sorted(bad, key=lambda p: (-_known(p.cpu), -_known(p.rss), p.pid))


def _flag_text(bad: list[Proc]) -> str:
    """`python 96%` for the worst offender, `+N` when more processes are over a limit."""
    if not bad:
        return ""
    worst = bad[0]
    reason = child_issue(worst.cpu, worst.rss).split()
    text = f"{_s(_exe(worst.cmd) or 'process', _CAP_NAME)} {reason[1]}"
    return text + (f" +{len(bad) - 1}" if len(bad) > 1 else "")


def _label_names(nodes: list[SessionNode]) -> None:
    """Display label: the name, with the pid in parentheses when two sessions share it."""
    count = Counter(n.name or "-" for n in nodes)
    for n in nodes:
        base = n.name or "-"
        n.label = f"{base} ({n.pid})" if count[base] > 1 else base


def _recent_key(s: Session) -> float:
    return -s.started if s.started > 0 else math.inf  # youngest first, unknown last


def _within_project_key(pair: tuple[Session, SessionNode]) -> tuple:
    s, n = pair
    return (_STATE_RANK.get(n.state, 3), _recent_key(s), n.name.lower(), n.pid)


def project_id(source: str, value: str) -> str:
    """Stable id of a project: a SHA-256 prefix of its source and full (uncapped) value."""
    return hashlib.sha256(f"{source}\0{value}".encode("utf-8", "replace")).hexdigest()[:12]


def _group_source(source: str) -> str:
    """The source a project group is keyed by. A repo seen live and the same repo attributed from
    recent activity are one project; each session row keeps its own source mark. Last-known and
    folder names stay apart (a folder name is not a repo name)."""
    return "live" if source == "activity" else source


def _project_groups(
    nodes: list[tuple[Session, SessionNode]], shown: set[int]
) -> list[ProjectGroup]:
    """The project of the current session first, then projects with an issue, then those with a
    busy session, then by name; inside a project busy sessions first, then the most recently
    started. Counts cover every session."""
    by_project: dict[tuple[str, str], list[tuple[Session, SessionNode]]] = {}
    for pair in nodes:  # the full project value groups; the capped label is display only
        gkey = (pair[0].project.value, _group_source(pair[0].project_source))
        by_project.setdefault(gkey, []).append(pair)
    keyed = []
    for (value, source), members in by_project.items():
        members.sort(key=_within_project_key)
        # the header names the repo; the from-activity mark stays on the session rows
        if source == "live":
            name = project_label(value, "live")
        else:
            name = members[0][1].project
        mnodes = [n for _, n in members]
        issue = any(n.issue for n in mnodes)
        busy = sum(_state_word(n.state) == "busy" for n in mnodes)
        pids = [n.pid for n in mnodes if n.pid in shown]
        group = ProjectGroup(
            name=name,
            summary=_project_summary(mnodes),
            total=len(mnodes),
            key=project_id(source, value),
            issue=issue,
            busy=busy,
            pids=pids,
            hidden=len(mnodes) - len(pids),
            main=next((n.agent for n in mnodes if n.is_current), mnodes[0].agent),
        )
        rank = 0 if issue else 1 if busy else 2
        # source and full value break ties, so equal names do not follow the input order
        keyed.append(
            ((not any(n.is_current for n in mnodes), rank, name.lower(), source, value), group)
        )
    return [g for _, g in sorted(keyed, key=lambda kg: kg[0])]


def project_header(g: ProjectGroup) -> str:
    """One line for a project: its name, the MAIN summary, then a count per attached block
    (`| other AI: ollama 1 busy | CI: 2 jobs running`). A block with nothing attached is absent.
    Table, pane and TUI all draw this line."""
    parts = [f"{g.name}  {g.summary}{'  !' if g.issue else ''}"]
    if g.other_ai_summary:
        parts.append(f"other AI: {g.other_ai_summary}")
    if g.ci_summary:
        parts.append(f"CI: {g.ci_summary}")
    return "  |  ".join(parts)


def project_sessions(views: Views, group: ProjectGroup) -> list[SessionNode]:
    """The shown sessions of a group, in the group's order."""
    by_pid = {n.pid: n for n in views.sessions}
    return [by_pid[p] for p in group.pids if p in by_pid]


def shown_children(node: SessionNode, expand: bool) -> list[ProcNode]:
    """THE collapsed-by-default decision, for every surface: only the offending children
    unless the surface expands the session's project; expanded is every process, the folded
    helpers included (each list is capped, the counts say what is past the cap)."""
    rows = [*node.children, *node.helpers] if expand else node.issue_children
    return [c for c in rows if not c.other_ai]


def _cap_sessions(ordered: list[SessionNode], limit: int | None = None) -> list[SessionNode]:
    """At most `limit` (default MAX_SESSIONS) rows; the current and flagged sessions are kept first."""
    limit = MAX_SESSIONS if limit is None else limit
    if len(ordered) <= limit:
        return ordered
    ranked = sorted(
        range(len(ordered)), key=lambda i: (not ordered[i].is_current, not ordered[i].issue, i)
    )
    keep = set(ranked[:limit])
    return [n for i, n in enumerate(ordered) if i in keep]


def _left_text(seconds: float) -> str:
    n = int(seconds)
    if n >= 86400:
        return f"{n // 86400}d{(n % 86400) // 3600:02d}h"
    if n >= 3600:
        return f"{n // 3600}h{(n % 3600) // 60:02d}m"
    return f"{max(n, 0) // 60}m"


def _window_text(w: dict, now: float, pace_name: str | None = None) -> str:
    """One quota window {used_pct, resets_in_s, as_of, stale}: "41% resets 2h10m stale 2h".
    With pace_name (the window's name, pace on) a known window adds "(pace 1.3x, out in 2d)"."""
    used = _num(w.get("used_pct"))
    text = f"{used:.0f}%" if used is not None else UNKNOWN
    left = _num(w.get("resets_in_s"))
    if left is not None and left > 0:
        text += f" resets {_left_text(left)}"
    pace = window_pace_text(
        pace_name, w.get("used_pct"), w.get("resets_in_s"), w.get("stale") is True
    )
    if pace:
        text += f" ({pace})"
    if w.get("stale") is True:
        as_of = _num(w.get("as_of"))
        text += f" stale {age_text(now - as_of if as_of is not None else None)}"
    return text


def quota_level(used_pct: object) -> str | None:
    """Level for a percent used: ok below 60, warn from 60 to under 85, crit from 85.

    Missing, non-numeric and non-finite values have no level (None): never guessed.
    """
    n = _num(used_pct)
    if n is None:
        return None
    if n >= QUOTA_CRIT_PCT:
        return LEVEL_CRIT
    if n >= QUOTA_WARN_PCT:
        return LEVEL_WARN
    return LEVEL_OK


def _row_stale(val: object) -> bool:
    if not isinstance(val, dict):
        return False
    if _flat_stale(val):
        return True
    return any(isinstance(w, dict) and w.get("stale") is True for w in val.values())


def _flat_stale(val: dict) -> bool:
    s = val.get("stale")
    return s is True or _num(s) == 1.0


def _quota_windows(val: object, now: float, pace: bool = False) -> list[QuotaWindowView]:
    """Windows of one quota row, both shapes: nested {used_pct, ...} objects (the Claude
    source) and the flat {"5h": pct, "5h_resets_in_s": s, "as_of": e, "stale": 0|1} dict (the
    Codex source). Bookkeeping keys of the flat shape are not windows."""
    if not isinstance(val, dict):
        return []
    out: list[QuotaWindowView] = []
    flat_stale = _flat_stale(val)
    for k in sorted(val, key=safe_str)[:8]:
        w = val[k]
        if isinstance(w, dict) and "used_pct" in w:
            out.append(
                QuotaWindowView(
                    _s(k, 16),
                    _window_text(w, now, safe_str(k) if pace else None),
                    quota_level(w.get("used_pct")) or "",
                    w.get("stale") is True,
                )
            )
        elif (
            _num(w) is not None
            and not isinstance(w, bool)
            and safe_str(k) not in FLAT_QUOTA_METADATA
            and not safe_str(k).endswith("_resets_in_s")
        ):
            text = f"{float(w):.0f}%"
            extra = (
                window_pace_text(safe_str(k), w, val.get(f"{safe_str(k)}_resets_in_s"), flat_stale)
                if pace
                else ""
            )
            out.append(
                QuotaWindowView(
                    _s(k, 16),
                    f"{text} ({extra})" if extra else text,
                    quota_level(w) or "",
                    flat_stale,
                )
            )
    return out


_FLAT_LABELS = {"wk": "weekly"}


def _is_flat_quota(val: object) -> bool:
    """The flat Codex shape carries bookkeeping keys; a plain {"5h": 41} dict does not."""
    return (
        isinstance(val, dict)
        and not any(isinstance(v, dict) and "used_pct" in v for v in val.values())
        and any(
            safe_str(k) in FLAT_QUOTA_METADATA or safe_str(k).endswith("_resets_in_s") for k in val
        )
    )


def _flat_text(val: dict, now: float, pace: bool = False) -> str:
    """The flat shape in the nested rows' words: "5h 7% resets 2h10m  weekly 42% resets 5d"."""
    flat_stale = _flat_stale(val)
    parts: list[str] = []
    for k in sorted(val, key=safe_str)[:8]:
        w = val[k]
        if (
            _num(w) is None
            or isinstance(w, bool)
            or safe_str(k) in FLAT_QUOTA_METADATA
            or safe_str(k).endswith("_resets_in_s")
        ):
            continue
        win = {
            "used_pct": w,
            "resets_in_s": val.get(f"{safe_str(k)}_resets_in_s"),
            "as_of": val.get("as_of"),
            "stale": flat_stale,
        }
        parts.append(
            f"{_FLAT_LABELS.get(safe_str(k), _s(k, 16))} {_window_text(win, now, safe_str(k) if pace else None)}"
        )
    return "  ".join(parts)


def balance_level(available: object, warn_below: object, crit_below: object) -> str | None:
    """Level for a prepaid API balance: crit at or below crit_below, warn at or below warn_below,
    else ok. A threshold of 0 disables that tier."""
    avail = _num(available)
    if avail is None:
        return None
    crit = _num(crit_below)
    warn = _num(warn_below)
    if crit is not None and crit > 0 and avail <= crit:
        return LEVEL_CRIT
    if warn is not None and warn > 0 and avail <= warn:
        return LEVEL_WARN
    return LEVEL_OK


def _money(amount: float, currency: str) -> str:
    if currency == "USD":
        return f"-${abs(amount):,.2f}" if amount < 0 else f"${amount:,.2f}"
    return f"{currency} {amount:,.2f}"


def _balance_lines(
    summary: BalanceSummary | None,
    now: float,
    balance_history: Mapping[BalanceKey, Sequence[BalanceSample]] | None = None,
) -> list[BalanceLine]:
    if summary is None or not isinstance(summary.accounts, list):
        return []
    stale_after = _num(getattr(summary, "stale_after_s", 1800.0))
    if stale_after is None or stale_after <= 0:
        stale_after = 1800.0
    warn_runway = _num(getattr(summary, "warn_runway_hours", 8.0))
    crit_runway = _num(getattr(summary, "crit_runway_hours", 2.0))
    paces = balance_paces(summary, balance_history, now)
    out: list[BalanceLine] = []
    for acct in sorted(
        summary.accounts[:64],
        key=lambda a: (safe_str(a.provider).lower(), safe_str(a.currency)),
    ):
        avail = _num(acct.available)
        if avail is None:
            continue
        prov = _s(acct.provider, 32)
        cur = _s(acct.currency, 8) or "USD"
        text = _money(avail, cur)
        parts: list[str] = []
        for label, raw in (
            ("cash", acct.cash),
            ("voucher", acct.voucher),
            ("spent", acct.spent),
            ("budget", acct.budget),
        ):
            val = _num(raw)
            if val is not None:
                parts.append(f"{label} {_money(val, cur)}")
        if parts:
            text += f" ({', '.join(parts)})"
        cap = _num(acct.captured_at)
        age = age_text(now - cap if cap is not None and cap > 0 else None)
        stale = (acct.stale is True) or (cap is not None and cap > 0 and (now - cap) > stale_after)
        level = balance_level(avail, summary.warn_below, summary.crit_below) or ""
        burn_per_hour: float | None = None
        runway_hours: float | None = None
        if stale:
            text += f" stale {age}"
        else:
            pace = paces.get((safe_str(acct.provider).lower(), cur))
            if pace is not None:
                burn_per_hour = round(pace.burn_per_hour, 4)
                runway_hours = round(pace.runway_hours, 2)
                text += f"  {format_burn_text(pace, cur)}"
                r_level = ""
                if crit_runway is not None and crit_runway > 0 and pace.runway_hours <= crit_runway:
                    r_level = LEVEL_CRIT
                elif (
                    warn_runway is not None and warn_runway > 0 and pace.runway_hours <= warn_runway
                ):
                    r_level = LEVEL_WARN
                if r_level and _LEVEL_RANK.get(r_level, -1) > _LEVEL_RANK.get(level, -1):
                    level = r_level
        out.append(
            BalanceLine(
                provider=prov,
                currency=cur,
                available=avail,
                text=text,
                level=level,
                stale=stale,
                age=age if stale else "",
                burn_per_hour=burn_per_hour,
                runway_hours=runway_hours,
            )
        )
    return out


def _quota_lines(
    quota: dict, now: float = 0.0, pace: bool = False, sparks: Mapping[str, str] | None = None
) -> list[QuotaLine]:
    def fmt(v: object, name: str | None = None) -> str:
        n = _num(v)
        if n is not None:
            return f"{n:g}"
        if isinstance(v, dict) and "used_pct" in v:
            return _window_text(v, now, name if pace else None)
        return _s(v, 40)

    def _split_nested_groups(provider: str, val: dict) -> list[tuple[str, dict]]:
        if provider != "antigravity":
            return [(provider, val)]
        meta: dict = {}
        groups: dict[str, dict] = {}
        other: dict = {}
        for k, v in val.items():
            sk = safe_str(k)
            if sk in FLAT_QUOTA_METADATA:
                meta[k] = v
                continue
            if sk.startswith("3p_"):
                groups.setdefault("agy 3p", {})[sk] = v
            elif sk.startswith("gemini_"):
                groups.setdefault("agy gemini", {})[sk] = v
            else:
                other[k] = v
        if len(groups) < 2:
            return [(provider, val)]
        rows = [(name, {**meta, **g}) for name, g in groups.items()]
        if other:
            rows.append((provider, {**meta, **other}))
        return rows

    out: list[QuotaLine] = []
    for key in quota_keys(quota)[:MAX_QUOTA]:
        val = quota[key]
        if _is_flat_quota(val):
            text = _flat_text(val, now, pace) or "no data"  # never the raw bookkeeping keys
            if val.get("live") == 1:
                text += "  live"
            windows = _quota_windows(val, now, pace)
            known = [w.level for w in windows if w.level]
            level = max(known, key=_LEVEL_RANK.__getitem__) if known else ""
            spark = sparks.get(safe_str(key), "") if sparks else ""
            out.append(QuotaLine(_s(key, 32), text, _row_stale(val), level, windows, spark))
        elif isinstance(val, dict):
            for label, subval in _split_nested_groups(safe_str(key), val):
                prefix = label.split(" ", 1)[1] + "_" if " " in label else ""
                ordered_keys = sorted(
                    (k for k in subval if safe_str(k) not in FLAT_QUOTA_METADATA),
                    key=lambda k: (
                        0 if prefix and safe_str(k).endswith("_weekly") else 1,
                        safe_str(k),
                    ),
                )[:8]
                parts = [
                    f"{_s(safe_str(k).removeprefix(prefix) if prefix else safe_str(k), 16)} {fmt(subval[k], safe_str(k))}"
                    for k in ordered_keys
                ]
                text = "  ".join(parts)
                windows = _quota_windows(subval, now, pace)
                known = [w.level for w in windows if w.level]
                level = max(known, key=_LEVEL_RANK.__getitem__) if known else ""
                spark = sparks.get(label, "") if sparks else ""
                out.append(
                    QuotaLine(_s(label, 32), text, _row_stale(subval), level, windows, spark)
                )
        else:
            text = fmt(val)
            windows = _quota_windows(val, now, pace)
            known = [w.level for w in windows if w.level]
            level = max(known, key=_LEVEL_RANK.__getitem__) if known else ""
            spark = sparks.get(safe_str(key), "") if sparks else ""
            out.append(QuotaLine(_s(key, 32), text, _row_stale(val), level, windows, spark))
    return out


def _llm_view(
    srv: LlmServer,
    names: dict[int, str],
    now: float,
    all_stale: bool,
    stale_after_s: float,
    snap_age: str,
    label: bool,
    taken: float,
) -> LlmView:
    gpu = srv.gpu if isinstance(srv.gpu, dict) else {}
    # One server's rows go stale on their own: its last poll failed or is older than the limit.
    aged = srv.last_ok > 0 and now - srv.last_ok > stale_after_s
    stale = all_stale or not srv.reachable or aged
    if all_stale or srv.last_ok <= 0:
        age = UNKNOWN if (not all_stale and not srv.reachable) else snap_age
    else:
        age = age_text(now - srv.last_ok)
    return LlmView(
        models=[
            ModelView(
                name=_s(m.name, _CAP_NAME),
                mru=m.mru,
                vram=size_text(m.vram),
                context=f"{m.context // 1000}k" if m.context >= 1000 else str(m.context),
                expires=(
                    UNKNOWN
                    if m.expires <= 0 or not math.isfinite(taken) or taken <= 0
                    else "forever"
                    if m.expires - taken >= 365 * 86400
                    else ("expired" if m.expires <= taken else age_text(m.expires - taken))
                ),
            )
            for m in srv.models[:MAX_MODELS]
        ],
        models_hidden=max(0, len(srv.models) - MAX_MODELS),
        queue=srv.queue,
        inflight=[
            InflightView(
                model=_s(i.model, _CAP_NAME),
                session=_s(names.get(i.session_pid, UNKNOWN), _CAP_NAME)
                if i.session_pid is not None
                else UNKNOWN,
            )
            for i in srv.inflight[:MAX_MODELS]
        ],
        gpu=pct_text(gpu.get("util")) if _num(gpu.get("util")) is not None else "",
        stale=stale,
        name=_s(srv.name, _CAP_NAME),
        label=label,
        age=age,
    )


def runner_facts(r) -> str:
    """Second-alias facts for one runner row, or "" when none is known. Only shown when present."""
    parts = []
    if r.mode == "local":
        parts.append("local runner, state inferred from load")
    if r.jobs is not None:
        parts.append(f"{r.jobs} job dir{'' if r.jobs == 1 else 's'}")
    if r.image in ("present", "missing"):  # "unknown" (unreadable) is never a fact
        parts.append(f"image {r.image}")
    return ", ".join(parts)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _other_ai_summary(counts: Counter[str]) -> str:
    """`ollama 1 busy, codex 2 procs, copilot 1 task`: one count per source, in a fixed order."""
    parts = []
    for kind in ("ollama", "codex", "gemini", "antigravity", "copilot"):
        n = counts[kind]
        if n:
            parts.append(
                f"ollama {n} busy"
                if kind == "ollama"
                else f"{kind} {_plural(n, 'task' if kind == 'copilot' else 'proc')}"
            )
    return ", ".join(parts)


def _attach(
    groups: list[ProjectGroup],
    nodes: list[tuple[Session, SessionNode]],
    cloud: list[tuple[Session, SessionNode]],
    owned: dict[int, list[Proc]],
    llms: list[tuple[LlmServer, LlmView]],
    runners: list[Runner],
    runner_views: list[RunnerView],
    all_stale: bool,
    snap_age: str,
    now: float,
) -> list[SessionNode]:
    """Fill each project's OTHER AI and CI blocks. A row is attached only when the source says
    which project it belongs to: an ollama call by the pid of a known session, a codex or gemini
    process owned by a session, a copilot task by its configured repo, a runner job by its repo.
    Names match a project only when the project is a repo name (live or last known), never a
    folder name. Returns the copilot nodes no project claims (they stay unattached)."""
    by_key = {g.key: g for g in groups}
    pid_key = {
        s.pid: project_id(_group_source(s.project_source), s.project.value) for s, _ in nodes
    }
    name_key: dict[str, str] = {}
    for s, _ in nodes:  # a live repo wins over the same name seen as a last-known repo
        if s.project_source == "folder" or not s.project.value:
            continue
        key = project_id(_group_source(s.project_source), s.project.value)
        if s.project.value not in name_key or _group_source(s.project_source) == "live":
            name_key[s.project.value] = key
    ai: dict[str, list[AttachedRow]] = {}
    counts: dict[str, Counter[str]] = {}
    ci: dict[str, list[AttachedRow]] = {}

    def add_ai(key: str, row: AttachedRow) -> None:
        ai.setdefault(key, []).append(row)
        counts.setdefault(key, Counter())[row.kind] += 1

    for s, node in nodes:
        key = pid_key[s.pid]
        for p in sorted(owned.get(s.pid, []), key=lambda p: p.pid):
            if p.agent in _OTHER_AI_AGENTS:
                pn = _proc_node(p, all_stale, snap_age)
                add_ai(
                    key,
                    AttachedRow(
                        p.agent,
                        f"{tidy_cmd(pn.cmd)}  pid {pn.pid}  {pn.cpu}  {pn.rss}",
                        pn.activity if pn.activity in ("active", "idle") else "",
                        pn.stale,
                    ),
                )
    for srv, lv in llms:
        for i, call in enumerate(srv.inflight):
            key = pid_key.get(call.session_pid) if call.session_pid is not None else None
            if key is not None:
                model = lv.inflight[i].model if i < len(lv.inflight) else _s(call.model, _CAP_NAME)
                where = f"  on {lv.name}" if lv.label else ""
                add_ai(key, AttachedRow("ollama", f"{model}{where}", "busy", lv.stale))
    unclaimed: list[SessionNode] = []
    for s, node in cloud:
        key = name_key.get(s.project.value)
        if key is None:
            unclaimed.append(node)
            continue
        add_ai(
            key,
            AttachedRow(
                "copilot", f"{node.name or node.task}  {node.task}".strip(), node.state, node.stale
            ),
        )
    for r, rv in zip(runners, runner_views):
        key = name_key.get(r.repo.rsplit("/", 1)[-1]) if r.repo else None
        if key is None:
            continue
        rv.project_key = key
        rv.project = by_key[key].name if key in by_key else ""
        text = "  ".join(
            x
            for x in (
                rv.name,
                rv.workflow,
                rv.job,
                f"step {rv.step}" if rv.step else "",
                rv.elapsed,
            )
            if x
        )
        ci.setdefault(key, []).append(AttachedRow("runner", text, rv.state, rv.stale))
    for key, rows in ai.items():
        g = by_key.get(key)
        if g is not None:
            g.other_ai = rows[:MAX_ATTACHED]
            g.other_ai_hidden = max(0, len(rows) - MAX_ATTACHED)
            g.other_ai_summary = _other_ai_summary(counts[key])
    for key, rows in ci.items():
        g = by_key.get(key)
        if g is not None:
            g.ci = rows[:MAX_ATTACHED]
            g.ci_hidden = max(0, len(rows) - MAX_ATTACHED)
            g.ci_summary = f"{_plural(len(rows), 'job')} running"
    return unclaimed


_ID_BITS = 63  # a pid or counter wider than this is not a plain integer here


def _int_or(v: object, default: int | None) -> int | None:
    """An exact int (not a bool), zero or more and under _ID_BITS bits, else default. Pids and
    counters are never negative, so a negative value is a bad value."""
    return v if type(v) is int and 0 <= v < (1 << _ID_BITS) else default


def _float_or(v: object, default: float) -> float:
    """A finite float via the shared total _num, else default (-1.0 reads as unknown)."""
    n = _num(v)
    return default if n is None else n


def _project_stamp(p: Stamped[str]) -> Stamped[str]:
    """The project stamp with a usable time (0.0 = unknown, which reads as stale)."""
    return Stamped(p.value, _float_or(p.as_of, 0.0))


def _llm_normalized(m: LlmServer) -> LlmServer:
    """A server with total numbers: last poll time, queue, and each loaded model and in-flight
    call (size and time unknown as -1.0 or 0.0, counts and pids never negative)."""
    return replace(
        m,
        last_ok=_float_or(m.last_ok, 0.0),
        queue=_int_or(m.queue, 0),
        models=[
            replace(
                x,
                vram=_float_or(x.vram, -1.0),
                context=_int_or(x.context, 0),
                expires=_float_or(x.expires, 0.0),
            )
            for x in m.models
        ],
        inflight=[
            replace(i, session_pid=_int_or(i.session_pid, None), started=_float_or(i.started, 0.0))
            for i in m.inflight
        ],
    )


def _normalized(snap: Snapshot) -> Snapshot:
    """The numeric fields of every session, process, runner, server and health row made total, so
    no comparison below can raise on a value of the wrong type or range. A row whose pid is not an
    integer is left out (it cannot be identified); other bad numbers become unknown (-1.0 for a
    measure, 0.0 for a time, which the builder already reads as unknown)."""
    sessions = [
        replace(
            s,
            pid=pid,
            cpu=_float_or(s.cpu, -1.0),
            rss=_float_or(s.rss, -1.0),
            started=_float_or(s.started, 0.0),
            project=_project_stamp(s.project),
        )
        for s in snap.sessions
        if (pid := _int_or(s.pid, None)) is not None
    ]
    procs = [
        replace(
            p,
            pid=pid,
            ppid=_int_or(p.ppid, 0),
            session_pid=_int_or(p.session_pid, None),
            cpu=_float_or(p.cpu, -1.0),
            rss=_float_or(p.rss, -1.0),
            started=_float_or(p.started, 0.0),
        )
        for p in snap.procs
        if (pid := _int_or(p.pid, None)) is not None
    ]
    runners = [
        replace(
            r,
            step_n=_int_or(r.step_n, 0),
            step_total=_int_or(r.step_total, 0),
            elapsed=_float_or(r.elapsed, -1.0),
            load=_float_or(r.load, -1.0),
            mem=_float_or(r.mem, -1.0),
            disk=_float_or(r.disk, -1.0),
            jobs=_int_or(r.jobs, None),
        )
        for r in snap.runners
    ]
    llms = [_llm_normalized(m) for m in snap.llms]
    health = [replace(h, last_ok=_float_or(h.last_ok, 0.0)) for h in snap.health]
    return replace(snap, sessions=sessions, procs=procs, runners=runners, llms=llms, health=health)


def _disk_lines(quota: object) -> list[list[str]]:
    rows = quota.get("disk") if isinstance(quota, dict) else None
    if not isinstance(rows, list):
        return []
    blocks = []
    for row in rows[:100]:
        if not isinstance(row, dict):
            continue
        name, kind = _s(row.get("name", ""), _CAP_NAME), _s(row.get("kind", ""), _CAP_SHORT)
        if row.get("status") != "ok":
            blocks.append([f"{name}  {kind}  absent"])
            continue
        delta = _num(row.get("delta_24h"))
        growth = "?" if delta is None else ("-" if delta < 0 else "+") + size_text(abs(delta))
        marker = " [inexact]" if row.get("inexact") is True else ""
        lines = [
            f"{name}  {kind}  {size_text(row.get('bytes'))}{marker}  24h {growth}  free {size_text(row.get('free_bytes'))}"
        ]
        children = row.get("children")
        if isinstance(children, list):
            for child in children[:1000]:
                if isinstance(child, dict):
                    age = _num(child.get("age_s"))
                    days = f"{max(0, int(age // 86400))}d" if age is not None else "?"
                    lines.append(
                        f"  {_s(child.get('name', ''), _CAP_NAME)}  {size_text(child.get('bytes'))}{' [inexact]' if child.get('inexact') is True else ''}  {days}"
                    )
        blocks.append(lines)
    return blocks


def build_views(
    snap: Snapshot | None,
    now: float,
    *,
    current_session_id: str | None = None,
    stale_after_s: float = 15.0,
    dead_after_s: float = 60.0,
    helpers: HelperPolicy | None = None,
    show_all: bool = False,
    sparks: Mapping[str, str] | None = None,
    usage: UsageData | None = None,
    balance_history: Mapping[BalanceKey, Sequence[BalanceSample]] | None = None,
) -> Views:
    """`show_all` lifts the display caps on sessions, processes and unattached rows (the snapshot
    is already in memory); the counts of rows the snapshot itself left out are unchanged."""
    unlimited = 1 << 30
    max_children = unlimited if show_all else MAX_CHILDREN
    max_group_rows = unlimited if show_all else MAX_GROUP_ROWS
    policy = helpers if helpers is not None else HelperPolicy()
    if _num(now) is None:  # an unusable clock: nothing can be aged, so show no collector
        snap, now = None, 0.0
    status, age = _snapshot_status(snap, now, stale_after_s, dead_after_s)
    if snap is None:
        return Views(
            status="no-collector",
            age_s=None,
            message=NO_COLLECTOR_TEXT,
            banner=_banner(None, current_session_id),
        )

    snap = _normalized(snap)
    snap_age = age_text(age)
    all_stale = status != "ok"
    message = ""
    if status == "no-collector":
        message = f"{NO_COLLECTOR_TEXT} (last update {snap_age} ago)"
    elif status == "stale":
        message = f"stale: last update {snap_age} ago"

    health = [
        SourceView(
            name=_s(h.name, _CAP_SHORT),
            status=_s(h.status, 16),
            age=age_text(now - h.last_ok) if h.last_ok > 0 else UNKNOWN,
        )
        for h in snap.health
    ]

    # Sessions: cloud runs (pid 0, copilot) are their own group, not Claude sessions.
    # Unmatched Antigravity sessions (pid 0) stay in the unattached antigravity group.
    nodes: list[tuple[Session, SessionNode]] = []
    cloud: list[tuple[Session, SessionNode]] = []
    agy_unattached: list[tuple[Session, SessionNode]] = []
    for s in snap.sessions:
        node = _session_node(s, now, stale_after_s, all_stale, snap_age)
        if s.pid == 0 and s.agent == "copilot":
            cloud.append((s, node))
        elif s.pid == 0 and s.agent == "antigravity":
            agy_unattached.append((s, node))
        else:
            nodes.append((s, node))

    current: SessionNode | None = None
    if current_session_id is not None:
        for s, node in nodes:
            if current_session_id in (s.session_id, s.address):
                node.is_current = True
                current = node
                break
    session_pids = {s.pid for s, _ in nodes}

    owned: dict[int, list[Proc]] = {}
    orphans: list[Proc] = []
    for p in snap.procs:
        if p.session_pid is not None and p.session_pid in session_pids:
            owned.setdefault(p.session_pid, []).append(p)
        else:
            orphans.append(p)

    for s, node in nodes:
        mine = owned.get(node.pid, [])
        node.cpu_total, node.rss_total = _session_totals(s, mine)
        bad = _offenders(mine)
        node.issue = _flag_text(bad)
        node.issue_children = [
            _owned_node(p, all_stale, snap_age) for p in bad[:MAX_ISSUE_CHILDREN]
        ]
        # Other AI's processes are listed in the project's OTHER AI block, never as session helpers.
        hidden = sum(p.agent not in _OTHER_AI_AGENTS for p in mine) - len(
            [c for c in node.issue_children if not c.other_ai]
        )
        if hidden > 0:
            node.helper_text = f"{'+' if node.issue_children else ''}{hidden} helpers"
    _label_names([n for _, n in nodes])

    ordered = sorted((n for _, n in nodes), key=_sort_key)
    shown = _cap_sessions(ordered, unlimited if show_all else None)
    projects = _project_groups(nodes, {n.pid for n in shown})
    for node in shown:
        # Codex and Gemini processes of a session render in OTHER AI (see shown_children), so they
        # must not count toward the per-session cap or the "+N more" count.
        procs = sorted(
            (p for p in owned.get(node.pid, []) if p.agent not in _OTHER_AI_AGENTS),
            key=lambda p: p.pid,
        )
        visible, folded = _split_helpers(procs, policy)
        node.children = [_owned_node(p, all_stale, snap_age) for p in visible[:max_children]]
        node.children_hidden = max(0, len(visible) - max_children)
        if folded:
            top = sorted(
                Counter(_exe(p.cmd) for p in folded).items(), key=lambda kv: (-kv[1], kv[0])
            )
            node.collapsed = len(folded)
            node.collapsed_names = [f"{n} x{c}" for n, c in top[:MAX_HELPER_NAMES]]
            node.helpers = [_owned_node(p, all_stale, snap_age) for p in folded[:max_children]]
            node.helpers_hidden = max(0, len(folded) - max_children)

    groups: dict[str, Group] = {}
    for p in sorted(orphans, key=lambda p: p.pid):
        gname = p.agent if p.agent in _OTHER_AI_AGENTS else "other"
        g = groups.setdefault(gname, Group(gname))
        if len(g.procs) < max_group_rows:
            g.procs.append(_proc_node(p, all_stale, snap_age, now))
        else:
            g.hidden += 1
    for _sess, agy_node in agy_unattached:
        g = groups.setdefault("antigravity", Group("antigravity"))
        if len(g.procs) + len(g.sessions) < max_group_rows:
            g.sessions.append(agy_node)
        else:
            g.hidden += 1
    unattached = [groups[n] for n in _GROUP_ORDER if n in groups]

    names = {s.pid: n.name or n.project or f"pid {s.pid}" for s, n in nodes}
    shown_llms = snap.llms[:MAX_LLM_SERVERS]
    label = len(shown_llms) > 1 or any(s.name != DEFAULT_LLM_NAME for s in shown_llms)
    llms = [
        _llm_view(
            s, names, now, all_stale, stale_after_s, snap_age, label, _float_or(snap.taken, 0.0)
        )
        for s in shown_llms
    ]

    runners = [
        RunnerView(
            name=_s(r.name, _CAP_NAME),
            state=_s(r.state, 16),
            repo=_s(r.repo, _CAP_PROJECT),
            workflow=_s(r.workflow, _CAP_PROJECT),
            job=_s(r.job, _CAP_PROJECT),
            step=(
                f"{r.step_n}/{r.step_total}"
                if r.step_total > 0
                else ("" if r.state == "idle" else UNKNOWN)
            ),
            elapsed=elapsed_text(r.elapsed) if r.state == "busy" else "",
            load=_metric(r.load, "{:.1f}"),
            mem=_metric(r.mem, "{:.0f}%"),
            disk=_metric(r.disk, "{:.0f}%"),
            stale=all_stale,
            jobs=r.jobs,
            image=_s(r.image, 16),
            mode=_s(r.mode, 16),
        )
        for r in snap.runners[:MAX_RUNNERS]
    ]

    cloud_left = _attach(
        projects,
        nodes,
        cloud,
        owned,
        list(zip(shown_llms, llms)),
        snap.runners[:MAX_RUNNERS],
        runners,
        all_stale,
        snap_age,
        now,
    )
    if cloud_left:
        cloud_left.sort(key=lambda n: (n.project.lower(), n.name.lower()))
        hidden = max(0, len(cloud_left) - max_group_rows)
        unattached.append(Group(CLOUD_GROUP, sessions=cloud_left[:max_group_rows], hidden=hidden))

    host = _host_view(snap.host)
    jobs = _jobs_view(snap.jobs) if snap.jobs is not None else None
    leases = _leases_line(snap, now)
    totals = _totals_view(snap, snap.llms)  # all servers: TOTAL is summed over the snapshot
    attn_all = compute_attention(snap, now, policy.attention, balance_history=balance_history)
    usage_lines, usage_attn = build_usage(
        usage,
        policy.usage,
        [(s.session_id, s.name) for s in snap.sessions if s.agent in ("claude", "codex")],
        now,
    )
    if policy.attention.enabled and usage_attn:
        attn_all = sorted(
            attn_all + usage_attn, key=lambda i: (0 if i.severity == "crit" else 1, -i.age, i.text)
        )
    attn_cap = max(1, policy.attention.max_lines)
    return Views(
        status=status,
        age_s=age,
        message=message,
        hint=down_hint(snap.health, now, llms=snap.llms, runners=snap.runners),
        health=health,
        host=host,
        sessions=shown,
        sessions_hidden=len(ordered) - len(shown),
        projects=projects,
        unattached=unattached,
        llm=llms[0] if llms else None,
        llms=llms,
        llms_hidden=max(0, len(snap.llms) - len(llms)),
        runners=runners,
        runners_hidden=max(0, len(snap.runners) - MAX_RUNNERS),
        quota=_quota_lines(snap.quota, now, policy.pace.enabled, sparks),
        balances=_balance_lines(snap.balances, now, balance_history=balance_history),
        banner=_banner(current, current_session_id),
        jobs=jobs,
        totals=totals,
        leases=leases,
        attention=attn_all[:attn_cap],
        attention_hidden=max(0, len(attn_all) - attn_cap),
        usage=usage_lines,
        disk=_disk_lines(snap.quota),
    )


def _totals_view(snap: Snapshot, llms: list[LlmServer]) -> TotalsView:
    """Procs and CPU by agent, Codex worker activity, and the local servers' loaded models and
    in-flight calls. Unknown activity is counted as neither active nor idle."""
    # The collector labels only the four known agent names, so a Claude session's helpers are
    # "other" and the session process itself is a Session row, not a Proc. Count both, once each.
    claude_sessions = [s for s in snap.sessions if s.agent == "claude" and s.pid > 0]
    session_pids = {s.pid for s in claude_sessions}
    helpers = [
        p
        for p in snap.procs
        if p.pid not in session_pids
        and (p.agent == "claude" or (p.session_pid in session_pids and p.agent == "other"))
    ]
    claude = [*claude_sessions, *helpers]
    cpu = [c for p in claude if (c := _num(p.cpu)) is not None and c >= 0]
    return TotalsView(
        claude_procs=len(claude),
        claude_cpu=pct_text(sum(cpu)) if cpu else pct_text(0.0),
        codex_active=sum(1 for p in snap.procs if p.agent == "codex" and p.activity == "active"),
        codex_idle=sum(1 for p in snap.procs if p.agent == "codex" and p.activity == "idle"),
        ollama_loaded=sum(len(s.models) for s in llms),
        ollama_inflight=sum(len(s.inflight) for s in llms),
        gemini_procs=sum(1 for p in snap.procs if p.agent == "gemini"),
    )


def _leases_line(snap: Snapshot, now: float) -> str:
    """ "local model leases: N in flight (model: n, ...), busy refusals B"; empty unless the
    llm_leases source reported and its health is ok."""
    lease = snap.leases
    if lease is None or not any(h.name == "llm_leases" and h.status == "ok" for h in snap.health):
        return ""
    models = [f"{_s(m.model, 40)}: {m.count}" for m in lease.models]
    if lease.models_hidden:
        models.append(f"+{lease.models_hidden} more")
    detail = f" ({', '.join(models)})" if models else ""
    old = f" (state file {age_text(lease.age)} old)" if lease.stale else ""
    return (
        f"local model leases: {lease.in_flight} in flight{detail}, busy refusals {lease.busy}{old}"
    )


def _jobs_view(j) -> JobsView:
    return JobsView(
        running=j.running,
        done=j.done,
        failed=j.failed,
        invalid=j.invalid,
        unread=j.unread,
        rows=[
            JobRowView(
                state=_s(r.state, 8),
                age=age_text(r.age),
                kind=_s(r.kind, 24),
                phase=_s(r.phase, 24),
                title=_s(r.title, 60),
            )
            for r in j.rows[:MAX_JOB_ROWS]
        ],
        hidden=j.hidden,
    )


def _banner(current: SessionNode | None, current_session_id: str | None) -> Banner | None:
    if current_session_id is None:
        return None
    if current is None:
        return Banner(UNKNOWN_SESSION_TEXT)
    text = (
        f"you are here: {current.name or '-'} | {current.project} | {current.task} "
        f"| pid {current.pid} | {current.state}"
    )
    return Banner(text, current)


def read_views(
    path: Path,
    now: float,
    *,
    current_session_id: str | None = None,
    stale_after_s: float = 15.0,
    dead_after_s: float = 60.0,
    helpers: HelperPolicy | None = None,
    history_path: Path | None = None,
    usage_path: Path | None = None,
    balance_history_path: Path | None = None,
) -> Views:
    """The only function here that touches the filesystem. history_path, when given, is the
    quota history file the sparklines are drawn from (a missing or bad file gives none); usage_path
    is the token ring file the USAGE block is drawn from (a missing or bad file gives none)."""
    policy = helpers if helpers is not None else HelperPolicy()
    sparks = (
        read_sparks(history_path, now) if history_path is not None and policy.pace.enabled else None
    )
    bal_hist = (
        read_balance_history(balance_history_path) if balance_history_path is not None else None
    )
    return build_views(
        read_snapshot(Path(path)),
        now,
        current_session_id=current_session_id,
        stale_after_s=stale_after_s,
        dead_after_s=dead_after_s,
        helpers=helpers,
        sparks=sparks,
        usage=read_usage(usage_path, now)
        if usage_path is not None and policy.usage.enabled
        else None,
        balance_history=bal_hist,
    )
