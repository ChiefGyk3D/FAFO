"""NEEDS ATTENTION zombie and dead-looking lines (#219). Synthetic data only."""

from __future__ import annotations

import psutil
import pytest
from claude_helpers import FakeErr, FakeProc

from fafo.attention import AttentionPolicy, compute_attention
from fafo.config import ConfigError, load_config
from fafo.model import SNAPSHOT_VERSION, Proc, Session, Snapshot, Stamped
from fafo.render.table import format_table
from fafo.render.view import build_views
from fafo.store import read_snapshot, write_snapshot

NOW = 1_000_000.0
MIN = 60.0
MB = 1024 * 1024


def sess(pid, name="src-8f", task="Bash: ls", state="busy", activity="active"):
    return Session(
        pid=pid, agent="claude", session_id=f"sid-{pid}", project=Stamped("proj", NOW),
        project_rule="adapter", task=task, state=state, branch="main", worktree="/w",
        started=NOW - 5 * 3600, cpu=1.0, rss=100 * MB, name=name, address=f"sid-{pid}",
        activity=activity,
        issue="#1",  # linked, so the no-issue rule (#192) stays out of these tests
    )


def proc(pid, cmd="python x.py", cpu=1.0, up=600.0, ppid=1, owner=None, zombie=False):
    return Proc(pid, ppid, owner, "other", cmd, cpu, 5 * MB, NOW - up, zombie=zombie)


def snap(**kw):
    return Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, **kw)


def run(s, **pol):
    return compute_attention(s, NOW, AttentionPolicy(**pol))


def of(items, kind):
    return [i for i in items if i.kind == kind]


# -- zombies --------------------------------------------------------------------------------


def test_zombies_one_line_per_owner_with_count_and_oldest():
    s = snap(
        sessions=[sess(10), sess(11, name="src-aa")],
        procs=[
            proc(100, "", up=2 * 3600 + 10 * MIN, owner=10, zombie=True),
            proc(101, "", up=600, owner=10, zombie=True),
            proc(102, "", up=60, owner=10, zombie=True),
            proc(103, "", up=900, owner=11, zombie=True),
            proc(104, "python", up=99999, owner=10),  # alive: not counted
        ],
    )
    z = of(run(s), "zombie")
    texts = sorted(i.text for i in z)
    assert len(z) == 2
    assert any(t.startswith("zombie 3 procs under src-8f, oldest 2h10m") for t in texts)
    assert any(t.startswith("zombie 1 proc under src-aa, oldest 15m") for t in texts)
    assert all("reason z-state" in t for t in texts)


def test_unowned_zombies_group_together_and_unknown_owner_names_the_pid():
    s = snap(
        sessions=[],
        procs=[proc(1, "", owner=None, zombie=True), proc(2, "", owner=None, zombie=True),
               proc(3, "", owner=777, zombie=True)],
    )
    texts = sorted(i.text for i in of(run(s), "zombie"))
    assert any("zombie 2 procs unowned" in t for t in texts)
    assert any("zombie 1 proc under pid 777" in t for t in texts)


def test_zombie_not_listed_twice_when_runaway_flags_it():
    s = snap(procs=[proc(5, "", cpu=99.0, zombie=True)])
    items = run(s)
    assert [i.kind for i in items] == ["runaway"]


def test_hostile_values_never_raise():
    big = 10**400
    s = snap(
        sessions=[sess(10, name="x\x1b[31m" + "y" * 500, task="t (" + "9" * 500 + "m ago)")],
        procs=[
            Proc(1, 1, 10, "a", "c", float("nan"), 1, float("inf"), zombie=True),
            Proc(2, 1, 10, "a", "c", big, 1, big, zombie=True),
            Proc(3, 1, 10, "a", "c", float("inf"), 1, -big, zombie=True),
            Proc(4, 1, big, "a", "c", 100.0, 1, 0.0, zombie=True),
            Proc(5, 1, 10, "a", "c", 60.0, 1, 0.0),
        ],
    )
    for i in run(s) + run(s, dead_minutes=1.0):
        assert "\x1b" not in i.text and len(i.text) < 400


# -- looks alive, is not ---------------------------------------------------------------------


def idle_sess(pid=10, minutes=75):
    return sess(pid, task=f"Bash: make ({minutes}m ago)")


def test_dead_looking_process_flagged_with_reason_and_ages():
    s = snap(sessions=[idle_sess()], procs=[proc(7, "python spin.py", cpu=60.0, up=2 * 3600, owner=10)])
    d = of(run(s), "dead")
    assert len(d) == 1
    t = d[0].text
    assert "python pid 7" in t and "cpu 60%" in t and "src-8f" in t and "75m" in t
    assert "reason cpu-no-tool-calls" in t


@pytest.mark.parametrize("label", [
    "Bash: ls",  # recent tool call: no age suffix
    "Bash: make (30m ago)",  # active inside the window
    "",  # no activity data at all
    "prompt text without suffix",
])
def test_not_flagged_when_session_shows_recent_or_no_activity(label):
    s = snap(sessions=[sess(10, task=label)], procs=[proc(7, cpu=90.0, up=7200, owner=10)])
    assert of(run(s), "dead") == []


def test_not_flagged_when_process_too_young_or_cpu_low_or_unowned():
    sessions = [idle_sess()]
    procs = [
        proc(7, cpu=90.0, up=30 * MIN, owner=10),  # young
        proc(8, cpu=10.0, up=7200, owner=10),  # low cpu
        proc(9, cpu=90.0, up=7200, owner=None),  # no owner: no data
        proc(12, cpu=90.0, up=7200, owner=999),  # owner not in snapshot
    ]
    assert of(run(snap(sessions=sessions, procs=procs)), "dead") == []


def test_capped_age_label_counts_as_at_least_99_minutes():
    s = snap(sessions=[sess(10, task="Bash: x (>99m ago)")],
             procs=[proc(7, cpu=90.0, up=7200, owner=10)])
    assert len(of(run(s, cpu_pct=100.0, dead_minutes=99.0), "dead")) == 1


def test_thresholds_are_tunable():
    s = snap(sessions=[idle_sess(minutes=10)], procs=[proc(7, cpu=40.0, up=1200, owner=10)])
    assert of(run(s), "dead") == []
    assert len(of(run(s, dead_minutes=5.0, dead_cpu_pct=30.0), "dead")) == 1


def test_one_line_per_process_runaway_and_orphan_win():
    s = snap(
        sessions=[idle_sess()],
        procs=[
            proc(7, "python hot.py", cpu=95.0, up=7200, owner=10),  # runaway (>=85)
            proc(20, "bash", cpu=60.0, up=7200, owner=10),  # orphan shell
            proc(21, "sleep <arg>", cpu=0.0, up=7200, ppid=20, owner=10),
            proc(8, "python warm.py", cpu=60.0, up=7200, owner=10),  # only dead-looking
        ],
    )
    items = run(s)
    assert sorted(i.kind for i in items) == ["dead", "orphan", "runaway"]
    assert "pid 8" in of(items, "dead")[0].text


def test_existing_runaway_unchanged_without_new_rules():
    s = snap(procs=[proc(7, "python hot.py", cpu=95.0)])
    assert [i.kind for i in run(s)] == ["runaway"]


# -- config ----------------------------------------------------------------------------------


def write(tmp_path, text):
    p = tmp_path / "c.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_config_defaults_and_values(tmp_path):
    a = load_config(None).attention
    assert (a.dead_minutes, a.dead_cpu_pct) == (60.0, 50.0)
    a = load_config(write(tmp_path, "[attention]\ndead_minutes = 20\ndead_cpu_pct = 70\n")).attention
    assert (a.dead_minutes, a.dead_cpu_pct) == (20.0, 70.0)


@pytest.mark.parametrize("body", [
    "dead_minutes = 0", "dead_minutes = 100", "dead_minutes = true", "dead_minutes = \"x\"",
    "dead_cpu_pct = 0", "dead_cpu_pct = 101", "dead_cpu_pct = true",
])
def test_config_rejects_bad_dead_values(tmp_path, body):
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, f"[attention]\n{body}\n"))


# -- store: additive field -------------------------------------------------------------------


def test_zombie_roundtrips_and_false_is_left_out_of_the_file(tmp_path):
    s = snap(procs=[proc(1, "", zombie=True), proc(2, "x")])
    path = tmp_path / "s.json"
    write_snapshot(path, s)
    raw = path.read_text()
    assert raw.count('"zombie"') == 1  # only the row that is a zombie carries the key
    back = read_snapshot(path)
    assert [p.zombie for p in back.procs] == [True, False]


def test_old_snapshot_without_zombie_key_reads_false(tmp_path):
    import json
    import os

    path = tmp_path / "s.json"
    write_snapshot(path, snap(procs=[proc(2, "x", zombie=True)]))
    doc = json.loads(path.read_text())
    del doc["procs"][0]["zombie"]  # what an older writer produced
    path.unlink()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f)
    assert read_snapshot(path).procs[0].zombie is False


# -- source ----------------------------------------------------------------------------------


def test_claude_source_marks_zombie_children(tmp_path):
    from claude_helpers import LIVE, ctx, make_dir, source

    procs = [
        FakeProc(4000, 1),
        FakeProc(5000, 4000, [], state="zombie"),
        FakeProc(5001, 4000, ["/bin/ok"], cwd="/x"),
    ]
    res = source(make_dir(tmp_path, ("4000",)), LIVE, procs).collect(ctx())
    z = {p.pid: p.zombie for p in res.procs}
    assert z == {5000: True, 5001: False}


def test_claude_source_tolerates_status_failure(tmp_path):
    from claude_helpers import LIVE, ctx, make_dir, source

    class NoStatus(FakeProc):
        def status(self):
            raise FakeErr("gone")

    procs = [FakeProc(4000, 1), NoStatus(5001, 4000, ["/bin/ok"], cwd="/x")]
    res = source(make_dir(tmp_path, ("4000",)), LIVE, procs).collect(ctx())
    assert [(p.pid, p.zombie) for p in res.procs] == [(5001, False)]


# -- render ----------------------------------------------------------------------------------


def test_table_shows_zombie_and_dead_lines():
    s = snap(
        sessions=[idle_sess()],
        procs=[proc(1, "", owner=10, zombie=True), proc(7, "python s.py", cpu=70.0, up=7200, owner=10)],
    )
    out = format_table(build_views(s, NOW), 120)
    assert "NEEDS ATTENTION" in out and "zombie 1 proc under src-8f" in out and "cpu-no-tool-calls" in out


# -- zombies with unreadable metadata, and every process source (Copilot findings) -----------

ACCESSORS = ["cmdline", "cwd", "memory_info", "create_time", "name", "cpu_percent"]


@pytest.mark.parametrize("broken", [[a] for a in ACCESSORS] + [ACCESSORS])
def test_claude_source_keeps_zombie_row_when_metadata_unreadable(tmp_path, broken):
    from claude_helpers import LIVE, ctx, make_dir, source

    class Z(FakeProc):
        pass

    for a in broken:
        def boom(self, *args, _a=a, **kw):
            raise FakeErr(f"zombie: {_a}")
        setattr(Z, a, boom)
    procs = [FakeProc(4000, 1), Z(5000, 4000, ["x"], state="zombie")]
    res = source(make_dir(tmp_path, ("4000",)), LIVE, procs).collect(ctx())
    rows = {p.pid: p for p in res.procs}
    assert rows[5000].zombie is True and rows[5000].session_pid == 4000
    assert rows[5000].cpu == 0.0 and rows[5000].rss == 0


class _Mem:
    rss = 4096


class ZProc:
    """A codex-type handle in kernel state Z: argv reads empty (or raises), memory is gone."""

    def __init__(self, pid, ppid, name, raises=False, state="zombie"):
        self.pid, self._ppid, self._name, self._raises, self._state = pid, ppid, name, raises, state

    def ppid(self):
        return self._ppid

    def status(self):
        return self._state

    def name(self):
        return self._name

    def cmdline(self):
        if self._raises:
            raise psutil.ZombieProcess(self.pid)
        return [] if self._state == "zombie" else [self._name, "exec"]

    def create_time(self):
        return 100.0

    def cpu_percent(self, interval=None):
        if self._state == "zombie":
            raise psutil.ZombieProcess(self.pid)
        return 1.0

    def memory_info(self):
        if self._state == "zombie":
            raise psutil.ZombieProcess(self.pid)
        return _Mem()


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("name,mod", [("codex", "codex"), ("gemini", "gemini")])
def test_codex_and_gemini_sources_report_zombies(name, mod, raises):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx
    from fafo.sources.codex import CodexSource
    from fafo.sources.gemini import GeminiSource

    cls = CodexSource if mod == "codex" else GeminiSource
    c = Ctx(cfg=SourceCfg(), clock=lambda: 0.0, log=logging.getLogger("t"))
    procs = [ZProc(10, 1, name, raises=raises), ZProc(11, 1, name, state="sleeping")]
    res = cls(lister=lambda: list(procs), show_args=set()).collect(c)
    rows = {p.pid: p for p in res.procs}
    assert rows[10].zombie is True and rows[10].cpu == 0.0 and rows[10].rss == 0
    assert rows[11].zombie is False
