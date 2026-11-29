"""Review fixes for the project groups: grouping key, folded rows on expand, export trim, TUI keys."""

from __future__ import annotations

import asyncio
import time

from fafo.model import SNAPSHOT_VERSION, Proc, Session, Snapshot, Stamped
from fafo.render import export
from fafo.render.export import encode_bounded, views_to_dict
from fafo.render.table import format_table
from fafo.render.tui import FafoApp, build_sessions_page, project_key
from fafo.render.view import build_views, shown_children
from fafo.store import write_snapshot

MB = 1024 * 1024
NOW = 1_000_000.0


def sess(pid, name, project, sid=None, state="busy", started=NOW - 600):
    return Session(
        pid=pid, agent="claude", session_id=sid or f"sid-{pid}", project=Stamped(project, NOW),
        project_rule="cwd-name", task="work", state=state, branch="main",
        worktree="/work/example", started=started, cpu=1.0, rss=100 * MB, name=name,
        address=sid or f"sid-{pid}",
    )


def proc(pid, owner, cmd, cpu=0.5):
    return Proc(pid, 1, owner, "claude", cmd, cpu, 5 * MB, NOW - 5)


def gkey(views, name):
    return next(g.key for g in views.projects if g.name == name)


def snap(sessions, procs=()):
    return Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, sessions=list(sessions),
                    procs=list(procs))


# ---- grouping key is not the capped label ------------------------------------------------------


def test_projects_sharing_the_first_64_characters_stay_separate():
    long_a = "p" * 64 + "-one"
    long_b = "p" * 64 + "-two"
    v = build_views(snap([sess(1, "a", long_a), sess(2, "b", long_b), sess(3, "c", long_b)]), NOW)
    assert sorted(g.total for g in v.projects) == [1, 2]
    assert len({g.key for g in v.projects}) == 2


# ---- expanding shows the folded helper rows ----------------------------------------------------


def folded_snapshot():
    kids = [proc(100 + i, 10, "sleep 5") for i in range(4)] + [proc(200, 10, "make all")]
    return snap([sess(10, "s1", "alpha")], kids)


def test_shown_children_expand_includes_folded_helpers_and_collapsed_does_not():
    node = build_views(folded_snapshot(), NOW).sessions[0]
    assert len(node.helpers) == 4
    assert sorted(c.pid for c in shown_children(node, True)) == [100, 101, 102, 103, 200]
    assert shown_children(node, False) == []


def test_table_expand_lists_every_folded_process():
    out = format_table(build_views(folded_snapshot(), NOW), 140, expand=True)
    assert out.count("sleep 5") == 4 and "make all" in out
    assert "sleep 5" not in format_table(build_views(folded_snapshot(), NOW), 140)


def test_tui_project_expand_shows_folded_rows_and_x_hides_them_per_session():
    views = build_views(folded_snapshot(), NOW)
    page = build_sessions_page(views, set(), "", expand_projects={gkey(views, "alpha")})
    cmds = [i.a.cmd for i in page.items if i.kind == "child"]
    assert cmds.count("sleep 5") == 4 and "make all" in cmds
    hidden = build_sessions_page(views, set(), "", {"sid-10"}, {gkey(views, "alpha")})
    assert [i.a.cmd for i in hidden.items if i.kind == "child"] == ["make all"]


# ---- TUI keys cannot collide with a session id -------------------------------------------------


def test_a_session_id_that_looks_like_a_project_key_does_not_collide():
    key = gkey(build_views(snap([sess(10, "s1", "alpha")]), NOW), "alpha")
    for sid in (f"p:{key}", key, "p:alpha"):  # ids shaped like any form a key could take
        views = build_views(snap([sess(10, "s1", "alpha", sid=sid)]), NOW)
        folded_project = build_sessions_page(views, {project_key(key)}, "")
        assert not any(i.kind == "sess" for i in folded_project.items)
        folded_session = build_sessions_page(views, {sid}, "")
        rows = [i for i in folded_session.items if i.kind == "sess"]
        assert len(rows) == 1 and rows[0].b is False  # the project stays open, the session folds


def test_tui_expand_key_distinguishes_same_named_capped_projects(tmp_path):
    long_a, long_b = "q" * 64 + "-a", "q" * 64 + "-b"
    path = tmp_path / "snapshot.json"
    s = snap([sess(1, "a", long_a), sess(2, "b", long_b)],
             [proc(11, 1, "tool-a"), proc(21, 2, "tool-b")])
    s.taken = time.time()
    for x in s.sessions:
        x.project = Stamped(x.project.value, time.time())
    write_snapshot(path, s)

    async def go():
        app = FafoApp(path, refresh_s=0.25)
        async with app.run_test(size=(160, 40)) as pilot:
            end = time.monotonic() + 8
            while app.reads < 1 and time.monotonic() < end:
                await pilot.pause(0.05)
            await pilot.pause(0.05)
            await pilot.press("e")
            await pilot.pause(0.1)
            text = app.dump()
            assert text.count("tool-a") + text.count("tool-b") == 1

    asyncio.run(go())


# ---- the bounded export keeps projects consistent with sessions --------------------------------


def test_export_trim_keeps_projects_in_step_with_the_remaining_sessions(monkeypatch):
    sessions = [sess(1000 + i, f"n{i:03d}", f"proj{i % 5}") for i in range(60)]
    procs = [proc(5000 + i, 1000 + i, "tool-x") for i in range(60)]
    doc = views_to_dict(build_views(snap(sessions, procs), NOW), generated=NOW)
    full = len(export._encode(doc))
    monkeypatch.setattr(export, "MAX_BYTES", full // 2)
    import json

    out = json.loads(encode_bounded(doc))
    kept = {n["pid"] for n in out["sessions"]}
    assert 0 < len(kept) < 60
    for g in out["projects"]:
        assert g["pids"] and set(g["pids"]) <= kept
        assert g["hidden"] == g["total"] - len(g["pids"])
    assert sum(len(g["pids"]) for g in out["projects"]) == len(kept)
    assert out["sessions_hidden"] == 60 - len(kept)


def test_project_key_is_a_fixed_sha256_prefix_of_source_and_full_name():
    key = gkey(build_views(snap([sess(10, "s1", "alpha")]), NOW), "alpha")
    assert key == "8c38d7e35593"


# ---- `--project` names one project, not a display label ---------------------------------------


def twin_snapshot():
    a, b = "q" * 64 + "-a", "q" * 64 + "-b"
    s = snap([sess(1, "a", a), sess(2, "b", b)], [proc(11, 1, "tool-a"), proc(21, 2, "tool-b")])
    return s, a, b


def test_project_flag_takes_the_full_value_or_the_stable_key():
    s, a, b = twin_snapshot()
    v = build_views(s, NOW)
    keys = {g.key for g in v.projects}
    out = format_table(v, 200, project=a)  # the full value, exact
    assert "tool-a" in out and "tool-b" not in out
    out = format_table(v, 200, project=sorted(keys)[0])  # the stable key
    assert out.count("tool-a") + out.count("tool-b") == 1


def test_an_ambiguous_display_name_expands_nothing_and_lists_the_keys():
    s, _, _ = twin_snapshot()
    v = build_views(s, NOW)
    shown = v.projects[0].name  # the capped label both groups share
    out = format_table(v, 200, project=shown)
    assert "tool-a" not in out and "tool-b" not in out
    assert "ambiguous" in out and all(g.key in out for g in v.projects)


def test_a_unique_display_name_still_matches():
    v = build_views(snap([sess(1, "a", "alpha")], [proc(11, 1, "tool-a")]), NOW)
    assert "tool-a" in format_table(v, 200, project="alpha")
