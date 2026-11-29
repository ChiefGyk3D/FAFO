"""`fafo table --all` reveals rows past the display caps, and a run of masked placeholders is
shown as the process name (the masker is untouched and stays the authority)."""

from __future__ import annotations

import pytest

from fafo import cli
from fafo.model import SNAPSHOT_VERSION, Proc, Session, Snapshot, Stamped
from fafo.redact import redact_argv
from fafo.render import view as viewmod
from fafo.render.table import format_table
from fafo.render.view import build_views, tidy_cmd

NOW = 1_000_000.0
MB = 1024 * 1024
ALL_HINT = "fafo table --all"


def sess(pid, project="alpha"):
    return Session(
        pid=pid, agent="claude", session_id=f"sid-{pid}", project=Stamped(project, NOW),
        project_rule="cwd-name", task="Bash: ls", state="idle", branch="main",
        worktree="/work/example", started=NOW - 100 - pid, cpu=1.0, rss=100 * MB,
        name=f"n-{pid}", address=f"sid-{pid}",
    )


def snap(n_sessions=6, orphans=0, orphan_cmd="codex <arg> <arg>"):
    procs = [Proc(5000 + i, 1, None, "codex", orphan_cmd, 0.1, MB, NOW - 5) for i in range(orphans)]
    return Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={},
                    sessions=[sess(100 + i) for i in range(n_sessions)], procs=procs)


# ---- --all ---------------------------------------------------------------------------------


def test_all_lifts_the_session_cap(monkeypatch):
    monkeypatch.setattr(viewmod, "MAX_SESSIONS", 3)
    capped = build_views(snap(), NOW)
    assert len(capped.sessions) == 3 and capped.sessions_hidden == 3
    full = build_views(snap(), NOW, show_all=True)
    assert len(full.sessions) == 6 and full.sessions_hidden == 0


def test_all_lifts_the_unattached_cap(monkeypatch):
    monkeypatch.setattr(viewmod, "MAX_GROUP_ROWS", 2)
    capped = build_views(snap(orphans=5), NOW)
    assert capped.unattached[0].hidden == 3
    full = build_views(snap(orphans=5), NOW, show_all=True)
    assert len(full.unattached[0].procs) == 5 and full.unattached[0].hidden == 0


def test_footer_names_the_flag_only_when_something_is_hidden(monkeypatch):
    monkeypatch.setattr(viewmod, "MAX_SESSIONS", 3)
    text = format_table(build_views(snap(), NOW), 140)
    assert ALL_HINT in text and "+3 more sessions" in text
    revealed = format_table(build_views(snap(), NOW, show_all=True), 140)
    assert ALL_HINT not in revealed and "more sessions" not in revealed
    nothing = format_table(build_views(snap(n_sessions=2), NOW), 140)
    assert ALL_HINT not in nothing


def test_cli_all_flag(tmp_path, capfdbinary, monkeypatch):
    from fafo.store import write_snapshot

    monkeypatch.setattr(viewmod, "MAX_SESSIONS", 3)
    p = tmp_path / "state" / "snapshot.json"
    write_snapshot(p, snap())
    base = ("table", "--snapshot", str(p), "--width", "140")
    assert cli.main(list(base)) == 0
    plain = capfdbinary.readouterr().out.decode()
    assert ALL_HINT in plain
    assert cli.main([*base, "--all"]) == 0
    every = capfdbinary.readouterr().out.decode()
    assert "n-105" in every and ALL_HINT not in every


# ---- masked placeholder noise --------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("codex <arg> <arg> <arg>", "codex"),
        ("/usr/bin/codex <arg>", "/usr/bin/codex"),
        ("codex exec <arg> <arg> <arg>", "codex exec"),
        ("codex resume <arg>", "codex resume"),
        ("codex", "codex"),
        ("", ""),
        ("<exe> <arg>", "<exe>"),
        ("tool --level=<arg>", "tool --level=<arg>"),
    ],
)
def test_tidy_cmd(raw, shown):
    assert tidy_cmd(raw) == shown


def test_tidy_cmd_never_adds_text_the_masker_hid():
    argv = ["codex", "mcp-server", "--token", "hunter2-secret-value"]
    masked = redact_argv(argv, {"exec", "resume"})
    out = tidy_cmd(masked)
    assert out == "codex"
    assert "hunter2" not in out and "mcp-server" not in out  # masker unchanged, not loosened


def test_table_and_views_show_the_process_name_not_a_run_of_placeholders():
    v = build_views(snap(orphans=2), NOW)
    assert v.unattached[0].procs[0].cmd == "codex"
    text = format_table(v, 140)
    assert "<arg>" not in text and "codex" in text
