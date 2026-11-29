"""`fafo events`: the pure diff, the rate cap, and the loop, all with a fake clock and no sleeps."""

from __future__ import annotations

import argparse
import io
import os
import stat

import pytest

from fafo import cli
from fafo.model import SNAPSHOT_VERSION, Session, Snapshot, SourceHealth, Stamped
from fafo.render import events as ev

NOW = 1_000_000.0
ESC = chr(27)


def sess(sid, agent="claude", activity="active"):
    return Session(
        pid=1, agent=agent, session_id=sid, project=Stamped("proj", NOW), project_rule="cwd",
        task="", state="busy", branch="main", worktree="/w", started=NOW - 60, cpu=1.0, rss=1,
        activity=activity,
    )


def snap(*, sessions=(), health=None, quota=None):
    return Snapshot(
        version=SNAPSHOT_VERSION, taken=NOW, host={}, sessions=list(sessions), procs=[],
        llms=[], runners=[], quota=dict(quota or {}),
        health=[SourceHealth(n, s, NOW, "") for n, s in (health or {}).items()],
    )


def state(*, sessions=(), health=None, quota=None):
    return ev.State(
        sessions={k: (a, act) for k, a, act in sessions},
        health=dict(health or {}),
        quota=dict(quota or {}),
    )


class FakeClock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


class FakeSleep:
    """Records each requested pause and advances the fake clock by it."""

    def __init__(self, clock=None):
        self.calls = []
        self.clock = clock

    def __call__(self, seconds):
        self.calls.append(seconds)
        if self.clock is not None:
            self.clock.t += seconds


# -- pure diff -------------------------------------------------------------------------------


def test_diff_first_snapshot_is_silent_baseline():
    cur = state(sessions=[("s1", "claude", "active")], health={"codex": "down"},
                quota={"5h": 90.0})
    d = ev.diff(None, cur)
    assert d.events == []
    assert d.overflow == 0


def test_diff_unchanged_state_is_silent():
    s = state(sessions=[("s1", "claude", "active")], health={"codex": "ok"}, quota={"5h": 10.0})
    assert ev.diff(s, s).events == []


def test_diff_session_appears():
    prev = state(sessions=[("s1", "claude", "active")])
    cur = state(sessions=[("s1", "claude", "active"), ("s2", "claude", "active")])
    d = ev.diff(prev, cur)
    assert [(e.kind, e.subject) for e in d.events] == [("appeared", "claude")]


def test_diff_session_goes_idle_only_from_active():
    prev = state(sessions=[("s1", "claude", "active")])
    cur = state(sessions=[("s1", "claude", "idle")])
    assert [e.kind for e in ev.diff(prev, cur).events] == ["idle"]


def test_diff_idle_stays_idle_is_silent():
    prev = state(sessions=[("s1", "claude", "idle")])
    cur = state(sessions=[("s1", "claude", "idle")])
    assert ev.diff(prev, cur).events == []


def test_diff_source_down_and_recovered():
    down = ev.diff(state(health={"codex": "ok"}), state(health={"codex": "down"}))
    assert [(e.kind, e.subject) for e in down.events] == [("down", "codex")]
    back = ev.diff(state(health={"codex": "down"}), state(health={"codex": "ok"}))
    assert [(e.kind, e.subject) for e in back.events] == [("recovered", "codex")]


def test_diff_source_still_down_is_silent_and_stale_is_not_an_event():
    still = ev.diff(state(health={"codex": "down"}), state(health={"codex": "down"}))
    assert still.events == []
    stale = ev.diff(state(health={"codex": "ok"}), state(health={"codex": "stale"}))
    assert stale.events == []


def test_diff_quota_threshold_crossed_upward_only():
    up = ev.diff(state(quota={"5h": 55.0}), state(quota={"5h": 61.0}))
    assert [(e.kind, e.subject, e.limit) for e in up.events] == [("quota", "5h", 60.0)]
    # a jump over both thresholds is one event, at the highest crossed
    jump = ev.diff(state(quota={"5h": 50.0}), state(quota={"5h": 90.0}))
    assert [e.limit for e in jump.events] == [85.0]
    # falling back, or moving inside a band, is silent
    assert ev.diff(state(quota={"5h": 70.0}), state(quota={"5h": 40.0})).events == []
    assert ev.diff(state(quota={"5h": 61.0}), state(quota={"5h": 62.0})).events == []


def test_diff_negative_quota_values_and_bool_are_not_numbers():
    s = snap(quota={"a": True, "b": "61", "c": float("nan"), "d": 61.0})
    assert set(ev.state_of(s).quota) == {"d"}


def test_diff_bounded_overflow_counts_the_rest():
    prev = state(sessions=[])
    cur = state(sessions=[(f"s{i}", "claude", "active") for i in range(300)])
    d = ev.diff(prev, cur)
    assert len(d.events) == 64
    assert d.overflow == 300 - 64


def test_state_of_snapshot_collects_keys():
    s = snap(sessions=[sess("s1", "claude", "idle")], health={"codex": "down"}, quota={"5h": 1.0})
    st = ev.state_of(s)
    assert st.sessions == {"claude:s1": ("claude", "idle")}
    assert st.health == {"codex": "down"}
    assert st.quota == {"5h": 1.0}


def test_quota_nested_window_crossing_is_reported():
    """The collector writes provider -> window -> value; a window crossing 60 must show."""
    prev = ev.state_of(snap(quota={"claude": {"5h": 55}}))
    cur = ev.state_of(snap(quota={"claude": {"5h": 61}}))
    assert [(e.kind, e.subject, e.limit) for e in ev.diff(prev, cur).events] == [
        ("quota", "claude/5h", 60.0)
    ]


def test_state_of_nested_quota_keeps_numbers_only():
    s = snap(quota={"claude": {"5h": 41, "wk": "x", "t": True, "n": float("inf")}})
    assert ev.state_of(s).quota == {"claude/5h": 41.0}


def test_nested_quota_under_threshold_is_silent():
    prev = ev.state_of(snap(quota={"claude": {"5h": 10}}))
    cur = ev.state_of(snap(quota={"claude": {"5h": 40}}))
    assert ev.diff(prev, cur).events == []


def test_source_recovers_only_when_ok():
    """down -> stale and down -> absent are not recoveries; down -> ok is."""
    for to in ("stale", "absent"):
        d = ev.diff(state(health={"codex": "down"}), state(health={"codex": to}))
        assert d.events == [], to
    stale_then_ok = ev.diff(state(health={"codex": "stale"}), state(health={"codex": "ok"}))
    assert stale_then_ok.events == []  # never went down: not a recovery


def test_recovery_after_a_stale_gap_is_still_reported(tmp_path):
    """down -> stale -> ok is one recovery, reported once, when the source is back to ok."""
    out = io.StringIO()
    clock = FakeClock()
    seq = [snap(health={"codex": "ok"}), snap(health={"codex": "down"}),
           snap(health={"codex": "stale"}), snap(health={"codex": "ok"})]
    ev.run(tmp_path / "snap.json", interval=1.0, clock=clock, sleep=FakeSleep(clock), out=out,
           ticks=len(seq), reader=Reader(seq))
    lines = out.getvalue().splitlines()
    assert [line.split(" ", 1)[1] for line in lines] == [
        "source down: codex", "source recovered: codex"]


def test_stale_gap_without_down_prints_nothing(tmp_path):
    out = io.StringIO()
    clock = FakeClock()
    seq = [snap(health={"codex": "ok"}), snap(health={"codex": "stale"}),
           snap(health={"codex": "ok"})]
    ev.run(tmp_path / "snap.json", interval=1.0, clock=clock, sleep=FakeSleep(clock), out=out,
           ticks=len(seq), reader=Reader(seq))
    assert out.getvalue() == ""


# -- rate cap --------------------------------------------------------------------------------


def test_rate_cap_hard_limit_per_window_under_a_burst():
    cap = ev.RateCap(max_lines=6, window=60.0)
    clock = FakeClock(0.0)
    accepted = []
    for _ in range(1000):
        if cap.offer(clock()):
            accepted.append(clock())
        clock.t += 0.05
    assert len(accepted) == 6


def test_rate_cap_never_exceeds_limit_in_any_window_over_a_long_run():
    cap = ev.RateCap(max_lines=6, window=60.0)
    clock = FakeClock(0.0)
    accepted = []
    for _ in range(3600):  # one offer per second for an hour
        if cap.offer(clock()):
            accepted.append(clock())
        clock.t += 1.0
    assert accepted, "something must get through"
    for t in accepted:
        assert sum(1 for u in accepted if t - 60.0 < u <= t) <= 6


def test_rate_cap_reopens_after_the_window():
    cap = ev.RateCap(max_lines=2, window=60.0)
    assert cap.offer(0.0) and cap.offer(1.0)
    assert not cap.offer(2.0)  # negative case: the cap bites
    assert cap.offer(60.0)


def test_rate_cap_clock_going_back_stays_closed():
    cap = ev.RateCap(max_lines=1, window=60.0)
    assert cap.offer(100.0)
    assert not cap.offer(50.0)


# -- loop ------------------------------------------------------------------------------------


class Reader:
    """Serves a list of states as snapshots, repeating the last one."""

    def __init__(self, snaps):
        self.snaps = list(snaps)
        self.calls = 0

    def __call__(self, path):
        self.calls += 1
        return self.snaps[min(self.calls - 1, len(self.snaps) - 1)]


def test_run_is_silent_when_nothing_changes(tmp_path):
    out = io.StringIO()
    clock = FakeClock()
    sleep = FakeSleep(clock)
    same = snap(sessions=[sess("s1", activity="active")], health={"codex": "ok"})
    rc = ev.run(tmp_path / "snap.json", interval=5.0, clock=clock, sleep=sleep, out=out,
                ticks=5, reader=Reader([same]))
    assert rc == 0
    assert out.getvalue() == ""
    assert sleep.calls == [5.0] * 5


def test_run_prints_one_line_per_change_and_scrubs_text(tmp_path):
    clock = FakeClock()
    sleep = FakeSleep(clock)
    out = io.StringIO()
    before = snap(health={"codex": "ok"}, quota={"5h": 10.0})
    after = snap(health={"codex": "down"}, quota={f"5h{ESC}[31m\n": 70.0})
    rc = ev.run(tmp_path / "snap.json", interval=2.0, clock=clock, sleep=sleep, out=out,
                ticks=2, reader=Reader([before, after]))
    lines = out.getvalue().splitlines()
    assert rc == 0
    assert len(lines) == 2
    assert "source down: codex" in lines[0]
    assert "quota" in lines[1] and "crossed 60%" in lines[1]
    assert ESC not in out.getvalue()
    assert "\n" not in lines[1]


def test_run_uses_the_bounded_rate_cap(tmp_path):
    clock = FakeClock()
    sleep = FakeSleep(clock)
    out = io.StringIO()
    flip = [snap(health={"codex": "ok"}), snap(health={"codex": "down"}),
            snap(health={"codex": "ok"})] * 40
    ev.run(tmp_path / "snap.json", interval=1.0, clock=clock, sleep=sleep, out=out,
           ticks=len(flip), reader=Reader(flip))
    # 119 changes at one per second: 6 lines in the first minute, 6 more once the window reopens
    assert len(out.getvalue().splitlines()) == 12


def test_run_sleeps_a_bounded_interval_between_reads(tmp_path):
    clock = FakeClock()
    sleep = FakeSleep(clock)
    ev.run(tmp_path / "snap.json", interval=7.5, clock=clock, sleep=sleep, out=io.StringIO(),
           ticks=3, reader=Reader([snap()]))
    assert sleep.calls == [7.5, 7.5, 7.5]


def test_run_refuses_an_unreadable_snapshot_without_output(tmp_path):
    """A snapshot the reader refuses (owner, mode or size) yields no event and no crash."""
    clock = FakeClock()
    sleep = FakeSleep(clock)
    out = io.StringIO()
    rc = ev.run(tmp_path / "snap.json", interval=1.0, clock=clock, sleep=sleep, out=out,
                ticks=3, reader=Reader([None, None, None]))
    assert rc == 0
    assert out.getvalue() == ""


def test_run_default_reader_goes_through_read_snapshot_owner_and_mode(tmp_path):
    """Negative guard: a group-readable file is refused by store.read_snapshot, so no output."""
    path = tmp_path / "snap.json"
    path.write_text('{"version": 2}')
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
    clock = FakeClock()
    out = io.StringIO()
    rc = ev.run(path, interval=1.0, clock=clock, sleep=FakeSleep(clock), out=out, ticks=2)
    assert rc == 0
    assert out.getvalue() == ""


def test_run_broken_pipe_exits_clean_and_stops(tmp_path):
    class Broken:
        def write(self, _text):
            raise BrokenPipeError

        def flush(self):
            raise BrokenPipeError

    clock = FakeClock()
    sleep = FakeSleep(clock)
    before = snap(health={"codex": "ok"})
    after = snap(health={"codex": "down"})
    rc = ev.run(tmp_path / "snap.json", interval=1.0, clock=clock, sleep=sleep, out=Broken(),
                ticks=10, reader=Reader([before, after]))
    assert rc == 0
    assert len(sleep.calls) <= 1


def test_run_keyboard_interrupt_exits_clean(tmp_path):
    clock = FakeClock()

    def interrupted(_seconds):
        raise KeyboardInterrupt

    rc = ev.run(tmp_path / "snap.json", interval=1.0, clock=clock, sleep=interrupted,
                out=io.StringIO(), reader=Reader([snap()]))
    assert rc == 0


# -- arguments and help ----------------------------------------------------------------------


@pytest.mark.parametrize("text", ["1", "5", "300", "2.5"])
def test_interval_arg_accepts_the_bounded_range(text):
    assert 1.0 <= ev.interval_arg(text) <= 300.0


@pytest.mark.parametrize("text", ["0", "0.5", "301", "-1", "nan", "inf", "soon"])
def test_interval_arg_refuses_out_of_range(text):
    with pytest.raises(argparse.ArgumentTypeError):
        ev.interval_arg(text)


def test_cli_help_lists_events(capsys):
    with pytest.raises(SystemExit) as top:
        cli.main(["--help"])
    assert top.value.code == 0
    assert "events" in capsys.readouterr().out
    with pytest.raises(SystemExit) as sub:
        cli.main(["events", "--help"])
    assert sub.value.code == 0
    text = capsys.readouterr().out
    assert "--interval" in text
    assert "--snapshot" in text
