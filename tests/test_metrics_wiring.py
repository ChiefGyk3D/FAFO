"""The collector feeds the metrics server after each snapshot; a failure there never stops it."""

import dataclasses
import os
import socket
import threading
import time
from pathlib import Path

from fafo.collector import Collector
from fafo.config import Config, SourceCfg
from fafo.metrics import MetricsCfg
from fafo.metrics_server import MetricsPublisher, MetricsServer
from fafo.model import Session, Stamped
from fafo.source import Ctx, SourceResult


class One:
    name = "codex"

    def collect(self, ctx: Ctx) -> SourceResult:
        s = Session(
            pid=7, agent="claude", session_id="id", project=Stamped("p", 1.0),
            project_rule="cwd-name", task="SECRET PROMPT TEXT", state="busy", branch="b",
            worktree="/home/u/w", started=1.0, cpu=0.0, rss=1, name="named",
        )
        return SourceResult(sessions=[s])


def _cfg(tmp_path: Path, metrics=None) -> Config:
    return Config(
        sources={"codex": SourceCfg(enabled=True, interval_s=0.1, timeout_s=0.5)}, aliases={},
        snapshot_path=tmp_path / "s.json", show_args=set(), metrics=metrics,
    )


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _get(path):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(3)
    s.connect(str(path))
    s.sendall(b"GET /metrics HTTP/1.1\r\nHost: x\r\n\r\n")
    out = b""
    while chunk := s.recv(65536):
        out += chunk
    s.close()
    return out


def _run(col):
    t = threading.Thread(target=col.run, daemon=True)
    t.start()
    return t


def test_collector_publishes_each_snapshot_to_the_server(tmp_path):
    d = tmp_path / "m"
    d.mkdir(mode=0o700)
    os.chmod(d, 0o700)
    mcfg = MetricsCfg(enabled=True, socket=True, timeout_s=1.0)
    cfg = _cfg(tmp_path, mcfg)
    srv = MetricsServer(mcfg, d / "m.sock")
    t = None
    pub = MetricsPublisher(cfg, srv)
    col = Collector(cfg, [One()], cfg.snapshot_path, on_snapshot=pub)
    try:
        assert srv.start()["socket"]
        t = _run(col)
        assert _wait(lambda: b'fafo_sessions{state="busy"} 1' in _get(d / "m.sock"))
        resp = _get(d / "m.sock")
        assert b'fafo_sessions{state="busy"} 1' in resp and resp.rstrip().endswith(b"# EOF")
        for leak in (b"SECRET PROMPT", b"/home/u", b"named"):
            assert leak not in resp
    finally:
        col.stop()
        if t:
            t.join(5)
        pub.close()
        srv.close()


def test_a_failing_callback_never_stops_the_collector(tmp_path):
    calls = []

    def bad(snap, now, usage=None):
        calls.append(1)
        raise RuntimeError("boom")

    cfg = _cfg(tmp_path)
    col = Collector(cfg, [One()], cfg.snapshot_path, on_snapshot=bad)
    t = _run(col)
    try:
        assert _wait(lambda: len(calls) >= 3)  # called again on later ticks
        assert t.is_alive()
    finally:
        col.stop()
        t.join(5)


def test_publisher_failure_clears_the_body(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, MetricsCfg(enabled=True))
    srv = MetricsServer(cfg.metrics, tmp_path / "x.sock")
    srv.publish(b"# EOF\n")
    import fafo.metrics_server as ms

    def boom(*a, **k):
        raise ValueError("x")

    monkeypatch.setattr(ms, "render_metrics", boom)
    snap = Collector(cfg, [One()], cfg.snapshot_path).snapshot()
    pub = MetricsPublisher(cfg, srv)
    try:
        pub(snap, 1.0)
        assert _wait(lambda: srv._current_body() is None)
    finally:
        pub.close()


def test_without_a_callback_nothing_changes(tmp_path):
    cfg = _cfg(tmp_path)
    col = Collector(cfg, [One()], cfg.snapshot_path)
    t = _run(col)
    try:
        assert _wait(lambda: cfg.snapshot_path.exists())
    finally:
        col.stop()
        t.join(5)


def test_metrics_is_off_unless_configured():
    assert dataclasses.fields(Config)  # the field exists with a None default
    cfg = Config(sources={}, aliases={}, snapshot_path=Path("/x/s.json"), show_args=set())
    assert cfg.metrics is None


def test_run_serves_metrics_beside_the_snapshot_and_removes_the_socket(tmp_path, capsys):
    import signal

    from fafo import cli

    snapdir = tmp_path / "state"
    snapdir.mkdir(mode=0o700)
    os.chmod(snapdir, 0o700)
    conf = tmp_path / "fafo.toml"
    conf.write_text("[metrics]\nenabled = true\n[sources.codex]\nenabled = true\ninterval_s = 0.1\n")
    seen = {}

    def probe():
        end = time.monotonic() + 8
        while time.monotonic() < end:
            try:
                resp = _get(snapdir / "metrics.sock")
                if b'fafo_sessions{state="busy"} 1' in resp:
                    seen["resp"] = resp
                    break
            except OSError:
                pass
            time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGTERM)

    th = threading.Thread(target=probe, daemon=True)
    th.start()
    code = cli.main(
        ["run", "--config", str(conf), "--snapshot", str(snapdir / "snap.json")],
        factories={"codex": lambda s, c, e: One()},
    )
    th.join(10)
    err = capsys.readouterr().err
    assert code == 0
    assert b"fafo_procs" in seen["resp"]
    assert "metrics" in err and str(snapdir) not in err  # a fixed note, never a path
    assert not (snapdir / "metrics.sock").exists()  # removed on the way out


def test_run_without_metrics_opens_no_socket(tmp_path, capsys):
    import signal

    from fafo import cli

    conf = tmp_path / "fafo.toml"
    conf.write_text("[sources.codex]\nenabled = true\ninterval_s = 0.1\n")
    threading.Timer(0.8, os.kill, (os.getpid(), signal.SIGTERM)).start()
    code = cli.main(
        ["run", "--config", str(conf), "--snapshot", str(tmp_path / "snap.json")],
        factories={"codex": lambda s, c, e: One()},
    )
    assert code == 0
    assert not list(tmp_path.glob("*.sock"))


# -- F-1: bounded work, off the collector thread -------------------------------------------------


def _huge(n):
    from fafo.model import SNAPSHOT_VERSION, Snapshot

    s = Session(
        pid=1, agent="claude", session_id="i", project=Stamped("p", 1.0), project_rule="r",
        task="t", state="busy", branch="b", worktree="w", started=1.0, cpu=0.0, rss=1,
    )
    return Snapshot(version=SNAPSHOT_VERSION, taken=1.0, host={}, sessions=[s] * n)


def test_handoff_of_a_million_rows_returns_fast_and_the_body_stays_bounded(tmp_path):
    cfg = _cfg(tmp_path, MetricsCfg(enabled=True))
    srv = MetricsServer(cfg.metrics, tmp_path / "x.sock")
    pub = MetricsPublisher(cfg, srv)
    snap = _huge(1_000_000)
    try:
        t0 = time.monotonic()
        pub(snap, 2.0)
        assert time.monotonic() - t0 < 0.05
        assert _wait(lambda: srv._current_body() is not None, 20)
        body = srv._current_body()
        assert len(body) < 64 * 1024
        assert b'fafo_sessions{state="busy"} 2000' in body
        assert b"fafo_metrics_truncated 998000" in body
    finally:
        pub.close()


def test_mailbox_keeps_only_the_newest_snapshot(tmp_path):
    cfg = _cfg(tmp_path, MetricsCfg(enabled=True))
    seen = []

    class Srv:
        def publish(self, body):
            seen.append(body)

    import fafo.metrics_server as ms

    gate = threading.Event()
    real = ms.render_metrics

    def slow(snap, now, views=None, usage=None):
        gate.wait(5)
        return real(snap, now, views, usage=usage)

    pub = MetricsPublisher(cfg, Srv())
    ms_render = ms.render_metrics
    ms.render_metrics = slow
    try:
        pub(_huge(1), 1.0)
        time.sleep(0.2)  # the worker is inside the first render
        for n in (2, 3, 4, 5):
            pub(_huge(n), 1.0)  # each replaces the one before it: nothing queues
        gate.set()
        assert _wait(lambda: len(seen) >= 2)
        time.sleep(0.3)
        assert len(seen) == 2  # the first, then only the newest
        assert b'fafo_sessions{state="busy"} 5' in seen[-1]
    finally:
        gate.set()
        ms.render_metrics = ms_render
        pub.close()


def test_close_joins_the_worker(tmp_path):
    cfg = _cfg(tmp_path, MetricsCfg(enabled=True))
    pub = MetricsPublisher(cfg, MetricsServer(cfg.metrics, tmp_path / "x.sock"))
    worker = pub._worker
    assert worker.is_alive()
    pub.close()
    assert not worker.is_alive()
    pub(_huge(1), 1.0)  # after close: ignored, never raises


def _usage_cfg(tmp_path):
    from fafo.usage import ProviderCap, UsagePolicy

    cfg = _cfg(tmp_path, MetricsCfg(enabled=True))
    return dataclasses.replace(
        cfg, usage=UsagePolicy(providers=(("claude", ProviderCap(day_cap=100)),))
    )


def _usage_data(tokens):
    from fafo.usage import UsageData

    return UsageData((("2023-11-14", "claude", "sid", (tokens, 0, 0, 0)),))


def _published(cfg, tmp_path, usage):
    seen = []

    class Srv:
        def publish(self, body):
            seen.append(body)

    pub = MetricsPublisher(cfg, Srv())
    try:
        pub(_huge(1), 1_700_000_000.0, usage=usage)
        assert _wait(lambda: seen)
    finally:
        pub.close()
    return seen[-1]


def test_usage_cap_reaches_attention_items_in_the_metrics(tmp_path):
    cfg = _usage_cfg(tmp_path)
    body = _published(cfg, tmp_path, _usage_data(90))
    assert b'fafo_attention_items{severity="warn"} 1' in body
    body = _published(cfg, tmp_path, _usage_data(100))
    assert b'fafo_attention_items{severity="crit"} 1' in body


def test_without_usage_data_no_usage_attention(tmp_path):
    body = _published(_usage_cfg(tmp_path), tmp_path, None)
    assert b'fafo_attention_items{severity="warn"} 0' in body
    assert b'fafo_attention_items{severity="crit"} 0' in body


def test_collector_hands_usage_to_the_hook(tmp_path):
    got = []

    def hook(snap, now, usage=None):
        got.append(usage)

    cfg = _usage_cfg(tmp_path)
    col = Collector(cfg, [One()], cfg.snapshot_path, on_snapshot=hook)
    t = _run(col)
    try:
        assert _wait(lambda: got)
        assert got[0] is not None and hasattr(got[0], "rows")
    finally:
        col.stop()
        t.join(5)


def test_close_while_rendering_publishes_nothing_and_drops_the_snapshot(tmp_path):
    import gc
    import weakref

    import fafo.metrics_server as ms

    cfg = _cfg(tmp_path, MetricsCfg(enabled=True))
    seen = []

    class Srv:
        def publish(self, body):
            seen.append(body)

    entered, gate = threading.Event(), threading.Event()
    real = ms.build_views

    def slow(*a, **k):
        entered.set()
        gate.wait(10)
        return real(*a, **k)

    pub = MetricsPublisher(cfg, Srv())
    pub._JOIN_S = 0.2  # the join is bounded: a slow worker is abandoned
    worker = pub._worker
    orig = ms.build_views
    ms.build_views = slow
    try:
        snap = _huge(3)
        ref = weakref.ref(snap)
        pub(snap, 1.0)
        del snap
        assert entered.wait(5)
        pub.close()  # returns although the worker is still inside build_views
        assert worker.is_alive()
        gate.set()
        worker.join(5)
        assert not worker.is_alive()
        gc.collect()
        assert seen == []  # nothing published after close
        assert ref() is None  # the retained snapshot is dropped
    finally:
        gate.set()
        ms.build_views = orig
        pub.close()


def _hook_calls(tmp_path, hook):
    cfg = _usage_cfg(tmp_path)
    col = Collector(cfg, [One()], cfg.snapshot_path, on_snapshot=hook)
    t = _run(col)
    return col, t


def test_two_argument_hook_still_receives_snapshots_with_usage_enabled(tmp_path):
    got = []

    def hook(snap, now):
        got.append(now)

    col, t = _hook_calls(tmp_path, hook)
    try:
        assert _wait(lambda: len(got) >= 2)  # called every tick, not failing silently
    finally:
        col.stop()
        t.join(5)


def test_keyword_and_var_keyword_hooks_receive_usage(tmp_path):
    for make in (lambda g: (lambda snap, now, usage=None: g.append(usage)),
                 lambda g: (lambda snap, now, **kw: g.append(kw.get("usage")))):
        got = []
        col, t = _hook_calls(tmp_path, make(got))
        try:
            assert _wait(got.copy)  # a copy is truthy once the hook has run
            assert got[0] is not None and hasattr(got[0], "rows")
        finally:
            col.stop()
            t.join(5)


def test_usage_totals_reach_the_published_metrics(tmp_path):
    cfg = _usage_cfg(tmp_path)
    body = _published(cfg, tmp_path, _usage_data(90))
    assert b'fafo_usage_tokens{provider="claude",kind="input"} 90' in body
    assert b'fafo_usage_inexact{provider="claude"} 0' in body


def test_without_usage_data_no_usage_series_are_published(tmp_path):
    body = _published(_usage_cfg(tmp_path), tmp_path, None)
    assert b"fafo_usage_tokens{" not in body
