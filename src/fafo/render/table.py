"""Plain-text and JSON output over the shared view model. No colors, no control codes."""

from __future__ import annotations

import dataclasses
import json
from dataclasses import asdict, dataclass

from ..jsonsafe import finite_copy
from ..links import link_text
from ..model import Snapshot
from ..pace import quota_keys
from .view import (
    UNKNOWN,
    AttachedRow,
    Group,
    ProcNode,
    SessionNode,
    TotalsView,
    Views,
    _exe,
    age_text,
    helper_summary,
    project_header,
    project_id,
    project_sessions,
    runner_facts,
    runner_pointer,
    shown_children,
    snapshot_status,
)

ELLIPSIS = "…"
MIN_WIDTH = 20
GAP = "  "
COL_CAP = 28
ELASTIC_CAP = 40
MIN_ELASTIC = 8


def clip(text: str, width: int) -> str:
    """Truncate to width characters, ending in an ellipsis when something was cut."""
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return ELLIPSIS
    return text[: width - 1] + ELLIPSIS


@dataclass
class _Row:
    cells: list[str]
    prefix: str = "  "
    indent: int = 0


_Item = _Row | str  # a str is a raw line (group header, "+N more")


def _grid(
    headers: list[str],
    items: list[_Item],
    priority: list[str],
    elastic: set[str],
    width: int,
) -> list[str]:
    """Render rows as aligned columns, dropping low-priority columns until the lines fit."""
    rows = [i for i in items if isinstance(i, _Row)]
    prefix_w = max((len(r.prefix) for r in rows), default=2)
    avail = width - prefix_w
    natural: dict[str, int] = {}
    for idx, h in enumerate(headers):
        longest = max([len(h)] + [len(r.cells[idx]) + (r.indent if idx == 0 else 0) for r in rows])
        cap = ELASTIC_CAP if h in elastic else COL_CAP
        natural[h] = min(longest, cap)

    chosen: dict[str, int] = {}
    used = 0
    for h in priority:
        need = natural[h] + (len(GAP) if chosen else 0)
        if used + need <= avail:
            chosen[h] = natural[h]
            used += need
        elif not chosen:
            chosen[h] = max(1, avail)
            used = avail
        elif h in elastic and avail - used - len(GAP) >= MIN_ELASTIC:
            w = avail - used - len(GAP)
            chosen[h] = w
            used += w + len(GAP)
    order = [h for h in headers if h in chosen]

    def fmt(cells: list[str], prefix: str, indent: int) -> str:
        parts = []
        for h in order:
            idx = headers.index(h)
            cell = cells[idx]
            if idx == 0 and indent:
                cell = " " * indent + cell
            parts.append(clip(cell, chosen[h]).ljust(chosen[h]))
        return clip((prefix + GAP.join(parts)).rstrip(), width)

    out = [fmt(headers, " " * prefix_w, 0)]
    for item in items:
        if isinstance(item, str):
            out.append(clip(item, width))
        else:
            out.append(fmt(item.cells, item.prefix.ljust(prefix_w), item.indent))
    return out


def _grid_without_blank(
    headers: list[str], items: list[_Item], priority: list[str], elastic: set[str], width: int, name: str
) -> list[str]:
    """_grid, minus the named column when no row has a value for it (blank or unknown only)."""
    idx = headers.index(name)
    rows = [i for i in items if isinstance(i, _Row)]
    if any(r.cells[idx] not in ("", UNKNOWN) for r in rows):
        return _grid(headers, items, priority, elastic, width)
    kept = [i for i in range(len(headers)) if i != idx]
    slim: list[_Item] = [
        _Row([i.cells[k] for k in kept], i.prefix, i.indent) if isinstance(i, _Row) else i
        for i in items
    ]
    return _grid([headers[k] for k in kept], slim, [h for h in priority if h != name], elastic, width)


_S_HEAD = ["PID", "NAME", "PROJECT", "TASK", "STATE", "ELAPSED", "CPU", "AGENT", "BRANCH", "RSS"]
_S_PRIO = ["PROJECT", "STATE", "NAME", "PID", "TASK", "ELAPSED", "CPU", "AGENT", "BRANCH", "RSS"]
_R_HEAD = ["RUNNER", "STATE", "REPO", "WORKFLOW", "JOB", "STEP", "ELAPSED", "LOAD", "MEM", "DISK"]
_R_PRIO = ["RUNNER", "STATE", "JOB", "STEP", "ELAPSED", "LOAD", "REPO", "WORKFLOW", "MEM", "DISK"]


def _state(state: str, stale: bool, age: str) -> str:
    return f"{state} ~{age}" if stale and age else state


def _activity_word(activity: str) -> str:
    """`active` or `idle` when known; nothing for unknown, so other rows look as before."""
    return activity if activity in ("active", "idle") else ""


def _session_state(n: SessionNode) -> str:
    """The reported state; when it is blank or unknown, the CPU-based activity word if known."""
    if n.state in ("", "unknown"):
        return _activity_word(n.activity) or n.state
    return n.state


def _unattached_cols(with_model: bool) -> tuple[list[str], list[str]]:
    head = list(_S_HEAD)
    prio = list(_S_PRIO)
    if with_model:
        head.insert(4, "MODEL")
        prio.insert(4, "MODEL")
    return head, prio


def _session_row(n: SessionNode, indent: int = 0, with_model: bool = False) -> _Row:
    cells = [
        str(n.pid) if n.pid else "-",
        n.name or "-",
        n.project,
        n.task,
        _state(_session_state(n), n.stale, n.age),
        n.elapsed,
        n.cpu,
        n.agent,
        " ".join(p for p in (n.branch, link_text(n.link_issue, n.link_pr)) if p),
        n.rss,
    ]
    if with_model:
        cells.insert(4, n.model)
    return _Row(
        cells,
        prefix="* " if n.is_current else "  ",
        indent=indent,
    )


def _proc_row(p: ProcNode, indent: int, unattached: bool = False, with_model: bool = False) -> _Row:
    elapsed = (p.elapsed or UNKNOWN) if unattached else ""
    state = f"! {p.reason}" if p.reason else _state(_activity_word(p.activity), p.stale, p.age).strip()
    cells = [str(p.pid), "", "", p.cmd, state, elapsed, p.cpu, p.agent, "", p.rss]
    if with_model:
        cells.insert(4, "")
    return _Row(
        cells,
        indent=indent,
    )


# The collapsed Sessions block: one line per session. FLAG is the issue marker and is kept
# right after the name when the width is short.
_N_HEAD = ["NAME", "FLAG", "STATE", "TASK", "AGE", "CPU", "MEM", "HELPERS"]
_N_PRIO = list(_N_HEAD)
# The LINKS column (issue, PR; #192) exists only when some session has a link, and the MODEL and
# TOKENS columns (Codex, #228) only when some session has them, so a table without them keeps its
# layout. LINKS is the first column dropped when the width is short, then TOKENS and MODEL.
def _line_cols(with_links: bool, with_codex: bool) -> tuple[list[str], list[str]]:
    head = list(_N_HEAD)
    prio = list(_N_PRIO)
    if with_codex:
        head[4:4] = ["MODEL", "TOKENS"]
        prio[5:5] = ["MODEL", "TOKENS"]
    if with_links:
        head.insert(head.index("AGE"), "LINKS")
        prio.append("LINKS")
    return head, prio


_MARK_HERE = "  > "
_MARK_NONE = "    "


def _line_row(n: SessionNode, with_links: bool = False, with_codex: bool = False) -> _Row:
    cells = [
        n.label or n.name or "-",
        f"! {n.issue}" if n.issue else "",
        _state(_session_state(n) or "unknown", n.stale, n.age),
        n.task,
        n.elapsed,
        f"cpu {n.cpu_total}",
        n.rss_total,
        n.helper_text,
    ]
    if with_codex:
        cells[4:4] = [n.model, n.tokens]
    if with_links:
        cells.insert(len(cells) - 4, link_text(n.link_issue, n.link_pr))
    return _Row(cells, prefix=_MARK_HERE if n.is_current else _MARK_NONE)


def _issue_line(p: ProcNode) -> str:
    return f"        {_exe(p.cmd) or 'process'}  pid {p.pid}  {p.cpu}  {p.rss}  <- {p.reason}"


def _child_lines(n: SessionNode, expand: bool) -> list[str]:
    lines = []
    for c in shown_children(n, expand):
        lines.append(_issue_line(c) if c.reason else f"        {c.pid}  {c.cmd}  {c.cpu}  {c.rss}")
    if expand:
        if n.collapsed:
            lines.append("        " + helper_summary(n.collapsed, n.collapsed_names))
        if n.children_hidden:
            lines.append(f"        +{n.children_hidden} more processes")
    return lines


_PROJECT_SOURCES = ("live", "last", "folder")


def _select_projects(views: Views, wanted: str | None) -> tuple[set[str], str]:
    """(keys of the projects to expand, a note). NAME may be the stable key, the full project
    value (exact), or the displayed name; a displayed name that fits several projects selects
    none and the note lists their keys."""
    wanted = (wanted or "").strip()
    if not wanted:
        return set(), ""
    groups = views.projects
    exact = {g.key for g in groups if wanted == g.key}
    exact |= {g.key for g in groups for s in _PROJECT_SOURCES if g.key == project_id(s, wanted)}
    if exact:
        return exact, ""
    shown = [g for g in groups if g.name.removesuffix("~").lower() == wanted.removesuffix("~").lower()]
    if len(shown) > 1:
        keys = ", ".join(g.key for g in shown)
        return set(), f"  project {wanted!r} is ambiguous; use one of these keys: {keys}"
    return {g.key for g in shown}, ""


def _attached_items(label: str, rows: list[AttachedRow], hidden: int) -> list[_Item]:
    """A labeled block of attached rows; an empty block prints nothing, not even its label."""
    if not rows:
        return []
    items: list[_Item] = [f"    {label}"]
    for r in rows:
        items.append(f"      {r.kind}  {r.text}" + (f"  {r.state}" if r.state else ""))
    if hidden:
        items.append(f"      +{hidden} more")
    return items


def _group_items(g: Group, with_model: bool = False) -> list[_Item]:
    count = len(g.procs) + len(g.sessions) + g.hidden
    items: list[_Item] = [f"  {g.name} ({count})"]
    items += [_proc_row(p, 1, True, with_model=with_model) for p in g.procs]
    items += [_session_row(n, 1, with_model=with_model) for n in g.sessions]
    if g.hidden:
        items.append(f"  +{g.hidden} more")
    return items


MACHINE_LABEL = "[machine]"
ACCOUNT_LABEL = "[account]"


def _total_line(t: TotalsView, width: int) -> str:
    """`TOTAL  claude ...  codex ...  ollama ...  gemini ...`. Segments that do not fit the width
    are dropped from the end whole, so no segment is ever cut mid-word."""
    segments = [
        f"claude {t.claude_procs} procs {t.claude_cpu} cpu",
        f"codex {t.codex_active} active {t.codex_idle} idle",
        f"ollama {t.ollama_loaded} loaded {t.ollama_inflight} in-flight",
        f"gemini {t.gemini_procs} procs",
    ]
    line = "TOTAL"
    for seg in segments:
        candidate = f"{line}  {seg}"
        if len(candidate) > width:
            break
        line = candidate
    return line


ALL_HINT = "rows hidden by display caps: fafo table --all shows them"


def _capped(views: Views) -> bool:
    """True when a display cap left rows out that `fafo table --all` would show."""
    return bool(
        views.sessions_hidden
        or any(g.hidden for g in views.unattached)
        or any(n.children_hidden or n.helpers_hidden for n in views.sessions)
    )


def format_table(
    views: Views, width: int = 100, *, expand: bool = False, project: str | None = None
) -> str:
    """Plain-text table. Sessions are grouped by project, collapsed by default (children only
    on an issue); `expand` shows every child, `project` expands that one project."""
    width = max(width, MIN_WIDTH)
    lines: list[str] = []

    h = views.host
    head = ["FAFO", f"view {age_text(views.age_s)}"]
    host_figs = [f"{label} {val}" for label, val in (("load", h.load), ("cpu", h.cpu), ("mem", h.mem), ("gpu", h.gpu)) if val]
    if host_figs:
        head.append(MACHINE_LABEL)
        head += host_figs
    lines.append("  ".join(head))
    if views.totals is not None:
        lines.append(_total_line(views.totals, width))
    if views.health:
        strip = "  ".join(f"{s.name} {s.status} {s.age}" for s in views.health)
        lines.append(f"sources: {strip}")
    if views.hint:
        lines.append(views.hint)
    if views.message:
        lines.append(views.message)
    if views.banner is not None:
        lines.append(views.banner.text)

    if views.attention:
        lines.append("")
        lines.append("NEEDS ATTENTION")
        for a in views.attention:
            mark = "!!" if a.severity == "crit" else "! "
            lines.append(clip(f"  {mark} {a.text}", width))
        if views.attention_hidden:
            lines.append(f"  +{views.attention_hidden} more")

    lines.append("")
    lines.append("SESSIONS")
    if views.sessions:
        items: list[_Item] = []
        with_links = any(link_text(n.link_issue, n.link_pr) for n in views.sessions)
        with_codex = any(n.model or n.tokens for n in views.sessions)
        open_keys, note = _select_projects(views, project)
        if note:
            items.append(note)
        for g in views.projects:
            members = project_sessions(views, g)
            items.append(f"  {project_header(g)}")
            # the project holding the current session starts open, like the pane
            open_ = expand or g.key in open_keys or any(n.is_current for n in members)
            labeled = open_ and bool(g.other_ai or g.ci)  # MAIN alone needs no label
            if labeled:
                items.append(f"    MAIN {g.main}".rstrip())
            for n in members:
                items.append(_line_row(n, with_links, with_codex))
                items += _child_lines(n, open_)
            if open_:
                items += _attached_items("OTHER AI", g.other_ai, g.other_ai_hidden)
                items += _attached_items("CI", g.ci, g.ci_hidden)
        if views.sessions_hidden:
            items.append(f"  +{views.sessions_hidden} more sessions")
        head, prio = _line_cols(with_links, with_codex)
        lines += _grid(head, items, prio, {"TASK"}, width)[1:]  # no header row
    else:
        lines.append("  none")

    if views.unattached:
        lines.append("")
        lines.append("UNATTACHED")
        items = []
        with_model = any(s.model for g in views.unattached for s in g.sessions)
        for g in views.unattached:
            items += _group_items(g, with_model=with_model)
        u_head, u_prio = _unattached_cols(with_model)
        lines += _grid_without_blank(u_head, items, u_prio, {"TASK"}, width, "ELAPSED")

    stale_age = age_text(views.age_s)
    if views.llms:
        lines.append("")
        lines.append("LOCAL LLM")
        for llm in views.llms:
            mark = f" ~{llm.age}" if llm.stale else ""
            if llm.label:
                lines.append(f"  server {llm.name}{mark}")
            for m in llm.models:
                lines.append(f"  {m.name}{' [MRU~]' if m.mru else ''}  {m.vram}  ctx {m.context}  exp {m.expires}{mark}")
            if llm.models_hidden:
                lines.append(f"  +{llm.models_hidden} more models")
            if not llm.models:
                lines.append("  no model loaded")
            gpu = f"  gpu {llm.gpu}" if llm.gpu else ""
            lines.append(f"  queue {llm.queue}  in-flight {len(llm.inflight)}{gpu}")
            for i in llm.inflight:
                lines.append(f"  in-flight {i.model}  session {i.session}")
        if views.llms_hidden:
            lines.append(f"  +{views.llms_hidden} more servers")

    if views.leases:
        lines.append("")
        lines.append(views.leases)

    if views.runners:
        lines.append("")
        lines.append("RUNNERS")
        items = []
        for r in views.runners:
            items.append(
                _Row(
                    [
                        r.name, _state(r.state, r.stale, stale_age),
                        *(("", "", runner_pointer(r), "") if r.project else (r.repo, r.workflow, r.job, r.step)),
                        r.elapsed, r.load, r.mem, r.disk,
                    ]
                )
            )
        if views.runners_hidden:
            items.append(f"  +{views.runners_hidden} more runners")
        lines += _grid(_R_HEAD, items, _R_PRIO, {"JOB", "REPO", "WORKFLOW"}, width)
        for r in views.runners:  # second-alias facts, one line per runner, only when known
            facts = runner_facts(r)
            if facts:
                lines.append(f"  {r.name}: {facts}")

    if views.jobs is not None:
        j = views.jobs
        lines.append("")
        lines.append("JOBS")
        lines.append(f"  {j.running} running, {j.done} done recently, {j.failed} failed recently")
        for r in j.rows:
            label = " ".join(x for x in (r.kind, r.phase) if x)
            parts = [f"{r.state:<7}", r.age.rjust(4), label]
            if r.title:
                parts.append(r.title)
            lines.append("  " + "  ".join(p for p in parts if p).rstrip())
        if j.hidden:
            lines.append(f"  +{j.hidden} more jobs")
        if j.invalid or j.unread:
            lines.append(f"  {j.invalid} unreadable job files, {j.unread} not examined")

    if views.disk:
        lines.append("")
        lines.append("DISK")
    for block in views.disk:
        lines.extend(clip("  " + line, width) for line in block)

    if views.usage:
        lines.append("")
        lines.append("USAGE")
        for u in views.usage:
            mark = {"crit": "!! ", "warn": "!  "}.get(u.level, "   ")
            lines.append(f"{mark}{u.label}  {u.text}")

    if views.quota:
        lines.append("")
        lines.append(f"QUOTA {ACCOUNT_LABEL}")
        for q in views.quota:
            lines.append(f"  {q.name}  {q.text}")

    if views.balances:
        lines.append("")
        lines.append(f"BALANCE {ACCOUNT_LABEL}")
        for b in views.balances:
            mark = {"crit": "!! ", "warn": "!  "}.get(b.level, "   ")
            lines.append(f"{mark}{b.provider}  {b.text}")

    if _capped(views):
        lines.append("")
        lines.append(ALL_HINT)

    return "\n".join(clip(line, width) for line in lines) + "\n"


def _dump(doc) -> str:
    return json.dumps(finite_copy(doc), indent=2, sort_keys=True, allow_nan=False) + "\n"


def _snapshot_doc(snap: Snapshot) -> dict:
    """Snapshot as plain dicts. asdict only sees the fixed-shape rows; the free-form host,
    quota and gpu values (untrusted nesting) are copied by the iterative finite_copy instead."""
    shell = dataclasses.replace(
        snap,
        host={},
        quota={},
        llms=[dataclasses.replace(s, gpu={}) for s in snap.llms],
    )
    doc = asdict(shell)
    doc["host"] = finite_copy(snap.host)
    doc["quota"] = finite_copy({key: snap.quota[key] for key in quota_keys(snap.quota)})
    for copy, server in zip(doc["llms"], snap.llms):
        copy["gpu"] = finite_copy(server.gpu)
    doc["llm"] = doc["llms"][0] if doc["llms"] else None  # first server, for older readers
    if doc.get("jobs") is None:
        doc.pop("jobs", None)  # additive key: absent unless a jobs source ran
    if doc.get("leases") is None:
        doc.pop("leases", None)  # additive key: absent unless a llm_leases source ran
    if doc.get("balances") is None:
        doc.pop("balances", None)  # additive key: absent unless api_balance source ran
    return doc


def format_json(snap: Snapshot | None, now: float) -> str:
    """Snapshot as JSON (sorted keys, indent 2) with status and age added at the top level."""
    status, age = snapshot_status(snap, now)
    if snap is None:
        return _dump({"status": status})
    doc = _snapshot_doc(snap)
    doc["status"] = status
    doc["age_s"] = age
    return _dump(doc)


def format_sessions(views: Views) -> str:
    """One line per Claude session: `name  session_id  project`, current session marked with `*`.

    Every line carries a two character lead ("* " or "  ") so columns line up.
    """
    nodes = [n for n in views.sessions if n.agent == "claude"]
    if not nodes:
        return ""
    name_w = max(len(n.name or "-") for n in nodes)
    id_w = max(len(n.session_id) for n in nodes)
    lines = []
    for n in nodes:
        lead = "* " if n.is_current else "  "
        lines.append(f"{lead}{(n.name or '-').ljust(name_w)}  {n.session_id.ljust(id_w)}  {n.project}")
    return "\n".join(line.rstrip() for line in lines) + "\n"
