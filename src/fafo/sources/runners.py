"""Runners source: CI runner activity from the Actions jobs API plus host load over read-only ssh.

One `Runner` row per configured runner. Activity comes from jobs whose `runner_name` matches
a configured runner (the runners-list endpoints need Administration read and are not used).
Host fields (load, memory percent, disk percent) come from the fixed ssh ops; they are -1.0
when unknown. An ssh failure is a note in `note` and unknown host fields, not a failed source.
A GitHub rate limit (or any GitHub error) is raised unchanged, so the collector keeps the
previous rows and reports the source stale or down.

Row state: busy (an in-progress job matched, or a Runner.Worker process is running), down
(ssh worked but no Runner.Listener process exists) or idle.

Keep-awake facts (off unless a host sets keepawake = true, which needs its ssh alias): the
live logind HandleLidSwitch value (the login1 property, not a config file), the Wi-Fi power
save state and the ActiveState of the egress filter unit. They come from one fixed read-only
ssh call with one line per fact, are validated against small shapes, and a fact that cannot
be read is "unknown" with a note naming it (never guessed). They are read only when the host's other
ssh checks succeeded in the same poll.

Poll deadline: one monotonic deadline is taken at the start of each poll and every ssh call in it
(host load, memory, disk and workers, keep-awake, status verb, status alias) gets only the time
left, capped at the default ssh deadline. A call is skipped with a per-host note when under a
second remains (after a short margin kept for the kill and reap of a timed-out call), and
nothing is retried in the same poll.

Job directory count and runner image (off unless a host sets status_alias, a second read-only
ssh alias that is a forced-command account running only the runner's status verb): one call
per poll, never retried in the same poll. It gets only the poll time still left, and is skipped
with a note when under a second remains. The count is capped, and the image is one of present,
missing or unknown. A fact that cannot be read is "unknown" and never guessed. The job names are
not read, only the count.

Local runner mode (off unless a host sets status_verb = true, which needs its ssh alias): one
ssh call with the fixed `status` verb of a forced-command read-only account, replacing the
per-fact calls. The sectioned text is parsed into load, memory percent, disk percent and the
keep-awake facts (lid, Wi-Fi power save, egress unit). Lines before the first section header
(stderr text mixed in) are ignored. A section that cannot be read is unknown, never an
exception, and the note names it without its text. There is no job data, so the row state is
inferred from load alone (busy at or above LOAD_BUSY, else idle) and the row says so
(`mode` = "local").
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fafo.ghapi import GhClient
from fafo.model import Runner
from fafo.redact import mask_credentials, sanitize_text
from fafo.source import Ctx, SourceResult
from fafo.sshro import DEFAULT_TIMEOUT_S, SshError, SshHost, ssh_ro

MAX_RUNS_PER_REPO = 20
MAX_JOBS_TOTAL = 100
TEXT_MAX = 200
UNKNOWN = -1.0
KA_UNKNOWN = "unknown"
_RUN_STATUSES = ("in_progress", "queued")
_KA_LID = re.compile(r's "([a-z-]{1,32})"')
_LID_WORD = re.compile(r"([a-z-]{1,32})")
_KA_WIFI = re.compile(r"Power save:\s*(on|off)", re.IGNORECASE)
_KA_EGRESS = re.compile(r"[a-z]{1,16}")
_KA_LINE = re.compile(r"(lid|wifi|egress)=(.*)")
MIN_PING_BUDGET_S = 1.0  # under this much usable poll time, an ssh call is skipped
# Held back from every call's budget: after a timeout ssh_ro still kills the child's process
# group and reaps it, which takes a moment past the call's own deadline.
CLEANUP_MARGIN_S = 0.5
MAX_JOB_DIRS = 100_000  # a count above this is not believed: the fact is unknown
_PING_JOBS = re.compile(r"jobs=(\d{1,7})")
_PING_IMAGE = re.compile(r"image=(present|missing)")
LOAD_BUSY = 1.0  # 1-minute load at or above this reads as busy in local mode (inferred)
MODE_LOCAL = "local"
_SECTION = re.compile(r"==\s*(.{1,80}?)\s*==")
_SIZE = re.compile(r"(\d{1,12}(?:\.\d{1,6})?)([KMGTP]?)(i?B?)?", re.IGNORECASE)
_SIZE_POW = {"": 0, "K": 1, "M": 2, "G": 3, "T": 4, "P": 5}
_PCT = re.compile(r"(\d{1,3})%")
_LID_LINE = re.compile(r"HandleLidSwitch=(.*)")
_UNIT_ACTIVE = re.compile(r"active=(\S*)")
EGRESS_UNIT = "ra-runner-egress.service:"


@dataclass
class RunnerHost:
    name: str
    ssh: SshHost | None = None
    repos: list[str] | None = None
    keepawake: bool = False
    status: SshHost | None = None  # second, forced-command alias for the ping verb (jobs, image)
    status_verb: bool = False  # local runner: one `status` call on `ssh` replaces the per-fact calls


@dataclass
class RunnersCfg:
    repos: list[str] = field(default_factory=list)
    runners: list[RunnerHost] = field(default_factory=list)
    token_env: str = "GITHUB_TOKEN"


def _txt(value: object) -> str:
    """API-supplied display text: credential-masked before the length cap."""
    return sanitize_text(mask_credentials(value), TEXT_MAX) if isinstance(value, str) else ""


def _ident(value: object) -> str:
    """Configured names (runner host, repo) identify a row: sanitized, never masked, so two
    distinct names cannot collapse into one."""
    return sanitize_text(value, TEXT_MAX) if isinstance(value, str) else ""


def _epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _valid_step(step: object) -> bool:
    """A step is usable only if its number is a real int (not bool) >= 0."""
    if not isinstance(step, dict):
        return False
    n = step.get("number")
    return type(n) is int and n >= 0


def _step_info(job: dict) -> tuple[str, int, int]:
    raw = job.get("steps")
    if not isinstance(raw, list):
        return "", 0, 0
    steps = [s for s in raw if _valid_step(s)]
    for s in steps:
        if s.get("status") != "completed":
            return _txt(s.get("name")), s["number"], len(steps)
    return "", 0, len(steps)


def _finite(value: float) -> float:
    if not math.isfinite(value) or value < 0:
        raise ValueError("non-finite or negative metric")
    return value


def _parse_load(text: str) -> float:
    return _finite(float(text.split()[0]))


def _parse_mem(text: str) -> float:
    vals: dict[str, int] = {}
    for line in text.splitlines():
        m = re.match(r"(MemTotal|MemAvailable):\s+(\d+)", line)
        if m:
            vals[m[1]] = int(m[2])
    total, avail = vals["MemTotal"], vals["MemAvailable"]
    if total <= 0:
        raise ValueError("no memory total")
    return _finite(round(100.0 * (1 - min(avail, total) / total), 1))


def _parse_disk(text: str) -> float:
    cols = text.strip().splitlines()[-1].split()
    return _finite(float(cols[4].rstrip("%")))


def _parse_lid(value: str) -> str:
    """The live logind value from `busctl get-property`: s "ignore". Config text is not it."""
    m = _KA_LID.fullmatch(value.strip())
    return m[1] if m else KA_UNKNOWN


def _parse_lid_word(value: str) -> str:
    """A bare HandleLidSwitch value from the status verb (hyphens allowed: hybrid-sleep)."""
    m = _LID_WORD.fullmatch(value.strip())
    return m[1] if m else KA_UNKNOWN


def _parse_wifi(value: str) -> str:
    m = _KA_WIFI.fullmatch(value.strip())
    return m[1].lower() if m else KA_UNKNOWN


def _parse_egress(value: str) -> str:
    v = value.strip()
    return v if _KA_EGRESS.fullmatch(v) else KA_UNKNOWN


def _sections(text: str) -> dict[str, list[str]]:
    """Lines per `== title ==` section, keyed by lowercased title. Lines before the first
    header are dropped; a repeated title keeps its first section."""
    out: dict[str, list[str]] = {}
    cur: list[str] | None = None
    for line in text.splitlines():
        m = _SECTION.fullmatch(line.strip())
        if m:
            key = m[1].lower()
            cur = out.setdefault(key, []) if key not in out else None
        elif cur is not None:
            cur.append(line)
    return out


def _section(secs: dict[str, list[str]], prefix: str) -> list[str]:
    for title, lines in secs.items():
        if title.startswith(prefix):
            return lines
    return []


def _size_bytes(token: str) -> float:
    m = _SIZE.fullmatch(token)
    if not m:
        raise ValueError("size")
    return _finite(float(m[1])) * 1024 ** _SIZE_POW[m[2].upper()]


def _status_load(lines: list[str]) -> float:
    return _parse_load(next(ln for ln in lines if ln.strip()))


def _status_mem(lines: list[str]) -> float:
    for ln in lines:
        cols = ln.split()
        if cols and cols[0] == "Mem:" and len(cols) >= 3:
            total, used = _size_bytes(cols[1]), _size_bytes(cols[2])
            if total <= 0:
                raise ValueError("no memory total")
            return _finite(round(100.0 * min(used, total) / total, 1))
    raise ValueError("no Mem line")


def _status_disk(lines: list[str]) -> float:
    for ln in reversed(lines):
        for col in ln.split():
            m = _PCT.fullmatch(col)
            if m and int(m[1]) <= 100:
                return float(m[1])
    raise ValueError("no disk percent")


def _first(lines: list[str], pattern: re.Pattern[str], prefix: str = "") -> str:
    for ln in lines:
        s = ln.strip()
        if s.startswith(prefix):
            m = pattern.search(s[len(prefix):] if prefix else s)
            if m:
                return m[1]
    return ""


def _parse_status(text: str) -> tuple[float, float, float, str, str, str]:
    """(load, mem, disk, lid, wifi, egress) from the status verb; each unreadable one is
    UNKNOWN (-1.0) or "unknown", independently of the others."""
    secs = _sections(text)

    def num(fn, prefix):
        try:
            return fn(_section(secs, prefix))
        except (ValueError, StopIteration, KeyError, IndexError):
            return UNKNOWN

    lid_raw = _first(_section(secs, "lid"), _LID_LINE)
    wifi_raw = _first(_section(secs, "wifi"), re.compile(r"power save:\s*(on|off)", re.IGNORECASE))
    egress_raw = _first(_section(secs, "runner units"), _UNIT_ACTIVE, EGRESS_UNIT)
    return (
        num(_status_load, "load"),
        num(_status_mem, "memory"),
        num(_status_disk, "disk"),
        _parse_lid_word(lid_raw),
        _parse_wifi(f"Power save: {wifi_raw}") if wifi_raw else KA_UNKNOWN,
        _parse_egress(egress_raw) if egress_raw else KA_UNKNOWN,
    )


def _parse_ping(text: str) -> tuple[int | None, str]:
    """(job directory count or None, image present|missing|unknown) from the runner's ping
    verb. The first jobs= and the first image= line count; a repeat is never used, and a value
    that is not exactly the expected shape is unknown."""
    jobs: int | None = None
    image = KA_UNKNOWN
    seen_jobs = seen_image = False
    for line in text.splitlines():
        s = line.strip()
        if not seen_jobs and s.startswith("jobs="):
            seen_jobs = True
            m = _PING_JOBS.fullmatch(s)
            if m and int(m[1]) <= MAX_JOB_DIRS:
                jobs = int(m[1])
        elif not seen_image and s.startswith("image="):
            seen_image = True
            m = _PING_IMAGE.fullmatch(s)
            if m:
                image = m[1]
    return jobs, image


def _parse_keepawake(text: str) -> dict[str, str]:
    """Raw value per fact from the labelled lines; a missing line is an empty value."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        m = _KA_LINE.fullmatch(line.strip())
        if m and m[1] not in found:
            found[m[1]] = m[2]
    return found


def _scan_procs(text: str) -> tuple[bool, bool]:
    """(listener, worker) from `ps -eo pid,etimes,comm,args` lines, judged by the comm column.

    ps, grep and shell lines that merely mention the runner names are never counted.
    """
    listener = worker = False
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        comm = parts[2]
        if comm == "Runner.Listener":
            listener = True
        elif comm == "Runner.Worker":
            worker = True
    return listener, worker


class RunnersSource:
    name = "runners"

    def __init__(
        self,
        cfg: RunnersCfg,
        gh: GhClient | None,
        ssh=ssh_ro,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg
        self.gh = gh
        self._ssh = ssh
        self._monotonic = monotonic  # poll deadline clock; injected by the tests
        self.note = ""

    # -- GitHub side -------------------------------------------------------------------------

    def _active_jobs(self) -> list[tuple[str, str, dict]]:
        """(repo, workflow name, job) for in-progress jobs, within the run and job caps."""
        out: list[tuple[str, str, dict]] = []
        if self.gh is None:
            return out
        seen_jobs = 0
        for repo in self.cfg.repos:
            runs: dict[int, str] = {}
            for status in _RUN_STATUSES:
                for run in self.gh.runs(repo, status)[:MAX_RUNS_PER_REPO]:
                    rid = run.get("id")
                    if type(rid) is int and rid not in runs and len(runs) < MAX_RUNS_PER_REPO:
                        runs[rid] = _txt(run.get("name"))
            for rid, wf in runs.items():
                if seen_jobs >= MAX_JOBS_TOTAL:
                    return out
                jobs = self.gh.jobs(repo, rid)[: MAX_JOBS_TOTAL - seen_jobs]
                seen_jobs += len(jobs)
                out.extend((repo, wf, j) for j in jobs if j.get("status") == "in_progress")
        return out

    # -- ssh side ----------------------------------------------------------------------------

    def _budget(self, deadline: float) -> float | None:
        """The time for the next ssh call: what is left before the poll `deadline` minus
        CLEANUP_MARGIN_S (the kill and reap after a timeout), capped at the default ssh deadline.
        None when under MIN_PING_BUDGET_S remains after the margin (the call is skipped)."""
        usable = deadline - self._monotonic() - CLEANUP_MARGIN_S
        if usable < MIN_PING_BUDGET_S:
            return None
        return min(DEFAULT_TIMEOUT_S, usable)

    def _host(
        self, host: RunnerHost, notes: list[str], deadline: float
    ) -> tuple[float, float, float, bool | None, bool]:
        """(load, mem, disk, listener present or None if unknown, worker present). Every call
        gets only the poll time still left; an exhausted budget skips the rest with one note."""
        if host.ssh is None:
            return UNKNOWN, UNKNOWN, UNKNOWN, None, False
        load = mem = disk = UNKNOWN
        listener: bool | None = None
        worker = False
        try:
            vals: list[str] = []
            for op in ("loadavg", "meminfo", "df", "workers"):
                budget = self._budget(deadline)
                if budget is None:
                    notes.append(f"{_txt(host.name)}: ssh skipped, no poll time left")
                    break
                vals.append(self._ssh(host.ssh, op, timeout_s=budget))
            else:
                load = _parse_load(vals[0])
                mem = _parse_mem(vals[1])
                disk = _parse_disk(vals[2])
                listener, worker = _scan_procs(vals[3])
        except SshError as exc:
            notes.append(f"{_txt(host.name)}: ssh {_txt(str(exc))}")
        except (ValueError, KeyError, IndexError):
            notes.append(f"{_txt(host.name)}: ssh output not understood")
        if notes and notes[-1].startswith(f"{_txt(host.name)}:"):
            load = mem = disk = UNKNOWN
            listener, worker = None, False
        return load, mem, disk, listener, worker

    def _keepawake(
        self, host: RunnerHost, notes: list[str], skip: bool, deadline: float
    ) -> tuple[str, str, str]:
        """(lid, wifi, egress) from one ssh call. ("", "", "") when the host did not opt in.
        `skip` is set when the host's ssh already failed this poll: it is not retried. The call
        gets only the poll time still left, and is skipped with a note when under a second remains."""
        if not host.keepawake:
            return "", "", ""
        if host.ssh is None or skip:
            return KA_UNKNOWN, KA_UNKNOWN, KA_UNKNOWN
        budget = self._budget(deadline)
        if budget is None:
            notes.append(f"{_txt(host.name)}: keep-awake skipped, no poll time left")
            return KA_UNKNOWN, KA_UNKNOWN, KA_UNKNOWN
        try:
            raw = _parse_keepawake(self._ssh(host.ssh, "keepawake", timeout_s=budget))
        except SshError as exc:
            notes.append(f"{_txt(host.name)}: keep-awake ssh {_txt(str(exc))}")
            return KA_UNKNOWN, KA_UNKNOWN, KA_UNKNOWN
        lid = _parse_lid(raw.get("lid", ""))
        wifi = _parse_wifi(raw.get("wifi", ""))
        egress = _parse_egress(raw.get("egress", ""))
        missing = [n for n, v in (("lid", lid), ("wifi", wifi), ("egress", egress)) if v == KA_UNKNOWN]
        if missing:  # names of unreadable facts only, never their values
            notes.append(f"{_txt(host.name)}: keep-awake unreadable: {', '.join(missing)}")
        return lid, wifi, egress

    def _status(
        self, host: RunnerHost, notes: list[str], skip: bool, deadline: float
    ) -> tuple[int | None, str]:
        """(jobs, image) from the ping verb on the second alias, one call, never retried.
        (None, "") when the host did not set status_alias; `skip` as for keep-awake. The call
        gets only the poll time still left before `deadline`, capped at the default ssh deadline,
        and is skipped with a note when under a second remains."""
        if host.status is None:
            return None, ""
        if skip:
            return None, KA_UNKNOWN
        budget = self._budget(deadline)
        if budget is None:
            notes.append(f"{_txt(host.name)}: status alias skipped, no poll time left")
            return None, KA_UNKNOWN
        try:
            text = self._ssh(host.status, "ping", timeout_s=budget)
        except SshError as exc:
            notes.append(f"{_txt(host.name)}: status alias ssh {_txt(str(exc))}")
            return None, KA_UNKNOWN
        jobs, image = _parse_ping(text)
        missing = [n for n, v in (("jobs", jobs), ("image", image)) if v is None or v == KA_UNKNOWN]
        if missing:  # names of unreadable facts only, never their values
            notes.append(f"{_txt(host.name)}: status alias unreadable: {', '.join(missing)}")
        return jobs, image

    def _local(
        self, host: RunnerHost, notes: list[str], deadline: float
    ) -> tuple[float, float, float, str, str, str]:
        """(load, mem, disk, lid, wifi, egress) from ONE `status` call on the host's ssh alias,
        never retried, given only the poll time still left. A failed call is a note."""
        unknown = (UNKNOWN, UNKNOWN, UNKNOWN, KA_UNKNOWN, KA_UNKNOWN, KA_UNKNOWN)
        if host.ssh is None:
            return unknown
        budget = self._budget(deadline)
        if budget is None:
            notes.append(f"{_txt(host.name)}: status skipped, no poll time left")
            return unknown
        try:
            text = self._ssh(host.ssh, "status", timeout_s=budget)
        except SshError as exc:
            notes.append(f"{_txt(host.name)}: status ssh {_txt(str(exc))}")
            return unknown
        res = _parse_status(text)
        names = ("load", "memory", "disk", "lid", "wifi", "egress")
        missing = [n for n, v in zip(names, res) if v in (UNKNOWN, KA_UNKNOWN)]
        if missing:  # names of unreadable facts only, never their text
            notes.append(f"{_txt(host.name)}: status unreadable: {', '.join(missing)}")
        return res

    # -- collect -----------------------------------------------------------------------------

    def collect(self, ctx: Ctx) -> SourceResult:
        now = ctx.clock()
        deadline = self._monotonic() + ctx.cfg.timeout_s  # the poll's hard budget, from its start
        active = self._active_jobs()  # may raise RateLimited or GhError: rows are kept
        notes: list[str] = []
        rows: list[Runner] = []
        for host in self.cfg.runners:
            match = next(
                (
                    (repo, wf, j)
                    for repo, wf, j in active
                    if j.get("runner_name") == host.name
                    and (host.repos is None or repo in host.repos)
                ),
                None,
            )
            mode = ""
            if host.status_verb:
                match = None  # local rows are load-only: no GitHub job fields
                mode = MODE_LOCAL
                load, mem, disk, lid, wifi, egress = self._local(host, notes, deadline)
                listener, worker = None, False
                jobs, image = self._status(host, notes, skip=False, deadline=deadline)
            else:
                notes_before = len(notes)
                load, mem, disk, listener, worker = self._host(host, notes, deadline)
                # the host's own ssh failed this poll: the keep-awake and status calls are not retried
                primary_failed = len(notes) > notes_before
                lid, wifi, egress = self._keepawake(host, notes, skip=primary_failed, deadline=deadline)
                jobs, image = self._status(host, notes, skip=primary_failed, deadline=deadline)
            repo = wf = jobname = step = ""
            step_n = step_total = 0
            elapsed = 0.0
            if match is not None:
                repo, wf, j = match
                repo = _ident(repo)
                jobname = _txt(j.get("name"))
                step, step_n, step_total = _step_info(j)
                started = _epoch(j.get("started_at"))
                elapsed = max(0.0, now - started) if started is not None else 0.0
            if mode == MODE_LOCAL:  # no job data: inferred from load alone, labeled by `mode`
                state = "unknown" if load == UNKNOWN else "busy" if load >= LOAD_BUSY else "idle"
            elif listener is False:
                state = "down"
            elif match is not None or worker:
                state = "busy"
            else:
                state = "idle"
            rows.append(
                Runner(
                    name=_ident(host.name),
                    state=state,
                    repo=repo,
                    workflow=wf,
                    job=jobname,
                    step=step,
                    step_n=step_n,
                    step_total=step_total,
                    elapsed=elapsed,
                    load=load,
                    mem=mem,
                    disk=disk,
                    lid=lid,
                    wifi=wifi,
                    egress=egress,
                    jobs=jobs,
                    image=image,
                    mode=mode,
                )
            )
        self.note = sanitize_text("; ".join(notes), 500)
        if self.note:
            ctx.log.warning("runners degraded: %s", self.note)
        return SourceResult(runners=rows)
