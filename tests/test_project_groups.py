"""Sessions block as project groups: one line per session, children only on an issue.

The snapshot below is shaped like a busy live one (several projects, sessions with 5 to 25
helper children each, one runaway child, duplicate session names). Names are synthetic.
"""

from __future__ import annotations

import json

import pytest

from fafo.model import SNAPSHOT_VERSION, Proc, Session, Snapshot, Stamped
from fafo.render import view as viewmod
from fafo.render.export import SCHEMA_VERSION, views_to_dict
from fafo.render.table import format_table
from fafo.render.view import (
    CHILD_CPU_ISSUE_PCT,
    CHILD_MEM_ISSUE_MB,
    HelperPolicy,
    build_views,
    child_issue,
    project_sessions,
    shown_children,
)

NOW = 1_000_000.0
MB = 1024 * 1024
RUNAWAY_PID = 9001


def sess(pid, name, project, state="idle", task="Bash: ls", started_ago=300, cpu=2.0, rss=300 * MB):
    return Session(
        pid=pid, agent="claude", session_id=f"sid-{pid}", project=Stamped(project, NOW),
        project_rule="cwd-name", task=task, state=state, branch="main",
        worktree="/work/example", started=NOW - started_ago, cpu=cpu, rss=rss,
        name=name, address=f"sid-{pid}",
    )


def proc(pid, owner, cmd="sleep 5", cpu=0.2, rss=2 * MB):
    return Proc(pid, owner, owner, "claude", cmd, cpu, rss, NOW - 30)


def helpers(owner, n, base):
    return [proc(base + i, owner, ["sleep 5", "cat", "bash -c true"][i % 3]) for i in range(n)]


def busy_snapshot(taken=NOW) -> Snapshot:
    sessions = [
        sess(101, "alpha-c6", "alpha", "idle", "Write: HANDOFF.md", 120),
        sess(102, "alpha-8e", "alpha", "busy", "Bash: cd", 240),
        sess(103, "alpha-c6", "alpha", "busy", "Agent: implementer", 1860, cpu=96.0),  # duplicate name
        sess(104, "alpha-09", "alpha", "idle", "Bash: cat", 3600),
        sess(105, "alpha-11", "alpha", "idle", "Read: x", 5000),
        sess(106, "alpha-12", "alpha", "idle", "Read: y", 6000),
        sess(107, "alpha-13", "alpha", "", "", 7000),
        sess(201, "beta-1", "beta", "idle", "Edit: z", 400),
        sess(202, "beta-2", "beta", "busy", "Bash: make", 60),
        sess(203, "beta-3", "beta", "idle", "", 900),
        sess(301, "gamma-02", "gamma", "idle", "", 259200, cpu=0.0, rss=90 * MB),
    ]
    procs = []
    base = 10_000
    for s in sessions:
        n = 5 + (s.pid % 21)  # 5 to 25 helpers
        procs += helpers(s.pid, n, base)
        base += 100
    procs.append(proc(RUNAWAY_PID, 103, "python /work/example/loop.py", cpu=96.0, rss=51 * MB))
    procs.append(proc(9002, 103, "pytest -q", cpu=12.0, rss=40 * MB))
    return Snapshot(version=SNAPSHOT_VERSION, taken=taken, host={}, sessions=sessions, procs=procs)


def views_for(snap=None, **kw):
    return build_views(snap or busy_snapshot(), NOW, **kw)


def table(views, width=140, **kw):
    return format_table(views, width, **kw)


def session_block(text: str) -> list[str]:
    lines = text.splitlines()
    start = lines.index("SESSIONS")
    out = []
    for line in lines[start + 1:]:
        if line == "":
            break
        out.append(line)
    return out


# ---- the shared issue helper ---------------------------------------------------------------


def test_thresholds_are_module_constants():
    assert CHILD_CPU_ISSUE_PCT == 50
    assert CHILD_MEM_ISSUE_MB == 1024


@pytest.mark.parametrize(
    ("cpu", "rss_mb", "flagged"),
    [(49.9, 10, False), (50.0, 10, True), (10.0, 1023, False), (10.0, 1024, True), (None, 5, False)],
)
def test_child_issue_boundaries(cpu, rss_mb, flagged):
    assert bool(child_issue(cpu, rss_mb * MB)) is flagged


def test_child_issue_names_the_reason():
    assert child_issue(96.0, 5 * MB).startswith("cpu 96%")
    assert child_issue(1.0, 2048 * MB).startswith("mem 2.0G")


def test_unknown_numbers_never_flag():
    assert child_issue(float("nan"), -1) == ""
    assert child_issue(-1.0, 0) == ""


# ---- grouping, counts, one line per session --------------------------------------------------


def test_one_group_per_project_with_state_counts():
    v = views_for()
    by = {g.name: g for g in v.projects}
    assert set(by) == {"alpha", "beta", "gamma"}
    assert by["alpha"].summary == "7 sessions: 2 busy, 4 idle, 1 unknown"
    assert by["beta"].summary == "3 sessions: 1 busy, 2 idle"
    assert by["gamma"].summary == "1 session: idle"
    assert by["alpha"].total == 7


def test_table_has_a_header_line_per_project_and_one_line_per_session():
    block = session_block(table(views_for(), 160))
    heads = [ln for ln in block if "sessions:" in ln or "session:" in ln]
    assert [h.split()[0] for h in heads] == ["alpha", "beta", "gamma"]
    for name in ("alpha-8e", "beta-2", "gamma-02", "alpha-09"):
        assert sum(name in ln for ln in block) == 1


def test_session_line_shows_state_task_age_cpu_mem_and_helper_count():
    block = session_block(table(views_for(), 200))
    line = next(ln for ln in block if "alpha-8e" in ln)
    assert "busy" in line and "Bash: cd" in line and "4m" in line
    assert "5 helpers" not in line  # its own count, not another session's
    pid = 102
    expect = 5 + (pid % 21)
    assert f"{expect} helpers" in line
    assert "cpu" in line


def test_cpu_and_memory_are_totals_over_the_session_and_its_processes():
    v = views_for()
    node = next(n for n in v.sessions if n.pid == 103)
    snap = busy_snapshot()
    kids = [p for p in snap.procs if p.session_pid == 103]
    own = next(s for s in snap.sessions if s.pid == 103)
    assert node.cpu_total == f"{own.cpu + sum(p.cpu for p in kids):.0f}%"
    total = own.rss + sum(p.rss for p in kids)
    assert node.rss_total == viewmod.size_text(total)


def test_children_hidden_by_default_and_only_the_offender_shown():
    text = table(views_for(), 200)
    assert "sleep 5" not in text and "pytest -q" not in text
    block = session_block(text)
    flagged = next(ln for ln in block if "alpha-c6" in ln and "busy" in ln)
    assert "! python 96%" in flagged
    child = [ln for ln in block if str(RUNAWAY_PID) in ln]
    assert len(child) == 1 and "<- cpu 96%" in child[0]


def test_unflagged_sessions_carry_no_marker_and_no_child_lines():
    block = session_block(table(views_for(), 200))
    assert sum("!" in ln for ln in block) == 2  # the flagged session line and its child line
    assert not any(" pid " in ln for ln in block if "alpha-8e" in ln)


def test_memory_hog_child_flags_its_session():
    snap = busy_snapshot()
    snap.procs.append(proc(9100, 201, "node big.js", cpu=1.0, rss=1500 * MB))
    v = views_for(snap)
    node = next(n for n in v.sessions if n.pid == 201)
    assert node.issue.startswith("node 1.5G")
    assert [c.pid for c in node.issue_children] == [9100]
    assert "mem" in node.issue_children[0].reason


def test_a_boring_helper_over_the_limit_is_never_folded_away():
    snap = busy_snapshot()
    snap.procs.append(proc(9101, 202, "sleep 1", cpu=1.0, rss=2000 * MB))
    node = next(n for n in views_for(snap).sessions if n.pid == 202)
    assert [c.pid for c in node.issue_children] == [9101]
    assert 9101 in [c.pid for c in node.children]


def test_duplicate_names_get_the_pid_and_unique_names_do_not():
    v = views_for()
    labels = {n.pid: n.label for n in v.sessions}
    assert labels[101] == "alpha-c6 (101)" and labels[103] == "alpha-c6 (103)"
    assert labels[102] == "alpha-8e"
    block = session_block(table(v, 200))
    assert any("alpha-c6 (103)" in ln for ln in block)


# ---- ordering ---------------------------------------------------------------------------------


def test_projects_with_an_issue_or_busy_sessions_come_first():
    snap = busy_snapshot()
    snap.sessions += [sess(401, "aaa-idle", "aaa-quiet", "idle")]
    names = [g.name for g in views_for(snap).projects]
    assert names == ["alpha", "beta", "aaa-quiet", "gamma"]


def test_within_a_project_busy_first_then_most_recent():
    v = views_for()
    g = next(g for g in v.projects if g.name == "alpha")
    assert [n.pid for n in project_sessions(v, g)] == [102, 103, 101, 104, 105, 106, 107]


# ---- truncation never drops the current or a flagged session first ----------------------------


def test_cap_keeps_current_and_flagged_and_states_the_hidden_count(monkeypatch):
    monkeypatch.setattr(viewmod, "MAX_SESSIONS", 3)
    v = views_for(current_session_id="sid-301")
    pids = {n.pid for n in v.sessions}
    assert 301 in pids and 103 in pids  # the current one and the flagged one
    assert v.sessions_hidden == 11 - 3
    text = table(v, 200)
    assert "+8 more sessions" in text


def test_current_session_marked_with_a_marker_on_its_line():
    v = views_for(current_session_id="sid-102")
    block = session_block(table(v, 200))
    line = next(ln for ln in block if "alpha-8e" in ln)
    assert line.lstrip().startswith(">")
    assert sum(ln.lstrip().startswith(">") for ln in block) == 1


# ---- expand control ---------------------------------------------------------------------------


def test_expand_flag_shows_every_child():
    collapsed = table(views_for(), 200)
    text = table(views_for(), 200, expand=True)
    assert "pytest -q" in text and "pytest -q" not in collapsed
    assert "+22 helpers (" in text and "+22 helpers (" not in collapsed  # session 101
    assert "+18 helpers (" in text  # session 202


def test_project_expands_only_that_project():
    text = table(views_for(), 200, project="beta")
    assert "+18 helpers (" in text  # session 202 is in beta
    assert "+22 helpers (" not in text and "pytest -q" not in text  # alpha stays collapsed
    assert "pytest -q" in table(views_for(), 200, project="alpha")
    assert "+18 helpers (" not in table(views_for(), 200, project="alpha")
    assert "+18 helpers (" not in table(views_for(), 200, project="nope")


def test_collapsed_is_decided_in_the_builder_only():
    v = views_for()
    node = next(n for n in v.sessions if n.pid == 103)
    assert [c.pid for c in shown_children(node, False)] == [RUNAWAY_PID]
    assert RUNAWAY_PID in [c.pid for c in shown_children(node, True)]
    assert len(shown_children(node, True)) > len(shown_children(node, False))


# ---- preserved lines --------------------------------------------------------------------------


def test_header_hint_total_and_unattached_survive():
    from fafo.model import SourceHealth

    snap = busy_snapshot()
    snap.health = [SourceHealth("ollama", "down", NOW - 180, "refused")]
    snap.procs.append(Proc(7000, 1, None, "codex", "codex exec", 80.0, 5 * MB, NOW - 5))
    v = views_for(snap, current_session_id="sid-101")
    text = table(v, 200)
    assert "TOTAL" in text and "down: ollama" in text and "you are here:" in text
    assert "UNATTACHED" in text and "codex exec" in text
    assert all(not n.issue for n in v.sessions if n.pid != 103)  # a down source flags no session


def test_unattached_group_processes_follow_the_issue_rule():
    snap = busy_snapshot()
    snap.procs.append(Proc(7000, 1, None, "codex", "codex exec", 80.0, 5 * MB, NOW - 5))
    snap.procs.append(Proc(7001, 1, None, "codex", "codex quiet", 1.0, 5 * MB, NOW - 5))
    v = views_for(snap)
    procs = {p.pid: p for g in v.unattached for p in g.procs}
    assert procs[7000].reason.startswith("cpu 80%") and procs[7001].reason == ""
    text = table(v, 200)
    assert any("codex exec" in ln and "cpu 80%" in ln for ln in text.splitlines())


def test_no_helper_collapse_policy_still_shows_only_the_offender():
    v = views_for(helpers=HelperPolicy(collapse=False))
    block = session_block(table(v, 200))
    assert "sleep 5" not in "\n".join(block)


def test_hostile_text_stays_scrubbed_in_the_block():
    snap = busy_snapshot()
    snap.procs.append(proc(9200, 202, "evil\x1b]0;x\x07 run \x1b[31mred", cpu=99.0))
    text = table(views_for(snap), 200)
    assert "\x1b" not in text and "\x07" not in text


def test_old_snapshot_dims_the_block_without_crashing():
    snap = busy_snapshot(taken=NOW - 3600)
    text = table(views_for(snap), 160)
    assert "stale" in text or "no-collector" in text or "collector" in text
    assert "alpha" in text


# ---- narrow widths ----------------------------------------------------------------------------


@pytest.mark.parametrize("width", [40, 60, 80, 120])
def test_no_line_exceeds_the_width_and_the_flag_survives(width):
    text = table(views_for(), width)
    assert all(len(ln) <= width for ln in text.splitlines())
    block = session_block(text)
    assert any("!" in ln for ln in block)


# ---- exported file ---------------------------------------------------------------------------


def test_views_json_carries_the_summary_fields_and_keeps_the_schema():
    doc = views_to_dict(views_for(), generated=NOW)
    assert doc["schema"] == SCHEMA_VERSION == 2
    assert {g["name"] for g in doc["projects"]} == {"alpha", "beta", "gamma"}
    node = next(n for n in doc["sessions"] if n["pid"] == 103)
    for key in ("label", "cpu_total", "rss_total", "issue", "issue_children"):
        assert key in node
    assert node["issue_children"][0]["pid"] == RUNAWAY_PID
    json.dumps(doc, allow_nan=False)
    for old in ("children", "children_hidden", "collapsed", "collapsed_names", "cpu", "rss"):
        assert old in node


def test_cap_keeps_a_flagged_session_that_sorts_last(monkeypatch):
    monkeypatch.setattr(viewmod, "MAX_SESSIONS", 3)
    snap = busy_snapshot()
    for p in snap.procs:
        if p.pid == RUNAWAY_PID:
            p.session_pid = 107  # the state-less session sorts after every busy and idle one
    v = views_for(snap, current_session_id="sid-301")
    assert {n.pid for n in v.sessions} >= {107, 301}
    assert len(v.sessions) == 3 and v.sessions_hidden == 8
    shown = [pid for g in v.projects for pid in g.pids]
    assert sorted(shown) == sorted(n.pid for n in v.sessions)
    assert sum(g.hidden for g in v.projects) == 8


# ---- hidden-process count on the session line --------------------------------------------------


def test_helper_text_counts_the_children_that_are_not_shown():
    v = views_for()
    by = {n.pid: n for n in v.sessions}
    assert by[102].helper_text == f"{5 + 102 % 21} helpers"  # nothing flagged: all hidden
    # the flagged session hides every child except the offender: the rest read `+N helpers`
    own_kids = 5 + 103 % 21 + 2
    assert by[103].helper_text == f"+{own_kids - 1} helpers"


def test_non_boring_children_count_too_and_no_children_prints_nothing():
    snap = busy_snapshot()
    snap.procs = [p for p in snap.procs if p.session_pid != 301]
    snap.procs += [proc(9300 + i, 202, "make -j", cpu=10.0) for i in range(3)]  # not boring
    v = views_for(snap)
    by = {n.pid: n for n in v.sessions}
    assert by[301].helper_text == ""
    assert by[202].helper_text == f"{5 + 202 % 21 + 3} helpers"
    block = session_block(table(v, 200))
    assert next(ln for ln in block if "gamma-02" in ln).rstrip().endswith("90M")


def test_flagged_session_shows_marker_only_offenders_and_the_rest_as_a_count():
    snap = busy_snapshot()
    snap.procs.append(proc(9400, 202, "node big.js", cpu=70.0, rss=1100 * MB))
    snap.procs.append(proc(9401, 202, "rustc", cpu=55.0, rss=10 * MB))
    v = views_for(snap)
    block = session_block(table(v, 200))
    line = next(ln for ln in block if "beta-2" in ln)
    assert "! node 70%" in line and "+1" in line and "+" in line.split("helpers")[0][-4:]
    kids = [ln for ln in block if "pid 9400" in ln or "pid 9401" in ln]
    assert len(kids) == 2 and all("<-" in k for k in kids)
    assert not any("ruff" in ln or "pid 10" in ln for ln in block)
    assert any("mem 1.1G" in k for k in kids)


def test_the_count_is_dropped_before_the_task_text_is_cut():
    text = table(views_for(), 70)
    block = session_block(text)
    line = next(ln for ln in block if "alpha-8e" in ln)
    assert "helpers" not in line and "Bash: cd" in line
