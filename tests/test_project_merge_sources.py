"""One project group per repo when live and from-activity sessions name the same repo (#210).

The source mark stays on each session row; folder names are not repo names and never merge.
Names are synthetic.
"""

from __future__ import annotations

import json

import pytest

from fafo.model import SNAPSHOT_VERSION, Runner, Session, Snapshot, Stamped
from fafo.render.export import views_to_dict
from fafo.render.table import format_table
from fafo.render.tui import build_sessions_page
from fafo.render.view import ACTIVITY_MARK, build_views, project_id, project_sessions

NOW = 1_000_000.0


def sess(pid, project, source, state="idle"):
    return Session(
        pid=pid, agent="claude", session_id=f"sid-{pid}", project=Stamped(project, NOW),
        project_rule="cwd-name", task="Bash: ls", state=state, branch="main",
        worktree="/work/example", started=NOW - pid, cpu=1.0, rss=1024,
        name=f"n-{pid}", address=f"sid-{pid}", project_source=source,
    )


def views_of(sessions, **kw):
    snap = Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, sessions=sessions, procs=[], **kw)
    return build_views(snap, NOW)


def pair():
    return [sess(101, "alpha", "live", "busy"), sess(102, "alpha", "activity")]


def test_live_and_activity_same_repo_make_one_group():
    v = views_of(pair())
    assert [g.name for g in v.projects] == ["alpha"]
    g = v.projects[0]
    assert g.total == 2 and sorted(g.pids) == [101, 102]
    assert g.busy == 1


def test_source_mark_kept_on_each_row():
    v = views_of(pair())
    rows = {n.pid: n.project for n in project_sessions(v, v.projects[0])}
    assert rows[101] == "alpha"
    assert rows[102] == "alpha" + ACTIVITY_MARK


def test_group_is_independent_of_input_order():
    a = views_of(pair())
    b = views_of(list(reversed(pair())))
    assert [(g.name, g.key, g.pids) for g in a.projects] == [(g.name, g.key, g.pids) for g in b.projects]


def test_group_name_has_no_activity_mark():
    only = views_of([sess(102, "alpha", "activity"), sess(103, "alpha", "activity")])
    both = views_of(pair())
    assert both.projects[0].name == "alpha"
    assert len(only.projects) == 1  # activity-only repos still group
    assert only.projects[0].name == "alpha"  # header is the repo, the mark stays on the rows
    rows = {n.project for n in project_sessions(only, only.projects[0])}
    assert rows == {"alpha" + ACTIVITY_MARK}


@pytest.mark.parametrize("order", [1, -1])
def test_folder_named_like_a_repo_stays_separate(order):
    v = views_of([sess(101, "alpha", "live"), sess(102, "alpha", "folder")][::order])
    # equal names tie on the sort; a source and value tie-breaker fixes the order
    assert [g.key for g in v.projects] == [project_id("folder", "alpha"), project_id("live", "alpha")]


@pytest.mark.parametrize("order", [1, -1])
def test_last_known_repo_does_not_steal_runner_from_activity_repo(order):
    ss = [sess(101, "alpha", "last"), sess(102, "alpha", "activity")][::order]
    rn = Runner("r1", "busy", "owner/alpha", "ci", "build", "", 2, 5, 1.0, 0.5, 10.0, 10.0)
    v = views_of(ss, runners=[rn])
    by_key = {g.key: g for g in v.projects}
    assert by_key[project_id("live", "alpha")].ci_summary  # the activity group (live-equivalent) wins
    assert not by_key[project_id("last", "alpha")].ci_summary


def test_table_has_one_header_and_both_rows():
    lines = format_table(views_of(pair()), 140).splitlines()
    headers = [ln for ln in lines if ln.strip().startswith("alpha") and "sessions" in ln]
    assert len(headers) == 1 and "2 sessions" in headers[0]
    assert sum(1 for ln in lines if ln.strip().startswith(("n-101", "n-102"))) == 2


def test_tui_page_has_one_project_head():
    v = views_of(pair())
    page = build_sessions_page(v, set(), "")
    heads = [i for i in page.items if i.kind == "head"]
    sessions = [i for i in page.items if i.kind == "sess"]
    assert len(heads) == 1 and len(sessions) == 2


def test_views_json_one_project_two_sessions():
    d = json.loads(json.dumps(views_to_dict(views_of(pair()))))
    assert [p["name"] for p in d["projects"]] == ["alpha"]
    assert sorted(d["projects"][0]["pids"]) == [101, 102]
