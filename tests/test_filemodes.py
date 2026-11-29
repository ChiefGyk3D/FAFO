"""Group-writable files in a private single-member group (issue 151).

Hostile modes come from fake stat results and a patched os.fstat only; no file is ever created
with group or other bits.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from fafo import filemodes
from fafo.filemodes import here_bits_ok, private_group_ok, write_bits_ok

EUID = os.geteuid()
EGID = os.getegid()
ME = "me"


class FakeDb:
    def __init__(self, members=(), others=(), boom=False, many=0):
        self.members = list(members)
        self.others = list(others)  # uids of other passwd entries with the primary gid
        self.boom = boom
        self.many = many
        self.calls = 0

    def euid(self):
        return EUID

    def egid(self):
        return EGID

    def username(self):
        return ME

    def members_of(self, gid):
        self.calls += 1
        if self.boom:
            raise KeyError("no such group")
        return list(self.members)

    def passwd_gid_uids(self, gid):
        if self.boom:
            raise OSError("lookup failed")
        yield from self.others
        for i in range(self.many):
            yield EUID


def st(mode, uid=EUID, gid=EGID):
    return SimpleNamespace(st_mode=stat.S_IFREG | mode, st_uid=uid, st_gid=gid)


def test_private_single_member_group_accepted():
    assert private_group_ok(st(0o664), FakeDb()) is True
    assert private_group_ok(st(0o664), FakeDb(members=[ME])) is True


def test_second_group_member_rejected():
    assert private_group_ok(st(0o664), FakeDb(members=["other"])) is False
    assert private_group_ok(st(0o664), FakeDb(members=[ME, "other"])) is False


def test_second_passwd_entry_with_that_primary_gid_rejected():
    assert private_group_ok(st(0o664), FakeDb(others=[2000])) is False


def test_own_passwd_entry_does_not_count():
    assert private_group_ok(st(0o664), FakeDb(others=[EUID])) is True


def test_world_writable_rejected():
    assert private_group_ok(st(0o666), FakeDb()) is False
    assert private_group_ok(st(0o662), FakeDb()) is False


def test_gid_not_egid_rejected():
    assert private_group_ok(st(0o664, gid=EGID + 1), FakeDb()) is False


def test_lookup_exception_fails_closed():
    assert private_group_ok(st(0o664), FakeDb(boom=True)) is False


def test_oversized_passwd_scan_fails_closed():
    assert private_group_ok(st(0o664), FakeDb(many=filemodes.MAX_PASSWD_SCAN + 5)) is False


def test_cache_memoizes_per_gid_within_one_pass():
    db, cache = FakeDb(), {}
    assert private_group_ok(st(0o664), db, cache) is True
    assert private_group_ok(st(0o664), db, cache) is True
    assert db.calls == 1
    assert private_group_ok(st(0o664), db, {}) is True  # a new pass looks again
    assert db.calls == 2


def test_write_bits_ok_cases():
    db = FakeDb()
    assert write_bits_ok(st(0o644), False, db)
    assert write_bits_ok(st(0o664), False, db)
    assert not write_bits_ok(st(0o664), True, db)  # strict_file_modes restores the old rule
    assert not write_bits_ok(st(0o666), False, db)
    assert not write_bits_ok(st(0o646), False, db)
    assert not write_bits_ok(st(0o664), False, FakeDb(members=["x"]))
    assert not write_bits_ok(st(0o664), False, FakeDb(boom=True))
    assert not write_bits_ok(st(0o664, gid=7), False, db)


def test_here_bits_ok_cases():
    db = FakeDb()
    assert here_bits_ok(st(0o600), False, db)
    assert here_bits_ok(st(0o600), True, db)
    assert here_bits_ok(st(0o660), False, db)
    assert here_bits_ok(st(0o770), False, db)
    assert not here_bits_ok(st(0o660), True, db)
    assert not here_bits_ok(st(0o664), False, db)  # any other-user bit is never accepted
    assert not here_bits_ok(st(0o604), False, db)
    assert not here_bits_ok(st(0o666), False, db)
    assert not here_bits_ok(st(0o660), False, FakeDb(others=[3]))
    assert not here_bits_ok(st(0o660), False, FakeDb(boom=True))


# ---- wiring through the real sources, with a patched os.fstat only ----

def _patched_fstat(monkeypatch, mode, gid=None, uid=None):
    real = os.fstat

    def fake(fd):
        r = real(fd)
        return SimpleNamespace(
            st_mode=stat.S_IFREG | mode if stat.S_ISREG(r.st_mode) else r.st_mode | mode,
            st_uid=r.st_uid if uid is None else uid,
            st_gid=r.st_gid if gid is None else gid,
            st_size=r.st_size,
        )

    monkeypatch.setattr(os, "fstat", fake)


@pytest.fixture
def private_group(monkeypatch):
    db = FakeDb()
    monkeypatch.setattr(filemodes, "SYSTEM_DB", db)
    return db


def test_ledger_accepts_group_writable_in_private_group(tmp_path, monkeypatch, private_group):
    from fafo.sources.ledger import _open_ledger

    p = tmp_path / "l.jsonl"
    p.write_text("{}\n")
    _patched_fstat(monkeypatch, 0o664)
    fd = _open_ledger(str(p))
    assert fd is not None
    os.close(fd)


def test_ledger_strict_and_hostile_cases_refuse(tmp_path, monkeypatch, private_group):
    from fafo.sources.ledger import _open_ledger

    p = tmp_path / "l.jsonl"
    p.write_text("{}\n")
    _patched_fstat(monkeypatch, 0o664)
    with pytest.raises(OSError):
        _open_ledger(str(p), strict=True)
    _patched_fstat(monkeypatch, 0o666)
    with pytest.raises(OSError):
        _open_ledger(str(p))
    _patched_fstat(monkeypatch, 0o664, uid=EUID + 1)
    with pytest.raises(OSError):
        _open_ledger(str(p))
    private_group.members = ["other"]
    _patched_fstat(monkeypatch, 0o664)
    with pytest.raises(OSError):
        _open_ledger(str(p))


def test_codex_jobs_read_fd(tmp_path, monkeypatch, private_group):
    from fafo.sources import codex_jobs as cj

    p = tmp_path / "j.json"
    p.write_text("{}")
    fd = os.open(str(p), os.O_RDONLY)
    try:
        _patched_fstat(monkeypatch, 0o664)
        assert cj._read_fd(fd) == b"{}"
        os.lseek(fd, 0, os.SEEK_SET)
        with pytest.raises(cj._Bad):
            cj._read_fd(fd, strict=True)
        _patched_fstat(monkeypatch, 0o666)
        with pytest.raises(cj._Bad):
            cj._read_fd(fd)
        _patched_fstat(monkeypatch, 0o664, gid=EGID + 1)
        with pytest.raises(cj._Bad):
            cj._read_fd(fd)
        _patched_fstat(monkeypatch, 0o664, uid=EUID + 1)
        with pytest.raises(cj._Bad):
            cj._read_fd(fd)
    finally:
        os.close(fd)


def test_options_parse_strict_file_modes():
    from fafo.config import ConfigError, _parse_options

    for src in ("codex", "codex_jobs", "ledger"):
        assert _parse_options(src, {"strict_file_modes": True})["strict_file_modes"] is True
        with pytest.raises(ConfigError) as e:
            _parse_options(src, {"strict_file_modes": "SECRETVALUE"})
        assert "SECRETVALUE" not in str(e.value)
    from fafo.config import OPTION_KEYS

    assert "strict_file_modes" not in OPTION_KEYS["claude_quota"]  # secret-bearing sources: no option
    assert "strict_file_modes" not in OPTION_KEYS["runners"]


def test_registry_passes_strict_file_modes():
    from fafo.config import SourceCfg
    from fafo.registry import _codex, _codex_jobs, _ledger

    class C:
        show_args = ()
        show_value_args = ()
        args_mode = "allowlist"
        snapshot_path = Path("/x/snap.json")

    for build, opts, attr in (
        (_codex_jobs, {"jobs_dir": "/x"}, "strict_file_modes"),
        (_ledger, {"ledger_path": "/x"}, "strict_file_modes"),
        (_codex, {}, "_strict_file_modes"),
    ):
        assert getattr(build(SourceCfg(True, 1, 1, dict(opts)), C(), {}), attr) is False
        assert getattr(build(SourceCfg(True, 1, 1, {**opts, "strict_file_modes": True}), C(), {}), attr) is True


def test_here_dir_group_writable_dir_and_file(tmp_path, monkeypatch, private_group):
    from fafo.sources import codex

    monkeypatch.setattr(codex, "_euid", lambda: os.geteuid())
    d = tmp_path / "here"
    d.mkdir(mode=0o700)
    f = d / "41.json"
    f.write_text("{}")
    f.chmod(0o600)
    _patched_fstat(monkeypatch, 0o770)
    # the directory passes (no exception, an empty list: the record itself is not valid JSON data)
    assert codex.read_here_dir(d, [41]) == []
    seen = []
    monkeypatch.setattr(codex, "_read_capped", lambda fd: seen.append(1) or None)
    codex.read_here_dir(d, [41])
    assert seen == [1]
    seen.clear()
    codex.read_here_dir(d, [41], strict=True)
    assert seen == []
    _patched_fstat(monkeypatch, 0o707)
    codex.read_here_dir(d, [41])
    assert seen == []


def test_helper_not_used_by_secret_bearing_paths():
    root = Path(filemodes.__file__).parent
    users = sorted(
        str(p.relative_to(root)) for p in root.rglob("*.py")
        if re.search(r"\b(private_group_ok|write_bits_ok|here_bits_ok)\b", p.read_text())
    )
    assert users == ["filemodes.py", "sources/codex.py", "sources/codex_jobs.py", "sources/ledger.py"]
    for secret in ("ghapi.py", "store.py", "sources/quota_claude.py", "sources/quota_codex.py"):
        assert "filemodes" not in (root / secret).read_text()
