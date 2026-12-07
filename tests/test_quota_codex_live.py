import json
import os

import pytest

from fafo.sources.quota_codex import _live_read


@pytest.fixture(autouse=True)
def block_host_codex(monkeypatch, request):
    from fafo.sources import quota_codex

    original = quota_codex.shutil.which

    def which(name, *args, **kwargs):
        if name == "codex" and request.node.name != "test_real_codex_app_server":
            pytest.fail("test attempted to resolve host codex")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(quota_codex.shutil, "which", which)


def server(tmp_path, body):
    path = tmp_path / "fake-codex"
    path.write_text("#!/usr/bin/python3\nimport sys, json, time\n" + body)
    path.chmod(0o700)
    return str(path)


def run(path, timeout=1):
    return _live_read(path, timeout, {"PATH": os.environ.get("PATH", "")}, 1800000000)


def test_good_reply(tmp_path):
    response = {"id": 2, "result": {"accountId": "private", "rateLimits": {
        "primary": {"usedPercent": 17, "windowDurationMins": 10080, "resetsAt": 1800000100},
        "secondary": None}}}
    script = "sys.stdin.readline()\nprint('{\"id\":1,\"result\":{}}', flush=True)\nsys.stdin.readline()\nsys.stdin.readline()\nprint(" + repr(json.dumps(response)) + ", flush=True)\n"
    assert run(server(tmp_path, script)) == {"wk": (17.0, 100)}


@pytest.mark.parametrize("body", [
    "time.sleep(2)\n",
    "print('x' * 70000, flush=True)\n",
    "print('bad', flush=True)\n",
    "print('{\"id\":1,\"id\":1,\"result\":{}}', flush=True)\n",
    "pass\n",
    "sys.stdin.readline()\nprint('{\"id\":1,\"result\":{}}', flush=True)\nsys.stdin.readline()\nsys.stdin.readline()\nprint('{\"id\":2,\"result\":{\"rateLimits\":null}}', flush=True)\n",
    "sys.stdin.readline()\nprint('{\"id\":1,\"result\":{}}', flush=True)\nsys.stdin.readline()\nsys.stdin.readline()\nprint('{\"id\":2,\"result\":{\"rateLimits\":{\"primary\":{\"usedPercent\":101,\"windowDurationMins\":300,\"resetsAt\":1800000100}}}}', flush=True)\n",
])
def test_failures(tmp_path, body):
    with pytest.raises((ValueError, TimeoutError, BrokenPipeError)):
        run(server(tmp_path, body), 0.1)


def test_missing_executable(tmp_path):
    with pytest.raises(FileNotFoundError):
        run(str(tmp_path / "missing"))


def test_blocked_stdin_deadline(tmp_path, monkeypatch):
    import time

    from fafo.sources import quota_codex

    monkeypatch.setattr(quota_codex, "__version__", "x" * 1000000)
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        run(server(tmp_path, "time.sleep(5)\n"), 0.15)
    assert time.monotonic() - start < 1


def test_spawn_deadline_and_late_cleanup(monkeypatch):
    import threading
    import time

    from fafo.sources import quota_codex

    release = threading.Event()
    killed = threading.Event()

    class Pipe:
        def close(self):
            pass

    class Child:
        stdin = Pipe()
        stdout = Pipe()
        pid = 123456789

        def wait(self, timeout=None):
            assert timeout is not None
            killed.set()

    def slow_spawn(*args, **kwargs):
        release.wait(2)
        return Child()

    monkeypatch.setattr(quota_codex.subprocess, "Popen", slow_spawn)
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        run("fake", 0.05)
    assert time.monotonic() - start < 1
    release.set()
    assert killed.wait(1)


def test_refresher_cache_fallback_and_interval(tmp_path, monkeypatch, caplog):
    import logging
    import threading

    from fafo.config import SourceCfg
    from fafo.source import Ctx, SourceResult
    from fafo.sources import quota_codex

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    clock = [1000.0]
    monkeypatch.setattr(quota_codex.time, "monotonic", lambda: clock[0])
    rollout = SourceResult(quota={"codex": {"wk": 99, "stale": 1}})
    source = quota_codex.CodexQuotaSource(tmp_path, live=True, executable=server(tmp_path, "pass\n"), interval=10)
    monkeypatch.setattr(source, "_read", lambda ctx: rollout)

    def live(*args):
        calls.append(1)
        entered.set()
        release.wait(2)
        return {"wk": (17, 100)}

    monkeypatch.setattr(quota_codex, "_live_read", live)
    original = source._refresh

    def refresh(clock_fn):
        original(clock_fn)
        finished.set()

    monkeypatch.setattr(source, "_refresh", refresh)
    ctx = Ctx(SourceCfg(), lambda: clock[0], logging.getLogger("test"))
    assert source.collect(ctx).quota == rollout.quota
    assert entered.wait(1)
    assert source.collect(ctx).quota == rollout.quota
    assert len(calls) == 1
    release.set()
    assert finished.wait(1)
    result = source.collect(ctx).quota["codex"]
    assert result["wk"] == 17 and result["live"] == 1 and result["stale"] == 0
    clock[0] += 29
    source.collect(ctx)
    assert len(calls) == 1
    clock[0] += 2
    finished.clear()
    monkeypatch.setattr(quota_codex, "_live_read", lambda *args: (_ for _ in ()).throw(ValueError("secret")))
    source.collect(ctx)
    assert finished.wait(1)
    with caplog.at_level(logging.DEBUG):
        assert source.collect(ctx).quota == rollout.quota
    assert "live-unavailable" in caplog.text
    assert "secret" not in caplog.text
    source._failed = False
    clock[0] += 30
    assert source.collect(ctx).quota == rollout.quota


def test_missing_live_executable_falls_back_to_stale_rollout(tmp_path, caplog):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx
    from fafo.sources.quota_codex import CodexQuotaSource

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    record = {"timestamp": "2020-01-01T00:00:00Z", "payload": {"rate_limits": {
        "primary": {"window_minutes": 10080, "used_percent": 42}}}}
    (sessions / "rollout-test.jsonl").write_text(json.dumps(record) + "\n")
    source = CodexQuotaSource(tmp_path, live=True, executable=str(tmp_path / "missing"))
    ctx = Ctx(SourceCfg(), lambda: 1800000000, logging.getLogger("test"))
    with caplog.at_level(logging.DEBUG):
        source.collect(ctx)
        _wait_refresh(source)
        result = source.collect(ctx)
    assert source.executable is None
    assert result.quota["codex"]["wk"] == 42
    assert result.quota["codex"]["stale"] == 1
    assert "codex_quota: live-unavailable" in caplog.text


def test_disabled_never_spawns(tmp_path, monkeypatch):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx, SourceResult
    from fafo.sources import quota_codex

    source = quota_codex.CodexQuotaSource(tmp_path)
    rollout = SourceResult(quota={"codex": {"wk": 99}})
    monkeypatch.setattr(source, "_read", lambda ctx: rollout)
    monkeypatch.setattr(quota_codex.threading, "Thread", lambda *a, **k: pytest.fail("spawned"))
    assert source.collect(Ctx(SourceCfg(), lambda: 1000, logging.getLogger("test"))) is rollout


def test_private_fields_dropped_at_parse_time():
    from fafo.sources.quota_codex import _unique

    parsed = json.loads('{"accountId":"private-id","other":1}', object_pairs_hook=_unique)
    assert parsed == {"other": 1}
    with pytest.raises(ValueError):
        json.loads('{"accountId":"a","accountId":"b"}', object_pairs_hook=_unique)


def test_private_data_never_reaches_snapshot_or_logs(tmp_path, caplog):
    import logging
    import threading

    from fafo.config import SourceCfg
    from fafo.source import Ctx
    from fafo.sources import quota_codex

    private = ["private-account-id", "private@example.test", "private-token"]
    response = {"id": 2, "result": {"accountId": private[0], "email": private[1],
                "token": private[2], "rateLimits": {"primary": {"usedPercent": 17,
                "windowDurationMins": 10080, "resetsAt": 1800000100}}}}
    body = ("sys.stdin.readline()\nprint('{\"id\":1,\"result\":{}}', flush=True)\n"
            "sys.stdin.readline()\nsys.stdin.readline()\nprint(" + repr(json.dumps(response)) + ", flush=True)\n")
    source = quota_codex.CodexQuotaSource(tmp_path, live=True, executable=server(tmp_path, body))
    completed = threading.Event()
    original = source._refresh

    def refresh(clock):
        original(clock)
        completed.set()

    source._refresh = refresh
    ctx = Ctx(SourceCfg(), lambda: 1800000000, logging.getLogger("privacy-test"))
    with caplog.at_level(logging.DEBUG):
        source.collect(ctx)
        assert completed.wait(1)
        snapshot = repr(source.collect(ctx).quota)
    assert source._reading is not None
    for value in private:
        assert value not in snapshot and value not in caplog.text and value not in repr(source._reading)


def test_live_configuration_and_staleness(tmp_path):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx
    from fafo.sources.quota_codex import CodexQuotaSource

    source = CodexQuotaSource(tmp_path, stale_after_s=5, live=True, executable=server(tmp_path, "pass\n"), interval=10,
                              env={"CODEX_HOME": "/wrong"})
    assert source.env["CODEX_HOME"] == str(tmp_path.resolve())
    source._reading = (1000, __import__("time").monotonic() - 8, {"wk": (17, 100)})
    source._last_attempt = __import__("time").monotonic()
    result = source.collect(Ctx(SourceCfg(), lambda: 1008, logging.getLogger("test")))
    assert result.quota["codex"]["stale"] == 1
    assert result.quota["codex"]["live"] == 1


@pytest.mark.parametrize("bad_id", [1.0, True, "1", None, -1, 10**30])
def test_wrong_response_id_is_ignored(tmp_path, bad_id):
    body = ("sys.stdin.readline()\nprint(" + repr(json.dumps({"id": bad_id, "error": {}})) + ", flush=True)\n"
            "time.sleep(1)\n")
    with pytest.raises(TimeoutError):
        run(server(tmp_path, body), 0.1)


def test_executable_validation(tmp_path, monkeypatch):
    from fafo.sources.quota_codex import _resolve_executable

    good = tmp_path / "good"
    good.write_text("#!/bin/sh\n")
    good.chmod(0o700)
    assert _resolve_executable(str(good), {}) == str(good.resolve())
    good.chmod(0o777)
    link = tmp_path / "link"
    link.symlink_to(good)
    assert _resolve_executable(str(link), {}) is None
    good.chmod(0o600)
    assert _resolve_executable(str(good), {}) is None
    monkeypatch.chdir(tmp_path)
    good.chmod(0o700)
    assert _resolve_executable("./good", {}) is None
    assert _resolve_executable("bad;name", {"PATH": str(tmp_path)}) is None
    good.chmod(0o700)
    tmp_path.chmod(0o770)
    assert _resolve_executable("good", {"PATH": str(tmp_path)}) is None


def test_reaper_waits_are_bounded(monkeypatch):
    import subprocess
    import threading

    from fafo.sources import quota_codex

    done = threading.Event()
    calls = []

    class Child:
        pid = 999999999
        stdin = stdout = None

        def poll(self):
            done.set()
            return 0

        def wait(self, timeout=None):
            calls.append(timeout)
            if timeout is None:
                done.wait(2)
                raise AssertionError('unbounded wait')
            if len(calls) >= 4:
                done.set()
            raise subprocess.TimeoutExpired('fake', timeout)

    monkeypatch.setattr(quota_codex.os, 'killpg', lambda *args: None)
    quota_codex._cleanup_child(Child())
    assert done.wait(1)
    assert all(timeout is not None for timeout in calls)


@pytest.mark.parametrize('shutdown', [False, True])
def test_process_group_cleanup(tmp_path, shutdown):
    import threading
    import time

    from fafo.sources import quota_codex

    pidfile = tmp_path / 'pids'
    body = ("import subprocess, signal, os\n"
            "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "def stop(*args):\n grand.wait(timeout=1); sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            f"open({str(pidfile)!r}, 'w').write(str(os.getpid()) + ' ' + str(grand.pid))\n"
            "time.sleep(30)\n")
    path = server(tmp_path, body)
    errors = []

    def invoke():
        try:
            run(path, 2 if shutdown else 0.2)
        except (TimeoutError, ValueError, BrokenPipeError) as exc:
            errors.append(exc)

    thread = threading.Thread(target=invoke, daemon=True)
    thread.start()
    deadline = time.monotonic() + 2
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    pids = [int(p) for p in pidfile.read_text().split()]
    if shutdown:
        quota_codex._shutdown_children()
    thread.join(3)
    assert not thread.is_alive()
    assert errors
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_refresh_thread_start_failure_falls_back(tmp_path, monkeypatch):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx, SourceResult
    from fafo.sources import quota_codex

    source = quota_codex.CodexQuotaSource(tmp_path, live=True, executable=server(tmp_path, "pass\n"))
    fallback = SourceResult(status="absent")
    monkeypatch.setattr(source, "_read", lambda ctx: fallback)
    monkeypatch.setattr(quota_codex.threading, "Thread", lambda **kwargs: (_ for _ in ()).throw(RuntimeError()))
    assert source.collect(Ctx(SourceCfg(), lambda: 1000, logging.getLogger("test"))) is fallback
    assert not source._running and source._failed


def test_live_metadata_is_not_a_window():
    from fafo.attention import _windows
    from fafo.pace import iter_windows

    quota = {"codex": {"wk": 17, "wk_resets_in_s": 100, "as_of": 1000, "stale": 0, "live": 1}}
    assert [row[1] for row in iter_windows(quota)] == ["wk"]
    assert [row[0] for row in _windows(quota["codex"])] == ["wk"]


def test_wall_clock_rollback_does_not_extend_live_reading(tmp_path, monkeypatch):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx, SourceResult
    from fafo.sources import quota_codex

    mono = [100.0]
    monkeypatch.setattr(quota_codex.time, "monotonic", lambda: mono[0])
    source = quota_codex.CodexQuotaSource(tmp_path, live=True, executable=server(tmp_path, "pass\n"), interval=30)
    fallback = SourceResult(status="absent")
    monkeypatch.setattr(source, "_read", lambda ctx: fallback)
    monkeypatch.setattr(quota_codex, "_live_read", lambda *args: {"wk": (17, 100)})
    source._refresh(lambda: 1000.0)
    source._last_attempt = 100.0
    ctx = Ctx(SourceCfg(), lambda: 999.0, logging.getLogger("test"))
    assert source.collect(ctx) is fallback


def test_only_one_blocked_spawn(monkeypatch):
    import threading

    from fafo.sources import quota_codex

    release = threading.Event()
    entered = threading.Event()
    calls = []

    def blocked(*args, **kwargs):
        calls.append(1)
        entered.set()
        release.wait(3)
        raise OSError("spawn failed")

    monkeypatch.setattr(quota_codex.subprocess, "Popen", blocked)
    try:
        with pytest.raises(TimeoutError):
            run("fake", 0.02)
        assert entered.wait(1)
        for _ in range(24):
            with pytest.raises(TimeoutError):
                run("fake", 0.01)
        assert len(calls) == 1
    finally:
        release.set()


@pytest.mark.parametrize("interval, delays", [(30, (30, 60, 120, 240, 480, 900, 900)),
                                            (3600, (3600,) * 7)])
def test_live_interval_and_failure_retry(tmp_path, monkeypatch, interval, delays):
    from fafo.sources import quota_codex

    ticks = [100.0]
    monkeypatch.setattr(quota_codex.time, "monotonic", lambda: ticks[0])
    source = quota_codex.CodexQuotaSource(tmp_path, live=True, executable=server(tmp_path, "pass\n"), interval=interval)
    assert source.interval >= 30
    monkeypatch.setattr(quota_codex, "_live_read", lambda *args: (_ for _ in ()).throw(ValueError()))
    for delay in delays:
        source._refresh(lambda: 1000.0)
        assert source._retry_delay == delay
    monkeypatch.setattr(quota_codex, "_live_read", lambda *args: {"wk": (17, 100)})
    source._refresh(lambda: 1000.0)
    assert source._retry_delay == interval


def test_reaper_keeps_polling_delayed_child(monkeypatch):
    import subprocess
    import threading
    import time

    from fafo.sources import quota_codex

    reaped = threading.Event()
    started = time.monotonic()

    class Child:
        pid = 999999999
        stdin = stdout = None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired('fake', timeout)

        def poll(self):
            if time.monotonic() - started >= 1.2:
                reaped.set()
                return 0
            return None

    monkeypatch.setattr(quota_codex.os, 'killpg', lambda *args: None)
    quota_codex._cleanup_child(Child())
    assert reaped.wait(2)


def test_live_metadata_excluded_from_all_window_consumers():
    from fafo.attention import _windows
    from fafo.history import HistoryRing
    from fafo.metrics import render_metrics
    from fafo.model import SNAPSHOT_VERSION, Snapshot
    from fafo.pace import iter_windows
    from fafo.render.events import state_of
    from fafo.render.view import _quota_windows

    quota = {"codex": {"wk": 85, "wk_resets_in_s": 100, "as_of": 1000, "stale": 0, "live": 1}}
    snapshot = Snapshot(version=SNAPSHOT_VERSION, taken=1000, host={}, sessions=[], procs=[],
                        llms=[], runners=[], quota=quota, health=[])
    assert [w[1] for w in iter_windows(quota)] == ["wk"]
    assert [w[0] for w in _windows(quota["codex"])] == ["wk"]
    assert [row[2] for row in HistoryRing._new_rows(quota, {}, 1000)] == ["wk"]
    assert set(state_of(snapshot).quota) == {"codex/wk"}
    assert 'window="live"' not in render_metrics(snapshot, 1000)
    assert "live" not in str(_quota_windows(quota["codex"], 1000))


def _sequence_server(tmp_path, modes):
    state = tmp_path / "sequence"
    state.write_text("0")
    body = (
        f"state = {str(state)!r}\n"
        f"modes = {modes!r}\n"
        "with open(state) as f: index = int(f.read())\n"
        "with open(state, 'w') as f: f.write(str(index + 1))\n"
        "mode = modes[index % len(modes)]\n"
        "if mode == 'exit': sys.exit(0)\n"
        "if mode == 'garbage': print('garbage', flush=True); sys.exit(0)\n"
        "sys.stdin.readline()\n"
        "if mode == 'initialize': time.sleep(1); sys.exit(0)\n"
        "print('{\"id\":1,\"result\":{}}', flush=True)\n"
        "sys.stdin.readline(); sys.stdin.readline()\n"
        "if mode == 'read': time.sleep(1); sys.exit(0)\n"
        "print(json.dumps({'id': 2, 'result': {'rateLimits': {'primary': "
        "{'usedPercent': index % 100, 'windowDurationMins': 10080, 'resetsAt': 1800000100}}}}), flush=True)\n"
    )
    return server(tmp_path, body)


def _wait_refresh(source):
    import time

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with source._lock:
            if not source._running:
                return
        time.sleep(0.002)
    pytest.fail("refresh did not finish")


def test_live_sequence_staleness_and_next_interval_recovery(tmp_path, monkeypatch):
    import logging
    import threading
    import time

    from fafo.config import SourceCfg
    from fafo.source import Ctx, SourceResult
    from fafo.sources import quota_codex

    source = quota_codex.CodexQuotaSource(tmp_path, live=True, executable=server(tmp_path, "pass\n"), interval=30)
    fallback = SourceResult(quota={'codex': {'wk': 99, 'stale': 1}})
    monkeypatch.setattr(source, '_read', lambda ctx: fallback)
    attempts = iter([None, None, None, None, 4, 5])

    def live(*args):
        value = next(attempts)
        if value is None:
            raise ValueError("unavailable")
        return {'wk': (value, 100)}

    monkeypatch.setattr(quota_codex, '_live_read', live)
    finished = threading.Event()
    original = source._refresh

    def refresh(clock):
        try:
            original(clock)
        finally:
            finished.set()

    monkeypatch.setattr(source, '_refresh', refresh)
    ctx = Ctx(SourceCfg(), lambda: 1800000000, logging.getLogger('test'))
    source._reading = (1800000000, time.monotonic() - 61, {'wk': (42, 100)})
    for index in range(6):
        if index:
            source._last_attempt = time.monotonic() - source._retry_delay - 0.01
        finished.clear()
        source.collect(ctx)
        assert finished.wait(1)
        result = source.collect(ctx).quota['codex']
        if index < 4:
            assert result['stale'] == 1
        else:
            assert result['live'] == 1 and result['stale'] == 0 and result['wk'] == index


def test_flaky_live_soak_has_bounded_resources(tmp_path, monkeypatch):
    import logging
    import random
    import threading
    import time

    from fafo.config import SourceCfg
    from fafo.source import Ctx, SourceResult
    from fafo.sources import quota_codex

    rng = random.Random(255)
    modes = [rng.choice(['initialize', 'read', 'exit', 'garbage', 'valid']) for _ in range(200)]
    path = _sequence_server(tmp_path, modes)
    source = quota_codex.CodexQuotaSource(tmp_path, live=True, executable=path, timeout=0.025)
    monkeypatch.setattr(source, '_read', lambda ctx: SourceResult(status='absent'))
    ctx = Ctx(SourceCfg(), lambda: 1800000000, logging.getLogger('test'))
    baseline_threads = {t.ident for t in threading.enumerate()}
    def children():
        from pathlib import Path

        result = set()
        for task in Path(f'/proc/{os.getpid()}/task').iterdir():
            try:
                result.update((task / 'children').read_text().split())
            except FileNotFoundError:
                continue  # A short-lived worker may exit during enumeration.
        return result
    baseline_children = children()
    started = time.monotonic()
    for _ in range(200):
        source._last_attempt = None
        before = time.monotonic()
        source.collect(ctx)
        assert time.monotonic() - before < 0.25
        _wait_refresh(source)
    assert time.monotonic() - started < 20
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and ({t.ident for t in threading.enumerate()} - baseline_threads or
                                           children() - baseline_children):
        time.sleep(0.02)
    assert {t.ident for t in threading.enumerate()} <= baseline_threads
    assert children() <= baseline_children


@pytest.mark.skipif(os.environ.get("FAFO_LIVE_CODEX") != "1", reason="live Codex smoke test is opt-in")
def test_real_codex_app_server():
    import logging
    import time
    from pathlib import Path

    from fafo.config import SourceCfg
    from fafo.source import Ctx
    from fafo.sources.quota_codex import CodexQuotaSource

    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    import shutil

    executable = shutil.which("codex")
    assert executable is not None
    source = CodexQuotaSource(codex_home, live=True, executable=executable)
    ctx = Ctx(SourceCfg(), time.time, logging.getLogger("codex-live-smoke"))
    source.collect(ctx)
    deadline = time.monotonic() + source.timeout + 2
    while time.monotonic() < deadline:
        with source._lock:
            if not source._running:
                break
        time.sleep(0.01)
    else:
        pytest.fail("live Codex refresh did not finish")
    quota = source.collect(ctx).quota.get("codex", {})
    assert quota.get("live") == 1
    assert 0 <= quota["wk"] <= 100


def _await_reaped(q, child):
    import time

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with q._reaper_lock:
            tracked = child in q._reaper_children or child in q._reserved_children
        if not tracked and not os.path.exists(f"/proc/{child.pid}"):
            return
        time.sleep(0.01)
    pytest.fail("child was not reaped and released")


def test_cleanup_wait_error_hands_real_child_to_reaper(monkeypatch):
    import subprocess

    from fafo.sources import quota_codex as q

    child = subprocess.Popen(['/bin/sleep', '2'], start_new_session=True)
    assert q._child_slots.acquire(False)
    with q._reaper_lock:
        q._reserved_children.add(child)
    original = child.wait
    monkeypatch.setattr(child, 'wait', lambda **kwargs: (_ for _ in ()).throw(RuntimeError()))
    try:
        q._cleanup_child(child)
        _await_reaped(q, child)
    finally:
        monkeypatch.setattr(child, 'wait', original)
        child.kill() if child.poll() is None else None
        child.wait()


def test_reaper_poll_error_retains_real_child(monkeypatch, caplog):
    import subprocess
    import threading

    from fafo.sources import quota_codex as q

    child = subprocess.Popen(['/bin/sleep', '0.1'])
    original = child.poll
    allow = threading.Event()
    failed = threading.Event()
    def poll():
        if not allow.is_set():
            failed.set()
            raise OSError('injected')
        return original()
    monkeypatch.setattr(child, 'poll', poll)
    assert q._child_slots.acquire(False)
    with q._reaper_lock:
        q._reserved_children.add(child)
    try:
        assert q._handoff_child(child)
        assert failed.wait(1)
        with q._reaper_lock:
            assert child in q._reaper_children and child in q._reserved_children
        allow.set()
        _await_reaped(q, child)
    finally:
        allow.set()
        monkeypatch.setattr(child, 'poll', original)
        child.wait()


def test_reaper_start_failure_retains_real_child(monkeypatch):
    import subprocess
    import threading

    from fafo.sources import quota_codex as q

    child = subprocess.Popen(['/bin/sleep', '0.1'])
    assert q._child_slots.acquire(False)
    with q._reaper_lock:
        q._reserved_children.add(child)
    real_thread = threading.Thread
    class BrokenThread:
        def __init__(self, **kwargs):
            pass
        def start(self):
            raise RuntimeError('injected')
    try:
        monkeypatch.setattr(q.threading, 'Thread', BrokenThread)
        assert not q._handoff_child(child)
        with q._reaper_lock:
            assert child in q._reaper_children and child in q._reserved_children
        monkeypatch.setattr(q.threading, 'Thread', real_thread)
        assert q._handoff_child(child)
        _await_reaped(q, child)
    finally:
        monkeypatch.setattr(q.threading, 'Thread', real_thread)
        child.wait()


def test_blocked_spawn_cap_recovery_and_late_cleanup(tmp_path, monkeypatch, caplog):
    import logging
    import threading
    import time

    from fafo.config import SourceCfg
    from fafo.source import Ctx, SourceResult
    from fafo.sources import quota_codex as q

    release = threading.Event()
    cleaned = []
    calls = []
    real_popen = q.subprocess.Popen

    def blocked(*args, **kwargs):
        calls.append(1)
        release.wait(5)
        return real_popen(["/bin/sleep", "30"], stdin=q.subprocess.PIPE,
                          stdout=q.subprocess.PIPE, start_new_session=True)

    original_cleanup = q._cleanup_child

    def cleanup(child):
        original_cleanup(child)
        cleaned.append(child.poll())

    monkeypatch.setattr(q.subprocess, "Popen", blocked)
    monkeypatch.setattr(q, "_cleanup_child", cleanup)
    monkeypatch.setattr(q, "_SPAWN_COOLDOWN", 0.01, raising=False)
    source = q.CodexQuotaSource(tmp_path, live=True, executable=server(tmp_path, "pass\n"), timeout=0.02, interval=30)
    monkeypatch.setattr(source, "_read", lambda ctx: SourceResult(quota={"codex": {"wk": 42, "stale": 0}}))
    ctx = Ctx(SourceCfg(), lambda: 1000, logging.getLogger("test"))
    try:
        with caplog.at_level(logging.WARNING):
            for _ in range(7):
                source._retry_delay = 0
                source._last_attempt = None
                source.collect(ctx)
                _wait_refresh(source)
                time.sleep(0.08)
            result = source.collect(ctx)
        assert len(calls) == 3
        assert result.quota["codex"]["stale"] == 1
        assert "live-spawn-stuck" in caplog.text
        release.set()
        deadline = time.monotonic() + 2
        while len(cleaned) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cleaned == [-15, -15, -15]
        source._last_attempt = None
        source.collect(ctx)
        _wait_refresh(source)
        assert len(calls) == 4
    finally:
        release.set()


def test_shutdown_continues_after_pipe_close_error(monkeypatch):
    import subprocess

    from fafo.sources import quota_codex as q

    children = [subprocess.Popen(['/bin/sleep', '30'], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, start_new_session=True) for _ in range(2)]
    with q._active_lock:
        q._active.update(children)
        first = next(child for child in q._active if child in children)
    original_close = first.stdin.close
    monkeypatch.setattr(first.stdin, 'close', lambda: (_ for _ in ()).throw(OSError('injected')))
    try:
        q._shutdown_children()
        for child in children:
            assert not os.path.exists(f'/proc/{child.pid}')
            assert child not in q._active
    finally:
        monkeypatch.setattr(first.stdin, 'close', original_close)
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()
            child.stdin.close()
            child.stdout.close()
            with q._active_lock:
                q._active.discard(child)


def test_live_read_survives_pipe_close_error(tmp_path, monkeypatch):
    from fafo.sources import quota_codex as q

    real_popen = q.subprocess.Popen
    children = []
    def popen(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        children.append(child)
        original = child.stdin.close
        def broken_close():
            original()
            raise OSError('injected')
        monkeypatch.setattr(child.stdin, 'close', broken_close)
        return child
    monkeypatch.setattr(q.subprocess, 'Popen', popen)
    path = _sequence_server(tmp_path, ['valid'])
    try:
        assert run(path) == {'wk': (0.0, 100)}
        assert run(path) == {'wk': (1.0, 100)}
        assert all(child not in q._active for child in children)
    finally:
        with q._active_lock:
            q._active.difference_update(children)


def test_live_request_duration_counts_toward_age_and_reset(tmp_path, monkeypatch):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx
    from fafo.sources import quota_codex as q

    ticks = [100.0]
    monkeypatch.setattr(q.time, 'monotonic', lambda: ticks[0])
    source = q.CodexQuotaSource(tmp_path, live=True, executable=server(tmp_path, 'pass\n'), interval=30)

    def read(*args):
        ticks[0] += 20
        return {'wk': (17, 100)}

    monkeypatch.setattr(q, '_live_read', read)
    source._refresh(lambda: 1000 + ticks[0] - 100)
    source._last_attempt = ticks[0]
    result = source.collect(Ctx(SourceCfg(), lambda: 1020, logging.getLogger('test'))).quota['codex']
    assert result['as_of'] == 1000
    assert result['wk_resets_in_s'] == 80


@pytest.mark.parametrize('state', ['failure', 'pending', 'missing', 'old', 'stuck'])
def test_live_fallback_is_always_stale(tmp_path, monkeypatch, state):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx, SourceResult
    from fafo.sources import quota_codex as q

    monkeypatch.setattr(q.time, 'monotonic', lambda: 100.0)
    monkeypatch.setattr(q, '_spawn_status', lambda *args: state == 'stuck')
    source = q.CodexQuotaSource(tmp_path, live=True, executable='missing' if state == 'missing' else server(tmp_path, 'pass\n'))
    fallback = SourceResult(quota={'codex': {'wk': 42, 'as_of': 999, 'stale': 0, 'live': 1}})
    monkeypatch.setattr(source, '_read', lambda ctx: fallback)
    source._last_attempt = 100.0
    if state == 'failure':
        source._failed = True
    elif state == 'pending':
        source._running = True
    elif state == 'old':
        source._reading = (1, -1000, {'wk': (17, 100)})
    elif state == 'missing':
        source._refresh(lambda: 1000)
    result = source.collect(Ctx(SourceCfg(), lambda: 1000, logging.getLogger('test'))).quota['codex']
    assert result == {'wk': 42, 'as_of': 999, 'stale': 1}
    assert fallback.quota['codex']['stale'] == 0


def test_live_disabled_preserves_rollout(tmp_path, monkeypatch):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx, SourceResult
    from fafo.sources import quota_codex as q

    source = q.CodexQuotaSource(tmp_path, live=False)
    fallback = SourceResult(quota={'codex': {'wk': 42, 'as_of': 999, 'stale': 0}})
    monkeypatch.setattr(source, '_read', lambda ctx: fallback)
    assert source.collect(Ctx(SourceCfg(), lambda: 1000, logging.getLogger('test'))) is fallback
