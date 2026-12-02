"""Codex session fields in the table, the terminal UI and the views file (#228)."""

import json

from fafo.model import Session, Snapshot, Stamped
from fafo.render.export import views_to_dict
from fafo.render.table import format_table
from fafo.render.tui import SESSION_COLS, _session_cells, build_sessions_page
from fafo.render.view import build_views

NOW = 1_800_000_000.0
SID = "0199aaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def codex(**kw) -> Session:
    base = {
        "pid": 50, "agent": "codex", "session_id": SID, "project": Stamped("widgets", NOW),
        "project_rule": "cwd-git", "task": "exec_command: git", "state": "busy", "branch": "",
        "worktree": "", "started": NOW - 3600, "cpu": 1.0, "rss": 4096, "name": "codex-0199aaaa",
        "address": SID, "model": "gpt-test-1", "effort": "high", "tokens": 1_300_000,
        "context_pct": 21.4, "task_started": NOW - 90,
    }
    base.update(kw)
    return Session(**base)


def claude() -> Session:
    return Session(pid=7, agent="claude", session_id="c1", project=Stamped("widgets", NOW),
                   project_rule="cwd-git", task="Bash: make", state="idle", branch="", worktree="",
                   started=NOW - 600, cpu=0.0, rss=1, name="c1")


def views(*sessions):
    snap = Snapshot(version=2, taken=NOW, host={}, sessions=list(sessions))
    return build_views(snap, NOW)


def node(v, agent="codex"):
    return next(n for n in v.sessions if n.agent == agent)


def test_node_carries_model_tokens_and_task_elapsed():
    n = node(views(codex()))
    assert n.model == "gpt-test-1 high"
    assert n.tokens == "1.3M tok ctx 21%"
    assert n.elapsed == "1m30s"  # a busy session counts from the start of the current turn


def test_idle_session_counts_from_the_process_start():
    n = node(views(codex(state="idle")))
    assert n.elapsed == "1h00m"


def test_unknown_values_show_nothing_not_zero():
    n = node(views(codex(model="", effort="", tokens=None, context_pct=None, task_started=None)))
    assert (n.model, n.tokens) == ("", "")
    n = node(views(codex(tokens=500, context_pct=None)))
    assert n.tokens == "500 tok"
    n = node(views(codex(tokens=None, context_pct=7.0)))
    assert n.tokens == "ctx 7%"
    for bad in (250.0, -5.0):
        assert node(views(codex(tokens=None, context_pct=bad))).tokens == ""


def test_hostile_numbers_and_text_do_not_reach_the_view():
    n = node(views(codex(model="m\x1b[31m\nx", tokens=-5, context_pct=float("nan"),
                         task_started=float("inf"))))
    assert "\x1b" not in n.model and "\n" not in n.model
    assert n.tokens == "" and n.elapsed == "1h00m"


def test_table_shows_the_columns_only_when_a_session_has_them():
    plain = format_table(views(claude()), 140)
    assert "MODEL" not in plain and "gpt-test" not in plain
    assert "Bash: make  10m00s" in plain  # no blank Codex columns pushed into the layout
    wide = format_table(views(codex(), claude()), 160)
    assert "gpt-test-1 high" in wide and "1.3M tok ctx 21%" in wide
    assert "widgets" in wide and "UNATTACHED" not in wide


def test_table_drops_the_columns_before_the_task_when_narrow():
    for width in (40, 60, 80, 100):
        out = format_table(views(codex()), width)
        assert max(len(line) for line in out.splitlines()) <= width


def test_tui_cells_and_columns():
    n = node(views(codex()))
    cells = _session_cells(n, "", 0)
    assert cells["MODEL"][0] == "gpt-test-1 high" and cells["TOKENS"][0] == "1.3M tok ctx 21%"
    assert {"MODEL", "TOKENS"} <= {c.head for c in SESSION_COLS}


def test_tui_page_has_the_columns_only_when_a_session_has_them():
    def heads(page):
        return {c.head for c in page.cols}

    assert {"MODEL", "TOKENS"} <= heads(build_sessions_page(views(codex(), claude()), set(), ""))
    assert not {"MODEL", "TOKENS"} & heads(build_sessions_page(views(claude()), set(), ""))


def test_tui_page_rows_carry_the_cells():
    page = build_sessions_page(views(codex()), set(), "")
    row = next(i for i in page.items if i.kind == "sess")
    _mark, cells, _cur = page.cells(row)
    assert cells["MODEL"][0] == "gpt-test-1 high"


def test_views_file_has_the_additive_keys():
    doc = views_to_dict(views(codex()))
    row = next(s for s in doc["sessions"] if s["agent"] == "codex")
    assert row["model"] == "gpt-test-1 high" and row["tokens"] == "1.3M tok ctx 21%"
    json.dumps(doc)
