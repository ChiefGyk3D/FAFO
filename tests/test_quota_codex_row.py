"""The Codex flat quota row reads like the Claude one: windows through the shared helper."""

from __future__ import annotations

from test_render_view import NOW, snap

from fafo.render.export import views_to_dict
from fafo.render.table import format_table
from fafo.render.tui import build_quota_page
from fafo.render.view import build_views

# Shaped like a live reading: epoch as_of, integer-ish stale flag, flat windows.
FLAT = {"as_of": NOW - 30, "stale": 0, "wk": 42, "wk_resets_in_s": 488841}


def _row(q):
    return build_views(snap(quota=q), NOW).quota[0]


def test_flat_row_text_uses_window_helper():
    assert _row({"codex": FLAT}).text == "weekly 42% resets 5d15h (pace 2.2x, out in 1d20h)"


def test_flat_row_maps_both_labels_and_hides_bookkeeping():
    flat = {**FLAT, "5h": 7.0, "5h_resets_in_s": 7800.0}
    t = _row({"codex": flat}).text
    assert t == "5h 7% resets 2h10m (pace 0.1x)  weekly 42% resets 5d15h (pace 2.2x, out in 1d20h)"
    assert "as_of" not in t and "stale" not in t and "e+09" not in t


def test_flat_row_without_reset_prints_percent_only():
    assert _row({"codex": {"as_of": NOW, "stale": 0, "wk": 42}}).text == "weekly 42%"


def test_flat_stale_row_is_tagged_and_dimmed():
    row = _row({"codex": {**FLAT, "as_of": NOW - 7200, "stale": 1}})
    assert row.stale and row.text == "weekly 42% resets 5d15h stale 2h"
    v = build_views(snap(quota={"codex": {**FLAT, "stale": 1}}), NOW)
    page = build_quota_page(v, "")
    _, cells, _ = page.cells(page.items[0])
    assert cells["USAGE"][1] == "stale"


def test_table_row_reads_like_claude_row():
    claude = {"weekly": {"used_pct": 8, "resets_in_s": 6 * 86400, "as_of": NOW, "stale": False}}
    out = format_table(build_views(snap(quota={"claude": claude, "codex": FLAT}), NOW), 144)
    assert "  claude  weekly 8% resets 6d00h (pace 0.6x)\n" in out
    assert "  codex  weekly 42% resets 5d15h (pace 2.2x, out in 1d20h)\n" in out


def test_export_schema_unchanged():
    doc = views_to_dict(build_views(snap(quota={"codex": FLAT}), NOW), generated=NOW)
    row = doc["quota"][0]
    assert set(row) == {"name", "text", "stale", "level", "windows"}
    assert [(w["name"], w["level"]) for w in row["windows"]] == [("wk", "ok")]
    assert row["text"] == "weekly 42% resets 5d15h (pace 2.2x, out in 1d20h)"


def test_flat_row_without_percent_prints_no_raw_bookkeeping():
    for q in (
        {"as_of": NOW, "stale": 0, "5h_resets_in_s": 5.0},
        {"as_of": NOW, "stale": 1},
        {"5h_resets_in_s": 5.0},
    ):
        row = _row({"codex": q})
        assert row.text == "no data" and row.windows == []
        assert "as_of" not in row.text and "resets_in_s" not in row.text
