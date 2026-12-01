"""Codex token totals in the usage ring (#228, feeds #195): counts only, only ever rising."""

import json
import logging
import os
from pathlib import Path

import pytest
from test_sources_codex_sessions import FULL, make

from fafo import usage
from fafo.collector import Collector
from fafo.config import Config, SourceCfg
from fafo.model import Session, Snapshot, Stamped
from fafo.render.view import build_views
from fafo.source import SourceResult
from fafo.sources.codex_sessions import RolloutReader
from fafo.usage import UsageMeter, UsagePolicy

SID = "0199aaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SID2 = "0199aaaa-bbbb-cccc-dddd-ffffffffffff"
T0 = 1_700_000_000.0  # 2023-11-14 UTC
DAY0, DAY1 = "2023-11-14", "2023-11-15"
DAY1_START = 1_700_006_400.0  # 2023-11-15T00:00:00Z


def meter(tmp_path: Path, **kw) -> UsageMeter:
    return UsageMeter(tmp_path / "snap" / usage.USAGE_NAME, UsagePolicy(**kw))


def rows(m, sid=SID):
    return {d: t for d, p, s, t in m.data().rows if p == "codex" and s == sid}


def test_first_sight_is_a_baseline_not_a_day_of_usage(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (800, 300, 200, 0))], T0)
    assert rows(m) == {}  # a lifetime total seen for the first time is not today's usage


def test_only_the_rise_after_first_sight_is_counted(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (800, 300, 200, 0))], T0)
    m.record("codex", [(SID, (1000, 350, 250, 0))], T0 + 5)
    assert rows(m) == {DAY0: (200, 50, 50, 0)}


def test_a_total_that_goes_down_never_lowers_the_row(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (800, 300, 200, 0))], T0)
    m.record("codex", [(SID, (1000, 400, 200, 0))], T0 + 5)
    m.record("codex", [(SID, (10, 5, 0, 0))], T0 + 10)
    assert rows(m) == {DAY0: (200, 100, 0, 0)}


def test_running_total_is_not_counted_twice_across_days(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (1000, 100, 0, 0))], T0)
    m.record("codex", [(SID, (1200, 150, 0, 0))], T0 + 5)
    m.record("codex", [(SID, (1500, 400, 0, 0))], T0 + 86400)
    assert rows(m) == {DAY0: (200, 50, 0, 0), DAY1: (300, 250, 0, 0)}


def test_a_dip_does_not_lower_the_base_of_the_next_day(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (1000, 0, 0, 0))], T0)
    m.record("codex", [(SID, (10, 0, 0, 0))], T0 + 5)
    m.record("codex", [(SID, (1500, 0, 0, 0))], T0 + 86400)
    assert rows(m)[DAY1] == (500, 0, 0, 0)


def test_row_survives_a_restart_and_does_not_shrink(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (800, 300, 200, 0))], T0)
    m.record("codex", [(SID, (900, 350, 200, 0))], T0 + 5)
    m._flush(m._rows, T0)
    again = meter(tmp_path)
    again.record("codex", [(SID, (700, 100, 0, 0))], T0 + 20)  # a new baseline after the restart
    assert rows(again) == {DAY0: (100, 50, 0, 0)}


def test_a_restart_does_not_count_the_whole_total_again(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (800, 300, 200, 0))], T0)
    m.record("codex", [(SID, (900, 350, 200, 0))], T0 + 5)
    m._flush(m._rows, T0)
    again = meter(tmp_path)
    again.record("codex", [(SID, (900, 350, 200, 0))], T0 + 20)
    again.record("codex", [(SID, (950, 360, 200, 0))], T0 + 25)
    assert rows(again) == {DAY0: (150, 60, 0, 0)}  # the earlier row stays and the new rise (50, 10) adds to it


def test_a_restart_adds_the_new_rise_to_the_earlier_one(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (800, 300, 200, 0))], T0)
    m.record("codex", [(SID, (900, 350, 200, 0))], T0 + 5)  # rise (100, 50) before the restart
    m._flush(m._rows, T0)
    again = meter(tmp_path)
    again.record("codex", [(SID, (900, 350, 200, 0))], T0 + 20)  # baseline after the restart
    again.record("codex", [(SID, (1100, 450, 200, 0))], T0 + 25)  # rise (200, 100) after it
    assert rows(again) == {DAY0: (300, 150, 0, 0)}  # the two segments add up, they do not max
    again._flush(again._rows, T0 + 30)
    third = meter(tmp_path)  # and a second restart keeps adding
    third.record("codex", [(SID, (1100, 450, 200, 0))], T0 + 40)
    third.record("codex", [(SID, (1150, 460, 200, 0))], T0 + 45)
    assert rows(third) == {DAY0: (350, 160, 0, 0)}


def test_a_restart_sum_is_bounded(tmp_path):
    m = meter(tmp_path)
    big = usage.MAX_TOKENS
    m.record("codex", [(SID, (0, 0, 0, 0))], T0)
    m.record("codex", [(SID, (big, 0, 0, 0))], T0 + 5)
    m._flush(m._rows, T0)
    again = meter(tmp_path)
    again.record("codex", [(SID, (0, 0, 0, 0))], T0 + 20)
    again.record("codex", [(SID, (big, 0, 0, 0))], T0 + 25)
    assert rows(again)[DAY0][0] == big  # the total already accounted is not added twice


@pytest.mark.parametrize(
    "sid, tok",
    [("not an id", (1, 1, 1, 1)), (SID, (True, 0, 0, 0)), (SID, (-1, 0, 0, 0)), (SID, (10**30, 0, 0, 0)),
     (SID, ("5", 0, 0, 0)), (SID, (1, 2, 3)), (SID, None), (7, (1, 1, 1, 1)), ("", (1, 1, 1, 1))],
)
def test_hostile_totals_are_read_as_nothing(tmp_path, sid, tok):
    m = meter(tmp_path)
    m.record("codex", [(sid, tok)], T0)
    assert m.data().rows == ()


def test_record_never_raises_on_hostile_input(tmp_path):
    m = meter(tmp_path)
    m.record("codex", 5, T0)  # not iterable
    m.record("codex", [object()], T0)
    m.record("bad provider!", [(SID, (1, 1, 1, 1))], T0)
    m.record("codex", [(SID, (1, 1, 1, 1))], float("nan"))
    assert m.data().rows == ()


def test_disabled_policy_records_nothing(tmp_path):
    m = meter(tmp_path, enabled=False)
    m.record("codex", [(SID, (1, 1, 1, 1))], T0)
    assert m.data().rows == ()


def test_session_count_is_bounded(tmp_path):
    m = meter(tmp_path)
    many = [(f"0199aaaa-bbbb-cccc-dddd-{n:012d}", (1, 1, 0, 0)) for n in range(usage.MAX_SESSIONS + 30)]
    m.record("codex", many, T0)
    m.record("codex", [(sid, (5, 5, 0, 0)) for sid, _t in many], T0 + 1)
    assert len(m.data().rows) == usage.MAX_SESSIONS


def test_ring_file_holds_counts_only(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (800, 300, 200, 0))], T0)
    m.record("codex", [(SID, (900, 300, 200, 0))], T0 + 1)
    m._flush(m._rows, T0)
    text = (tmp_path / "snap" / usage.USAGE_NAME).read_text()
    assert "codex" in text and SID in text and "/" not in text.replace("\\/", "")


# -- the collector feeds the meter ---------------------------------------------------------


class Totals:
    name = "codex_sessions"

    def __init__(self, totals=None, boom=False):
        self._totals = totals if totals is not None else [(SID, (800, 300, 200, 0))]
        self._boom = boom

    def collect(self, ctx):
        return SourceResult()

    def usage_totals(self, now):
        if self._boom:
            raise RuntimeError("no")
        return self._totals


def collector(tmp_path, src):
    cfg = Config(
        sources={src.name: SourceCfg()}, aliases={}, snapshot_path=tmp_path / "snap" / "snapshot.json",
        show_args=set(),
    )
    return Collector(cfg, [src], cfg.snapshot_path, clock=lambda: T0)


def test_collector_records_codex_totals(tmp_path):
    src = Totals()
    col = collector(tmp_path, src)
    col._record_usage(Snapshot(version=2, taken=T0, host={}))
    src._totals = [(SID, (900, 350, 200, 0))]
    col._record_usage(Snapshot(version=2, taken=T0, host={}))
    assert rows(col._usage) == {DAY0: (100, 50, 0, 0)}


def test_collector_hands_its_clock_to_the_totals_call(tmp_path):
    seen = []

    class Clocked(Totals):
        def usage_totals(self, now):
            seen.append(now)
            return []

    col = collector(tmp_path, Clocked())
    col._record_usage(Snapshot(version=2, taken=T0, host={}))
    assert seen == [T0]


def test_collector_reads_its_clock_once_across_midnight(tmp_path):
    """The rollouts are chosen and the rise is dated with one clock read (R4-2): a clock that
    crosses UTC midnight between two reads must not date the rise to a day the totals were not
    chosen for."""
    late, early = DAY1_START - 1.0, DAY1_START + 1.0
    ticks = iter([late, early, early, early])
    seen = []

    class Clocked(Totals):
        def usage_totals(self, now):
            seen.append(now)
            return self._totals

    src = Clocked()
    cfg = Config(
        sources={src.name: SourceCfg()}, aliases={}, snapshot_path=tmp_path / "snap" / "snapshot.json",
        show_args=set(),
    )
    col = Collector(cfg, [src], cfg.snapshot_path, clock=lambda: next(ticks))
    col._usage.record("codex", [(SID, (800, 300, 200, 0))], late)  # baseline, day 0
    src._totals = [(SID, (900, 350, 200, 0))]
    col._record_usage(Snapshot(version=2, taken=late, host={}))
    assert seen == [late]
    assert rows(col._usage) == {DAY0: (100, 50, 0, 0)}  # not dated to the day after


def test_collector_survives_a_broken_totals_call(tmp_path, caplog):
    col = collector(tmp_path, Totals(boom=True))
    with caplog.at_level(logging.WARNING):
        col._record_usage(Snapshot(version=2, taken=T0, host={}))
    assert col._usage.data().rows == ()


def test_collector_without_the_source_records_nothing(tmp_path):
    class Other(Totals):
        name = "other"

    col = collector(tmp_path, Other())
    col._record_usage(Snapshot(version=2, taken=T0, host={}))
    assert col._usage.data().rows == ()


def test_codex_session_gets_a_usage_line_and_the_day_total(tmp_path):
    s = Session(pid=5, agent="codex", session_id=SID, project=Stamped("widgets", T0),
                project_rule="cwd-git", task="codex", state="idle", branch="", worktree="",
                started=T0 - 60, cpu=0.0, rss=1, name="codex-0199aaaa", address=SID)
    snap = Snapshot(version=2, taken=T0, host={}, sessions=[s])
    m = meter(tmp_path)
    m.record("codex", [(SID, (800, 300, 200, 0))], T0)
    m.record("codex", [(SID, (900, 300, 200, 0))], T0 + 1)
    v = build_views(snap, T0, usage=m.data())
    labels = [u.label for u in v.usage]
    assert "codex today" in labels and any(label.startswith("session codex-0199") for label in labels)
    assert os.path  # keep the import used


def test_a_stale_rollout_adds_no_row_for_today(tmp_path):
    """A 60 day old rollout with a large lifetime total: no usage today (the reader leaves it out,
    and a first sight is only a baseline anyway)."""
    home = tmp_path / "home"
    make(home, FULL, mtime=T0 - 60 * 86400)
    rd = RolloutReader(home)
    rd.refresh(T0)
    assert rd.usage_totals(T0) == []
    m = meter(tmp_path)
    m.record("codex", rd.usage_totals(T0), T0)
    assert m.data().rows == ()


def test_a_lower_baseline_after_a_restart_and_a_return_to_the_old_total_adds_nothing(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (0, 0, 0, 0))], T0)
    m.record("codex", [(SID, (100, 0, 0, 0))], T0 + 5)  # row 100, total accounted so far 100
    m.record("codex", [(SID, (900, 0, 0, 0))], T0 + 6)  # and on to 900: row 900
    m._flush(m._rows, T0)
    again = meter(tmp_path)
    again.record("codex", [(SID, (100, 0, 0, 0))], T0 + 20)  # an older duplicate rollout seen first
    again.record("codex", [(SID, (900, 0, 0, 0))], T0 + 25)  # back to the total already accounted
    assert rows(again) == {DAY0: (900, 0, 0, 0)}  # no tokens were spent in between
    again.record("codex", [(SID, (950, 0, 0, 0))], T0 + 30)  # genuine growth above the old total
    assert rows(again) == {DAY0: (950, 0, 0, 0)}


def test_the_high_water_survives_the_ring_file_and_is_bounded(tmp_path):
    m = meter(tmp_path)
    m.record("codex", [(SID, (800, 0, 0, 0))], T0)
    m.record("codex", [(SID, (900, 0, 0, 0))], T0 + 5)
    m._flush(m._rows, T0)
    ring = usage.read_usage(tmp_path / "snap" / usage.USAGE_NAME, T0)
    assert ring.high == (("codex", SID, (900, 0, 0, 0)),)
    path = tmp_path / "snap" / usage.USAGE_NAME
    doc = json.loads(path.read_bytes())
    doc["high"] = [["codex", SID, -1, 0, 0, 0], ["codex", "bad id", 1, 0, 0, 0], "x", ["codex", SID, 1.5, 0, 0, 0]]
    path.write_bytes(json.dumps(doc).encode())
    assert usage.read_usage(path, T0).high == ()  # a damaged entry is dropped, never believed
