"""Tests for AntigravityQuotaSource: agy usage --json, cache mode, hardening, rendering."""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
from datetime import datetime
from pathlib import Path

import pytest
from test_render_view import snap

from fafo.config import ConfigError, SourceCfg, load_config
from fafo.registry import build
from fafo.render.table import format_json, format_table
from fafo.render.tui import build_quota_page
from fafo.render.view import build_views
from fafo.source import Ctx
from fafo.sources.quota_antigravity import (
    MAX_BYTES,
    AntigravityQuotaSource,
    parse_usage_json,
)

# Timestamp just after 2026-12-16T00:00:00Z (matching the verified live capture).
NOW = datetime.fromisoformat("2026-12-16T00:11:42+00:00").timestamp()

VERIFIED_AGY_1_5_31 = {
    "conversation_id": "",
    "status": "SUCCESS",
    "duration_seconds": 0,
    "num_turns": 0,
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.9787330627441406,
                            "reset_time": "2026-12-22T14:18:19Z",
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.9498666524887085,
                            "reset_time": "2026-12-16T04:55:14Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 1,
                        },
                        {
                            "id": "3p-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 1,
                        },
                    ],
                },
            ]
        },
    },
}


def _ctx(now: float = NOW) -> Ctx:
    return Ctx(cfg=SourceCfg(), clock=lambda: now, log=logging.getLogger("fafo.test.agy_quota"))


def _write_cache(path: Path, data: bytes | dict, *, mtime: float | None = None) -> Path:
    raw = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(raw)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _make_script(tmp_path: Path, name: str, body: str) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(mode=0o700, exist_ok=True)
    script = bindir / name
    script.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    os.chmod(script, 0o700)
    return script


# --- Exact verified agy 1.5.31 parsing -------------------------------------------------------


def test_parses_verified_agy_1_5_31_via_fake_runner():
    payload = json.dumps(VERIFIED_AGY_1_5_31).encode("utf-8")
    seen_argv: list[list[str]] = []

    def fake_runner(argv, timeout, env):
        seen_argv.append(list(argv))
        return 0, payload

    src = AntigravityQuotaSource(binary="agy", runner=fake_runner)
    res = src.collect(_ctx())
    assert res.status == "ok"
    assert seen_argv == [["agy", "usage", "--json"]]

    q = res.quota["antigravity"]
    assert set(q) == {"gemini_5h", "gemini_weekly", "3p_5h", "3p_weekly"}

    assert q["gemini_5h"]["used_pct"] == 5.01
    assert q["gemini_5h"]["reset_time"] == "2026-12-16T04:55:14Z"
    assert q["gemini_5h"]["resets_in_s"] == int(
        datetime.fromisoformat("2026-12-16T04:55:14+00:00").timestamp() - NOW
    )
    assert q["gemini_5h"]["stale"] is False

    assert q["gemini_weekly"]["used_pct"] == 2.13
    assert q["gemini_weekly"]["reset_time"] == "2026-12-22T14:18:19Z"
    assert q["gemini_weekly"]["resets_in_s"] > 5 * 86400

    assert q["3p_5h"]["used_pct"] == 0.0
    assert q["3p_5h"]["reset_time"] is None
    assert q["3p_5h"]["resets_in_s"] is None

    assert q["3p_weekly"]["used_pct"] == 0.0
    assert q["3p_weekly"]["reset_time"] is None


def test_parses_verified_agy_1_5_31_via_cache_file(tmp_path):
    cdir = tmp_path / "cache"
    cdir.mkdir(mode=0o700)
    cache = _write_cache(cdir / "agy.json", VERIFIED_AGY_1_5_31, mtime=NOW - 30.0)
    res = AntigravityQuotaSource(usage_cache=cache).collect(_ctx())
    assert res.status == "ok"
    q = res.quota["antigravity"]
    assert q["gemini_5h"]["used_pct"] == 5.01
    assert q["gemini_weekly"]["used_pct"] == 2.13
    assert q["gemini_5h"]["as_of"] == NOW - 30.0
    assert q["gemini_5h"]["stale"] is False


def test_boundary_remaining_fractions():
    doc = json.loads(json.dumps(VERIFIED_AGY_1_5_31))
    doc["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = 0.0
    doc["command"]["data"]["groups"][0]["buckets"][1]["remaining_fraction"] = 0.5
    q = parse_usage_json(json.dumps(doc).encode("utf-8"), NOW)
    assert q["gemini_weekly"]["used_pct"] == 100.0
    assert q["gemini_5h"]["used_pct"] == 50.0


# --- Hostile inputs & fail-closed (never fabricates 0%) --------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"not json at all",
        b"\xff\xfe",  # invalid utf-8
        b'{"status": "SUCCESS", "status": "SUCCESS"}',  # duplicate key
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": NaN}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": Infinity}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": -Infinity}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": -0.01}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": 1.01}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": true}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": "0.5"}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": 0.5, "remaining_fraction": 0.5}]}]}}}',
        b'{"status": "ERROR", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": 0.5}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "other", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": 0.5}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "unknown-bucket", "remaining_fraction": 0.5}]}]}}}',
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": 0.5, "reset_time": "2026-12-16T04:55:14"}]}]}}}',  # naive TS
        b'{"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": 0.5}, {"id": "gemini-5h", "remaining_fraction": 0.4}]}]}}}',  # dup bucket id
        b"[" * 30 + b"]" * 30,  # too deep
        b" " * (MAX_BYTES + 1),  # oversize
    ],
)
def test_rejects_hostile_payloads_and_never_fabricates_zero(raw):
    src = AntigravityQuotaSource(runner=lambda argv, t, e: (0, raw))
    res = src.collect(_ctx())
    assert res.status == "down"
    assert res.quota == {}
    assert src.last_reason in ("corrupt", "schema", "too_large")


def test_fake_runner_timeout_and_nonzero_exit():
    def timed_out(argv, t, e):
        raise TimeoutError("timed out")

    src_to = AntigravityQuotaSource(runner=timed_out)
    res_to = src_to.collect(_ctx())
    assert res_to.status == "down"
    assert res_to.quota == {}
    assert src_to.last_reason == "timeout"

    src_err = AntigravityQuotaSource(runner=lambda argv, t, e: (2, b'{"secret":"nope"}'))
    res_err = src_err.collect(_ctx())
    assert res_err.status == "down"
    assert res_err.quota == {}
    assert src_err.last_reason == "exit_nonzero"


# --- Real subprocess execution & hardening ---------------------------------------------------


def test_real_subprocess_success_and_env_allowlist(tmp_path):
    os.chmod(tmp_path, 0o700)
    script = _make_script(
        tmp_path,
        "fake-agy",
        (
            "import json, os, sys\n"
            "assert sys.argv[1:] == ['usage', '--json']\n"
            "assert 'SUPER_SECRET_TOKEN' not in os.environ\n"
            f"print(json.dumps({VERIFIED_AGY_1_5_31!r}))\n"
        ),
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "SUPER_SECRET_TOKEN": "hunter2",
    }
    src = AntigravityQuotaSource(binary=str(script), timeout_s=5.0, env=env)
    res = src.collect(_ctx())
    assert res.status == "ok"
    assert res.quota["antigravity"]["gemini_5h"]["used_pct"] == 5.01


def test_real_subprocess_timeout_kills_group_and_returns_down(tmp_path):
    os.chmod(tmp_path, 0o700)
    script = _make_script(
        tmp_path,
        "hang-agy",
        "import time\ntime.sleep(30)\n",
    )
    src = AntigravityQuotaSource(binary=str(script), timeout_s=0.3, env={"PATH": "/usr/bin:/bin"})
    res = src.collect(_ctx())
    assert res.status == "down"
    assert res.quota == {}
    assert src.last_reason == "timeout"


def test_real_subprocess_oversize_stdout_rejected(tmp_path):
    os.chmod(tmp_path, 0o700)
    script = _make_script(
        tmp_path,
        "big-agy",
        f"import sys\nsys.stdout.write('x' * {MAX_BYTES + 4096})\n",
    )
    src = AntigravityQuotaSource(binary=str(script), timeout_s=5.0, env={"PATH": "/usr/bin:/bin"})
    res = src.collect(_ctx())
    assert res.status == "down"
    assert res.quota == {}
    assert src.last_reason == "too_large"


def test_real_subprocess_missing_or_unsafe_binary_refused(tmp_path, monkeypatch):
    os.chmod(tmp_path, 0o700)
    # Missing binary
    src_missing = AntigravityQuotaSource(binary=str(tmp_path / "no-such-agy"), env={"PATH": ""})
    res = src_missing.collect(_ctx())
    assert res.status == "down" and res.quota == {} and src_missing.last_reason == "missing_binary"

    # Relative path with slash
    src_rel = AntigravityQuotaSource(binary="./agy", env={"PATH": ""})
    res_rel = src_rel.collect(_ctx())
    assert res_rel.status == "down" and res_rel.quota == {}

    # Group-writable / world-writable binary refused (simulated via stat; never created permissive on disk)
    writable = _make_script(tmp_path, "unsafe-agy", "print('{}')")
    target = writable.resolve()
    real_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        if self == target:
            fields = list(st)
            fields[stat.ST_MODE] = stat.S_IFREG | 0o770
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(Path, "stat", fake_stat)
    res_w = AntigravityQuotaSource(binary=str(writable), env={"PATH": ""}).collect(_ctx())
    assert res_w.status == "down" and res_w.quota == {}


# --- Cache file security & staleness ---------------------------------------------------------


def test_cache_missing_stale_symlink_mode_and_fifo(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    cdir = tmp_path / "cache"
    cdir.mkdir(mode=0o700)

    # Missing -> absent
    res_abs = AntigravityQuotaSource(usage_cache=cdir / "missing.json").collect(_ctx())
    assert res_abs.status == "absent" and res_abs.quota == {}

    # Stale cache -> status="stale", preserves real used_pct, marks stale
    stale_file = _write_cache(cdir / "stale.json", VERIFIED_AGY_1_5_31, mtime=NOW - 3600.0)
    res_stale = AntigravityQuotaSource(usage_cache=stale_file, stale_after_s=1800.0).collect(_ctx())
    assert res_stale.status == "stale"
    q = res_stale.quota["antigravity"]
    assert q["stale"] == 1
    assert q["gemini_5h"]["stale"] is True
    assert q["gemini_5h"]["used_pct"] == 5.01

    # Symlink cache refused
    link = cdir / "link.json"
    link.symlink_to(stale_file)
    res_link = AntigravityQuotaSource(usage_cache=link).collect(_ctx())
    assert res_link.status == "down" and res_link.quota == {}

    # Symlinked cache parent directory refused (O_NOFOLLOW on dir)
    fresh_file = _write_cache(cdir / "fresh.json", VERIFIED_AGY_1_5_31, mtime=NOW - 10.0)
    assert fresh_file.exists()
    dir_link = tmp_path / "cache_link"
    dir_link.symlink_to(cdir)
    res_dlink = AntigravityQuotaSource(usage_cache=dir_link / "fresh.json").collect(_ctx())
    assert res_dlink.status == "down" and res_dlink.quota == {}

    # Group-readable file mode refused (simulated via fstat; stays 0o600 on disk)
    perm = _write_cache(cdir / "perm.json", VERIFIED_AGY_1_5_31, mtime=NOW - 10.0)
    real_fstat = os.fstat

    def fake_file_fstat(fd):
        st = real_fstat(fd)
        if stat.S_ISREG(st.st_mode):
            fields = list(st)
            fields[stat.ST_MODE] = stat.S_IFREG | stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP
            return os.stat_result(fields)
        return st

    with monkeypatch.context() as mp:
        mp.setattr(os, "fstat", fake_file_fstat)
        src_perm = AntigravityQuotaSource(usage_cache=perm)
        res_perm = src_perm.collect(_ctx())
    assert res_perm.status == "down" and res_perm.quota == {} and src_perm.last_reason == "refused"

    # FIFO refused without hanging
    fifo = cdir / "pipe.json"
    os.mkfifo(fifo, mode=0o600)
    res_fifo = AntigravityQuotaSource(usage_cache=fifo).collect(_ctx())
    assert res_fifo.status == "down" and res_fifo.quota == {}

    # Corrupt file logs only reason word, never secret bytes
    corrupt = _write_cache(cdir / "corrupt.json", b"SECRET-CACHE-LEAK-9999", mtime=NOW - 10.0)
    res_c = AntigravityQuotaSource(usage_cache=corrupt).collect(_ctx())
    assert res_c.status == "down" and res_c.quota == {}
    assert "SECRET-CACHE-LEAK-9999" not in caplog.text

    # Group-writable parent directory refused (simulated via fstat; stays 0o700 on disk)
    bad_dir = tmp_path / "bad_dir"
    bad_dir.mkdir(mode=0o700)
    f_in_bad = _write_cache(bad_dir / "u.json", VERIFIED_AGY_1_5_31, mtime=NOW - 10.0)
    real_fstat = os.fstat

    def fake_dir_fstat(fd):
        st = real_fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            fields = list(st)
            fields[stat.ST_MODE] = stat.S_IFDIR | stat.S_IRWXU | stat.S_IWGRP
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "fstat", fake_dir_fstat)
    res_bd = AntigravityQuotaSource(usage_cache=f_in_bad).collect(_ctx())
    assert res_bd.status == "down" and res_bd.quota == {}


# --- Config, registry & renderer integration -------------------------------------------------


def test_config_and_registry_wiring(tmp_path):
    cfg_default = load_config(None)
    assert cfg_default.sources["antigravity_quota"].enabled is False
    assert cfg_default.sources["antigravity_quota"].interval_s == 60.0
    assert "antigravity_quota" not in [s.name for s in build(cfg_default, {}).sources]

    p = tmp_path / "fafo.toml"
    p.write_text(
        "[sources.antigravity_quota]\n"
        "enabled = true\n"
        'binary = "/usr/local/bin/agy"\n'
        "stale_after_s = 900\n"
        "timeout_s = 4\n",
        encoding="utf-8",
    )
    cfg = load_config(p)
    built = {s.name: s for s in build(cfg, {}).sources}
    src = built["antigravity_quota"]
    assert isinstance(src, AntigravityQuotaSource)
    assert src.binary == "/usr/local/bin/agy"
    assert src.stale_after_s == 900.0
    assert src.timeout_s == 4.0

    bad = tmp_path / "bad.toml"
    bad.write_text("[sources.antigravity_quota]\nbogus = true\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(bad)


def test_renders_cleanly_in_views_table_json_and_tui():
    payload = json.dumps(VERIFIED_AGY_1_5_31).encode("utf-8")
    res = AntigravityQuotaSource(runner=lambda argv, t, e: (0, payload)).collect(_ctx())
    s = snap(taken=NOW, quota=res.quota)
    views = build_views(s, NOW)
    assert len(views.quota) == 2
    by_name = {q.name: q for q in views.quota}
    assert set(by_name) == {"agy gemini", "agy 3p"}
    gem = by_name["agy gemini"]
    tp = by_name["agy 3p"]
    assert gem.stale is False and tp.stale is False
    assert gem.level == "ok" and tp.level == "ok"
    assert "5h 5%" in gem.text
    assert "weekly 2%" in gem.text
    assert "resets 6d" in gem.text
    assert "5h 0%" in tp.text
    assert "weekly 0%" in tp.text

    table_out = format_table(views, 160)
    assert "QUOTA [account]" in table_out
    assert "agy gemini" in table_out
    assert "agy 3p" in table_out

    json_doc = json.loads(format_json(s, NOW))
    assert json_doc["quota"]["antigravity"]["gemini_5h"]["used_pct"] == 5.01

    page = build_quota_page(views, "")
    assert len(page.items) == 2
    names = {page.cells(it)[1]["NAME"][0] for it in page.items}
    assert names == {"agy gemini", "agy 3p"}
    assert all(page.cells(it)[1]["USAGE"][1] == "fg" for it in page.items)


def test_split_antigravity_preserves_parent_stale_metadata():
    payload = json.dumps(VERIFIED_AGY_1_5_31).encode("utf-8")
    res = AntigravityQuotaSource(runner=lambda argv, t, e: (0, payload)).collect(_ctx())
    q = {"antigravity": {**res.quota["antigravity"], "stale": True}}
    views = build_views(snap(taken=NOW, quota=q), NOW)
    assert len(views.quota) == 2
    assert all(row.stale is True for row in views.quota)


def test_split_antigravity_rows_do_not_reuse_aggregate_sparkline():
    payload = json.dumps(VERIFIED_AGY_1_5_31).encode("utf-8")
    res = AntigravityQuotaSource(runner=lambda argv, t, e: (0, payload)).collect(_ctx())
    views = build_views(
        snap(taken=NOW, quota=res.quota),
        NOW,
        sparks={"antigravity": "▁▂▃▄", "agy gemini": "▁▃▅"},
    )
    by_name = {row.name: row for row in views.quota}
    assert by_name["agy gemini"].spark == "▁▃▅"
    assert by_name["agy 3p"].spark == ""
