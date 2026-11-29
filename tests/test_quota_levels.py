"""Quota levels: one shared helper, the view model, views.json and the TUI Quota page."""

from __future__ import annotations

import pytest
from test_render_view import NOW, snap

from fafo.render import view
from fafo.render.export import views_to_dict
from fafo.render.tui import PALETTE, build_quota_page
from fafo.render.view import build_views, quota_level


def W(pct, **kw):
    return {"used_pct": pct, "resets_in_s": 600.0, "as_of": NOW, "stale": False, **kw}


@pytest.mark.parametrize(
    "pct,level",
    [(0, "ok"), (59.9, "ok"), (60, "warn"), (84.9, "warn"), (85, "crit"), (100, "crit"), (140, "crit")],
)
def test_thresholds(pct, level):
    assert quota_level(pct) == level


@pytest.mark.parametrize("bad", [None, "50", True, float("nan"), float("inf"), [], {}])
def test_unknown_percent_has_no_level(bad):
    assert quota_level(bad) is None


def test_constants_live_in_the_helper_module():
    assert (view.QUOTA_WARN_PCT, view.QUOTA_CRIT_PCT) == (60.0, 85.0)


def test_view_windows_carry_levels_and_row_takes_the_worst():
    q = {"claude": {"5h": W(41.0), "wk": W(90.0)}, "codex": {"5h": W(None)}, "plain": "ok"}
    v = build_views(snap(quota=q), NOW)
    rows = {r.name: r for r in v.quota}
    assert [(w.name, w.level) for w in rows["claude"].windows] == [("5h", "ok"), ("wk", "crit")]
    assert rows["claude"].level == "crit"
    assert rows["codex"].level == "" and rows["codex"].windows[0].level == ""
    assert rows["plain"].level == "" and rows["plain"].windows == []


def test_export_level_is_additive_and_absent_when_unknown():
    q = {"claude": {"5h": W(41.0), "wk": W(70.0)}, "codex": {"5h": W(None)}, "gone": "ok"}
    doc = views_to_dict(build_views(snap(quota=q), NOW), generated=NOW)
    assert doc["schema"] == 2
    rows = {r["name"]: r for r in doc["quota"]}
    assert {"name", "text", "stale"} <= set(rows["claude"])
    assert [(w["name"], w["level"]) for w in rows["claude"]["windows"]] == [("5h", "ok"), ("wk", "warn")]
    assert rows["claude"]["level"] == "warn"
    assert "level" not in rows["codex"] and "level" not in rows["codex"]["windows"][0]
    assert "windows" not in rows["gone"] and "level" not in rows["gone"]


def _color(views, name):
    page = build_quota_page(views, "")
    item = next(i for i in page.items if i.a.name == name)
    return page.cells(item)[1]["USAGE"][1]


def test_tui_colors_by_level_and_stale_stays_dim():
    q = {
        "a": {"5h": W(10.0)},
        "b": {"5h": W(70.0)},
        "c": {"5h": W(95.0)},
        "d": {"5h": W(95.0, stale=True)},
        "e": {"5h": W(None)},
        "f": "ok",
    }
    v = build_views(snap(quota=q), NOW)
    assert [_color(v, n) for n in "abcdef"] == ["fg", "waiting", "down", "stale", "stale", "stale"]
    assert all(c in PALETTE for c in ("fg", "waiting", "down", "stale"))


CODEX = {"5h": 41.0, "5h_resets_in_s": 600.0, "wk": 91.0, "wk_resets_in_s": 9000.0, "as_of": NOW, "stale": 0}


def test_flat_codex_shape_gets_levels_and_bookkeeping_is_not_a_window():
    v = build_views(snap(quota={"codex": CODEX}), NOW)
    row = v.quota[0]
    assert [(w.name, w.level) for w in row.windows] == [("5h", "ok"), ("wk", "crit")]
    assert row.level == "crit" and not row.stale
    doc = views_to_dict(v, generated=NOW)
    assert [w["level"] for w in doc["quota"][0]["windows"]] == ["ok", "crit"]


def test_flat_stale_row_is_stale_and_dimmed():
    v = build_views(snap(quota={"codex": {**CODEX, "stale": 1}}), NOW)
    assert v.quota[0].stale and v.quota[0].level == "crit"
    assert _color(v, "codex") == "stale"


def test_flat_row_without_percent_has_no_level():
    v = build_views(snap(quota={"codex": {"as_of": NOW, "stale": 0, "5h_resets_in_s": 5.0}}), NOW)
    assert v.quota[0].level == "" and v.quota[0].windows == []
