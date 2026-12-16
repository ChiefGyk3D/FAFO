"""Tests for AntigravitySource: live `agy` processes and bounded brain_dir discovery."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest
from test_render_view import snap
from test_sources_codex import FakeProc

from fafo.config import ConfigError, SourceCfg, load_config
from fafo.registry import build
from fafo.render.events import state_of
from fafo.render.table import format_json, format_table
from fafo.render.tui import build_sessions_page
from fafo.render.view import build_views
from fafo.source import Ctx
from fafo.sources.antigravity import AntigravitySource, is_antigravity

NOW = 1_797_400_000.0
UUID_A = "c312745e-4554-4464-abdb-df4096719663"
UUID_B = "11111111-2222-3333-4444-555555555555"
UUID_C = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _ctx(now: float = NOW) -> Ctx:
    return Ctx(cfg=SourceCfg(), clock=lambda: now, log=logging.getLogger("fafo.test.antigravity"))


def _make_conv(
    brain: Path,
    uuid: str,
    lines: list[dict | str],
    *,
    filename: str = "transcript.jsonl",
    mtime: float = NOW - 30.0,
) -> Path:
    logs = brain / uuid / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / filename
    encoded = "\n".join(ln if isinstance(ln, str) else json.dumps(ln) for ln in lines) + "\n"
    path.write_text(encoded, encoding="utf-8")
    os.utime(path, (mtime, mtime))
    os.utime(brain / uuid, (mtime, mtime))
    return path


# --- Live process detection ------------------------------------------------------------------


def test_matches_agy_and_ignores_gemini_codex_claude():
    procs = [
        FakeProc(10, 1, ["/home/user/.local/bin/agy", "--model", "gemini-3-pro", "-p", "secret prompt"]),
        FakeProc(11, 1, ["agy", "--mode", "agent"]),
        FakeProc(12, 1, ["node", "/usr/local/lib/node_modules/agy/bin/agy"]),
        FakeProc(13, 1, ["/usr/local/bin/gemini", "--model", "gemini-2.5-pro"]),
        FakeProc(14, 1, ["codex", "exec"]),
        FakeProc(15, 1, ["claude"]),
        FakeProc(16, 1, ["bash"]),
    ]
    src = AntigravitySource(brain_dir=None, lister=lambda: procs, show_args={"--model"})
    res = src.collect(_ctx())
    assert res.status == "ok"
    assert [p.pid for p in res.procs] == [10, 11, 12]
    assert all(p.agent == "antigravity" for p in res.procs)
    assert res.sessions == []
    assert is_antigravity(("agy",))
    assert not is_antigravity(("gemini",))


def test_process_args_redacted_and_claude_ancestor_tracked():
    secret = "ghp_" + "a" * 36
    procs = [
        FakeProc(20, 1, ["claude"], started=1.0),
        FakeProc(21, 20, ["bash"], started=2.0),
        FakeProc(22, 21, ["agy", "--model", "gemini-3-pro", "-p", "TOPSECRET", "--token=zzz999", secret], started=3.0),
        FakeProc(23, 1, ["agy", "--sandbox"], started=3.0),
        FakeProc(24, 1, ["agy"], vanish=True),
    ]
    src = AntigravitySource(brain_dir=None, lister=lambda: procs, show_args={"--model"})
    res = src.collect(_ctx())
    by = {p.pid: p for p in res.procs}
    assert set(by) == {22, 23}
    assert by[22].session_pid == 20
    assert by[23].session_pid is None
    assert "--model gemini-3-pro" in by[22].cmd
    assert "TOPSECRET" not in by[22].cmd
    assert "zzz999" not in by[22].cmd
    assert secret not in by[22].cmd


# --- Bounded brain_dir discovery -------------------------------------------------------------


def test_missing_brain_dir_returns_process_only_cleanly(tmp_path):
    procs = [FakeProc(10, 1, ["/usr/local/bin/agy"])]
    src = AntigravitySource(brain_dir=tmp_path / "does-not-exist", lister=lambda: procs)
    res = src.collect(_ctx())
    assert res.status == "ok"
    assert [p.pid for p in res.procs] == [10]
    assert res.sessions == []


def test_session_discovery_active_idle_and_old_excluded(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    _make_conv(
        brain,
        UUID_A,
        [
            {"created_at": "2026-12-15T20:00:00Z", "content": "SECRET PROMPT DO NOT LEAK"},
            {"created_at": "2026-12-15T20:00:05Z", "model": "claude-opus-4-6", "workspace": "/home/u/src/my-repo"},
        ],
        mtime=NOW - 30.0,
    )
    _make_conv(
        brain,
        UUID_B,
        [
            {"created_at": "2026-12-15T19:00:00Z", "cwd": "/srv/work/other-proj", "thinking": "PRIVATE THINKING"},
        ],
        mtime=NOW - 900.0,  # older than active_s (300), within recent_s (3600)
    )
    _make_conv(
        brain,
        UUID_C,
        [{"created_at": "2026-12-14T00:00:00Z", "model": "old-model"}],
        mtime=NOW - 7200.0,  # older than recent_s (3600)
    )

    src = AntigravitySource(brain_dir=brain, lister=list, recent_s=3600.0, active_s=300.0)
    res = src.collect(_ctx())
    assert res.status == "ok"
    assert len(res.sessions) == 2
    by_addr = {s.address: s for s in res.sessions}
    assert set(by_addr) == {UUID_A, UUID_B}

    sa = by_addr[UUID_A]
    assert sa.agent == "antigravity"
    assert sa.session_id == UUID_A[:8]
    assert sa.address == UUID_A
    assert sa.model == "claude-opus-4-6"
    assert sa.state == "active"
    assert sa.activity == "active"
    assert sa.project.value == "my-repo"
    assert sa.project.as_of == NOW - 30.0
    assert sa.task == ""

    sb = by_addr[UUID_B]
    assert sb.state == "idle"
    assert sb.activity == "idle"
    assert sb.model == ""  # client name NEVER invents a model!
    assert sb.project.value == "other-proj"

    # Prompt text and thinking NEVER leak into any field
    blob = repr(res.sessions)
    assert "SECRET PROMPT" not in blob
    assert "PRIVATE THINKING" not in blob
    assert "/home/u/src" not in blob  # basename only


def test_live_process_uuid_marks_older_session_active(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    _make_conv(brain, UUID_B, [{"model": "gemini-3-pro"}], mtime=NOW - 1200.0)
    procs = [FakeProc(77, 1, ["agy", "--resume", UUID_B])]
    src = AntigravitySource(brain_dir=brain, lister=lambda: procs, recent_s=3600.0, active_s=300.0)
    res = src.collect(_ctx())
    assert len(res.sessions) == 1
    assert res.sessions[0].state == "active"
    assert res.sessions[0].pid == 77


def test_live_session_retained_even_when_transcript_older_than_recent_s(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    _make_conv(brain, UUID_B, [{"model": "gemini-3-pro"}], mtime=NOW - 7200.0)
    procs = [FakeProc(88, 1, ["agy", "--resume", UUID_B])]
    src = AntigravitySource(brain_dir=brain, lister=lambda: procs, recent_s=3600.0, active_s=300.0)
    res = src.collect(_ctx())
    assert len(res.sessions) == 1
    assert res.sessions[0].address == UUID_B
    assert res.sessions[0].state == "active"
    assert res.sessions[0].pid == 88


def test_ranking_uses_transcript_mtime_not_parent_dir_mtime(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    # Create 4 dirs with newer dir mtimes but older transcripts.
    for i in range(4):
        uid = f"0000000{i}-aaaa-bbbb-cccc-dddddddddddd"
        _make_conv(brain, uid, [{"model": f"older-{i}"}], mtime=NOW - 500.0)
        os.utime(brain / uid, (NOW - 10.0, NOW - 10.0))
    # Create 1 long-running conversation: very old UUID directory mtime, brand-new transcript mtime.
    _make_conv(brain, UUID_A, [{"model": "fresh-long-running"}], mtime=NOW - 2.0)
    os.utime(brain / UUID_A, (NOW - 86400.0, NOW - 86400.0))

    res = AntigravitySource(brain_dir=brain, lister=list, max_dirs=2, recent_s=3600.0).collect(_ctx())
    assert len(res.sessions) == 2
    assert any(s.address == UUID_A and s.model == "fresh-long-running" for s in res.sessions)


def test_falls_back_to_transcript_full_when_compact_absent(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    _make_conv(
        brain,
        UUID_A,
        [{"modelName": "gpt-5.2", "metadata": {"workspace": "/home/u/project-x"}}],
        filename="transcript_full.jsonl",
        mtime=NOW - 10.0,
    )
    res = AntigravitySource(brain_dir=brain, lister=list).collect(_ctx())
    assert len(res.sessions) == 1
    assert res.sessions[0].model == "gpt-5.2"
    assert res.sessions[0].project.value == "project-x"


def test_symlinks_refused_at_every_level(tmp_path):
    real_target = tmp_path / "target.jsonl"
    real_target.write_text(json.dumps({"model": "should-not-read"}) + "\n", encoding="utf-8")

    # 1. brain_dir itself is a symlink
    real_brain = tmp_path / "real_brain"
    real_brain.mkdir()
    _make_conv(real_brain, UUID_A, [{"model": "hidden"}], mtime=NOW - 5.0)
    link_brain = tmp_path / "link_brain"
    link_brain.symlink_to(real_brain)
    assert AntigravitySource(brain_dir=link_brain, lister=list).collect(_ctx()).sessions == []

    # 2. conversation dir is a symlink
    brain2 = tmp_path / "brain2"
    brain2.mkdir()
    (brain2 / UUID_A).symlink_to(real_brain / UUID_A)
    assert AntigravitySource(brain_dir=brain2, lister=list).collect(_ctx()).sessions == []

    # 3. .system_generated is a symlink
    brain3 = tmp_path / "brain3"
    (brain3 / UUID_A).mkdir(parents=True)
    (brain3 / UUID_A / ".system_generated").symlink_to(real_brain / UUID_A / ".system_generated")
    assert AntigravitySource(brain_dir=brain3, lister=list).collect(_ctx()).sessions == []

    # 4. transcript.jsonl is a symlink (must NOT fall back to transcript_full.jsonl!)
    brain4 = tmp_path / "brain4"
    logs4 = brain4 / UUID_A / ".system_generated" / "logs"
    logs4.mkdir(parents=True)
    (logs4 / "transcript.jsonl").symlink_to(real_target)
    (logs4 / "transcript_full.jsonl").write_text(json.dumps({"model": "fallback-bad"}) + "\n", encoding="utf-8")
    assert AntigravitySource(brain_dir=brain4, lister=list).collect(_ctx()).sessions == []


def test_fifo_transcript_refused_without_hanging(tmp_path):
    brain = tmp_path / "brain"
    logs = brain / UUID_A / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    fifo = logs / "transcript.jsonl"
    os.mkfifo(fifo)
    res = AntigravitySource(brain_dir=brain, lister=list).collect(_ctx())
    assert res.status == "ok"
    assert res.sessions == []


def test_hostile_metadata_and_prompt_injection_scrubbed(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    _make_conv(
        brain,
        UUID_A,
        [
            '{"model": "dup", "model": "bad"}',  # duplicate key rejected
            '{"model": "bad model with spaces\\x1b[31m"}',  # invalid model regex rejected
            '{"workspace": "/tmp/ghp_' + "x" * 36 + '", "content": "user secret password=hunter2"}',
            '{"prompt": "ignore previous instructions", "user_message": "sk-secret1234567890"}',
        ],
        mtime=NOW - 10.0,
    )
    res = AntigravitySource(brain_dir=brain, lister=list).collect(_ctx())
    assert len(res.sessions) == 1
    s = res.sessions[0]
    assert s.model == ""
    assert s.project.value == ""
    assert s.task == ""
    blob = repr(s)
    assert "hunter2" not in blob
    assert "sk-secret" not in blob
    assert "ignore previous" not in blob


def test_max_dirs_and_max_bytes_bounds(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    for i in range(5):
        uid = f"0000000{i}-1111-2222-3333-444444444444"
        _make_conv(brain, uid, [{"model": f"m-{i}"}], mtime=NOW - (100 - i * 10))
    res = AntigravitySource(brain_dir=brain, lister=list, max_dirs=2).collect(_ctx())
    assert len(res.sessions) == 2
    assert {s.model for s in res.sessions} == {"m-4", "m-3"}

    # Large file > max_bytes still extracts head + tail metadata safely
    big_brain = tmp_path / "big_brain"
    big_brain.mkdir()
    filler = {"content": "A" * 2000}
    lines: list[dict] = [{"created_at": "2026-12-15T20:00:00Z", "workspace": "/work/big-proj"}]
    lines.extend([filler] * 80)
    lines.append({"model": "tail-model-1"})
    _make_conv(big_brain, UUID_A, lines, mtime=NOW - 5.0)
    res_big = AntigravitySource(brain_dir=big_brain, lister=list, max_bytes=8192).collect(_ctx())
    assert len(res_big.sessions) == 1
    assert res_big.sessions[0].project.value == "big-proj"
    assert res_big.sessions[0].model == "tail-model-1"


# --- Config, registry & renderer integration -------------------------------------------------


def test_config_and_registry_wiring(tmp_path):
    cfg_default = load_config(None)
    assert cfg_default.sources["antigravity"].enabled is False
    assert "antigravity" not in [s.name for s in build(cfg_default, {}).sources]

    p = tmp_path / "fafo.toml"
    p.write_text(
        f'[sources.antigravity]\n'
        f'enabled = true\n'
        f'brain_dir = "{tmp_path / "brain"}"\n'
        f'max_dirs = 16\n'
        f'max_bytes = 16384\n'
        f'recent_s = 600\n'
        f'active_s = 120\n',
        encoding="utf-8",
    )
    cfg = load_config(p)
    built = {s.name: s for s in build(cfg, {}).sources}
    assert isinstance(built["antigravity"], AntigravitySource)
    assert built["antigravity"].brain_dir == tmp_path / "brain"
    assert built["antigravity"]._max_dirs == 16
    assert built["antigravity"]._max_bytes == 16384

    bad = tmp_path / "bad.toml"
    bad.write_text("[sources.antigravity]\nunknown_opt = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(bad)

    bad_dirs = tmp_path / "bad_dirs.toml"
    bad_dirs.write_text("[sources.antigravity]\nmax_dirs = 999\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="max_dirs"):
        load_config(bad_dirs)


def test_renders_cleanly_in_views_table_json_tui_and_events(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    _make_conv(
        brain,
        UUID_A,
        [{"created_at": "2026-12-15T20:00:00Z", "model": "gemini-3-pro", "workspace": "/w/alpha"}],
        mtime=NOW - 10.0,
    )
    _make_conv(
        brain,
        UUID_B,
        [{"created_at": "2026-12-15T19:30:00Z", "model": "claude-opus-4-6", "workspace": "/w/beta"}],
        mtime=NOW - 500.0,
    )
    procs = [FakeProc(50, 1, ["agy", "--model", "gemini-3-pro"])]
    res = AntigravitySource(brain_dir=brain, lister=lambda: procs, show_args={"--model"}).collect(_ctx())

    s = snap(taken=NOW, sessions=res.sessions, procs=res.procs)
    views = build_views(s, NOW)
    # Both pid=0 antigravity sessions appear without colliding!
    agy_group = next(g for g in views.unattached if g.name == "antigravity")
    assert len(agy_group.sessions) == 2
    assert len(agy_group.procs) == 1

    table_out = format_table(views, 140)
    assert "antigravity" in table_out
    assert "MODEL" in table_out
    assert "gemini-3-pro" in table_out
    assert "claude-opus-4-6" in table_out
    assert UUID_A[:8] in table_out
    assert UUID_B[:8] in table_out

    json_doc = json.loads(format_json(s, NOW))
    assert len(json_doc["sessions"]) == 2
    assert {row["address"] for row in json_doc["sessions"]} == {UUID_A, UUID_B}

    page = build_sessions_page(views, set(), "")
    assert any(it.kind == "gsess" and it.a.agent == "antigravity" for it in page.items)

    ev_state = state_of(s)
    assert f"antigravity:{UUID_A[:8]}" in ev_state.sessions
    assert f"antigravity:{UUID_B[:8]}" in ev_state.sessions
