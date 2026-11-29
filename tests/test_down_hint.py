"""One down/unreachable hint, built once in render/view.py, shown by table, TUI, pane view and line."""

from __future__ import annotations

import asyncio
import json
import time

from fafo.model import SNAPSHOT_VERSION, Snapshot, SourceHealth
from fafo.render.export import views_to_dict
from fafo.render.line import render_line
from fafo.render.table import format_table
from fafo.render.tui import FafoApp
from fafo.render.view import MAX_HINT, build_views, down_hint
from fafo.store import write_snapshot

NOW = 1_000_000.0
ESC = chr(27)


def hl(**kw):
    """name=(status, seconds since last ok)"""
    return [SourceHealth(n, st, NOW - age, "") for n, (st, age) in kw.items()]


def snap(health, taken=NOW - 2):
    return Snapshot(version=SNAPSHOT_VERSION, taken=taken, host={}, health=health)


def line(s, width=80):
    return render_line(s, NOW, width=width, color=False, stale_after=15.0, quiet=False)


def test_helper_exact_text_single_and_multiple():
    assert down_hint(hl(ollama=("down", 180)), NOW) == "down: ollama, last ok 3m"
    got = down_hint(hl(ollama=("down", 180), runners=("down", 30), codex=("ok", 1)), NOW)
    assert got == "down: ollama, last ok 3m; runners, last ok 30s"


def test_helper_empty_when_ok_stale_or_absent_or_no_health():
    assert down_hint([], NOW) == ""
    assert down_hint(hl(a=("ok", 1), b=("stale", 90), c=("absent", 0)), NOW) == ""


def test_helper_unknown_age_and_hostile_name_and_bound():
    assert down_hint([SourceHealth("x", "down", 0.0, "")], NOW) == "down: x, last ok ?"
    bad = down_hint([SourceHealth("a" + ESC + "[31m\nb", "down", NOW - 5, "")], NOW)
    assert ESC not in bad and "\n" not in bad and bad.startswith("down: ")
    many = hl(**{f"source{i}": ("down", 5) for i in range(30)})
    out = down_hint(many, NOW)
    assert 0 < len(out) <= MAX_HINT and "more" in out
    assert len(down_hint(many, NOW, cap=20)) <= 20


def test_views_carry_hint_and_export_has_it():
    v = build_views(snap(hl(ollama=("down", 180))), NOW)
    assert v.hint == "down: ollama, last ok 3m"
    assert views_to_dict(v, generated=NOW)["hint"] == v.hint
    ok = build_views(snap(hl(ollama=("ok", 1))), NOW)
    assert ok.hint == "" and views_to_dict(ok, generated=NOW)["hint"] == ""
    assert build_views(None, NOW).hint == ""
    json.dumps(views_to_dict(v, generated=NOW))


def test_table_shows_hint_only_when_down():
    down = format_table(build_views(snap(hl(ollama=("down", 180))), NOW), 80)
    assert "down: ollama, last ok 3m" in down.splitlines()
    ok = format_table(build_views(snap(hl(ollama=("ok", 1))), NOW), 80)
    assert "down:" not in ok
    assert all(len(x) <= 40 for x in format_table(build_views(snap(hl(ollama=("down", 180))), NOW), 40).splitlines())


def test_line_shows_hint_and_matches_helper():
    s = snap(hl(ollama=("down", 180)))
    out = line(s)
    assert build_views(s, NOW).hint in out
    assert len(out) <= 80 and len(line(s, 30)) <= 30 and len(line(s, 5)) <= 5


def test_line_silent_when_everything_ok():
    assert line(snap(hl(claude=("ok", 1), ollama=("ok", 1)))) == ""


def test_tui_shows_hint(tmp_path):
    now = time.time()
    p = tmp_path / "snapshot.json"
    write_snapshot(p, snap([SourceHealth("ollama", "down", now - 180, "")], taken=now))

    async def go():
        app = FafoApp(p, session_id=None, refresh_s=0.25)
        async with app.run_test(size=(120, 30)) as pilot:
            for _ in range(100):
                if app.reads >= 1:
                    break
                await pilot.pause(0.05)
            await pilot.pause(0.05)
            assert "down: ollama, last ok 3m" in app.dump()

    asyncio.run(go())


def test_minimal_export_fallback_keeps_the_hint(monkeypatch):
    from fafo.render import export

    s = snap(hl(ollama=("down", 180)))
    monkeypatch.setattr(export, "MAX_BYTES", 400)
    raw = export.encode_bounded(views_to_dict(build_views(s, NOW), snapshot=s, generated=NOW))
    doc = json.loads(raw)
    assert doc["sessions"] == [] and doc["hint"] == "down: ollama, last ok 3m"
