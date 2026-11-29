"""Group-writable files in a private single-member group (issue 151).

The system databases are replaced by adapter-level fakes (the FakeDb interface of filemodes), and
the real adapter is exercised with fake pwd and grp modules. Hostile modes come from fake stat
results and a patched os.fstat only; no file is created with group or other bits.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from fafo import filemodes
from fafo.filemodes import (
    here_bits_ok,
    here_mode_reason,
    private_group_ok,
    write_bits_ok,
    write_mode_reason,
)

EUID = os.geteuid()
EGID = os.getegid()
ME = "me"


class FakeDb:
    """One private group named like the user. Every state is a plain attribute to change."""

    def __init__(self):
        self.login = ME
        self.primary = EGID
        self.direct = (ME, [])  # the direct lookup answer
        self.groups = [(EGID, ME, [])]  # the enumeration answer
        self.passwd = [(EUID, EGID)]
        self.boom = False
        self.group_calls = 0
        self.passwd_calls = 0
        self.acl = False  # an extended ACL on the descriptor
        self.acl_error = None  # an OSError raised by the ACL probe
        self.checkable = True

    def euid(self):
        return EUID

    def egid(self):
        return EGID

    def login_name(self):
        if self.boom:
            raise KeyError("no such user")
        return self.login

    def primary_gid(self):
        return self.primary

    def group_record(self, gid):
        self.group_calls += 1
        return self.direct

    def all_groups(self):
        return list(self.groups)

    def all_passwd(self):
        self.passwd_calls += 1
        return list(self.passwd)

    def acl_checkable(self):
        return self.checkable

    def has_extended_acl(self, fd):
        if self.acl_error is not None:
            raise self.acl_error
        return self.acl


def st(mode, uid=EUID, gid=EGID):
    return SimpleNamespace(st_mode=stat.S_IFREG | mode, st_uid=uid, st_gid=gid)


def ok(db=None, cache=None, clock=None, **kw):
    args = {"db": db or FakeDb(), "cache": cache, "fd": 3}
    if clock is not None:
        args["clock"] = clock
    return private_group_ok(st(0o664, **kw), **args)


def test_private_group_accepted():
    assert ok() is True
    db = FakeDb()
    db.direct = (ME, [ME])
    db.groups = [(EGID, ME, [ME])]
    assert ok(db) is True


def test_second_member_in_direct_record_refused():
    db = FakeDb()
    db.direct = (ME, ["other"])
    assert ok(db) is False


def test_second_member_in_enumerated_record_refused():
    db = FakeDb()
    db.groups = [(EGID, ME, [ME, "other"])]
    assert ok(db) is False


def test_duplicate_gid_records_refused():
    db = FakeDb()
    db.groups = [(EGID, ME, []), (EGID, "twin", ["other"])]
    assert ok(db) is False


def test_enumeration_missing_the_record_refused():
    db = FakeDb()
    db.groups = [(EGID + 5, "x", [])]  # direct lookup answers, enumeration omits it
    assert ok(db) is False


def test_enumeration_disagreeing_with_direct_lookup_refused():
    db = FakeDb()
    db.groups = [(EGID, "renamed", [])]
    assert ok(db) is False


def test_group_name_not_the_login_name_refused():
    db = FakeDb()
    db.direct = ("staff", [])
    db.groups = [(EGID, "staff", [])]
    assert ok(db) is False


def test_direct_record_name_disagreeing_with_the_enumeration_refused():
    db = FakeDb()
    db.direct = ("staff", [])  # the enumeration still shows the login name
    assert ok(db) is False


def test_gid_that_is_primary_but_not_the_effective_gid_refused():
    db = FakeDb()
    other = EGID + 1
    db.primary = other
    db.direct = (ME, [])
    db.groups = [(other, ME, [])]
    db.passwd = [(EUID, other)]
    assert private_group_ok(st(0o664, gid=other), db, fd=3) is False


def test_primary_group_mismatch_refused():
    db = FakeDb()
    db.primary = EGID + 1
    assert ok(db) is False


def test_second_passwd_entry_with_that_primary_gid_refused():
    db = FakeDb()
    db.passwd = [(EUID, EGID), (EUID + 1, EGID)]
    assert ok(db) is False


def test_own_passwd_entries_do_not_count():
    db = FakeDb()
    db.passwd = [(EUID, EGID), (EUID + 1, EGID + 9)]
    assert ok(db) is True


def test_world_writable_refused():
    assert private_group_ok(st(0o666), FakeDb(), fd=3) is False
    assert private_group_ok(st(0o662), FakeDb(), fd=3) is False


def test_gid_not_egid_refused():
    assert private_group_ok(st(0o664, gid=EGID + 1), FakeDb(), fd=3) is False


def test_owner_not_euid_refused():
    assert private_group_ok(st(0o664, uid=EUID + 1), FakeDb(), fd=3) is False


@pytest.mark.parametrize("bad", [True, str(EGID), float(EGID), None])
def test_non_int_gid_refused(bad):
    db = FakeDb()
    s = st(0o664)
    s.st_gid = bad
    assert private_group_ok(s, db, fd=3) is False


def test_bool_gid_refused_even_when_it_equals_egid(monkeypatch):
    db = FakeDb()
    db.egid = lambda: 1  # True == 1
    db.primary = 1
    db.direct = (ME, [])
    db.groups = [(1, ME, [])]
    s = st(0o664)
    s.st_gid = True
    assert private_group_ok(s, db, fd=3) is False


def test_lookup_exception_refuses():
    db = FakeDb()
    db.boom = True
    assert ok(db) is False


def test_group_database_larger_than_the_cap_refused():
    db = FakeDb()
    db.groups = [(EGID, ME, [])] + [(70000 + i, f"g{i}", []) for i in range(filemodes.MAX_DB_RECORDS)]
    assert ok(db) is False


def test_passwd_database_larger_than_the_cap_refused():
    db = FakeDb()
    db.passwd = [(EUID, EGID)] + [(70000 + i, 70000 + i) for i in range(filemodes.MAX_DB_RECORDS)]
    assert ok(db) is False


def test_slow_decision_refused():
    t = [0.0]

    def clock():
        t[0] += filemodes.DECISION_BUDGET_S / 2  # every look at the clock costs half the budget
        return t[0]

    assert ok(clock=clock) is False
    assert ok(clock=lambda: 0.0) is True  # the same database passes with a fast clock


def test_membership_change_between_opens_refuses_the_second():
    db, cache = FakeDb(), {}
    assert ok(db, cache) is True
    db.direct = (ME, ["newcomer"])
    db.groups = [(EGID, ME, ["newcomer"])]
    assert ok(db, cache) is False  # a positive decision is not reused


def test_duplicate_record_appearing_between_opens_refuses_the_second():
    db, cache = FakeDb(), {}
    assert ok(db, cache) is True
    db.groups = [(EGID, ME, []), (EGID, "twin", ["other"])]
    assert ok(db, cache) is False


def test_group_records_and_passwd_scan_are_read_again_on_every_open():
    db, cache = FakeDb(), {}
    assert ok(db, cache) is True
    assert ok(db, cache) is True
    assert (db.group_calls, db.passwd_calls) == (2, 2)


def test_passwd_change_between_two_opens_refuses_the_second():
    db, cache = FakeDb(), {}
    assert ok(db, cache) is True
    db.passwd = [(EUID, EGID), (EUID + 1, EGID)]
    assert ok(db, cache) is False


def test_clock_jump_during_an_empty_passwd_answer_refuses():
    """The last database call ends past the deadline: refuse although nothing was left to scan."""
    db = FakeDb()
    db.passwd = []
    t = [0.0]

    def clock():
        return t[0]

    real_all_passwd = db.all_passwd

    def slow_all_passwd():
        t[0] += filemodes.DECISION_BUDGET_S * 4
        return real_all_passwd()

    db.all_passwd = slow_all_passwd
    assert ok(db, clock=clock) is False
    assert ok(FakeDb(), clock=clock) is True  # the same answers with a fast clock accept


def test_slow_owner_check_refuses():
    t = [0.0]
    db = FakeDb()
    real_euid = db.euid

    def slow_euid():
        t[0] += filemodes.DECISION_BUDGET_S * 4
        return real_euid()

    db.euid = slow_euid
    assert ok(db, clock=lambda: t[0]) is False
    assert ok(FakeDb(), clock=lambda: 0.0) is True  # the same answers with a fast clock accept


def test_clock_jump_during_the_acl_probe_refuses():
    db = FakeDb()
    t = [0.0]
    db.has_extended_acl = lambda fd: t.__setitem__(0, 10.0) or False
    assert ok(db, clock=lambda: t[0]) is False


def test_extended_acl_refuses():
    db = FakeDb()
    db.acl = True
    assert ok(db) is False
    assert write_bits_ok(st(0o664), False, db, fd=3) is False
    assert here_bits_ok(st(0o660), False, db, fd=3) is False


def test_acl_probe_error_refuses():
    db = FakeDb()
    db.acl_error = PermissionError(errno.EACCES, "denied")
    assert ok(db) is False


def test_acl_not_checkable_turns_the_relaxation_off_but_not_the_strict_cases():
    db = FakeDb()
    db.checkable = False
    assert ok(db) is False
    assert write_bits_ok(st(0o664), False, db, fd=3) is False
    assert write_bits_ok(st(0o600), False, db, fd=3) is True
    assert write_bits_ok(st(0o644), False, db, fd=3) is True
    assert here_bits_ok(st(0o660), False, db, fd=3) is False
    assert here_bits_ok(st(0o600), False, db, fd=3) is True


def test_directories_follow_the_same_acl_rules():
    d = SimpleNamespace(st_mode=stat.S_IFDIR | 0o770, st_uid=EUID, st_gid=EGID)
    db = FakeDb()
    assert here_bits_ok(d, False, db, fd=3) is True
    db.acl = True
    assert here_bits_ok(d, False, db, fd=3) is False
    db.acl = False
    db.checkable = False
    assert here_bits_ok(d, False, db, fd=3) is False
    d.st_mode = stat.S_IFDIR | 0o700
    assert here_bits_ok(d, False, db, fd=3) is True


def test_missing_descriptor_refuses_the_relaxation():
    assert private_group_ok(st(0o664), FakeDb()) is False  # no fd given
    assert write_bits_ok(st(0o644), False, FakeDb()) is True  # the strict case needs none


def test_strict_rule_is_not_more_permissive():
    db = FakeDb()
    for mode in (0o620, 0o660, 0o664, 0o670, 0o666, 0o602):
        assert write_bits_ok(st(mode), True, db, fd=3) is False
    for mode in (0o660, 0o770, 0o640, 0o604, 0o606):
        assert here_bits_ok(st(mode), True, db, fd=3) is False


def test_real_adapter_acl_absent_accepts(monkeypatch):
    db = real_adapter(monkeypatch, [_user()], [_grp()])

    def probe(fd, name):
        assert name == "system.posix_acl_access"
        raise OSError(errno.ENODATA, "x")

    monkeypatch.setattr(os, "getxattr", probe, raising=False)
    assert db.has_extended_acl(3) is False
    assert private_group_ok(st(0o664), db, fd=3) is True


@pytest.mark.parametrize("err", [errno.ENOTSUP, errno.EOPNOTSUPP])
def test_real_adapter_acl_unsupported_keeps_the_strict_rule(monkeypatch, err):
    """A filesystem that cannot report ACLs is not shown to have none."""
    db = real_adapter(monkeypatch, [_user()], [_grp()])

    def probe(fd, name):
        raise OSError(err, "x")

    monkeypatch.setattr(os, "getxattr", probe, raising=False)
    assert private_group_ok(st(0o664), db, fd=3) is False
    assert write_bits_ok(st(0o664), False, db, fd=3) is False
    assert here_bits_ok(st(0o660), False, db, fd=3) is False
    assert write_bits_ok(st(0o644), False, db, fd=3) is True  # accepted under the strict rule
    assert write_bits_ok(st(0o600), False, db, fd=3) is True
    assert here_bits_ok(st(0o600), False, db, fd=3) is True


def test_real_adapter_acl_present_refuses(monkeypatch):
    db = real_adapter(monkeypatch, [_user()], [_grp()])
    monkeypatch.setattr(os, "getxattr", lambda fd, name: b"acl-bytes", raising=False)
    assert db.has_extended_acl(3) is True
    assert private_group_ok(st(0o664), db, fd=3) is False


@pytest.mark.parametrize("err", [errno.EACCES, errno.EBADF, errno.EIO])
def test_real_adapter_other_acl_errors_refuse(monkeypatch, err):
    db = real_adapter(monkeypatch, [_user()], [_grp()])

    def probe(fd, name):
        raise OSError(err, "x")

    monkeypatch.setattr(os, "getxattr", probe, raising=False)
    assert private_group_ok(st(0o664), db, fd=3) is False


def test_real_adapter_off_linux_or_without_getxattr_is_not_checkable(monkeypatch):
    db = real_adapter(monkeypatch, [_user()], [_grp()])
    monkeypatch.setattr(filemodes.sys, "platform", "linux")
    assert db.acl_checkable() is True
    monkeypatch.setattr(filemodes.sys, "platform", "darwin")
    assert db.acl_checkable() is False
    assert private_group_ok(st(0o664), db, fd=3) is False
    monkeypatch.setattr(filemodes.sys, "platform", "linux")
    monkeypatch.delattr(os, "getxattr")
    assert db.acl_checkable() is False
    assert private_group_ok(st(0o664), db, fd=3) is False


def test_file_specific_refusals_are_not_remembered_for_the_pass():
    """The first file has an extended ACL; a later file of the same group has none."""
    db, cache = FakeDb(), {}
    db.acl = True
    assert ok(db, cache) is False
    db.acl = False
    assert ok(db, cache) is True
    # a clock overrun while probing one file does not refuse the next file either
    t = [0.0]
    slow = FakeDb()
    slow.has_extended_acl = lambda fd: t.__setitem__(0, 10.0) or False
    assert ok(slow, cache, clock=lambda: t[0]) is False
    t[0] = 0.0
    assert ok(FakeDb(), cache, clock=lambda: t[0]) is True
    # the owner and the mode of one file are not remembered
    assert private_group_ok(st(0o664, uid=EUID + 1), FakeDb(), cache, fd=3) is False
    assert private_group_ok(st(0o666), FakeDb(), cache, fd=3) is False
    assert ok(FakeDb(), cache) is True
    assert private_group_ok(st(0o664), FakeDb(), cache) is False  # no descriptor
    assert ok(FakeDb(), cache) is True


def test_group_level_refusal_applies_to_every_later_file_in_the_pass():
    db, cache = FakeDb(), {}
    db.direct = (ME, ["other"])
    assert ok(db, cache) is False
    db.direct = (ME, [])
    assert ok(db, cache) is False  # same gid, same pass: not looked at again
    assert db.group_calls == 1
    assert ok(db, {}) is True  # a new pass looks again


def test_a_refusal_is_remembered_for_the_pass():
    db, cache = FakeDb(), {}
    db.direct = (ME, ["other"])
    assert ok(db, cache) is False
    db.direct = (ME, [])
    assert ok(db, cache) is False
    assert ok(db, {}) is True


def test_write_bits_ok_cases():
    db = FakeDb()
    assert write_bits_ok(st(0o644), False, db, fd=3)
    assert write_bits_ok(st(0o664), False, db, fd=3)
    assert not write_bits_ok(st(0o664), True, db, fd=3)  # strict_file_modes restores the old rule
    assert not write_bits_ok(st(0o666), False, db, fd=3)
    assert not write_bits_ok(st(0o646), False, db, fd=3)
    assert not write_bits_ok(st(0o664, gid=7), False, db, fd=3)
    db.direct = (ME, ["x"])
    assert not write_bits_ok(st(0o664), False, db, fd=3)


def test_here_bits_ok_cases():
    db = FakeDb()
    assert here_bits_ok(st(0o600), False, db, fd=3)
    assert here_bits_ok(st(0o600), True, db, fd=3)
    assert here_bits_ok(st(0o660), False, db, fd=3)
    assert here_bits_ok(st(0o770), False, db, fd=3)
    assert not here_bits_ok(st(0o660), True, db, fd=3)
    assert not here_bits_ok(st(0o664), False, db, fd=3)  # any other-user bit is never accepted
    assert not here_bits_ok(st(0o604), False, db, fd=3)
    assert not here_bits_ok(st(0o666), False, db, fd=3)
    db.passwd = [(EUID + 1, EGID)]
    assert not here_bits_ok(st(0o660), False, db, fd=3)


def test_reason_words_are_fixed():
    db = FakeDb()
    assert write_mode_reason(st(0o644), False, db, fd=3) is None
    assert write_mode_reason(st(0o666), False, db, fd=3) == "mode"
    assert write_mode_reason(st(0o664), True, db, fd=3) == "mode"
    db.direct = (ME, ["x"])
    assert write_mode_reason(st(0o664), False, db, fd=3) == "group_lookup"
    assert here_mode_reason(st(0o664), False, db, fd=3) == "mode"
    assert here_mode_reason(st(0o660), False, db, fd=3) == "group_lookup"


# ---- the real adapter, against fake pwd and grp modules ----

def _user(name=ME, uid=EUID, gid=EGID):
    return SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=gid)


def _grp(gid=EGID, name=ME, mem=()):
    return SimpleNamespace(gr_name=name, gr_gid=gid, gr_mem=list(mem))


class FakePwd:
    def __init__(self, users):
        self.users = users

    def getpwuid(self, uid):
        for u in self.users:
            if u.pw_uid == uid:
                return u
        raise KeyError(uid)

    def getpwall(self):
        return list(self.users)


class FakeGrp:
    def __init__(self, groups):
        self.groups = groups

    def getgrgid(self, gid):
        for g in self.groups:
            if g.gr_gid == gid:
                return g
        raise KeyError(gid)

    def getgrall(self):
        return list(self.groups)


def real_adapter(monkeypatch, users, groups):
    def no_acl(fd, name):
        raise OSError(errno.ENODATA, "no data")

    monkeypatch.setattr(os, "getxattr", no_acl, raising=False)
    monkeypatch.setattr(filemodes, "pwd", FakePwd(users))
    monkeypatch.setattr(filemodes, "grp", FakeGrp(groups))
    return filemodes._SystemDb()


def test_real_adapter_accepts_a_private_group(monkeypatch):
    db = real_adapter(monkeypatch, [_user()], [_grp()])
    assert private_group_ok(st(0o664), db, fd=3) is True


def test_real_adapter_refuses_two_records_with_one_gid(monkeypatch):
    db = real_adapter(monkeypatch, [_user(), _user("low", EUID + 1, EGID + 1)],
                      [_grp(), _grp(name="twin", mem=["low"])])
    assert private_group_ok(st(0o664), db, fd=3) is False


def test_real_adapter_refuses_a_name_that_is_not_the_login_name(monkeypatch):
    db = real_adapter(monkeypatch, [_user()], [_grp(name="staff")])
    assert private_group_ok(st(0o664), db, fd=3) is False


def test_real_adapter_refuses_a_second_account_with_the_primary_gid(monkeypatch):
    db = real_adapter(monkeypatch, [_user(), _user("other", EUID + 1, EGID)], [_grp()])
    assert private_group_ok(st(0o664), db, fd=3) is False


def test_real_adapter_refuses_when_the_group_is_unknown(monkeypatch):
    db = real_adapter(monkeypatch, [_user()], [_grp(gid=EGID + 3)])
    assert private_group_ok(st(0o664), db, fd=3) is False  # StopIteration-free: KeyError-like miss refuses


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


def test_ledger_refusals_carry_a_fixed_reason(tmp_path, monkeypatch, private_group):
    from fafo.sources.ledger import Refused, _open_ledger

    p = tmp_path / "l.jsonl"
    p.write_text("{}\n")

    def reason(**kw):
        with pytest.raises(Refused) as e:
            _open_ledger(str(p), **kw)
        return e.value.reason

    _patched_fstat(monkeypatch, 0o664)
    assert reason(strict=True) == "mode"
    _patched_fstat(monkeypatch, 0o666)
    assert reason() == "mode"
    _patched_fstat(monkeypatch, 0o664, uid=EUID + 1)
    assert reason() == "owner"
    private_group.direct = (ME, ["other"])
    _patched_fstat(monkeypatch, 0o664, uid=EUID)
    assert reason() == "group_lookup"


def test_ledger_warning_names_only_the_reason_word(tmp_path, monkeypatch, private_group, caplog):
    import logging

    from fafo.config import SourceCfg
    from fafo.source import Ctx
    from fafo.sources.ledger import LedgerSource

    p = tmp_path / "secretname.jsonl"
    p.write_text("{}\n")
    private_group.direct = (ME, ["other"])
    _patched_fstat(monkeypatch, 0o664)
    log = logging.getLogger("fafo-test-ledger")
    with caplog.at_level(logging.WARNING, logger=log.name):
        LedgerSource(str(p)).collect(Ctx(cfg=SourceCfg(), clock=lambda: 0.0, log=log))
    assert "ledger: refused (group_lookup)" in caplog.text
    assert "secretname" not in caplog.text and str(tmp_path) not in caplog.text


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


def test_codex_jobs_membership_change_between_two_files_refuses_the_second(
    tmp_path, monkeypatch, private_group
):
    from fafo.sources import codex_jobs as cj

    p = tmp_path / "j.json"
    p.write_text("{}")
    fd = os.open(str(p), os.O_RDONLY)
    cache: dict = {}
    try:
        _patched_fstat(monkeypatch, 0o664)
        assert cj._read_fd(fd, False, cache) == b"{}"
        private_group.direct = (ME, ["newcomer"])
        os.lseek(fd, 0, os.SEEK_SET)
        with pytest.raises(cj._Bad):
            cj._read_fd(fd, False, cache)
    finally:
        os.close(fd)


def test_options_parse_strict_file_modes():
    from fafo.config import OPTION_KEYS, ConfigError, _parse_options

    for src in ("codex", "codex_jobs", "ledger"):
        assert _parse_options(src, {"strict_file_modes": True})["strict_file_modes"] is True
        with pytest.raises(ConfigError) as e:
            _parse_options(src, {"strict_file_modes": "SECRETVALUE"})
        assert "SECRETVALUE" not in str(e.value)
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


def test_here_dir_rechecks_the_group_for_each_file(tmp_path, monkeypatch, private_group):
    from fafo.sources import codex

    monkeypatch.setattr(codex, "_euid", lambda: os.geteuid())
    d = tmp_path / "here"
    d.mkdir(mode=0o700)
    for pid in (41, 42):
        (d / f"{pid}.json").write_text("{}")
    _patched_fstat(monkeypatch, 0o770)
    reads = []

    def read_capped(fd):  # returns None, like a record that is not usable
        reads.append(1)
        private_group.direct = (ME, ["newcomer"])  # membership changes after the first file

    monkeypatch.setattr(codex, "_read_capped", read_capped)
    codex.read_here_dir(d, [41, 42])
    assert reads == [1]


def test_helper_not_used_by_secret_bearing_paths():
    root = Path(filemodes.__file__).parent
    names = r"\b(private_group_ok|write_bits_ok|here_bits_ok|write_mode_reason|here_mode_reason)\b"
    users = sorted(
        str(p.relative_to(root)) for p in root.rglob("*.py") if re.search(names, p.read_text())
    )
    assert users == ["filemodes.py", "sources/codex.py", "sources/codex_jobs.py", "sources/ledger.py"]
    for secret in ("ghapi.py", "store.py", "sources/quota_claude.py", "sources/quota_codex.py"):
        assert "filemodes" not in (root / secret).read_text()


def test_docstrings_state_the_private_group_rule_and_the_opt_out():
    from fafo.sources import codex, codex_jobs, ledger

    texts = {
        "codex.read_here_dir": codex.read_here_dir.__doc__,
        "codex_jobs": codex_jobs.__doc__,
        "ledger": ledger.__doc__,
        "ledger._open_ledger": ledger._open_ledger.__doc__,
    }
    assert len(texts) == 4
    for name, text in texts.items():
        flat = " ".join((text or "").split())
        assert "private group" in flat, name
        assert "strict_file_modes" in flat, name
        assert "provably" not in flat, name
        if name != "codex.read_here_dir" and name != "ledger._open_ledger":
            assert "ACL" in flat and "Linux" in flat, name
        else:
            assert "filemodes" in flat, name
        assert "no group or other access" not in flat and "not group or world writable" not in flat, name


def test_real_descriptor_without_acl_reports_none(tmp_path):
    p = tmp_path / "f"
    p.write_text("x")
    fd = os.open(str(p), os.O_RDONLY)
    try:
        assert filemodes.SYSTEM_DB.has_extended_acl(fd) is False
    finally:
        os.close(fd)


def test_sources_pass_the_descriptor_to_the_acl_check(tmp_path, monkeypatch, private_group):
    from fafo.sources import codex_jobs
    from fafo.sources.ledger import Refused, _open_ledger

    seen = []
    private_group.has_extended_acl = lambda fd: seen.append(fd) or True
    p = tmp_path / "f.json"
    p.write_text("{}")
    _patched_fstat(monkeypatch, 0o664)
    with pytest.raises(Refused) as e:
        _open_ledger(str(p))
    assert e.value.reason == "group_lookup"
    fd = os.open(str(p), os.O_RDONLY)
    try:
        with pytest.raises(codex_jobs._Bad):
            codex_jobs._read_fd(fd)
    finally:
        os.close(fd)
    assert len(seen) == 2 and all(type(x) is int for x in seen)


def test_here_reader_passes_the_descriptor_to_the_acl_check(tmp_path, monkeypatch, private_group):
    from fafo.sources import codex

    seen = []
    private_group.has_extended_acl = lambda fd: seen.append(fd) or True
    monkeypatch.setattr(codex, "_euid", lambda: os.geteuid())
    d = tmp_path / "here"
    d.mkdir(mode=0o700)
    (d / "41.json").write_text("{}")
    _patched_fstat(monkeypatch, 0o770)
    reads = []
    monkeypatch.setattr(codex, "_read_capped", lambda fd: reads.append(1))
    assert codex.read_here_dir(d, [41]) == [] and reads == []  # the directory has an ACL
    assert len(seen) == 1 and type(seen[0]) is int
    private_group.has_extended_acl = lambda fd: False
    codex.read_here_dir(d, [41])
    assert reads == [1]


class CountingDb:
    """Counts every adapter call a decision makes."""

    def __init__(self, inner):
        self._inner = inner
        self.calls = 0

    def __getattr__(self, name):
        fn = getattr(self._inner, name)

        def counted(*args):
            self.calls += 1
            return fn(*args)

        return counted


def test_clock_is_read_after_every_database_call_and_before_accepting():
    """One read to set the deadline, one after each adapter call, one more before the accepting
    return. A decision whose last read is past the deadline refuses."""
    db, reads = CountingDb(FakeDb()), []
    assert ok(db, clock=lambda: reads.append(1) or 0.0) is True
    assert len(reads) == 1 + db.calls + 1  # the owner check is timed too
    n = []
    total = len(reads)

    def clock():
        n.append(1)
        return 10.0 if len(n) == total else 0.0  # only the final read is past the deadline

    assert ok(CountingDb(FakeDb()), clock=clock) is False


def test_module_docstring_states_the_acl_and_clock_rules():
    flat = " ".join((filemodes.__doc__ or "").split())
    for phrase in ("Only ENODATA", "ENOTSUP", "strict rule applies", "after every adapter call",
                   "just before the first adapter call", "time spent inside it"):
        assert phrase in flat, phrase
    assert "or a filesystem without ACL support" not in flat and "provably" not in flat
