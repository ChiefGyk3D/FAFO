"""build_views is total over hostile numeric fields on sessions, procs, runners and health
(#217). Synthetic data only."""

from __future__ import annotations

import pytest

from fafo.model import (
    SNAPSHOT_VERSION,
    Inflight,
    LlmServer,
    LoadedModel,
    Proc,
    Runner,
    Session,
    Snapshot,
    SourceHealth,
    Stamped,
)
from fafo.render.view import build_views

NOW = 1_000_000.0
MB = 1024 * 1024

HOSTILE = [
    float("nan"),
    float("inf"),
    float("-inf"),
    True,
    False,
    "7",
    "",
    None,
    10**400,
    -(10**400),
    2**64,
    -1,
    b"x",
    [1],
    {"a": 1},
    object(),
]


def sess(pid=10, **kw):
    base = {
        "pid": pid,
        "agent": "claude",
        "session_id": f"sid-{pid}",
        "project": Stamped("proj", NOW),
        "project_rule": "adapter",
        "task": "Bash: ls",
        "state": "busy",
        "branch": "main",
        "worktree": "/w",
        "started": NOW - 3600,
        "cpu": 1.0,
        "rss": 100 * MB,
        "name": "n",
        "address": f"sid-{pid}",
        "issue": "#1",
    }
    base.update(kw)
    return Session(**base)


def proc(pid=100, **kw):
    base = {
        "pid": pid,
        "ppid": 1,
        "session_pid": 10,
        "agent": "other",
        "cmd": "python x.py",
        "cpu": 1.0,
        "rss": 5 * MB,
        "started": NOW - 600,
    }
    base.update(kw)
    return Proc(**base)


def runner(**kw):
    base = {
        "name": "r1",
        "state": "busy",
        "repo": "o/r",
        "workflow": "w",
        "job": "j",
        "step": "s",
        "step_n": 1,
        "step_total": 3,
        "elapsed": 5.0,
        "load": 1.0,
        "mem": 10.0,
        "disk": 20.0,
    }
    base.update(kw)
    return Runner(**base)


def health(**kw):
    base = {"name": "claude", "status": "ok", "last_ok": NOW - 1, "error": ""}
    base.update(kw)
    return SourceHealth(**base)


def build(**rows):
    snap = Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, **rows)
    return build_views(snap, NOW)


def _cases():
    out = []
    for f in ("pid", "started", "cpu", "rss"):
        for v in HOSTILE:
            out.append(
                pytest.param("session", f, v, id=f"session.{f}={type(v).__name__}:{str(v)[:12]}")
            )
    for f in ("pid", "ppid", "session_pid", "started", "cpu", "rss"):
        for v in HOSTILE:
            out.append(pytest.param("proc", f, v, id=f"proc.{f}={type(v).__name__}:{str(v)[:12]}"))
    for f in ("step_n", "step_total", "elapsed", "load", "mem", "disk", "jobs"):
        for v in HOSTILE:
            out.append(
                pytest.param("runner", f, v, id=f"runner.{f}={type(v).__name__}:{str(v)[:12]}")
            )
    for f in ("last_ok",):
        for v in HOSTILE:
            out.append(
                pytest.param("health", f, v, id=f"health.{f}={type(v).__name__}:{str(v)[:12]}")
            )
    return out


@pytest.mark.parametrize(("kind", "field", "value"), _cases())
def test_hostile_numeric_field_never_raises(kind, field, value):
    rows = {
        "session": lambda: {"sessions": [sess(**{field: value}), sess(11)], "procs": [proc()]},
        "proc": lambda: {
            "sessions": [sess(), sess(11)],
            "procs": [proc(**{field: value}), proc(101)],
        },
        "runner": lambda: {
            "runners": [runner(**{field: value}), runner(name="r2")],
            "sessions": [sess()],
        },
        "health": lambda: {"health": [health(**{field: value}), health(name="b")]},
    }[kind]()
    views = build(**rows)  # must not raise
    assert views.status in ("ok", "stale", "no-collector")


def test_a_hostile_row_does_not_hide_its_good_neighbours():
    views = build(sessions=[sess(10, cpu=float("nan")), sess(11, name="good")], procs=[proc()])
    assert len(views.sessions) == 2


def test_unusable_numbers_show_as_unknown_not_zero():
    views = build(sessions=[sess(10, cpu=float("nan"), rss="7")])
    assert views.sessions[0].cpu_total == "?"
    assert views.sessions[0].rss_total == "?"


def test_row_with_unusable_pid_is_left_out_not_fatal():
    views = build(sessions=[sess(True), sess("7"), sess(10**400), sess(11)])
    assert [n.pid for n in views.sessions] == [11]


def test_negative_ids_and_counters_are_not_real_values():
    views = build(
        sessions=[sess(-1), sess(11)],
        procs=[proc(-5), proc(101, session_pid=-1, ppid=-3)],
        runners=[runner(step_n=-2, step_total=-3, jobs=-4)],
    )
    assert [n.pid for n in views.sessions] == [11]
    r = views.runners[0]
    assert r.step == "?"  # no usable step total; never a negative count shown as real
    assert r.jobs is None


def test_negative_runner_counters_never_render_as_values():
    views = build(runners=[runner(step_n=-2, step_total=5, jobs=-4)])
    assert views.runners[0].step == "0/5"
    assert views.runners[0].jobs is None


@pytest.mark.parametrize("value", HOSTILE)
def test_hostile_project_timestamp_never_raises(value):
    s = sess(10)
    s.project = Stamped("proj", value)
    views = build(sessions=[s])
    assert len(views.sessions) == 1


def _server(**kw):
    base = {
        "models": [LoadedModel("m", 10, 8192, NOW + 60)],
        "queue": 0,
        "inflight": [Inflight("m", 10, NOW - 1)],
        "gpu": {},
    }
    base.update(kw)
    return LlmServer(**base)


def _llm_cases():
    out = []
    for f in ("vram", "context", "expires"):
        for v in [*HOSTILE, "8k"]:
            out.append(
                pytest.param("model", f, v, id=f"model.{f}={type(v).__name__}:{str(v)[:12]}")
            )
    for f in ("session_pid", "started"):
        for v in [*HOSTILE, []]:
            out.append(
                pytest.param("inflight", f, v, id=f"inflight.{f}={type(v).__name__}:{str(v)[:12]}")
            )
    for v in HOSTILE:
        out.append(pytest.param("server", "queue", v, id=f"queue={type(v).__name__}:{str(v)[:12]}"))
        out.append(
            pytest.param("server", "last_ok", v, id=f"last_ok={type(v).__name__}:{str(v)[:12]}")
        )
    return out


@pytest.mark.parametrize(("kind", "field", "value"), _llm_cases())
def test_hostile_llm_server_fields_never_raise(kind, field, value):
    if kind == "model":
        srv = _server(models=[LoadedModel("m", 10, 8192, NOW + 60), LoadedModel("n", 1, 1, 1.0)])
        setattr(srv.models[0], field, value)
    elif kind == "inflight":
        srv = _server(inflight=[Inflight("m", 10, NOW - 1), Inflight("n", None, 1.0)])
        setattr(srv.inflight[0], field, value)
    else:
        srv = _server()
        setattr(srv, field, value)
    views = build(sessions=[sess()], llms=[srv])
    assert views.llm is not None
    assert type(views.llm.queue) is int
    assert views.llm.queue >= 0
