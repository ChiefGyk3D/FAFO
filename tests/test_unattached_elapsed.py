"""UNATTACHED process rows fill ELAPSED from the process start time, or drop the column."""

from __future__ import annotations

from test_render_table import NOW, proc, sess

from fafo.model import SNAPSHOT_VERSION, Proc, Snapshot
from fafo.render.table import format_table
from fafo.render.view import build_views


def _snap(procs, sessions=()):
    return Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, sessions=list(sessions), procs=procs)


def _unattached(out: str) -> list[str]:
    lines = out.splitlines()
    return lines[lines.index("UNATTACHED"):]


def _p(pid, started, agent="codex"):
    return Proc(pid=pid, ppid=1, session_pid=None, agent=agent, cmd="tool run",
                cpu=1.0, rss=1024, started=started)


def test_row_elapsed_is_snapshot_time_minus_start():
    v = build_views(_snap([_p(500, NOW - 720), _p(501, NOW - 3 * 3600 - 30)]), NOW)
    assert [p.elapsed for g in v.unattached for p in g.procs] == ["12m00s", "3h00m"]


def test_table_unattached_rows_show_elapsed():
    out = format_table(build_views(_snap([_p(500, NOW - 720)]), NOW), 144)
    block = _unattached(out)
    assert "ELAPSED" in block[1]
    assert any(line.lstrip().startswith("500") and "12m00s" in line for line in block)


def test_column_dropped_when_no_row_has_a_value():
    for started in (0.0, NOW + 5000, float("nan"), -1.0):
        out = format_table(build_views(_snap([_p(500, started)]), NOW), 144)
        block = _unattached(out)
        assert "ELAPSED" not in "\n".join(block), started
        assert any("500" in line for line in block)


def test_mixed_group_keeps_column_and_marks_unknown_rows():
    out = format_table(build_views(_snap([_p(500, NOW - 60), _p(501, 0.0)]), NOW), 144)
    rows = {line.split()[0]: line for line in _unattached(out) if line.split() and line.split()[0].isdigit()}
    assert "1m00s" in rows["500"] and "ELAPSED" in _unattached(out)[1]
    assert " ? " in rows["501"]


def test_sessions_block_unchanged_by_the_unattached_fill():
    out = format_table(build_views(_snap([proc(101, 100), _p(500, NOW - 60)], [sess(100, "s1", "n", "p")]), NOW), 144, expand=True)
    sessions_block = out[: out.index("UNATTACHED")]
    child = next(line for line in sessions_block.splitlines() if "git status" in line)
    assert "1m00s" not in child


def test_elapsed_does_not_make_views_differ():
    """The TUI compares views to skip rebuilds; a ticking elapsed must not count as a change."""
    a = build_views(_snap([_p(500, NOW - 60)]), NOW)
    b = build_views(_snap([_p(500, NOW - 60)]), NOW)
    b.unattached[0].procs[0].elapsed = "9h00m"
    assert a.unattached == b.unattached
