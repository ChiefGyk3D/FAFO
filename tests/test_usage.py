"""Token usage (#195): counts only, bounded reads, caps, the ring and the views.

Made-up transcripts only. The phrase SECRET_PHRASE sits in message content and in a path; no test
may find it in the ring file, a view or an attention line.
"""

from __future__ import annotations

import json
import math
import os
import stat
from pathlib import Path

import pytest

from fafo import transcript, usage
from fafo.collector import Collector
from fafo.config import Config, ConfigError, SourceCfg
from fafo.model import SNAPSHOT_VERSION, Session, Snapshot, Stamped
from fafo.render.export import encode_bounded, views_to_dict
from fafo.render.table import format_table
from fafo.render.view import HelperPolicy, build_views, read_views
from fafo.source import Ctx, SourceResult
from fafo.store import write_snapshot
from fafo.usage import (
    ProviderCap,
    UsageConfigError,
    UsageData,
    UsageMeter,
    UsagePolicy,
    build_usage,
    parse_usage,
    read_usage,
)

SECRET_PHRASE = "zebra-secret-phrase-77"
SID = "11111111-aaaa-bbbb-cccc-222222222222"
SID2 = "33333333-aaaa-bbbb-cccc-444444444444"
SID3 = "55555555-aaaa-bbbb-cccc-666666666666"
T0 = 1_700_000_000.0  # 2023-11-14 UTC
DAY0 = "2023-11-14"


@pytest.fixture(autouse=True)
def _fresh():
    transcript.clear_cache()
    yield
    transcript.clear_cache()


def line(i=0, o=0, cr=0, cc=0, *, mid="m1", rid="r1", ts="2023-11-14T10:00:00.000Z", extra=None):
    usage_obj = {
        "input_tokens": i, "output_tokens": o,
        "cache_read_input_tokens": cr, "cache_creation_input_tokens": cc,
    }
    if extra:
        usage_obj.update(extra)
    return json.dumps({
        "type": "assistant", "timestamp": ts, "requestId": rid, "cwd": f"/home/{SECRET_PHRASE}",
        "message": {"id": mid, "role": "assistant", "usage": usage_obj,
                    "content": [{"type": "text", "text": SECRET_PHRASE}]},
    })


def put(proj: Path, lines, sid: str = SID, mtime: float = T0) -> Path:
    d = proj / "-example-proj"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(f, (mtime, mtime))
    return f


def meter(tmp_path: Path, **kw) -> UsageMeter:
    return UsageMeter(tmp_path / "snap" / usage.USAGE_NAME, UsagePolicy(**kw))


def sess_total(m: UsageMeter, sid: str = SID) -> usage.Tokens:
    t = usage._ZERO
    for _d, _p, s, tok in m.data().rows:
        if s == sid:
            t = usage._add(t, tok)
    return t


def scan(m, proj, sids=(SID,), now=T0 + 100):
    m.scan("claude", proj, list(sids), now)


# -- config ----------------------------------------------------------------------------------
def test_default_policy_and_valid_table():
    assert parse_usage(None) == UsagePolicy()
    p = parse_usage({
        "cap_warn_pct": 70, "claude": {"day_cap": 100, "session_cap": 50, "price_input": 3,
                                       "price_output": 15.5},
    })
    assert p.cap_warn_pct == 70.0
    assert p.cap("claude") == ProviderCap(100, 50, (3.0, 15.5, 0.0, 0.0))
    assert p.cap("other") == ProviderCap()  # no cap, no prices
    assert parse_usage({"claude": {"day_cap": 0}}).cap("claude").prices is None  # no default prices


HOSTILE = [
    {"enabled": 1}, {"enabled": "yes"}, {"cap_warn_pct": True}, {"cap_warn_pct": 0},
    {"cap_warn_pct": 101}, {"cap_warn_pct": float("nan")}, {"cap_warn_pct": float("inf")},
    {"cap_warn_pct": "80"}, {"max_files_per_tick": 0}, {"max_files_per_tick": 65},
    {"max_files_per_tick": True}, {"max_files_per_tick": 2.5}, {"max_bytes_per_tick": 10},
    {"max_bytes_per_tick": 10**30}, {"claude": 5}, {"claude": {"day_cap": -1}},
    {"claude": {"day_cap": True}}, {"claude": {"day_cap": 10**40}}, {"claude": {"day_cap": 1.5}},
    {"claude": {"session_cap": "9"}}, {"claude": {"price_input": float("nan")}},
    {"claude": {"price_input": float("inf")}}, {"claude": {"price_input": -1}},
    {"claude": {"price_input": 10**400}}, {"claude": {"price_output": True}},
    {"claude": {"unknown": 1}}, {"bad name!": {}}, {"": {}}, "text", 5, [],
    {f"p{i}": {} for i in range(9)},
]


@pytest.mark.parametrize("table", HOSTILE, ids=range(len(HOSTILE)))
def test_hostile_config_raises_only_usage_config_error(table):
    with pytest.raises(UsageConfigError):
        parse_usage(table)


def test_config_load_wraps_error_and_accepts_table(tmp_path):
    from fafo.config import load_config

    good = tmp_path / "good.toml"
    good.write_text("[usage]\ncap_warn_pct = 60\n[usage.claude]\nday_cap = 1000\n")
    assert load_config(good).usage.cap("claude").day_cap == 1000
    bad = tmp_path / "bad.toml"
    bad.write_text("[usage.claude]\nday_cap = -5\n")
    with pytest.raises(ConfigError) as ei:
        load_config(bad)
    assert "-5" not in str(ei.value)  # the value is never echoed


def test_total_helpers_never_raise():
    for v in (True, False, "9", 1.5, -1, 10**30, float("nan"), float("inf"), None, [], {}, 5e-324):
        assert usage._int(v) == 0
    assert usage._int(7) == 7
    for v in (float("nan"), float("inf"), True, "x", 10**400, 5e-324):
        assert usage._day_of(v) is None or isinstance(usage._day_of(v), str)
    assert usage._day_of(float("nan")) is None and usage._day_of(10**400) is None
    assert usage._tok(10**30).endswith("B") and usage._tok(-5) == "0"


# -- reading transcripts ---------------------------------------------------------------------
def test_counts_four_fields_and_day(tmp_path):
    put(tmp_path, [line(10, 20, 30, 40)])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert m.data().rows == ((DAY0, "claude", SID, (10, 20, 30, 40)),)
    assert usage.counted((10, 20, 30, 40)) == 70  # cache read is not counted toward a cap


def test_streamed_repeats_count_once_last_wins(tmp_path):
    put(tmp_path, [line(5, 1, mid="a"), line(5, 9, mid="a"), line(7, 7, mid="b"), line(1, 1, mid="c", rid="x"),
                   line(1, 1, mid="c", rid="y")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert sess_total(m) == (5 + 7 + 1 + 1, 9 + 7 + 1 + 1, 0, 0)


def test_hostile_numbers_in_transcript_read_as_zero(tmp_path):
    bad = line(True, "9", 1.5, -4, mid="h1")
    huge = line(10**30, 2, mid="h2")
    nan = (
        '{"message":{"id":"h3","usage":{"input_tokens":NaN,"output_tokens":Infinity}}}'
    )
    put(tmp_path, [bad, huge, nan, "{not json usage", '"usage"', "[]", line(3, 4, mid="ok")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert sess_total(m) == (3, 4 + 2, 0, 0)


def test_no_text_path_or_content_is_stored(tmp_path):
    put(tmp_path, [line(1, 2, 3, 4)])
    m = meter(tmp_path, max_files_per_tick=8)
    scan(m, tmp_path, now=T0 + 100)
    scan(m, tmp_path, now=T0 + 200)
    ring = (tmp_path / "snap" / usage.USAGE_NAME).read_bytes()
    assert SECRET_PHRASE.encode() not in ring and b"/home" not in ring and b"-example-proj" not in ring
    doc = json.loads(ring)
    assert set(doc) == {"v", "rows"} and all(len(r) == 7 for r in doc["rows"])
    lines, attn = build_usage(m.data(), UsagePolicy(), [(SID, "alpha")], T0 + 100)
    shown = json.dumps([vars(x) for x in lines]) + "".join(a.text for a in attn)
    assert SECRET_PHRASE not in shown


def test_ring_file_is_owner_only_and_written_through_the_safe_path(tmp_path):
    put(tmp_path, [line(1)])
    m = meter(tmp_path)
    scan(m, tmp_path)
    f = tmp_path / "snap" / usage.USAGE_NAME
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert read_usage(f).rows == ((DAY0, "claude", SID, (1, 0, 0, 0)),)
    assert usage._write is __import__("fafo.history", fromlist=["_write"])._write  # one write path


def test_symlinked_transcript_is_refused(tmp_path):
    real = put(tmp_path, [line(9)], sid="aaaa0000-0000-0000-0000-000000000000")
    d = tmp_path / "-example-proj"
    (d / f"{SID}.jsonl").symlink_to(real)
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert m.data().rows == ()


def test_fifo_transcript_is_refused_without_hanging(tmp_path):
    d = tmp_path / "-example-proj"
    d.mkdir()
    os.mkfifo(d / f"{SID}.jsonl")
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert m.data().rows == ()


def test_missing_and_bad_session_ids_fail_closed(tmp_path):
    m = meter(tmp_path)
    m.scan("claude", tmp_path, ["../etc/passwd", "", None, 5, True, SID, "a" * 500], T0)
    assert m.data().rows == ()
    m.scan("claude", tmp_path / "nope", [SID], T0)
    m.scan("claude", tmp_path, [SID], float("nan"))
    m.scan("claude", tmp_path, [SID], True)
    m.scan("bad provider!", tmp_path, [SID], T0)
    assert m.data().rows == ()


def test_unchanged_file_is_not_reread(tmp_path, monkeypatch):
    f = put(tmp_path, [line(5)])
    with open(f, "a", encoding="utf-8") as fh:
        fh.write('{"half a line')  # no newline: the offset stays short of the size
    os.utime(f, (T0, T0))
    m = meter(tmp_path)
    scan(m, tmp_path)
    calls = []
    real = os.pread
    monkeypatch.setattr(os, "pread", lambda *a: calls.append(a) or real(*a))
    scan(m, tmp_path, now=T0 + 200)
    scan(m, tmp_path, now=T0 + 300)
    assert calls == []
    assert sess_total(m)[0] == 5


def test_appended_lines_are_read_from_the_offset(tmp_path, monkeypatch):
    f = put(tmp_path, [line(5, mid="a")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    start = f.stat().st_size
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(line(7, mid="b") + "\n")
    os.utime(f, (T0 + 50, T0 + 50))
    seen = []
    real = os.pread
    monkeypatch.setattr(os, "pread", lambda fd, n, off: seen.append(off) or real(fd, n, off))
    scan(m, tmp_path, now=T0 + 200)
    assert seen == [start] and sess_total(m)[0] == 12


def test_partial_last_line_waits_for_its_newline(tmp_path):
    f = put(tmp_path, [line(5, mid="a")])
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(line(7, mid="b")[:40])
    os.utime(f, (T0 + 1, T0 + 1))
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert sess_total(m)[0] == 5
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(line(7, mid="b")[40:] + "\n")
    os.utime(f, (T0 + 2, T0 + 2))
    scan(m, tmp_path, now=T0 + 200)
    assert sess_total(m)[0] == 12


def test_first_read_is_capped_to_the_tail(tmp_path, monkeypatch):
    lines = [line(1, mid=f"m{i}") for i in range(200)]
    f = put(tmp_path, lines)
    monkeypatch.setattr(usage, "MAX_INITIAL", len(lines[0]) * 10)
    m = meter(tmp_path)
    scan(m, tmp_path)
    got = sess_total(m)[0]
    assert 5 <= got <= 11 and f.stat().st_size > usage.MAX_INITIAL  # the cut first line is dropped


def test_per_tick_byte_budget_spreads_a_big_file_over_ticks(tmp_path, monkeypatch):
    lines = [line(1, mid=f"m{i}") for i in range(60)]
    put(tmp_path, lines)
    one = len(lines[0]) + 1
    monkeypatch.setattr(usage, "MAX_LINE", one + 10)
    m = meter(tmp_path, max_bytes_per_tick=one * 10)  # only the budget bounds a tick here
    scan(m, tmp_path, now=T0 + 100)
    first = sess_total(m)[0]
    assert 0 < first <= 10
    for k in range(2, 12):
        scan(m, tmp_path, now=T0 + 100 + k)
    assert sess_total(m)[0] == 60


def test_per_tick_file_budget_rotates_fairly(tmp_path):
    for sid in (SID, SID2, SID3):
        put(tmp_path, [line(4)], sid=sid)
    m = meter(tmp_path, max_files_per_tick=1)
    seen = set()
    for k in range(3):
        scan(m, tmp_path, sids=(SID, SID2, SID3), now=T0 + 100 + k)
        seen = {s for _d, _p, s, _t in m.data().rows}
        assert len(seen) == k + 1  # one new file per tick, none starved
    assert seen == {SID, SID2, SID3}


def test_line_over_cap_is_skipped_not_stalled(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "MAX_LINE", 400)
    big = line(99, mid="big", extra={"pad": "x" * 2000})
    put(tmp_path, [line(1, mid="a"), big, line(2, mid="b")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert sess_total(m)[0] == 3


def test_shrunk_or_replaced_file_resets_but_the_ring_never_shrinks(tmp_path):
    f = put(tmp_path, [line(50, mid="a")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    f.unlink()
    put(tmp_path, [line(7, mid="z")], mtime=T0 + 9)
    scan(m, tmp_path, now=T0 + 300)
    assert sess_total(m)[0] == 50  # a row only grows


def test_old_ring_rows_are_loaded_and_extended(tmp_path):
    put(tmp_path, [line(10, mid="a")])
    scan(meter(tmp_path), tmp_path)
    put(tmp_path, [line(10, mid="a"), line(5, mid="b")], mtime=T0 + 5)
    m2 = meter(tmp_path)  # a restart
    scan(m2, tmp_path, now=T0 + 400)
    assert sess_total(m2)[0] == 15


def test_day_buckets_use_the_line_timestamp(tmp_path):
    put(tmp_path, [line(1, mid="a", ts="2023-11-13T23:59:59Z"), line(2, mid="b", ts="garbage"),
                   line(4, mid="c", ts="2023-11-14T00:00:01Z"), line(8, mid="d", ts=12345)])
    m = meter(tmp_path)
    scan(m, tmp_path)
    by_day = {d: t[0] for d, _p, _s, t in m.data().rows}
    assert by_day["2023-11-13"] == 1 and by_day[DAY0] == 2 + 4 + 8  # unusable stamps use the file's day


# -- the ring --------------------------------------------------------------------------------
def test_ring_is_bounded_in_rows_and_days(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "MAX_ROWS", 3)
    old = "2023-10-01T00:00:00Z"
    put(tmp_path, [line(1, mid="o", ts=old)] + [line(1, mid=f"d{i}", ts=f"2023-11-{10 + i:02d}T00:00:00Z")
                                                for i in range(5)])
    m = meter(tmp_path)
    scan(m, tmp_path)
    days = sorted({d for d, *_ in m.data().rows})
    assert len(m.data().rows) <= 3 and "2023-10-01" not in days
    assert days[-1] == "2023-11-14"  # the newest days stay


def test_rows_older_than_keep_days_are_dropped(tmp_path):
    d = tmp_path / "snap"
    d.mkdir(mode=0o700)
    ring = d / usage.USAGE_NAME
    ring.write_text(json.dumps({"v": 1, "rows": [["2023-10-01", "claude", SID2, 1, 1, 1, 1],
                                                   ["2023-11-10", "claude", SID2, 2, 0, 0, 0]]}))
    ring.chmod(0o600)
    put(tmp_path, [line(4, mid="n")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert sorted(d for d, *_ in m.data().rows) == ["2023-11-10", DAY0]


def test_ring_loader_drops_hostile_rows_and_files(tmp_path):
    d = tmp_path / "snap"
    d.mkdir(mode=0o700)
    f = d / usage.USAGE_NAME
    rows = [
        [DAY0, "claude", SID, 1, 2, 3, 4],
        [DAY0, "claude", SID, True, 2, 3, 4], [DAY0, "claude", SID, -1, 2, 3, 4],
        [DAY0, "claude", SID, 10**30, 2, 3, 4], [DAY0, "claude", SID, 1.5, 2, 3, 4],
        ["x", "claude", SID, 1, 2, 3, 4], [DAY0, "bad name", SID, 1, 2, 3, 4],
        [DAY0, "claude", "../x", 1, 2, 3, 4], [DAY0, "claude", SID, 1, 2, 3], "text", None, 5,
    ]
    f.write_text(json.dumps({"v": 1, "rows": rows}))
    f.chmod(0o600)
    assert read_usage(f).rows == ((DAY0, "claude", SID, (1, 2, 3, 4)),)
    f.write_text(json.dumps({"v": 2, "rows": rows}))
    assert read_usage(f).rows == ()
    f.write_text('{"v":1,"rows":[NaN]}')
    assert read_usage(f).rows == ()
    f.write_text("[" * 100000)
    assert read_usage(f).rows == ()
    f.write_text(json.dumps({"v": 1, "rows": rows}))
    f.chmod(0o644)  # not owner-only: discarded
    assert read_usage(f).rows == ()
    assert read_usage(d / "missing.json").rows == ()


def test_ring_symlink_is_not_followed(tmp_path):
    d = tmp_path / "snap"
    d.mkdir(mode=0o700)
    real = d / "real.json"
    real.write_text(json.dumps({"v": 1, "rows": [[DAY0, "claude", SID, 1, 1, 1, 1]]}))
    real.chmod(0o600)
    (d / usage.USAGE_NAME).symlink_to(real)
    assert read_usage(d / usage.USAGE_NAME).rows == ()


def test_unwritable_directory_does_not_raise(tmp_path, monkeypatch):
    put(tmp_path, [line(3)])
    m = UsageMeter(tmp_path / "snap" / usage.USAGE_NAME, UsagePolicy())
    monkeypatch.setattr(usage, "_write", lambda *a: (_ for _ in ()).throw(OSError("denied")))
    scan(m, tmp_path)
    assert sess_total(m)[0] == 3  # still in memory for the views


# -- caps, levels, attention -----------------------------------------------------------------
def data_of(day_tokens: int, sid=SID, day=DAY0) -> UsageData:
    return UsageData(((day, "claude", sid, (day_tokens, 0, 0, 0)),))


def policy(day=0, sess=0, warn=80.0, prices=None) -> UsagePolicy:
    return UsagePolicy(cap_warn_pct=warn, providers=(("claude", ProviderCap(day, sess, prices)),))


@pytest.mark.parametrize("used,level,sev", [(79, "ok", None), (80, "warn", "warn"), (99, "warn", "warn"),
                                            (100, "crit", "crit"), (500, "crit", "crit")])
def test_session_cap_thresholds(used, level, sev):
    lines, attn = build_usage(data_of(used), policy(sess=100), [(SID, "alpha")], T0)
    row = next(x for x in lines if x.label.startswith("session"))
    assert row.level == level
    assert [a.severity for a in attn] == ([sev] if sev else [])
    if sev:
        assert attn[0].kind == "usage" and "alpha" in attn[0].text and f"{used}%" in attn[0].text


def test_day_cap_counts_today_only():
    d = UsageData((("2023-11-13", "claude", SID, (900, 0, 0, 0)), (DAY0, "claude", SID, (85, 0, 0, 0))))
    lines, attn = build_usage(d, policy(day=100), [(SID, "a")], T0)
    assert lines[0].label == "claude today" and lines[0].level == "warn"
    assert "85%" in attn[0].text and "today" in attn[0].text


def test_no_cap_means_no_attention_and_no_percent():
    lines, attn = build_usage(data_of(10**9), UsagePolicy(), [(SID, "a")], T0)
    assert attn == [] and lines  # the counts still show
    assert all(x.level == "" and "cap" not in x.text for x in lines)


def test_cap_warn_pct_is_configurable():
    _l, attn = build_usage(data_of(50), policy(sess=100, warn=50.0), [(SID, "a")], T0)
    assert [a.severity for a in attn] == ["warn"]


def test_spend_estimate_needs_a_user_price_table():
    d = UsageData(((DAY0, "claude", SID, (1_000_000, 2_000_000, 1_000_000, 0)),))
    plain, _ = build_usage(d, UsagePolicy(), [(SID, "a")], T0)
    assert "$" not in plain[0].text
    priced, _ = build_usage(d, policy(prices=(3.0, 15.0, 0.3, 3.75)), [(SID, "a")], T0)
    assert "est $33.30" in priced[0].text


def test_view_numbers_never_raise_and_text_is_sanitized():
    huge = UsageData(((DAY0, "claude", SID, (usage.MAX_SUM,) * 4),))
    pol = policy(day=1, sess=1, prices=(usage.MAX_PRICE,) * 4)
    for now in (float("nan"), float("inf"), -1.0, True, "x", None, 10**400, 5e-324, T0):
        build_usage(huge, pol, [(SID, "a")], now)
    lines, attn = build_usage(huge, pol, [(SID, "bad\x1b[31m\nname"), (5, "x"), (SID, "dup"), (None, None)], T0)
    for x in lines:
        assert "\x1b" not in x.label + x.text and "\n" not in x.label + x.text
    for a in attn:
        assert "\x1b" not in a.text
    assert build_usage(None, pol, [], T0) == ([], [])
    assert build_usage(UsageData(), pol, [], T0) == ([], [])
    assert build_usage(huge, UsagePolicy(enabled=False), [], T0) == ([], [])
    assert build_usage(object(), pol, 5, T0) == ([], [])  # garbage in: nothing, never a raise


def test_session_lines_are_capped_and_worst_first():
    rows = tuple((DAY0, "claude", f"s{i:03d}", (i + 1, 0, 0, 0)) for i in range(20))
    lines, attn = build_usage(UsageData(rows), policy(sess=10), [(f"s{i:03d}", f"n{i}") for i in range(20)], T0)
    sess = [x for x in lines if x.label.startswith("session")]
    assert len(sess) == usage.MAX_SESSION_LINES and sess[0].level == "crit"
    assert len(attn) == 13  # sessions at 8..20 tokens of a 10 cap: all listed, not only the five shown


# -- views, table, export --------------------------------------------------------------------
def make_session(sid=SID, name="alpha", pid=100) -> Session:
    return Session(
        pid=pid, agent="claude", session_id=sid, project=Stamped("src-1", T0), project_rule="cwd-name",
        task="", state="busy", branch="main", worktree="w", started=T0 - 3600, cpu=1.0, rss=1,
        name=name, address=sid,
    )


def snap_of(*sessions) -> Snapshot:
    return Snapshot(version=SNAPSHOT_VERSION, taken=T0, host={}, sessions=list(sessions))


def test_no_data_leaves_views_table_and_json_unchanged():
    s = snap_of(make_session())
    base = build_views(s, T0)
    assert base.usage == []
    assert build_views(s, T0, usage=UsageData()).usage == []
    assert "USAGE" not in format_table(base, 100)
    assert "usage" not in views_to_dict(base)
    assert "usage" not in views_to_dict(build_views(s, T0, usage=UsageData()))


def test_data_renders_in_views_table_attention_and_json():
    s = snap_of(make_session())
    helpers = HelperPolicy(usage=policy(day=1000, sess=100))
    v = build_views(s, T0, helpers=helpers, usage=data_of(150))
    assert [x.label for x in v.usage][:2] == ["claude today", "session alpha"]
    assert any(a.kind == "usage" and a.severity == "crit" for a in v.attention)
    table = format_table(v, 120)
    assert "USAGE" in table and "claude today" in table and "NEEDS ATTENTION" in table
    doc = views_to_dict(v)
    assert doc["usage"][0]["label"] == "claude today"
    assert json.loads(encode_bounded(doc))["usage"]


def test_attention_off_hides_usage_attention_but_not_the_block():
    from fafo.attention import AttentionPolicy

    helpers = HelperPolicy(attention=AttentionPolicy(enabled=False), usage=policy(sess=10))
    v = build_views(snap_of(make_session()), T0, helpers=helpers, usage=data_of(50))
    assert v.attention == [] and v.usage


def test_usage_disabled_in_policy_shows_nothing():
    helpers = HelperPolicy(usage=UsagePolicy(enabled=False))
    assert build_views(snap_of(make_session()), T0, helpers=helpers, usage=data_of(5)).usage == []


def test_minimal_export_fallback_keeps_usage_when_it_fits(monkeypatch):
    from fafo.render import export

    v = build_views(snap_of(make_session()), T0, helpers=HelperPolicy(usage=policy(sess=100)), usage=data_of(90))
    kept = []
    for cap in range(3000, 300, -50):  # shrink the bound until only the minimal document fits
        monkeypatch.setattr(export, "MAX_BYTES", cap)
        out = json.loads(encode_bounded(views_to_dict(v)))
        if out["sessions"] == []:
            kept.append(("usage" in out, "attention" in out and bool(out["attention"])))
    assert kept and kept[0] == (True, True)  # the minimal document keeps usage while it fits
    assert any(not u for u, _a in kept)  # and drops it, before the attention lines, when it must


def test_read_views_reads_the_ring_beside_the_snapshot(tmp_path):
    snap_path = tmp_path / "snapshot.json"
    write_snapshot(snap_path, snap_of(make_session()))
    put(tmp_path, [line(12)])
    m = UsageMeter(usage.usage_path(snap_path), UsagePolicy())
    scan(m, tmp_path)
    v = read_views(snap_path, T0 + 100, usage_path=usage.usage_path(snap_path))
    assert v.usage and "12 tok" in v.usage[0].text
    assert read_views(snap_path, T0 + 100).usage == []  # no path given: no block
    off = read_views(snap_path, T0 + 100, helpers=HelperPolicy(usage=UsagePolicy(enabled=False)),
                     usage_path=usage.usage_path(snap_path))
    assert off.usage == []


# -- collector wiring ------------------------------------------------------------------------
class FakeClaude:
    name = "claude"

    def __init__(self, projects: Path):
        self.projects = projects

    def collect(self, ctx: Ctx) -> SourceResult:
        return SourceResult(sessions=[make_session()])


def test_collector_records_usage_beside_the_snapshot(tmp_path):
    put(tmp_path / "projects", [line(21)])
    cfg = Config(sources={"claude": SourceCfg()}, aliases={}, snapshot_path=tmp_path / "s" / "s.json",
                 show_args=set())
    col = Collector(cfg, [FakeClaude(tmp_path / "projects")], tmp_path / "s" / "s.json",
                    clock=lambda: T0 + 100, write_views_file=False)
    col._states[0].result = SourceResult(sessions=[make_session()])
    col._record_usage(col.snapshot())
    assert col._usage.data().rows == ((DAY0, "claude", SID, (21, 0, 0, 0)),)
    assert (tmp_path / "s" / usage.USAGE_NAME).exists()


def test_collector_usage_off_reads_nothing(tmp_path):
    put(tmp_path / "projects", [line(21)])
    cfg = Config(sources={"claude": SourceCfg()}, aliases={}, snapshot_path=tmp_path / "s.json",
                 show_args=set(), usage=UsagePolicy(enabled=False))
    col = Collector(cfg, [FakeClaude(tmp_path / "projects")], tmp_path / "s.json", clock=lambda: T0 + 100,
                    write_views_file=False)
    col._states[0].result = SourceResult(sessions=[make_session()])
    col._record_usage(col.snapshot())
    assert col._usage.data().rows == ()


def test_math_is_total_for_subnormals_and_nan_in_levels():
    assert usage._level(1, 10**12, 80.0)[0] == "ok"
    assert usage._level(10**15, 1, 80.0)[0] == "crit"
    assert usage._level(0, 0, 80.0) == ("", None)
    assert not math.isnan(usage._level(5, 10, 80.0)[1])


# -- Daybreak round 1 (#195) -----------------------------------------------------------------
def test_f1_failed_lookups_consume_the_file_budget(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(usage._tr, "_locate_cached", lambda *a: calls.append(a) or None)
    m = meter(tmp_path, max_files_per_tick=1)
    m._scan("claude", Path("/nonexistent"), [f"s{i}" for i in range(64)], 1796000000.0)
    assert len(calls) == 1


def test_f1_missing_sessions_rotate_and_do_not_starve_a_real_one(tmp_path, monkeypatch):
    put(tmp_path, [line(4)], sid=SID3)
    real = usage._tr._locate_cached
    tried = []
    monkeypatch.setattr(usage._tr, "_locate_cached", lambda sid, *a: tried.append(sid) or real(sid, *a))
    m = meter(tmp_path, max_files_per_tick=1)
    ids = ("gone1", "gone2", SID3)
    for k in range(6):
        scan(m, tmp_path, sids=ids, now=T0 + 100 + k)
    assert sorted(tried) == sorted(ids * 2)  # a fair turn each: two attempts apiece over six ticks
    assert sess_total(m, SID3)[0] == 4


def test_f1_tick_deadline_stops_a_slow_discovery(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(usage, "_mono", lambda: clock[0])
    calls = []

    def slow(*a):
        calls.append(a)
        clock[0] += 0.3

    monkeypatch.setattr(usage._tr, "_locate_cached", slow)
    m = meter(tmp_path, max_files_per_tick=64)
    scan(m, tmp_path, sids=[f"s{i}" for i in range(40)])
    assert 1 <= len(calls) <= 3 and usage.TICK_DEADLINE_S == 0.5


def test_f2_impossible_dates_are_rejected():
    for ts in ("9999-99-99T00:00:00Z", "2026-02-30T00:00:00Z", "0000-00-00", "2026-13-01T00:00:00Z"):
        raw = line(1, ts=ts).encode()
        assert usage._parse_line(raw, "2026-11-30")[1] == "2026-11-30", ts
    assert usage._parse_line(line(1, ts="2026-11-29T01:02:03Z").encode(), "2026-11-30")[1] == "2026-11-29"


def test_f2_future_and_expired_days_fall_back_to_the_file_day(tmp_path):
    put(tmp_path, [line(1, mid="f", ts="2023-12-30T00:00:00Z"), line(2, mid="o", ts="2020-01-01T00:00:00Z"),
                   line(4, mid="t", ts="2023-11-15T00:00:00Z")])  # tomorrow is tolerated
    m = meter(tmp_path)
    scan(m, tmp_path)
    by_day = {d: t[0] for d, _p, _s, t in m.data().rows}
    assert by_day == {DAY0: 1 + 2, "2023-11-15": 4}


def test_f2_ring_loader_rejects_impossible_days(tmp_path):
    d = tmp_path / "snap"
    d.mkdir(mode=0o700)
    f = d / usage.USAGE_NAME
    f.write_text(json.dumps({"v": 1, "rows": [["9999-99-99", "claude", SID, 1, 1, 1, 1],
                                                [DAY0, "claude", SID, 1, 1, 1, 1]]}))
    f.chmod(0o600)
    assert [r[0] for r in read_usage(f).rows] == [DAY0]


def test_f3_saturated_file_counts_overflow_ids_and_flags_the_total_inexact(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "MAX_KEYS", 5)
    ids = [f"m{i}" for i in range(7)]
    put(tmp_path, [line(1, mid=i) for i in ids] + [line(1, mid="m0")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert sess_total(m)[0] == 7  # 5 exact ids (m0 replaced, not added) + 2 overflow ids, none lost
    lines, _ = build_usage(m.data(), UsagePolicy(), [(SID, "a")], T0 + 100)
    assert any("inexact" in x.text for x in lines)
    scan(meter(tmp_path), tmp_path)  # a second meter reads the ring: the marker persists
    assert ("claude", SID) in read_usage(tmp_path / "snap" / usage.USAGE_NAME).capped


def test_f3_below_the_limit_nothing_is_marked(tmp_path):
    put(tmp_path, [line(1, mid="a"), line(1, mid="b")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    lines, _ = build_usage(m.data(), UsagePolicy(), [(SID, "a")], T0 + 100)
    assert not any("inexact" in x.text for x in lines)


def test_f4_a_backward_clock_step_still_flushes(tmp_path, monkeypatch):
    m = meter(tmp_path)
    flushes = []
    monkeypatch.setattr(m, "_flush", lambda rows, now: flushes.append(now))
    monkeypatch.setattr(usage, "_mono", lambda: 50.0)
    m._dirty = True
    m._last_write = 100.0
    m._scan("claude", tmp_path, [], 50.0)
    assert len(flushes) == 1


def test_f4_the_flush_is_throttled_by_the_monotonic_clock(tmp_path, monkeypatch):
    m = meter(tmp_path)
    flushes = []
    monkeypatch.setattr(m, "_flush", lambda rows, now: flushes.append(now))
    mono = [1000.0]
    monkeypatch.setattr(usage, "_mono", lambda: mono[0])
    m._dirty = True
    m._scan("claude", tmp_path, [], T0)
    m._dirty = True
    mono[0] += 1.0
    m._scan("claude", tmp_path, [], T0 + 5000.0)  # the wall clock jumped forward: still throttled
    assert len(flushes) == 1
    mono[0] += usage.WRITE_INTERVAL_S
    m._scan("claude", tmp_path, [], T0)  # and a wall clock that stepped back changes nothing
    assert len(flushes) == 2


def test_f5_an_in_place_rewrite_with_the_same_size_and_mtime_is_seen(tmp_path):
    f = put(tmp_path, [line(11)])
    m = meter(tmp_path)
    scan(m, tmp_path)
    before = f.stat().st_size
    with open(f, "r+", encoding="utf-8") as fh:  # same inode, same length
        fh.write(line(22) + "\n")
    os.utime(f, (T0, T0))
    assert f.stat().st_size == before
    scan(m, tmp_path, now=T0 + 200)
    assert sess_total(m)[0] == 22


def test_f5_a_rewrite_that_grows_with_an_older_mtime_restarts(tmp_path):
    f = put(tmp_path, [line(5, mid="m0")], mtime=T0)
    m = meter(tmp_path)
    scan(m, tmp_path)
    with open(f, "w", encoding="utf-8") as fh:  # same inode, longer, older mtime
        fh.write(line(9, mid="m1") + "\n" + line(8, mid="m2") + "\n")
    os.utime(f, (T0 - 100, T0 - 100))
    scan(m, tmp_path, now=T0 + 200)
    assert sess_total(m)[0] == 17


# -- Daybreak round 2 (#195) -----------------------------------------------------------------
WIDE = "".join(chr(0xFF10 + int(c)) for c in "2026") + "-01-01"  # fullwidth digits


def test_r24_overflow_usage_is_never_silently_low(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "MAX_KEYS", 2)
    put(tmp_path, [line(4, mid="a"), line(4, mid="b"), line(5, mid="a"), line(1_000_000, mid="c")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert sess_total(m)[0] >= 1_000_009
    lines, attn = build_usage(m.data(), policy(sess=100), [(SID, "a")], T0 + 100)
    row = next(x for x in lines if x.label.startswith("session"))
    assert row.level == "crit" and "inexact" in row.text
    assert any(a.severity == "crit" for a in attn)


def test_r25_marker_clears_when_the_file_is_replaced(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "MAX_KEYS", 1)
    f = put(tmp_path, [line(1, mid="a"), line(1, mid="b")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert ("claude", SID) in m.data().capped
    f.unlink()
    put(tmp_path, [line(1, mid="z")], mtime=T0 + 50)  # a new file, a new inode
    scan(m, tmp_path, now=T0 + 300)
    assert ("claude", SID) not in m.data().capped


def test_r25_daily_line_is_marked_only_for_the_provider_with_a_capped_session():
    d = UsageData(((DAY0, "claude", SID, (1, 0, 0, 0)), (DAY0, "other", SID2, (1, 0, 0, 0)),
                   ("2023-11-13", "other", SID3, (1, 0, 0, 0))), frozenset({("claude", SID), ("other", SID3)}))
    lines, _ = build_usage(d, UsagePolicy(), [], T0)
    by = {x.label: x.text for x in lines}
    assert "inexact" in by["claude today"] and "inexact" not in by["other today"]  # SID3 is another day


def test_r22_day_checks_are_ascii_only():
    assert not usage._valid_day(WIDE)
    assert usage._valid_day("2026-01-01") == "2026-01-01"
    assert usage._valid_row([WIDE, "claude", SID, 1, 1, 1, 1]) is None


def test_r22_trim_enforces_both_bounds():
    rows = {("9999-12-31", "claude", "sid"): (1, 0, 0, 0), ("0001-01-01", "claude", "old"): (1, 0, 0, 0),
            ("2026-11-30", "claude", "ok"): (1, 0, 0, 0)}
    usage.UsageMeter._trim(rows, 1796000000.0)  # 2026-11-30
    assert list(rows) == [("2026-11-30", "claude", "ok")]


def test_r22_ring_loader_drops_rows_outside_the_window(tmp_path):
    d = tmp_path / "snap"
    d.mkdir(mode=0o700)
    f = d / usage.USAGE_NAME
    f.write_text(json.dumps({"v": 1, "rows": [["9999-12-31", "claude", SID, 1, 1, 1, 1],
                                                ["2020-01-01", "claude", SID, 1, 1, 1, 1],
                                                [DAY0, "claude", SID, 1, 1, 1, 1]]}))
    f.chmod(0o600)
    assert [r[0] for r in read_usage(f, T0).rows] == [DAY0]
    assert len(read_usage(f).rows) == 3  # without a clock only the shape is checked
    m = UsageMeter(f, UsagePolicy())
    m._scan("claude", tmp_path, [], T0)
    assert [r[0] for r in m.data().rows] == [DAY0]


@pytest.mark.parametrize("ts,day", [
    ("2026-11-30T23:30:00-05:00", "2026-12-01"), ("2026-12-01T00:30:00+01:00", "2026-11-30"),
    ("2026-11-30T10:00:00.123456Z", "2026-11-30"), ("2026-11-30T10:00:00+0530", "2026-11-30"),
    ("2026-11-30tgarbage", "FB"), ("2026-11-30 extra", "FB"), ("2026-11-30t10:00:00Z", "FB"),
    ("2026-11-30 10:00:00Z", "FB"), ("2026-11-30T10:00:00Z junk", "FB"), ("2026-11-30T25:00:00Z", "FB"),
    ("2026-11-30T10:00:60Z", "FB"), ("2026-11-30T10:00:00+99:99", "FB"), ("2026-11-30T10:00:00", "FB"),
    ("2026-11-30T10:00:00Z" + " " * 40, "FB"), ("2026-11-30", "FB"),
    (WIDE[:4] + "-11-30T10:00:00Z", "FB"), ("9999-12-31T23:59:59-23:59", "FB"),
])
def test_r23_timestamps_use_a_bounded_grammar_and_utc(ts, day):
    got = usage._parse_line(line(1, ts=ts).encode(), "2026-11-15", ("2026-11-01", "2026-12-02"))[1]
    assert got == ("2026-11-15" if day == "FB" else day)


# -- Daybreak round 3 (#195) -----------------------------------------------------------------
ESC = chr(27)


def test_r31_a_replaced_inexact_file_does_not_leave_its_inflated_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "MAX_KEYS", 1)
    f = put(tmp_path, [line(1000, mid="a"), line(1000, mid="b")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert sess_total(m)[0] == 2000
    f.unlink()
    put(tmp_path, [line(1, mid="z")], mtime=T0 + 50)
    scan(m, tmp_path, now=T0 + 300)
    assert sess_total(m)[0] == 1 and ("claude", SID) not in m.data().capped


def test_r31_an_exact_file_that_is_replaced_keeps_its_rows(tmp_path):
    f = put(tmp_path, [line(50, mid="a")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    f.unlink()
    put(tmp_path, [line(7, mid="z")], mtime=T0 + 9)
    scan(m, tmp_path, now=T0 + 300)
    assert sess_total(m)[0] == 50


def test_r32_the_id_limit_is_a_crit_attention_line_with_no_cap_set():
    d = UsageData(((DAY0, "claude", "s123", (10, 0, 0, 0)),), frozenset({("claude", "s123")}))
    _lines, attn = build_usage(d, UsagePolicy(), [("s123", "a" + ESC + "b"), ("s123", "dup")], T0)
    assert len(attn) == 1 and attn[0].severity == "crit" and attn[0].kind == "usage"
    assert "inexact" in attn[0].text and ESC not in attn[0].text and len(attn[0].text) <= 120
    both = build_usage(d, policy(day=1, sess=1), [("s123", "a")], T0)[1]
    assert sum("id limit" in a.text for a in both) == 1  # not once per day line and session line


def test_r32_it_counts_in_the_attention_cap_and_honors_attention_off():
    from fafo.attention import AttentionPolicy

    d = UsageData(((DAY0, "claude", SID, (10, 0, 0, 0)),), frozenset({("claude", SID)}))
    on = build_views(snap_of(make_session()), T0, helpers=HelperPolicy(attention=AttentionPolicy(max_lines=1)),
                     usage=d)
    assert [a.kind for a in on.attention] == ["usage"]
    off = build_views(snap_of(make_session()), T0,
                      helpers=HelperPolicy(attention=AttentionPolicy(enabled=False)), usage=d)
    assert off.attention == [] and any("inexact" in x.text for x in off.usage)


def test_r33_markers_are_scoped_by_provider():
    d = UsageData(((DAY0, "claude", "same", (1, 0, 0, 0)), (DAY0, "other", "same", (1, 0, 0, 0))),
                  frozenset({("claude", "same")}))
    lines, attn = build_usage(d, UsagePolicy(), [("same", "n")], T0)
    marked = {x.label: "inexact" in x.text for x in lines}
    assert marked["claude today"] and not marked["other today"]
    assert len(attn) == 1 and "claude" in attn[0].text


def test_r33_ring_encodes_pairs_and_reads_the_old_bare_shape(tmp_path):
    d = tmp_path / "snap"
    d.mkdir(mode=0o700)
    f = d / usage.USAGE_NAME
    rows = [[DAY0, "claude", SID, 1, 1, 1, 1], [DAY0, "other", SID2, 1, 1, 1, 1]]
    f.write_text(json.dumps({"v": 1, "rows": rows, "capped": [SID, ["other", SID2], ["bad name", SID],
                                                               ["claude", "nothere"], 5, None, [1, 2]]}))
    f.chmod(0o600)
    assert read_usage(f).capped == {("claude", SID), ("other", SID2)}  # bare id = claude; markers need rows
    enc = json.loads(usage._encode({(DAY0, "other", SID2): (1, 0, 0, 0)}, {("other", SID2)}))
    assert enc["capped"] == [["other", SID2]]


def test_r33_trim_prunes_markers_without_live_rows():
    rows = {("2020-01-01", "claude", "dead"): (1, 0, 0, 0), (DAY0, "claude", "live"): (1, 0, 0, 0)}
    capped = {("claude", "dead"), ("claude", "live"), ("claude", "never")}
    usage.UsageMeter._trim(rows, T0, capped)
    assert capped == {("claude", "live")}


def test_r34_duplicate_ring_rows_collapse_to_one_with_the_larger_values(tmp_path):
    d = tmp_path / "snap"
    d.mkdir(mode=0o700)
    f = d / usage.USAGE_NAME
    f.write_text(json.dumps({"v": 1, "rows": [[DAY0, "claude", SID, 900, 0, 5, 0],
                                                [DAY0, "claude", SID, 1, 7, 0, 0]]}))
    f.chmod(0o600)
    assert read_usage(f).rows == ((DAY0, "claude", SID, (900, 7, 5, 0)),)
    m = UsageMeter(f, UsagePolicy())
    m._scan("claude", tmp_path, [], T0)
    assert sess_total(m)[0] == 900
    lines, _ = build_usage(read_usage(f), UsagePolicy(), [(SID, "a")], T0)
    assert "907 tok" in lines[0].text  # fieldwise larger: not the 913 a sum would give


# -- Copilot: only assistant records count (#195) --------------------------------------------
def rec(rtype="assistant", role="assistant", usage_obj=None, drop_role=False):
    msg = {"id": "m1", "usage": usage_obj or {"input_tokens": 9, "output_tokens": 1}}
    if not drop_role:
        msg["role"] = role
    doc = {"timestamp": "2023-11-14T10:00:00Z", "message": msg}
    if rtype is not None:
        doc["type"] = rtype
    return json.dumps(doc).encode()


def test_only_assistant_records_count():
    assert usage._parse_line(rec(), DAY0)[2] == (9, 1, 0, 0)
    assert usage._parse_line(rec(drop_role=True), DAY0)[2] == (9, 1, 0, 0)  # no role key: type decides
    for raw in (rec("user"), rec("system"), rec("event"), rec(None), rec("assistant", "user"),
                rec("user", "assistant"), rec("assistant", "tool"), rec("assistant", None),
                rec("assistant", ["assistant"]), rec("assistant", 5), rec(["assistant"]),
                rec(5), rec(True), rec("ASSISTANT"), rec("assistant", "Assistant")):
        assert usage._parse_line(raw, DAY0) is None, raw


def test_non_assistant_lines_do_not_inflate_totals(tmp_path):
    user = json.dumps({"type": "user", "message": {"role": "user", "id": "u1",
                                                    "usage": {"input_tokens": 10**6}}})
    event = json.dumps({"type": "event", "message": {"id": "e1", "usage": {"output_tokens": 10**6}}})
    odd = json.dumps({"type": "assistant", "message": {"role": 7, "id": "o1", "usage": {"input_tokens": 10**6}}})
    put(tmp_path, [user, event, odd, line(3, 4, mid="real")])
    m = meter(tmp_path)
    scan(m, tmp_path)
    assert sess_total(m) == (3, 4, 0, 0)
