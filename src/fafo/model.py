"""Typed rows and the snapshot container. Plain data only, no I/O."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Generic, Literal, TypeVar

T = TypeVar("T")

# 2: Snapshot.llms (several local LLM servers) and LlmServer.name/last_ok/reachable. The file
# still carries "llm" (the first server) for older readers. Version 1 files are still read.
SNAPSHOT_VERSION = 2
OLD_SNAPSHOT_VERSION = 1
DEFAULT_LLM_NAME = "ollama"
MAX_LLM_SERVERS = 8

Status = Literal["ok", "stale", "down", "absent"]
ProjectSource = Literal["live", "last", "folder", "activity"]
ActivityState = Literal["active", "idle", "unknown"]


@dataclass(frozen=True)
class Stamped(Generic[T]):
    """A value with the time it was last observed (epoch seconds)."""

    value: T
    as_of: float


@dataclass
class Session:
    pid: int
    agent: str
    session_id: str
    project: Stamped[str]
    project_rule: str
    task: str
    state: str
    branch: str
    worktree: str
    started: float
    cpu: float
    rss: int
    name: str = ""
    address: str = ""  # full session id, for manual cross-session messaging
    project_source: ProjectSource = "live"  # live repo, last-known repo (idle), folder name, or repo from recent activity
    activity: ActivityState = "unknown"  # CPU time moving (active) or flat (idle); see activity.py
    issue: str = ""  # `owner/repo#N` or `#N` from a brief line or the branch name; see links.py
    pr: str = ""  # `owner/repo#N` named by a brief line; never looked up
    # Codex rollout facts (#228), all optional: absent in older snapshots and left out of the file
    # when unset. tokens is the running input plus output; context_pct is the share of the model's
    # context window the last request filled (an estimate); task_started is the epoch start of
    # the current or last turn.
    model: str = ""
    effort: str = ""
    tokens: int | None = None
    context_pct: float | None = None
    task_started: float | None = None


@dataclass
class Proc:
    pid: int
    ppid: int
    session_pid: int | None
    agent: str
    cmd: str  # already redacted by the collector
    cpu: float
    rss: int
    started: float
    activity: ActivityState = "unknown"
    zombie: bool = False  # kernel process state Z (exited, not yet reaped); additive, absent = False


@dataclass
class LoadedModel:
    name: str
    vram: int
    context: int
    expires: float
    mru: bool = False


@dataclass
class Inflight:
    model: str
    session_pid: int | None
    started: float


@dataclass
class LlmServer:
    models: list[LoadedModel]
    queue: int
    inflight: list[Inflight]
    gpu: dict
    # Which server these rows describe; time of the last good poll (0.0 = never);
    # False when the latest poll failed (the rows are then the last good ones, kept).
    name: str = DEFAULT_LLM_NAME
    last_ok: float = 0.0
    reachable: bool = True


@dataclass
class Runner:
    name: str
    state: str
    repo: str
    workflow: str
    job: str
    step: str
    step_n: int
    step_total: int
    elapsed: float
    load: float
    mem: float
    disk: float
    # Keep-awake facts (opt-in per host). "" = not checked; "unknown" = checked but not readable.
    lid: str = ""  # effective HandleLidSwitch value, e.g. ignore or suspend
    wifi: str = ""  # Wi-Fi power save: on or off
    egress: str = ""  # ActiveState of the egress filter unit, e.g. active
    # Second-alias facts (opt-in). jobs: job directory count, None = not checked or unreadable.
    # image: "" = not checked; present, missing, or unknown when unreadable.
    jobs: int | None = None
    image: str = ""
    # "local" = a local runner read through the status verb: no job data, so state is inferred from load.
    mode: str = ""


@dataclass
class JobRow:
    """One Codex plugin job. title is empty unless the source option show_titles is set."""

    state: str  # running | done | failed
    age: float  # seconds since start (running) or finish (done, failed)
    kind: str
    phase: str
    title: str


@dataclass
class JobSummary:
    """Counts are always set; rows are bounded and hold titles only when the option allows."""

    running: int = 0
    done: int = 0
    failed: int = 0
    hidden: int = 0  # classified rows past the row cap
    invalid: int = 0  # files refused as unsafe or malformed
    unread: int = 0  # directory entries not examined (past the caps)
    rows: list[JobRow] = field(default_factory=list)


@dataclass
class InflightCall:
    """One call started today with no end row. job is cleaned and capped; never prompt text."""

    job: str
    age: float  # seconds since the start row


@dataclass
class LedgerSummary:
    """Counts from a JSONL call ledger. newest_age is None when no valid row was read."""

    entries_today: int = 0  # valid rows whose timestamp is on today's local date
    newest_age: float | None = None  # seconds since the newest valid row
    in_flight: int = 0  # calls started today with no end row (total, before the row cap)
    inflight: list[InflightCall] = field(default_factory=list)  # bounded
    invalid: int = 0  # lines refused as unsafe or malformed


@dataclass
class ModelLeaseCount:
    """In-flight leases for one model. The name is scrubbed and capped."""

    model: str
    count: int


@dataclass
class LeaseSummary:
    """Lease state of a local model tool: leases in flight and its counters. Counts only; no
    prompt data. age is seconds since the state file was written (None when unknown)."""

    in_flight: int = 0  # leases not yet expired
    models: list[ModelLeaseCount] = field(default_factory=list)  # bounded, busiest first
    models_hidden: int = 0  # distinct models past the cap
    admit: int = 0
    busy: int = 0
    retry: int = 0
    eviction: int = 0
    invalid: int = 0  # lease rows or counters repaired or not examined
    age: float | None = None
    stale: bool = False  # the file is older than the source's stale_after_s


@dataclass
class BalanceAccount:
    """One prepaid API balance entry from a local cache file."""

    provider: str
    currency: str
    available: float
    cash: float | None = None
    voucher: float | None = None
    spent: float | None = None
    budget: float | None = None
    captured_at: float = 0.0
    stale: bool = False


@dataclass
class BalanceSummary:
    """Prepaid API balances and their configured low-balance thresholds."""

    accounts: list[BalanceAccount] = field(default_factory=list)
    warn_below: float = 5.0
    crit_below: float = 1.0
    stale_after_s: float = 1800.0
    warn_runway_hours: float = 8.0
    crit_runway_hours: float = 2.0


@dataclass
class SourceHealth:
    name: str
    status: Status
    last_ok: float
    error: str


@dataclass
class Snapshot:
    version: int
    taken: float
    host: dict
    sessions: list[Session] = field(default_factory=list)
    procs: list[Proc] = field(default_factory=list)
    llms: list[LlmServer] = field(default_factory=list)
    runners: list[Runner] = field(default_factory=list)
    quota: dict = field(default_factory=dict)
    health: list[SourceHealth] = field(default_factory=list)
    jobs: JobSummary | None = None  # Codex plugin jobs; left out of the file when None
    ledger: LedgerSummary | None = None  # JSONL call ledger; left out of the file when None
    leases: LeaseSummary | None = None  # local model lease state; left out of the file when None
    balances: BalanceSummary | None = None  # prepaid API balances; left out of the file when None

    @property
    def llm(self) -> LlmServer | None:
        """The first server, for readers written before several servers were supported."""
        return self.llms[0] if self.llms else None
