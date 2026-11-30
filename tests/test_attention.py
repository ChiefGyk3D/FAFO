"""NEEDS ATTENTION: one pure function over the snapshot, shown first. Synthetic data only."""

from __future__ import annotations

import pytest

from fafo.attention import AttentionPolicy, compute_attention
from fafo.config import ConfigError, load_config
from fafo.model import (
    SNAPSHOT_VERSION,
    Proc,
    Runner,
    Session,
    Snapshot,
    SourceHealth,
    Stamped,
)
from fafo.render.export import views_to_dict
from fafo.render.table import format_table
from fafo.render.tui import build_sessions_page
from fafo.render.view import HelperPolicy, build_views, policy_from_config

NOW = 1_000_000.0
MB = 1024 * 1024
MIN = 60.0


def sess(pid, state="busy", activity="idle", up=40 * MIN, cpu=1.0, name="alpha"):
    return Session(
        pid=pid, agent="claude", session_id=f"sid-{pid}", project=Stamped("proj-a", NOW),
        project_rule="adapter", task="Bash: ls", state=state, branch="main",
        worktree="/work/example", started=NOW - up, cpu=cpu, rss=100 * MB,
        name=name, address=f"sid-{pid}", activity=activity,
        issue="#1",  # linked, so the no-issue rule (#192) stays out of the other rules' tests
    )


def proc(pid, cmd, cpu=1.0, up=30.0, ppid=1, owner=None):
    return Proc(pid, ppid, owner, "other", cmd, cpu, 5 * MB, NOW - up)


def runner(name, state):
    return Runner(name, state, "", "", "", "", 0, 0, 0.0, 0.5, 10.0, 10.0)


def snap(**kw):
    return Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, **kw)


def run(s, policy=None):
    return compute_attention(s, NOW, policy or AttentionPolicy())


def kinds(items):
    return [i.kind for i in items]


def test_empty_snapshot_has_nothing():
    assert run(snap(sessions=[sess(1, state="idle")])) == []


def test_busy_session_flat_cpu_past_limit_is_listed_and_says_why():
    items = run(snap(sessions=[sess(1)]))
    assert kinds(items) == ["stuck"]
    assert "pid 1" in items[0].text and "busy" in items[0].text
    assert "cpu flat" in items[0].text
    assert "busy start not recorded" in items[0].text


def test_busy_session_with_moving_cpu_or_young_or_unknown_is_not_listed():
    assert run(snap(sessions=[sess(1, activity="active")])) == []
    assert run(snap(sessions=[sess(2, up=10 * MIN)])) == []
    assert run(snap(sessions=[sess(3, activity="unknown")])) == []
    assert run(snap(sessions=[sess(4, state="idle")])) == []


def test_session_limit_is_configurable():
    s = snap(sessions=[sess(1, up=10 * MIN)])
    assert kinds(run(s, AttentionPolicy(busy_minutes=5))) == ["stuck"]


def test_waiting_session_past_limit_is_listed_with_age_standin():
    items = run(snap(sessions=[sess(1, state="waiting", up=265 * MIN, name="src-a8")]))
    assert kinds(items) == ["waiting"]
    assert items[0].severity == "warn"
    assert items[0].text.startswith("src-a8 waiting for input 4h25m")
    assert "wait start not recorded" in items[0].text
    assert "Bash" not in items[0].text


def test_waiting_limit_is_inclusive_and_below_is_not_listed():
    assert kinds(run(snap(sessions=[sess(1, state="waiting", up=30 * MIN)]))) == ["waiting"]
    assert run(snap(sessions=[sess(2, state="waiting", up=30 * MIN - 1)])) == []


def test_waiting_only_for_waiting_state():
    for st in ("busy", "idle", ""):
        got = run(snap(sessions=[sess(1, state=st, activity="active", up=600 * MIN)]))
        assert [i for i in got if i.kind == "waiting"] == []


def test_waiting_cloud_session_without_pid_is_listed_and_says_so():
    s = sess(0, state="waiting", up=60 * MIN, name="task-1")
    items = run(snap(sessions=[s]))
    assert kinds(items) == ["waiting"]
    assert "task-1 waiting for input 1h" in items[0].text
    assert "since created" in items[0].text and "wait start not recorded" in items[0].text


def test_waiting_cloud_session_boundary_state_and_missing_start():
    assert kinds(run(snap(sessions=[sess(0, state="waiting", up=30 * MIN)]))) == ["waiting"]
    assert run(snap(sessions=[sess(0, state="waiting", up=30 * MIN - 1)])) == []
    assert run(snap(sessions=[sess(0, state="busy", up=600 * MIN, activity="active")])) == []
    for bad in (0.0, -5.0, None, float("nan")):
        s = sess(0, state="waiting", up=600 * MIN)
        s.started = bad
        assert run(snap(sessions=[s])) == []


def test_waiting_limit_is_configurable():
    s = snap(sessions=[sess(1, state="waiting", up=10 * MIN)])
    assert run(s) == []
    assert kinds(run(s, AttentionPolicy(waiting_minutes=5))) == ["waiting"]


def test_waiting_disabled_when_attention_disabled():
    s = snap(sessions=[sess(1, state="waiting", up=600 * MIN)])
    assert run(s, AttentionPolicy(enabled=False)) == []


def test_waiting_orders_with_other_warnings_older_first_crit_first():
    s = snap(
        sessions=[sess(1, state="waiting", up=100 * MIN), sess(2, up=40 * MIN)],
        procs=[proc(9, "node", cpu=99.0, up=70 * MIN)],
        runners=[runner("runner-a", "down")],
    )
    assert kinds(run(s)) == ["runner", "waiting", "runaway", "stuck"]


def test_waiting_respects_line_cap_and_more_count():
    sessions = [sess(i, state="waiting", up=(60 + i) * MIN, name=f"s{i}") for i in range(1, 6)]
    pol = HelperPolicy(attention=AttentionPolicy(max_lines=2))
    v = build_views(snap(sessions=sessions), NOW, helpers=pol)
    assert len(v.attention) == 2 and v.attention_hidden == 3
    assert "waiting for input" in v.attention[0].text
    assert any(l.strip() == "+3 more" for l in format_table(v, 80).splitlines())


def test_waiting_name_is_sanitized():
    items = run(snap(sessions=[sess(1, state="waiting", up=90 * MIN, name="ev\x1b[31m\nil")]))
    assert "\x1b" not in items[0].text and "\n" not in items[0].text


def test_runaway_process_shows_kind_and_pid():
    items = run(snap(procs=[proc(77, "python3 <arg>", cpu=92.0), proc(78, "node", cpu=84.9)]))
    assert kinds(items) == ["runaway"]
    assert "python3" in items[0].text and "pid 77" in items[0].text and "92%" in items[0].text
    assert "<arg>" not in items[0].text


def test_limits_are_inclusive():
    assert kinds(run(snap(procs=[proc(1, "node", cpu=85.0)]))) == ["runaway"]
    assert kinds(run(snap(quota={"claude": {"5h": {"used_pct": 90.0}}}))) == ["quota"]


def test_runaway_session_itself():
    items = run(snap(sessions=[sess(5, state="idle", cpu=99.0)]))
    assert kinds(items) == ["runaway"]
    assert "pid 5" in items[0].text


def test_orphan_shell_with_only_a_bare_sleep_child():
    procs = [
        proc(10, "bash", up=2 * 3600),
        proc(11, "sleep <arg>", up=2 * 3600, ppid=10),
        proc(20, "bash", up=2 * 3600),  # two children: not the pattern
        proc(21, "sleep <arg>", up=2 * 3600, ppid=20),
        proc(22, "cat", up=2 * 3600, ppid=20),
        proc(30, "bash", up=600),  # too young
        proc(31, "sleep <arg>", up=600, ppid=30),
        proc(40, "bash", up=2 * 3600),  # no child
    ]
    items = run(snap(procs=procs))
    assert kinds(items) == ["orphan"]
    assert "pid 10" in items[0].text and "sleep" in items[0].text


def test_orphan_requires_sleep_without_real_arguments_beyond_masked():
    procs = [proc(10, "zsh", up=7200), proc(11, "sleeper", up=7200, ppid=10)]
    assert run(snap(procs=procs)) == []


def test_source_down_and_stale_and_ages():
    health = [
        SourceHealth("ollama", "down", NOW - 120, "x"),
        SourceHealth("host", "ok", NOW - 1, ""),
        SourceHealth("claude", "ok", NOW - 100, ""),  # 50 intervals of 2s: stale by age
        SourceHealth("codex", "absent", 0.0, ""),
        SourceHealth("codex_quota", "ok", NOW - 60, ""),  # 30s interval: within 3x
    ]
    pol = AttentionPolicy(intervals=(("codex_quota", 30.0),))
    items = run(snap(health=health), pol)
    texts = " | ".join(i.text for i in items)
    assert "ollama" in texts and "down" in texts
    assert "claude" in texts and "stale" in texts
    assert "host" not in texts and "codex" not in texts.replace("codex_quota", "")
    assert "codex_quota" not in texts
    assert items[0].kind == "source" and items[0].severity == "crit"  # down first


def test_runner_unknown_or_down():
    items = run(snap(runners=[runner("runner-a", "down"), runner("runner-b", "unknown"),
                              runner("runner-c", "idle"), runner("runner-d", "busy")]))
    assert kinds(items) == ["runner", "runner"]
    assert "runner-a" in items[0].text and "runner-b" in items[1].text


def test_local_mode_runner_unknown_or_down_is_listed():
    a, b, c = runner("runner-a", "unknown"), runner("runner-b", "down"), runner("runner-c", "idle")
    for r in (a, b, c):
        r.mode = "local"
    items = run(snap(runners=[a, b, c]))
    assert [(i.severity, i.text) for i in items] == [
        ("crit", "runner runner-b down"), ("warn", "runner runner-a unknown"),
    ]
    out = format_table(build_views(snap(runners=[a, b, c]), NOW), 80)
    assert "runner runner-b down" in out and "runner runner-c" not in out.split("SESSIONS")[0]


def test_quota_window_at_or_above_limit_both_shapes():
    quota = {
        "claude": {"5h": {"used_pct": 93.0, "resets_in_s": 600}, "wk": {"used_pct": 20.0}},
        "codex": {"5h": 91, "5h_resets_in_s": 100, "wk": 10, "as_of": NOW, "stale": 0},
        "other": {"5h": {"used_pct": 89.9}},
    }
    items = run(snap(quota=quota))
    assert kinds(items) == ["quota", "quota"]
    text = " | ".join(i.text for i in items)
    assert "claude 5h 93%" in text and "codex 5h 91%" in text and "other" not in text


def test_ordering_is_severity_then_age_and_stable():
    health = [SourceHealth("ollama", "down", NOW - 500, "")]
    s = snap(
        sessions=[sess(1, up=40 * MIN), sess(2, up=90 * MIN)],
        runners=[runner("runner-a", "unknown")],
        health=health,
    )
    a = run(s)
    b = run(s)
    assert [i.text for i in a] == [i.text for i in b]
    sev = [i.severity for i in a]
    assert sev == sorted(sev, key=lambda v: {"crit": 0, "warn": 1}[v])
    stuck = [i for i in a if i.kind == "stuck"]
    assert "pid 2" in stuck[0].text and "pid 1" in stuck[1].text  # older first


def test_text_is_sanitized_and_has_no_prompt_text():
    s = sess(1, name="evil\x1b[31m\nname")
    s.task = "SECRET PROMPT TEXT"
    items = run(snap(sessions=[s]))
    assert "\x1b" not in items[0].text and "\n" not in items[0].text
    assert "SECRET PROMPT" not in items[0].text
    r = runner("run\x1b[1mner\n", "down")
    t = run(snap(runners=[r]))[0].text
    assert "\x1b" not in t and "\n" not in t


def test_disabled_policy_returns_nothing():
    assert run(snap(runners=[runner("runner-a", "down")]), AttentionPolicy(enabled=False)) == []


# -- views, caps and renderers ---------------------------------------------------------------


def many_runners(n):
    return snap(runners=[runner(f"runner-{i:02d}", "down") for i in range(n)])


def test_views_cap_with_more_count():
    v = build_views(many_runners(12), NOW)
    assert len(v.attention) == 8
    assert v.attention_hidden == 4


def test_views_cap_is_configurable():
    pol = HelperPolicy(attention=AttentionPolicy(max_lines=3))
    v = build_views(many_runners(5), NOW, helpers=pol)
    assert len(v.attention) == 3 and v.attention_hidden == 2


def test_table_shows_block_first_with_more_line_and_fits_width():
    v = build_views(many_runners(10), NOW)
    out = format_table(v, 60)
    lines = out.splitlines()
    assert "NEEDS ATTENTION" in lines
    i = lines.index("NEEDS ATTENTION")
    assert i < lines.index("SESSIONS")
    assert any(l.strip() == "+2 more" for l in lines)
    assert all(len(l) <= 60 for l in lines)


def test_table_omits_empty_block_entirely():
    v = build_views(snap(sessions=[sess(1, state="idle")]), NOW)
    assert "NEEDS ATTENTION" not in format_table(v, 80)
    assert v.attention == [] and v.attention_hidden == 0


def test_disabled_in_views():
    pol = HelperPolicy(attention=AttentionPolicy(enabled=False))
    v = build_views(many_runners(3), NOW, helpers=pol)
    assert v.attention == [] and "NEEDS ATTENTION" not in format_table(v, 80)


def test_views_json_carries_attention_additively():
    v = build_views(many_runners(2), NOW)
    doc = views_to_dict(v, generated=NOW)
    assert [a["kind"] for a in doc["attention"]] == ["runner", "runner"]
    assert doc["attention_hidden"] == 0
    assert doc["schema"] == 2


def test_tui_page_starts_with_attention_block():
    v = build_views(many_runners(2), NOW)
    page = build_sessions_page(v, set(), "")
    texts = [str(i.a) for i in page.items[:3]]
    assert "NEEDS ATTENTION" in texts[0]
    assert "runner-00" in texts[1]


def test_tui_page_has_no_block_when_empty_or_filtering():
    v = build_views(snap(sessions=[sess(1, state="idle")]), NOW)
    assert all("NEEDS ATTENTION" not in str(i.a) for i in build_sessions_page(v, set(), "").items)
    v2 = build_views(many_runners(2), NOW)
    assert all("NEEDS ATTENTION" not in str(i.a) for i in build_sessions_page(v2, set(), "alpha").items)


# -- config ----------------------------------------------------------------------------------


def write(tmp_path, text):
    p = tmp_path / "c.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_config_defaults():
    cfg = load_config(None)
    a = cfg.attention
    assert (a.enabled, a.busy_minutes, a.cpu_pct, a.orphan_minutes, a.stale_factor,
            a.quota_pct, a.max_lines, a.waiting_minutes) == (True, 30.0, 85.0, 60.0, 3.0, 90.0, 8, 30.0)


def test_config_reads_waiting_minutes(tmp_path):
    cfg = load_config(write(tmp_path, "[attention]\nwaiting_minutes = 5\n"))
    assert cfg.attention.waiting_minutes == 5.0


def test_config_reads_table_and_passes_source_intervals(tmp_path):
    cfg = load_config(write(tmp_path, "[attention]\nbusy_minutes = 5\nmax_lines = 2\n"
                                      "[sources.host]\ninterval_s = 7\n"))
    assert cfg.attention.busy_minutes == 5 and cfg.attention.max_lines == 2
    pol = policy_from_config(cfg)
    assert dict(pol.attention.intervals)["host"] == 7.0
    assert pol.attention.max_lines == 2


@pytest.mark.parametrize("body", [
    "enabled = 1", "busy_minutes = 0", "busy_minutes = -1", "cpu_pct = 0", "cpu_pct = 101",
    "quota_pct = 0", "quota_pct = 101", "max_lines = 0", "max_lines = 100",
    "stale_factor = 1", "orphan_minutes = 0", "nope = 1", "busy_minutes = true",
    "busy_minutes = \"x\"", "waiting_minutes = 0", "waiting_minutes = 10081",
    "waiting_minutes = true",
])
def test_config_rejects_bad_values(tmp_path, body):
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, f"[attention]\n{body}\n"))


def test_config_attention_must_be_a_table(tmp_path):
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "attention = 3\n"))


def _runners_attention(age, interval):
    pol = AttentionPolicy(intervals=(("runners", interval),) if interval else ())
    return run(snap(health=[SourceHealth("runners", "ok", NOW - age, "")]), pol)


def test_stale_limit_scales_with_the_source_interval():  # #220
    assert _runners_attention(24, 30.0) == []  # limit is 3 x 30 = 90s
    assert _runners_attention(89, 30.0) == []
    flagged = _runners_attention(91, 30.0)
    assert len(flagged) == 1 and "limit 1m" in flagged[0].text


def test_fast_source_and_unknown_source_keep_the_old_limit():  # #220
    assert _runners_attention(5, 2.0) == []
    assert "limit 6s" in _runners_attention(7, 2.0)[0].text
    assert "limit 6s" in _runners_attention(7, None)[0].text  # no configured interval


def test_tui_entry_point_passes_the_config_source_intervals(tmp_path, monkeypatch):  # #220
    import fafo.config as fconfig
    from fafo.render import tui

    cfg = load_config(write(tmp_path, "[sources.runners]\ninterval_s = 30\n"))
    monkeypatch.setattr(fconfig, "load_reader_config", lambda _p=None: cfg)
    seen = {}
    monkeypatch.setattr(
        tui, "run_tui", lambda path, sid, refresh, helpers=None: seen.update(h=helpers) or 0
    )
    assert tui.main([]) == 0
    assert dict(seen["h"].attention.intervals)["runners"] == 30.0


def _fake_home(tmp_path, monkeypatch, body=None):
    home = tmp_path / "home"
    (home / ".config" / "fafo").mkdir(parents=True)
    if body is not None:
        (home / ".config" / "fafo" / "fafo.toml").write_text(body, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("FAFO_CONFIG", raising=False)


def test_reader_without_config_flag_reads_the_default_config(tmp_path, monkeypatch):  # #220
    import argparse

    from fafo.render.commands import _helper_policy

    _fake_home(tmp_path, monkeypatch, "[sources.runners]\ninterval_s = 30\n")
    pol = _helper_policy(argparse.Namespace(config=None)).attention
    assert dict(pol.intervals)["runners"] == 30.0
    assert run(snap(health=[SourceHealth("runners", "ok", NOW - 24, "")]), pol) == []


def test_default_config_path_env_override_and_missing_file(tmp_path, monkeypatch):  # #220
    import argparse

    from fafo.config import resolve_config_path
    from fafo.render.commands import _helper_policy

    _fake_home(tmp_path, monkeypatch)  # no file: silent fallback to built-in defaults
    assert resolve_config_path(None) is None
    pol = _helper_policy(argparse.Namespace(config=None)).attention
    assert dict(pol.intervals)["runners"] == 2.0
    other = write(tmp_path, "[sources.runners]\ninterval_s = 11\n")
    monkeypatch.setenv("FAFO_CONFIG", str(other))
    assert resolve_config_path(None) == other
    explicit = tmp_path / "x.toml"
    assert resolve_config_path(explicit) == explicit  # a given path always wins
