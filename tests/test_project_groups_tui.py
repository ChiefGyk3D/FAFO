"""TUI Sessions page as project groups: collapsed by default, `e` expands one project."""

from __future__ import annotations

import asyncio
import time

from fafo.model import SNAPSHOT_VERSION, Proc, Session, Snapshot, Stamped
from fafo.render.tui import FafoApp, build_sessions_page, project_key
from fafo.render.view import build_views
from fafo.store import write_snapshot

MB = 1024 * 1024


def sess(pid, name, project, state="busy"):
    now = time.time()
    return Session(
        pid=pid, agent="claude", session_id=f"sid-{pid}", project=Stamped(project, now),
        project_rule="cwd-name", task="work", state=state, branch="main",
        worktree="/work/example", started=now - 600, cpu=1.0, rss=100 * MB, name=name,
        address=f"sid-{pid}",
    )


def proc(pid, owner, cmd, cpu=0.5):
    return Proc(pid, 1, owner, "claude", cmd, cpu, 5 * MB, time.time() - 5)


def snapshot() -> Snapshot:
    return Snapshot(
        version=SNAPSHOT_VERSION, taken=time.time(), host={},
        sessions=[sess(100, "a-1", "alpha"), sess(200, "b-1", "beta"), sess(300, "c-1", "gamma")],
        procs=[
            proc(101, 100, "pytest alpha"),
            proc(102, 100, "runaway --loop", cpu=88.0),
            proc(201, 200, "ruff check"),
            proc(301, 300, "make gamma"),
        ],
    )


def test_page_is_grouped_collapsed_and_shows_only_the_offender():
    views = build_views(snapshot(), time.time())
    page = build_sessions_page(views, set(), "")
    heads = [i for i in page.items if i.kind == "head"]
    assert [i.a.split()[0] for i in heads] == ["alpha", "beta", "gamma"]
    kids = [i.a.cmd for i in page.items if i.kind == "child"]
    assert kids == ["runaway --loop"]


def test_expand_project_and_expand_all_show_every_child():
    views = build_views(snapshot(), time.time())
    one = build_sessions_page(views, set(), "", expand_projects={next(g.key for g in views.projects if g.name == "beta")})
    assert sorted(i.a.cmd for i in one.items if i.kind == "child") == ["ruff check", "runaway --loop"]
    everything = build_sessions_page(views, set(), "", expand_all=True)
    assert len([i for i in everything.items if i.kind == "child"]) == 4


def test_a_folded_project_hides_its_sessions():
    views = build_views(snapshot(), time.time())
    page = build_sessions_page(views, {project_key(next(g.key for g in views.projects if g.name == "alpha"))}, "")
    assert not any(i.kind == "sess" and i.a.project == "alpha" for i in page.items)
    assert any(i.kind == "sess" and i.a.project == "beta" for i in page.items)


def test_e_key_toggles_the_project_under_the_cursor(tmp_path):
    path = tmp_path / "snapshot.json"
    write_snapshot(path, snapshot())

    async def go():
        app = FafoApp(path, refresh_s=0.25)
        async with app.run_test(size=(144, 40)) as pilot:
            end = time.monotonic() + 8
            while app.reads < 1 and time.monotonic() < end:
                await pilot.pause(0.05)
            await pilot.pause(0.05)
            first = app.page.items[app.sel_idx]
            assert first.kind == "sess" and first.a.project == "alpha"  # cursor on a session
            text = app.dump()
            assert "runaway --loop" in text and "pytest alpha" not in text
            await pilot.press("e")
            await pilot.pause(0.1)
            text = app.dump()
            assert "pytest alpha" in text and "ruff check" not in text  # alpha only
            assert app.state.expand_projects == {next(g.key for g in app.views.projects if g.name == "alpha")}
            await pilot.press("e")
            await pilot.pause(0.1)
            assert "pytest alpha" not in app.dump() and not app.state.expand_projects

    asyncio.run(go())


def test_e_with_no_project_under_the_cursor_toggles_all(tmp_path):
    path = tmp_path / "snapshot.json"
    write_snapshot(path, Snapshot(version=SNAPSHOT_VERSION, taken=time.time(), host={}))

    async def go():
        app = FafoApp(path, refresh_s=0.25)
        async with app.run_test(size=(144, 40)) as pilot:
            end = time.monotonic() + 8
            while app.reads < 1 and time.monotonic() < end:
                await pilot.pause(0.05)
            await pilot.press("e")
            await pilot.pause(0.05)
            assert app.state.expand_all is True
            await pilot.press("e")
            await pilot.pause(0.05)
            assert app.state.expand_all is False

    asyncio.run(go())


def test_keys_line_mentions_expand():
    from fafo.render import tui

    assert "e expand" in tui.KEYS_LONG and "e expand" in tui.KEYS_MID


def test_session_row_carries_the_hidden_count():
    from fafo.render.tui import SESSION_COLS, _session_cells

    views = build_views(snapshot(), time.time())
    by = {n.pid: n for n in views.sessions}
    assert any(c.head == "HELPERS" for c in SESSION_COLS)
    assert _session_cells(by[200], "", 0)["HELPERS"][0] == "1 helpers"
    assert _session_cells(by[100], "", 0)["HELPERS"][0] == "+1 helpers"
