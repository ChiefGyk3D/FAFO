"""Quota pace and burn forecast (#191): pure pace, bounded history ring, sparkline, attention rule.

Synthetic data only. The hostile cases: no reset time, zero elapsed, used over 100, a reset in the
past, a clock that goes backwards, and a huge or corrupt history file.
"""

from __future__ import annotations

import json
import os
import stat

import pytest
from test_render_view import NOW, snap

from fafo.attention import AttentionPolicy, compute_attention
from fafo.config import ConfigError, load_config
from fafo.history import (
    HISTORY_NAME,
    MAX_BYTES,
    HistoryRing,
    load_samples,
    read_sparks,
    sparks_from,
)
from fafo.pace import (
    FIVE_HOUR_S,
    ROUND_HALF_PCT,
    WEEK_S,
    PacePolicy,
    compute_pace,
    iter_windows,
    pace_text,
)
from fafo.render.export import views_to_dict
from fafo.render.table import format_table
from fafo.render.tui import QUOTA_COLS, build_quota_page
from fafo.render.view import HelperPolicy, build_views, policy_from_config, read_views
from fafo.store import write_snapshot

H = 3600.0


# -- pure pace ----------------------------------------------------------------------------------


def test_on_budget_is_one_and_never_runs_out_early():
    p = compute_pace(50.0, FIVE_HOUR_S / 2, FIVE_HOUR_S)
    assert p is not None and p.ratio == pytest.approx(1.0) and p.out_in_s is None
    assert pace_text(p) == "pace 1.0x"


def test_burning_fast_projects_exhaustion_before_reset():
    p = compute_pace(65.0, FIVE_HOUR_S / 2, FIVE_HOUR_S)  # 65 percent used at 50 percent elapsed
    assert p is not None and p.ratio == pytest.approx(1.3)
    assert p.out_in_s == pytest.approx(35.0 / (65.0 / 9000.0))
    assert pace_text(p) == "pace 1.3x, out in 1h20m"


def test_weekly_projection_reads_in_days():
    p = compute_pace(60.0, WEEK_S * 0.5, WEEK_S)  # 60 at half elapsed: out in 2d08h
    assert p is not None and pace_text(p) == "pace 1.2x, out in 2d08h"


def test_slow_burn_has_no_exhaustion_text():
    p = compute_pace(10.0, FIVE_HOUR_S / 2, FIVE_HOUR_S)
    assert p is not None and p.ratio == pytest.approx(0.2) and p.out_in_s is None
    assert pace_text(p) == "pace 0.2x"


def test_already_exhausted_says_out_now():
    p = compute_pace(100.0, FIVE_HOUR_S / 2, FIVE_HOUR_S)
    assert p is not None and pace_text(p) == "pace 2.0x, out now"


def test_zero_used_has_pace_zero_and_no_exhaustion():
    p = compute_pace(0.0, FIVE_HOUR_S / 2, FIVE_HOUR_S)
    assert p is not None and p.ratio == 0.0 and p.out_in_s is None


def test_used_over_100_is_clamped_not_extrapolated():
    p = compute_pace(480.0, FIVE_HOUR_S / 2, FIVE_HOUR_S)
    assert p is not None and p.ratio == pytest.approx(2.0)


def test_negative_used_is_clamped_to_zero():
    p = compute_pace(-5.0, FIVE_HOUR_S / 2, FIVE_HOUR_S)
    assert p is not None and p.ratio == 0.0


@pytest.mark.parametrize(
    "used,left",
    [
        (50.0, None),  # no reset time
        (50.0, 0.0),  # reset now
        (50.0, -30.0),  # reset in the past
        (50.0, FIVE_HOUR_S),  # zero elapsed
        (50.0, FIVE_HOUR_S - 60.0),  # a minute in: below the minimum elapsed share, too noisy
        (50.0, FIVE_HOUR_S * 2),  # more left than the window is long: inconsistent
        (50.0, float("nan")),
        (50.0, float("inf")),
        (50.0, True),
        (50.0, "9000"),
        (None, 9000.0),
        (float("nan"), 9000.0),
        (float("inf"), 9000.0),
        (True, 9000.0),
        ("50", 9000.0),
    ],
)
def test_hostile_inputs_give_no_pace(used, left):
    assert compute_pace(used, left, FIVE_HOUR_S) is None


@pytest.mark.parametrize("length", [None, 0.0, -1.0, float("nan"), float("inf")])
def test_bad_window_length_gives_no_pace(length):
    assert compute_pace(50.0, 9000.0, length) is None


def test_pace_ratio_is_capped_in_text():
    p = compute_pace(100.0, FIVE_HOUR_S * 0.97, FIVE_HOUR_S)  # 3 percent elapsed
    assert p is not None and pace_text(p) == "pace 33.3x, out now"
    p = compute_pace(100.0, FIVE_HOUR_S * 0.979, FIVE_HOUR_S)  # 2.1 percent elapsed: 47.6x
    assert p is not None and pace_text(p).startswith("pace 47.6x")


def test_iter_windows_reads_both_row_shapes_and_survives_junk():
    nested = {"five_hour": {"used_pct": 40.0, "resets_in_s": 9000, "stale": False}, "x": 1}
    flat = {"5h": 7.0, "5h_resets_in_s": 7800.0, "wk": 42, "as_of": NOW, "stale": 0}
    got = list(iter_windows({"claude": nested, "codex": flat, "bad": "text", "worse": [1]}))
    names = {(p, w) for p, w, *_ in got}
    assert (
        ("claude", "five_hour") in names and ("codex", "5h") in names and ("codex", "wk") in names
    )
    assert ("bad", "x") not in names


# -- views: the text rides in the existing quota fields -----------------------------------------


def _row(quota, pace=True):
    helpers = HelperPolicy(pace=PacePolicy(enabled=pace))
    return build_views(snap(quota=quota), NOW, helpers=helpers).quota[0]


CLAUDE_HOT = {
    "five_hour": {"used_pct": 65.0, "resets_in_s": 9000, "as_of": NOW, "stale": False},
}


def test_nested_window_text_carries_pace():
    row = _row({"claude": CLAUDE_HOT})
    assert row.text == "five_hour 65% resets 2h30m (pace 1.3x, out in 1h20m)"
    assert row.windows[0].text == "65% resets 2h30m (pace 1.3x, out in 1h20m)"


def test_flat_codex_row_carries_pace():
    flat = {"as_of": NOW, "stale": 0, "wk": 60, "wk_resets_in_s": WEEK_S / 2}
    assert _row({"codex": flat}).text == "weekly 60% resets 3d12h (pace 1.2x, out in 2d08h)"


def test_pace_disabled_leaves_text_unchanged():
    assert _row({"claude": CLAUDE_HOT}, pace=False).text == "five_hour 65% resets 2h30m"


def test_stale_reading_has_no_pace():
    stale = {"five_hour": {**CLAUDE_HOT["five_hour"], "stale": True, "as_of": NOW - 7200}}
    assert "pace" not in _row({"claude": stale}).text


def test_unknown_window_name_has_no_pace():
    odd = {"month": {"used_pct": 65.0, "resets_in_s": 9000, "as_of": NOW, "stale": False}}
    assert "pace" not in _row({"x": odd}).text


def test_missing_reset_prints_no_pace():
    w = {"five_hour": {"used_pct": 65.0, "resets_in_s": None, "as_of": NOW, "stale": False}}
    assert _row({"claude": w}).text == "five_hour 65%"


def test_table_and_views_json_show_the_pace_text():
    v = build_views(snap(quota={"claude": CLAUDE_HOT}), NOW)
    assert "pace 1.3x, out in 1h20m" in format_table(v, 144)
    doc = views_to_dict(v)
    assert "pace 1.3x" in doc["quota"][0]["text"]
    assert "pace 1.3x" in doc["quota"][0]["windows"][0]["text"]
    json.dumps(doc, allow_nan=False)


# -- rounding range (#263) ------------------------------------------------------------------------


def test_range_early_in_a_week_shows_low_and_high():
    p = compute_pace(4.0, WEEK_S - 4.05 * H, WEEK_S)  # 4 percent, 2.4 percent elapsed
    assert p is not None and ROUND_HALF_PCT == 0.5
    assert p.low == pytest.approx(3.5 / (100 * 4.05 / 168)) and p.high == pytest.approx(
        4.5 / (100 * 4.05 / 168)
    )
    assert p.low < p.ratio < p.high
    assert pace_text(p) == "pace 1.7x, 1.5-1.9x, out in 4d01h"


def test_range_collapses_late_in_the_window():
    p = compute_pace(60.0, WEEK_S * 0.5, WEEK_S)
    assert p is not None and p.low < p.ratio < p.high
    assert pace_text(p) == "pace 1.2x, out in 2d08h"


def test_range_width_threshold_is_two_tenths_at_one_decimal():
    p = compute_pace(10.0, WEEK_S * 0.5, WEEK_S)  # 0.19..0.21: width 0.0
    assert pace_text(p) == "pace 0.2x"
    from fafo.pace import Pace

    assert pace_text(Pace(1.0, None, 0.9, 1.1)) == "pace 1.0x, 0.9-1.1x"
    assert pace_text(Pace(1.0, None, 0.95, 1.04)) == "pace 1.0x"  # rounds to 1.0-1.0


def test_range_edges_zero_and_hundred_are_clamped():
    z = compute_pace(0.0, WEEK_S * 0.5, WEEK_S)
    assert z is not None and z.low == 0.0 and z.ratio == 0.0 and z.high > 0.0
    top = compute_pace(100.0, WEEK_S * 0.5, WEEK_S)
    assert top is not None and top.high == pytest.approx(top.ratio) and top.low < top.ratio
    assert top.out_in_s == 0.0
    early0 = compute_pace(0.0, WEEK_S - 4.05 * H, WEEK_S)
    assert pace_text(early0) == "pace 0.0x, 0.0-0.2x"


def test_range_text_respects_the_ratio_cap():
    from fafo.pace import Pace

    assert pace_text(Pace(500.0, None, 400.0, 600.0)) == "pace 99.9x"


def test_default_pace_constructor_still_works():
    from fafo.pace import Pace

    p = Pace(1.3, None)
    assert p.low == 1.3 and p.high == 1.3 and pace_text(p) == "pace 1.3x"


def test_range_in_views_json_and_table():
    q = {"codex": {"weekly": 4.0, "weekly_resets_in_s": WEEK_S - 4.05 * H}}
    v = build_views(snap(quota=q), NOW)
    assert "pace 1.7x, 1.5-1.9x, out in 4d01h)" in format_table(v, 144)
    assert "pace 1.7x, 1.5-1.9x, out in 4d01h)" in views_to_dict(v)["quota"][0]["text"]


# -- attention rule -----------------------------------------------------------------------------


def _attn(quota, **kw):
    return compute_attention(snap(quota=quota), NOW, AttentionPolicy(**kw))


def test_pace_at_the_limit_is_listed_as_a_warning():
    hot = {"five_hour": {"used_pct": 80.0, "resets_in_s": 9000, "stale": False}}  # 1.6x, low 1.59x
    items = [i for i in _attn({"claude": hot}) if i.kind == "pace"]
    assert len(items) == 1 and items[0].severity == "warn"
    assert "claude" in items[0].text and "1.6x" in items[0].text and "out in" in items[0].text


def test_pace_below_limit_or_stale_or_off_is_not_listed():
    ok = {"five_hour": {"used_pct": 70.0, "resets_in_s": 9000, "stale": False}}
    assert [i for i in _attn({"claude": ok}) if i.kind == "pace"] == []
    hot = {"five_hour": {"used_pct": 80.0, "resets_in_s": 9000, "stale": False}}
    assert [i for i in _attn({"claude": hot}, pace_limit=0.0) if i.kind == "pace"] == []
    stale = {"five_hour": {"used_pct": 80.0, "resets_in_s": 9000, "stale": True}}
    assert [i for i in _attn({"claude": stale}) if i.kind == "pace"] == []


def test_low_bound_under_the_limit_is_not_listed_though_the_point_is_over():
    # 75 percent at half elapsed: point 1.50x (at the limit), low 1.49x. Rounding noise, no line.
    w = {"five_hour": {"used_pct": 75.0, "resets_in_s": 9000, "stale": False}}
    assert [i for i in _attn({"claude": w}) if i.kind == "pace"] == []
    # early window: 4 percent at 2.4 percent elapsed is 1.66x, low 1.45x under 1.5: no line either
    early = {"weekly": {"used_pct": 4.0, "resets_in_s": WEEK_S - 4.05 * H, "stale": False}}
    assert compute_pace(4.0, WEEK_S - 4.05 * H, WEEK_S).ratio > 1.5
    assert [i for i in _attn({"codex": early}) if i.kind == "pace"] == []
    # the same window with a low bound over the limit is listed
    over = {"weekly": {"used_pct": 6.0, "resets_in_s": WEEK_S - 4.05 * H, "stale": False}}
    assert len([i for i in _attn({"codex": over}) if i.kind == "pace"]) == 1


def test_pace_rule_follows_the_attention_switch():
    hot = {"five_hour": {"used_pct": 80.0, "resets_in_s": 9000, "stale": False}}
    assert _attn({"claude": hot}, enabled=False) == []


def test_pace_rule_without_reset_time_is_silent():
    w = {"five_hour": {"used_pct": 75.0, "resets_in_s": None, "stale": False}}
    assert [i for i in _attn({"claude": w}) if i.kind == "pace"] == []


# -- config -------------------------------------------------------------------------------------


def _load(tmp_path, body):
    p = tmp_path / "c.toml"
    p.write_text(body)
    return load_config(p)


def test_config_defaults(tmp_path):
    cfg = load_config(None)
    assert cfg.pace == PacePolicy(True, 300.0, 2000, 1.5)
    assert policy_from_config(cfg).attention.pace_limit == 1.5


def test_config_reads_table(tmp_path):
    cfg = _load(
        tmp_path,
        "[pace]\nenabled = false\nhistory_interval_s = 60\n"
        "history_max_samples = 50\npace_warn = 2\n",
    )
    assert cfg.pace == PacePolicy(False, 60.0, 50, 2.0)
    assert policy_from_config(cfg).attention.pace_limit == 0.0  # off with the feature


@pytest.mark.parametrize(
    "body",
    [
        "[pace]\nenabled = 1\n",
        "[pace]\nhistory_interval_s = 1\n",
        "[pace]\nhistory_interval_s = 999999\n",
        '[pace]\nhistory_interval_s = "300"\n',
        "[pace]\nhistory_max_samples = 3\n",
        "[pace]\nhistory_max_samples = 100000\n",
        "[pace]\nhistory_max_samples = 50.5\n",
        "[pace]\nhistory_max_samples = true\n",
        "[pace]\npace_warn = 0.5\n",
        "[pace]\npace_warn = 99\n",
        "[pace]\npace_warn = nan\n",
        "[pace]\nwhat = 1\n",
        "pace = 3\n",
    ],
)
def test_config_rejects_bad_values(tmp_path, body):
    with pytest.raises(ConfigError):
        _load(tmp_path, body)


# -- history ring -------------------------------------------------------------------------------

QUOTA = {
    "claude": {
        "five_hour": {"used_pct": 41.4, "resets_in_s": 9000, "as_of": NOW, "stale": False},
        "weekly": {"used_pct": 20.0, "resets_in_s": 400000, "as_of": NOW, "stale": False},
    },
    "codex": {"5h": 7.0, "5h_resets_in_s": 7800.0, "as_of": NOW, "stale": 0},
}


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def ring(tmp_path, clock=None, **kw):
    clock = clock or Clock()
    pol = PacePolicy(**{"history_interval_s": 300.0, "history_max_samples": 2000, **kw})
    return HistoryRing(tmp_path / HISTORY_NAME, pol, clock=clock), clock


def test_record_writes_numbers_only_private_file(tmp_path):
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {"load1": 0.52})
    path = tmp_path / HISTORY_NAME
    st = path.stat()
    assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600
    doc = json.loads(path.read_text())
    assert doc["v"] == 1 and len(doc["samples"]) == 3
    row = next(s for s in doc["samples"] if s[2] == "five_hour")
    assert row == [NOW, "claude", "five_hour", 41.4, 0.52]
    rows = load_samples(path, 2000)
    assert {(s[1], s[2]) for s in rows} == {
        ("claude", "five_hour"),
        ("claude", "weekly"),
        ("codex", "5h"),
    }


def test_write_is_throttled_to_the_interval(tmp_path):
    r, clock = ring(tmp_path)
    assert r.record(QUOTA, {})
    clock.t += 299
    assert not r.record(QUOTA, {})
    clock.t += 2
    assert r.record(QUOTA, {})
    assert len(load_samples(tmp_path / HISTORY_NAME, 2000)) == 6


def test_throttle_survives_a_restart(tmp_path):
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {})
    r2, _ = ring(tmp_path, clock=Clock(NOW + 10))
    assert not r2.record(QUOTA, {})


def test_count_cap_drops_the_oldest(tmp_path):
    r, clock = ring(tmp_path, history_max_samples=10)
    for _ in range(8):
        r.record(QUOTA, {})
        clock.t += 301
    rows = load_samples(tmp_path / HISTORY_NAME, 10)
    assert len(rows) == 10
    assert rows[-1][0] == NOW + 7 * 301  # newest kept
    assert rows[0][0] > NOW  # oldest gone


def test_byte_cap_prunes_on_write(tmp_path):
    r, clock = ring(tmp_path, history_max_samples=20000)
    big = {
        f"p{i}": {"five_hour": {"used_pct": 1.0, "resets_in_s": 9000, "stale": False}}
        for i in range(30)
    }
    for _ in range(40):
        r.record(big, {"load1": 1.0})
        clock.t += 301
    size = (tmp_path / HISTORY_NAME).stat().st_size
    assert 0 < size <= MAX_BYTES


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"\x00\xff\xfe",
        b"[]",
        b"null",
        b'{"v":1}',
        b'{"v":1,"samples":5}',
        b'{"v":2,"samples":[]}',
        b"[" * 5000 + b"]" * 5000,
        b'{"v":1,"samples":[[1,2,3]]}',
    ],
)
def test_corrupt_file_is_discarded_and_rebuilt(tmp_path, content):
    path = tmp_path / HISTORY_NAME
    path.write_bytes(content)
    os.chmod(path, 0o600)
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {})
    assert len(load_samples(path, 2000)) == 3


def test_bad_rows_are_dropped_good_rows_kept(tmp_path):
    path = tmp_path / HISTORY_NAME
    rows = [
        [NOW - 600, "claude", "weekly", 10.0, None],
        [NOW - 500, "x" * 99, "w", 1.0, 0.0],
        [NOW - 400, "claude", "weekly", 500.0, 0.0],
        [True, "claude", "weekly", 1.0, 0.0],
        "junk",
        [NOW - 300, "a b", "weekly", 1.0, 0.0],
    ]
    path.write_text(json.dumps({"v": 1, "samples": rows}))
    os.chmod(path, 0o600)
    got = load_samples(path, 2000)
    assert [s[0] for s in got] == [NOW - 600]


def test_huge_file_is_refused_not_read_and_not_fatal(tmp_path):
    path = tmp_path / HISTORY_NAME
    with open(path, "wb") as fh:
        fh.truncate(MAX_BYTES + 1)
    os.chmod(path, 0o600)
    assert load_samples(path, 2000) == []
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {})
    assert (tmp_path / HISTORY_NAME).stat().st_size <= MAX_BYTES


def test_group_readable_file_is_refused_then_rebuilt_private(tmp_path):
    path = tmp_path / HISTORY_NAME
    path.write_text(json.dumps({"v": 1, "samples": [[NOW - 9, "claude", "weekly", 1.0, 0.0]]}))
    os.chmod(path, 0o640)
    assert load_samples(path, 2000) == []
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_symlink_is_not_followed_for_read_or_write(tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"v": 1, "samples": [[NOW - 9, "claude", "weekly", 1.0, 0.0]]}))
    os.chmod(target, 0o600)
    link = tmp_path / HISTORY_NAME
    link.symlink_to(target)
    assert load_samples(link, 2000) == []
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {})
    assert not link.is_symlink()  # replaced by a regular file, never written through
    assert json.loads(target.read_text())["samples"] == [[NOW - 9, "claude", "weekly", 1.0, 0.0]]


def test_fifo_does_not_hang(tmp_path):
    path = tmp_path / HISTORY_NAME
    os.mkfifo(path)
    assert load_samples(path, 2000) == []


def test_unwritable_target_never_raises(tmp_path):
    (tmp_path / HISTORY_NAME).mkdir()
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {}) is False


def test_clock_going_backwards_drops_future_samples_and_still_records(tmp_path):
    r, clock = ring(tmp_path)
    assert r.record(QUOTA, {})
    clock.t = NOW - 10_000  # the clock stepped back
    assert r.record(QUOTA, {})
    rows = load_samples(tmp_path / HISTORY_NAME, 2000)
    assert all(s[0] <= NOW - 10_000 for s in rows) and len(rows) == 3


def test_stale_and_junk_windows_are_not_recorded(tmp_path):
    q = {
        "claude": {
            "five_hour": {"used_pct": 41.0, "resets_in_s": 9000, "stale": True},
            "weekly": {"used_pct": float("nan"), "resets_in_s": 9000, "stale": False},
        },
        "bad key!": {"weekly": {"used_pct": 5.0, "stale": False}},
    }
    r, _ = ring(tmp_path)
    assert r.record(q, {}) is False
    assert not (tmp_path / HISTORY_NAME).exists()


def test_disabled_ring_writes_nothing(tmp_path):
    r, _ = ring(tmp_path, enabled=False)
    assert r.record(QUOTA, {}) is False
    assert not (tmp_path / HISTORY_NAME).exists()


def test_odd_host_load_is_stored_as_null(tmp_path):
    r, _ = ring(tmp_path)
    r.record(QUOTA, {"load1": float("nan")})
    assert all(s[4] is None for s in load_samples(tmp_path / HISTORY_NAME, 2000))


# -- sparkline ----------------------------------------------------------------------------------


def _samples(provider, window, points):
    return [(NOW - ago, provider, window, pct, None) for ago, pct in points]


def test_sparkline_covers_24h_in_buckets_and_prefers_the_longest_window():
    s = _samples("claude", "five_hour", [(3 * H, 90.0), (H, 10.0)])
    s += _samples("claude", "weekly", [(23 * H, 0.0), (12 * H, 50.0), (60.0, 100.0)])
    sp = sparks_from(sorted(s), NOW)
    line = sp["claude"]
    assert len(line) == 12 and line[0] == "▁" and line[-1] == "█"
    assert line[6] in "▅▄"  # the 12h-ago point sits near the middle


def test_old_and_future_samples_are_left_out_and_one_point_is_no_line():
    s = _samples("claude", "weekly", [(30 * H, 10.0), (-500.0, 99.0), (10.0, 20.0)])
    assert sparks_from(sorted(s), NOW) == {}


def test_read_sparks_reads_the_file_and_tolerates_a_missing_one(tmp_path):
    assert read_sparks(tmp_path / HISTORY_NAME, NOW) == {}
    r, clock = ring(tmp_path)
    for _ in range(3):
        r.record(QUOTA, {})
        clock.t += 301
    assert set(read_sparks(tmp_path / HISTORY_NAME, clock.t)) == {"claude", "codex"}


def test_view_and_tui_show_the_sparkline(tmp_path):
    sp = {"claude": "▁▂▃▄▅▆▇██▇▆▅"}
    v = build_views(snap(quota=QUOTA), NOW, sparks=sp)
    rows = {q.name: q for q in v.quota}
    assert rows["claude"].spark == sp["claude"] and rows["codex"].spark == ""
    page = build_quota_page(v, "")
    assert [c.head for c in page.cols] == [c.head for c in QUOTA_COLS]
    cells = {it.a.name: page.cells(it)[1] for it in page.items}
    assert cells["claude"]["24H"][0] == sp["claude"] and cells["codex"]["24H"][0] == ""
    doc = views_to_dict(v)
    by = {q["name"]: q for q in doc["quota"]}
    assert by["claude"]["spark"] == sp["claude"] and "spark" not in by["codex"]


def test_read_views_reads_the_history_file(tmp_path):
    write_snapshot(tmp_path / "s.json", snap(quota=QUOTA))
    r, clock = ring(tmp_path)
    for _ in range(3):
        r.record(QUOTA, {})
        clock.t += 301
    v = read_views(tmp_path / "s.json", clock.t, history_path=tmp_path / HISTORY_NAME)
    assert {q.name: q.spark for q in v.quota}["claude"] != ""


def test_collector_writes_the_history_file_beside_the_snapshot(tmp_path):
    from test_collector import Running, fast, make_cfg, wait_for

    from fafo.collector import Collector
    from fafo.source import Ctx, SourceResult

    class Q:
        name = "counter"

        def collect(self, ctx: Ctx) -> SourceResult:
            return SourceResult(quota=QUOTA)

    cfg = make_cfg(tmp_path, counter=fast())
    col = Collector(cfg, [Q()], cfg.snapshot_path, clock=lambda: NOW)
    with Running(col):
        wait_for(lambda: (tmp_path / HISTORY_NAME).exists())
    assert {s[1] for s in load_samples(tmp_path / HISTORY_NAME, 2000)} == {"claude", "codex"}


# -- round 1 security review: huge integers and the parent directory ---------------------------

HUGE = 10**10000
HUGE_NEG = -(10**10000)
FILE_HUGE = 10**4000  # still parses as JSON (the int digit limit is 4300)


@pytest.mark.parametrize("bad", [HUGE, HUGE_NEG], ids=["pos", "neg"])
def test_huge_integers_are_not_numbers_anywhere_in_pace(bad):
    from fafo.pace import window_pace_text

    assert compute_pace(bad, 9000.0, FIVE_HOUR_S) is None
    assert compute_pace(50.0, bad, FIVE_HOUR_S) is None
    assert compute_pace(50.0, 9000.0, bad) is None
    assert window_pace_text("five_hour", bad, 9000.0, False) == ""
    q = {
        "claude": {"five_hour": {"used_pct": bad, "resets_in_s": bad, "stale": False}},
        "codex": {"5h": bad, "5h_resets_in_s": bad, "stale": bad, "as_of": bad},
    }
    list(iter_windows(q))  # must not raise


@pytest.mark.parametrize("bad", [HUGE, HUGE_NEG], ids=["pos", "neg"])
def test_huge_integers_in_attention_and_the_ring(tmp_path, bad):
    q = {
        "claude": {"five_hour": {"used_pct": bad, "resets_in_s": bad, "as_of": bad, "stale": bad}},
        "codex": {"5h": bad, "5h_resets_in_s": bad, "stale": bad, "as_of": bad},
        "x": {"five_hour": {"used_pct": 50.0, "resets_in_s": bad, "stale": False}},
    }
    compute_attention(snap(quota=q), NOW, AttentionPolicy())
    r, _ = ring(tmp_path)
    assert r.record(q, {"load1": bad}) in (True, False)  # never raises


@pytest.mark.parametrize("bad", [FILE_HUGE, -FILE_HUGE], ids=["pos", "neg"])
def test_huge_integers_in_history_rows_are_dropped(tmp_path, bad):
    path = tmp_path / HISTORY_NAME
    good = [NOW - 600, "claude", "weekly", 10.0, None]
    rows = [
        good,
        [bad, "claude", "weekly", 1.0, None],
        [NOW - 5, "claude", "weekly", bad, None],
        [NOW - 4, "claude", "weekly", 1.0, bad],
    ]
    path.write_text(json.dumps({"v": 1, "samples": rows}))
    os.chmod(path, 0o600)
    assert [s[0] for s in load_samples(path, 2000)] == [NOW - 600]
    assert read_sparks(path, NOW) == {}
    write_snapshot(tmp_path / "s.json", snap(quota=QUOTA))
    read_views(tmp_path / "s.json", NOW, history_path=path)


def test_huge_clock_value_never_raises(tmp_path):
    r, _ = ring(tmp_path, clock=Clock(HUGE))
    assert r.record(QUOTA, {}) is False


def _collector(tmp_path, quota):
    from test_collector import fast, make_cfg

    from fafo.collector import Collector
    from fafo.source import Ctx, SourceResult

    class Q:
        name = "counter"

        def collect(self, ctx: Ctx) -> SourceResult:
            return SourceResult(quota=quota)

    cfg = make_cfg(tmp_path, counter=fast())
    return cfg, Collector(cfg, [Q()], cfg.snapshot_path)


def _keeps_ticking(cfg):
    from test_collector import wait_for

    from fafo.store import read_snapshot

    wait_for(lambda: read_snapshot(cfg.snapshot_path) is not None)
    first = read_snapshot(cfg.snapshot_path).taken
    wait_for(lambda: read_snapshot(cfg.snapshot_path).taken > first)


def test_collector_survives_a_hostile_quota_and_still_writes_the_snapshot(tmp_path):
    from test_collector import Running

    hostile = {
        "claude": {
            "five_hour": {"used_pct": HUGE, "resets_in_s": HUGE_NEG, "as_of": HUGE, "stale": False}
        }
    }
    cfg, col = _collector(tmp_path, hostile)
    with Running(col):
        _keeps_ticking(cfg)


def test_collector_loop_survives_a_raising_history_ring(tmp_path):
    from test_collector import Running

    cfg, col = _collector(tmp_path, QUOTA)

    def boom(*a, **k):
        raise OverflowError("x")

    col._history.record = boom
    with Running(col):
        _keeps_ticking(cfg)


def test_group_writable_parent_is_refused(tmp_path):
    d = tmp_path / "st"
    d.mkdir(mode=0o700)
    os.chmod(d, 0o770)
    r = HistoryRing(d / HISTORY_NAME, PacePolicy(), clock=Clock())
    assert r.record(QUOTA, {}) is False
    assert os.listdir(d) == []


def test_other_writable_parent_is_refused(tmp_path):
    d = tmp_path / "st"
    d.mkdir()
    os.chmod(d, 0o703)
    r = HistoryRing(d / HISTORY_NAME, PacePolicy(), clock=Clock())
    assert r.record(QUOTA, {}) is False
    assert os.listdir(d) == []


def test_other_owned_parent_is_refused(tmp_path, monkeypatch):
    import fafo.history as h

    d = tmp_path / "st"
    d.mkdir(mode=0o700)
    monkeypatch.setattr(h, "_euid", lambda: os.geteuid() + 1)
    r = HistoryRing(d / HISTORY_NAME, PacePolicy(), clock=Clock())
    assert r.record(QUOTA, {}) is False
    assert os.listdir(d) == []


def test_symlinked_parent_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    r = HistoryRing(link / HISTORY_NAME, PacePolicy(), clock=Clock())
    assert r.record(QUOTA, {}) is False
    assert os.listdir(real) == []


def test_normal_private_parent_is_written_and_missing_parent_is_created(tmp_path):
    d = tmp_path / "a" / "b"
    r = HistoryRing(d / HISTORY_NAME, PacePolicy(), clock=Clock())
    assert r.record(QUOTA, {}) is True
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert os.listdir(d) == [HISTORY_NAME]  # no temp file left behind


def test_refused_parent_warns_once(tmp_path, caplog):
    d = tmp_path / "st"
    d.mkdir()
    os.chmod(d, 0o770)
    clock = Clock()
    r = HistoryRing(d / HISTORY_NAME, PacePolicy(), clock=clock)
    with caplog.at_level("WARNING"):
        for _ in range(3):
            r.record(QUOTA, {})
            clock.t += 301
    assert len([x for x in caplog.records if "history" in x.getMessage()]) == 1


def test_events_and_views_survive_huge_quota_numbers():
    from fafo.render.events import state_of

    q = {
        "claude": {
            "five_hour": {"used_pct": HUGE, "resets_in_s": HUGE, "as_of": HUGE, "stale": False}
        },
        "codex": {"5h": HUGE, "5h_resets_in_s": HUGE, "stale": HUGE, "as_of": HUGE},
    }
    state_of(snap(quota=q))
    build_views(snap(quota=q), NOW)


# -- round 2: subnormals, top-level numbers, NotImplementedError, stale temp files --------------


def test_subnormal_used_percent_does_not_divide_by_zero():
    p = compute_pace(5e-324, 9000.0, 18000.0)
    assert p is not None and p.ratio == 0.0 and p.out_in_s is None
    p = compute_pace(1e-310, 9000.0, 18000.0)
    assert p is None or p.out_in_s is None


def test_top_level_huge_numbers_render_as_unknown():
    from fafo.model import Snapshot
    from fafo.render.export import views_to_dict as v2d
    from fafo.render.view import Views

    s = Snapshot(2, 1.0, {}, quota={"x": HUGE, "y": {"a": HUGE, "b": [HUGE]}})
    v = build_views(s, 1.0)
    assert v.quota[0].text.startswith("?") or "?" in v.quota[0].text
    assert build_views(Snapshot(2, 1.0, {}), HUGE).status == "no-collector"
    assert build_views(Snapshot(2, HUGE, {}), 1.0).status == "no-collector"
    assert build_views(Snapshot(2, 1.0, {}), HUGE_NEG).status == "no-collector"
    doc = v2d(Views(status="ok", age_s=0.0), generated=HUGE)
    assert doc["generated"] is None or "generated" in doc
    v2d(Views(status="ok", age_s=HUGE))
    assert compute_attention(snap(quota=s.quota), HUGE, AttentionPolicy()) == []


def test_safe_str_and_age_helpers_are_total():
    from fafo.pace import safe_str
    from fafo.render.view import age_text, elapsed_text, size_text

    assert safe_str(HUGE) == "?" and safe_str(12) == "12" and safe_str("a") == "a"
    for f in (age_text, elapsed_text, size_text):
        assert f(HUGE) == "-" or f(HUGE) == f(None)
        f(HUGE_NEG)


def test_not_implemented_error_is_fail_closed(tmp_path, monkeypatch, caplog):
    import fafo.history as h

    def nope(*a, **k):
        raise NotImplementedError

    monkeypatch.setattr(h, "_write", nope)
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {}) is False


def _tmpname(name=HISTORY_NAME, pid=123, hexs="0123456789ab"):
    return f".{name}.{pid}.{hexs}.tmp"


def _age(path, seconds):
    import time

    t = time.time() - seconds
    os.utime(path, (t, t), follow_symlinks=False)


def test_stale_temp_files_are_swept_on_write(tmp_path):
    old, fresh, other = tmp_path / _tmpname(), tmp_path / _tmpname(pid=9), tmp_path / ".other.tmp"
    for f in (old, fresh, other):
        f.write_text("x")
    _age(old, 7200)
    _age(other, 7200)
    outside = tmp_path / "outside"
    outside.write_text("keep")
    _age(outside, 7200)
    link = tmp_path / _tmpname(pid=77)
    link.symlink_to(outside)
    _age(link, 7200)
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {})
    left = set(os.listdir(tmp_path))
    assert old.name not in left  # old matching regular file: removed
    assert fresh.name in left  # fresh: kept
    assert other.name in left  # non-matching name: kept
    assert link.name in left and outside.read_text() == "keep"  # symlink: not followed, not removed


def test_sweep_removes_at_most_a_bounded_number(tmp_path):
    import fafo.history as h

    for i in range(h.MAX_TMP_REMOVE + 5):
        f = tmp_path / _tmpname(pid=i)
        f.write_text("x")
        _age(f, 7200)
    r, _ = ring(tmp_path)
    assert r.record(QUOTA, {})
    left = [n for n in os.listdir(tmp_path) if n != HISTORY_NAME]
    assert len(left) == 5


# -- harden pace edge cases (#191) ----------------------------------------------------------------

_EDGE = (5e-324, -5e-324, 0.0, 1.0, 1e308)
_HUGE_KEYS = (10**10000, -(10**10000))


@pytest.mark.parametrize("used", _EDGE)
@pytest.mark.parametrize("left", _EDGE)
@pytest.mark.parametrize("length", _EDGE)
def test_compute_pace_never_raises_on_subnormal_and_extreme_inputs(used, left, length):
    p = compute_pace(used, left, length)
    assert p is None or (p.ratio == p.ratio)


@pytest.mark.parametrize("key", _HUGE_KEYS, ids=["pos", "neg"])
def test_huge_int_quota_keys_do_not_raise_anywhere(key):
    from test_render_events import snap as ev_snap

    from fafo.render import events as ev

    assert isinstance(list(iter_windows({key: {"5h": 1}})), list)
    assert isinstance(list(iter_windows({"p": {key: {"used_pct": 1}, "5h": 1}})), list)
    ev.state_of(ev_snap(quota={key: {"5h": 1, key: 2}}))
    ev.state_of(ev_snap(quota={key: 3}))
    nested = {"used_pct": 90, "resets_in_s": 100, "as_of": 1}
    for q in ({key: {"5h": 1}}, {key: {key: nested, "5h": 5}}, {"p": {key: nested, "5h": 5}}):
        build_views(snap(quota=q), NOW)
        compute_attention(snap(quota=q), NOW, AttentionPolicy())
    compute_attention(snap(quota={key: 90}), NOW, AttentionPolicy())
    build_views(snap(quota={key: 90}), NOW)


def test_collector_views_json_carries_the_history_spark(tmp_path):
    from test_collector import Counter, fast, make_cfg

    from fafo.collector import Collector

    clock = Clock()
    cfg = make_cfg(tmp_path, counter=fast())
    col = Collector(cfg, [Counter()], cfg.snapshot_path, clock=clock)
    for _ in range(3):
        col._history.record(QUOTA, {})
        clock.t += 301
    col._write_views(snap(quota=QUOTA))
    doc = json.loads((tmp_path / "views.json").read_text())
    by = {q["name"]: q for q in doc["quota"]}
    assert by["claude"].get("spark")
    # no history file: no spark, and no error
    (tmp_path / HISTORY_NAME).unlink()
    col._write_views(snap(quota=QUOTA))
    doc = json.loads((tmp_path / "views.json").read_text())
    assert "spark" not in {q["name"]: q for q in doc["quota"]}["claude"]
    assert col.views_write_failures == 0


class _HostileQuota(dict):
    def __iter__(self):
        raise RuntimeError("hostile")


def test_record_never_raises_on_an_unexpected_exception_class(tmp_path):
    r, _ = ring(tmp_path)
    assert r.record(_HostileQuota(claude={"5h": 1}), {}) is False


@pytest.mark.parametrize(
    "now",
    [10**10000, -(10**10000), float("nan"), float("inf"), "12", True, None],
    ids=["huge", "neghuge", "nan", "inf", "str", "bool", "none"],
)
def test_sparks_total_over_an_invalid_now(tmp_path, now):
    r, clock = ring(tmp_path)
    for _ in range(3):
        r.record(QUOTA, {})
        clock.t += 301
    assert sparks_from(load_samples(tmp_path / HISTORY_NAME, 2000), now) == {}
    assert read_sparks(tmp_path / HISTORY_NAME, now) == {}
