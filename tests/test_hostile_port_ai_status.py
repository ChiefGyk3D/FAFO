"""Hostile-input regression tests ported from the old ai-status test suite (FAFO#109).

The old suite fed hostile job files, process names and model names through the table and the
status line. FAFO has two independent layers for every such value:

- the source (collector) layer, which cleans text before it enters a snapshot, and
- the render layer (render/view.py `_s`), which cleans every snapshot string again before output.

Each class is tested at both layers, so reverting either one turns a test red on its own.
The CLI test is end to end and covers the composed output only.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime

from fafo.config import SourceCfg
from fafo.model import SNAPSHOT_VERSION, JobRow, JobSummary, Proc, Snapshot
from fafo.render.line import render_line
from fafo.render.table import format_table
from fafo.render.view import build_views
from fafo.source import Ctx
from fafo.sources import codex as codex_source
from fafo.sources.codex import CodexSource
from fafo.sources.codex_jobs import CodexJobsSource
from fafo.sources.ollama import HttpResponse, OllamaSource
from fafo.store import write_snapshot

NOW = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC).timestamp()
ESC = chr(27)
BEL = chr(7)
NUL = chr(0)
TAB = chr(9)
NL = chr(10)
URL = "http://localhost:11434"
CTX = Ctx(cfg=SourceCfg(), clock=lambda: NOW, log=logging.getLogger("test.hostile_port"))
RUN_A = "A" * 50
SHOW_ARGS = {"exec", "resume", "--resume", "--model"}
HOSTILE_KIND = "res" + ESC + "]0;pwn" + BEL + "c"
HOSTILE_PHASE = "do" + ESC + "[2Jne"
HOSTILE_TITLE = (
    ESC
    + "[31mRED"
    + ESC
    + "[0m "
    + ESC
    + "[2J"
    + ESC
    + "[HX"
    + TAB
    + "tab"
    + NL
    + "newline"
    + BEL
    + "bell"
    + NUL
    + "nul "
    + "A" * 120
)
HOSTILE_MODEL = "reg.example/org/evil" + ESC + "[31m" + BEL + "model:latest"
HOSTILE_CMD = "ev" + chr(1) + chr(2) + "il;rm$(id)" + chr(3) + "bad café " + ESC + "[0m"


def _control_chars(text: str) -> list[str]:
    """Characters a terminal would act on. The newline is excluded because a table needs it."""
    return [c for c in text if (ord(c) < 32 and c != NL) or ord(c) == 127 or 0x80 <= ord(c) < 0xA0]


def _iso(offset_s: float) -> str:
    return datetime.fromtimestamp(NOW + offset_s, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hostile_job(pid: int) -> str:
    """The old hostile.json.in fixture, as a running job with a live pid."""
    return json.dumps(
        {
            "status": "running",
            "phase": HOSTILE_PHASE,
            "pid": pid,
            "kindLabel": HOSTILE_KIND,
            "title": HOSTILE_TITLE,
            "startedAt": _iso(-60),
        }
    )


class _Fake:
    """Stands in for the HTTP getter: /api/ps returns the hostile model, /api/version is fine."""

    def __call__(self, url, timeout, max_bytes):
        if url.endswith("/api/ps"):
            body = {"models": [{"name": HOSTILE_MODEL}]}
            return HttpResponse(200, json.dumps(body).encode())
        return HttpResponse(200, b'{"version":"0.0.0"}')


def _render(snap: Snapshot) -> tuple[str, str]:
    table = format_table(build_views(snap, NOW))
    line = render_line(snap, NOW, width=200, color=False, stale_after=1e9, quiet=False)
    return table, line


def test_guard_bites_on_raw_controls():
    # Negative case: the guard must flag a raw tab, escape and bell, or the tests prove nothing.
    assert _control_chars("a" + TAB + "b") == [TAB]
    assert _control_chars(ESC + "[31m") == [ESC]
    assert _control_chars("x" + BEL) == [BEL]
    assert _control_chars("plain " + NL + "text") == []


# ---- Codex plugin job file (old hostile.json.in) ----


def test_codex_job_source_cleans_title_kind_and_phase(tmp_path):
    jd = tmp_path / "jobs"
    jd.mkdir(mode=0o700)
    p = jd / "hostile.json"
    p.write_text(_hostile_job(os.getpid()), encoding="utf-8")
    p.chmod(0o600)
    jobs = CodexJobsSource(str(jd), show_titles=True).collect(CTX).jobs
    assert jobs is not None and jobs.running == 1, "hostile job was not collected"
    row = jobs.rows[0]
    assert _control_chars(row.title) == [] and RUN_A not in row.title and "RED" in row.title
    assert len(row.title) <= 60
    assert row.kind == "" and row.phase == "", "labels with controls must be dropped"
    assert "pwn" not in repr(jobs)


def test_codex_job_render_cleans_raw_values_end_to_end_text():
    raw = JobRow("running", 30.0, HOSTILE_KIND, HOSTILE_PHASE, HOSTILE_TITLE)
    snap = Snapshot(
        version=SNAPSHOT_VERSION,
        taken=NOW,
        host={},
        jobs=JobSummary(running=1, done=0, failed=0, rows=[raw]),
    )
    table, line = _render(snap)
    assert _control_chars(table) == [] and _control_chars(line) == []
    assert "RED" in table and RUN_A not in table
    assert "pwn" not in table and "[2J" not in table
    assert max(len(r) for r in table.split(NL)) <= 100, "table must fit its width"


# ---- Ollama model name (old ps-hostile.json) ----


def test_ollama_source_cleans_model_name():
    res = OllamaSource(URL, http=_Fake()).collect(CTX)
    name = res.llms[0].models[0].name
    assert _control_chars(name) == [] and "pwn" not in name and name.startswith("reg.example")


def test_ollama_render_cleans_raw_model_name():
    res = OllamaSource(URL, http=_Fake()).collect(CTX)
    server = res.llms[0]
    raw_model = dataclasses.replace(server.models[0], name=HOSTILE_MODEL)
    server = dataclasses.replace(server, models=[raw_model])
    snap = Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, llms=[server])
    table, line = _render(snap)
    assert _control_chars(table) == [] and _control_chars(line) == []
    assert "evil" in table and "model:latest" in table


# ---- Process command (old ps-hostile names: control bytes, shell text, high bytes) ----


def test_process_render_keeps_shell_text_inert_and_strips_controls():
    proc = Proc(
        pid=500,
        ppid=100,
        session_pid=None,
        agent="claude",
        cmd=HOSTILE_CMD,
        cpu=1.0,
        rss=1000,
        started=NOW - 60,
    )
    snap = Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, procs=[proc])
    table, _ = _render(snap)
    assert _control_chars(table) == []
    assert "il;rm$(id)" in table, "shell text must stay as inert text"


def test_cli_table_output_is_clean_end_to_end(tmp_path):
    proc = Proc(
        pid=500,
        ppid=100,
        session_pid=None,
        agent="claude",
        cmd=HOSTILE_CMD,
        cpu=1.0,
        rss=1000,
        started=NOW - 60,
    )
    snap = Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, procs=[proc])
    snap_path = tmp_path / "snap.json"

    write_snapshot(snap_path, snap)
    snap_path.chmod(0o600)
    cfg = tmp_path / "cfg.toml"
    cfg.write_text("", encoding="utf-8")
    cfg.chmod(0o600)
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "fafo.cli",
            "table",
            "--config",
            str(cfg),
            "--snapshot",
            str(snap_path),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr[-300:]
    assert _control_chars(run.stdout) == []
    assert "il;rm$(id)" in run.stdout


# ---- Codex process table (source layer; the reviewer's gap on PR #122) ----


class _StubProc:
    """The psutil.Process methods CodexSource reads, with a hostile command line."""

    def __init__(self, pid, argv):
        self.pid = pid
        self._argv = argv

    def ppid(self):
        return 1

    def cmdline(self):
        return list(self._argv)

    def cpu_percent(self, interval=None):
        return 1.5

    def memory_info(self):
        return type("Mem", (), {"rss": 4096})()

    def create_time(self):
        return 100.0


def test_codex_process_source_cleans_hostile_argv_before_render():
    argv = [
        "codex",
        "exec",
        "--model",
        "ev" + chr(1) + chr(2) + "il;rm$(id)" + chr(3) + "café",
        ESC + "[31mred" + BEL,
    ]
    result = CodexSource(lister=lambda: [_StubProc(500, argv)], show_args=SHOW_ARGS).collect(CTX)
    assert len(result.procs) == 1, "codex process was not collected"
    cmd = result.procs[0].cmd
    assert _control_chars(cmd) == [], "source layer must strip controls from the command"
    assert "il;rm$(id)" in cmd, "shell text must stay as inert text"
    assert ESC not in cmd and BEL not in cmd
    assert "<arg>" in cmd, "a positional argument that is not shown must stay masked"


def test_codex_process_source_does_not_trust_redaction_alone(monkeypatch):
    # The source cleans its own output too: if the redactor ever passed controls through, the
    # command must still come out clean. This is the layer that the argv test cannot reach.
    hostile = "codex --model ev" + chr(1) + "il;rm$(id)" + chr(3) + " " + ESC + "[31mred" + BEL
    monkeypatch.setattr(codex_source, "redact_argv", lambda *a, **k: hostile)
    argv = ["codex", "exec"]
    result = CodexSource(lister=lambda: [_StubProc(500, argv)], show_args=SHOW_ARGS).collect(CTX)
    cmd = result.procs[0].cmd
    assert _control_chars(cmd) == [] and ESC not in cmd and BEL not in cmd
    assert "il;rm$(id)" in cmd
