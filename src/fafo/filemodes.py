"""Judge a group-writable file on a user-private group (issue 151).

Only for files that hold no secret (Codex job files, the call ledger, the `here` records). The
token file, the snapshot and the usage cache never use this module.

A file with the group-write bit is accepted only when ALL of these hold; anything else, any lookup
error, any ambiguity, and any database that cannot be read within the bounds below refuses:

* the file belongs to this user, its gid is the effective gid, and that gid is this user's
  primary group;
* the direct record for the gid has the same name as the login name (the user-private-group
  convention) and lists no member but this user;
* enumerating every group record finds exactly one record with that gid, with the same name and
  no other member;
* no passwd entry other than this user has that primary gid;
* the other-write bit is not set.

Completeness of a directory-service enumeration cannot be proven, so the rule is deliberately
conservative: a setup it cannot vouch for keeps the strict rule, and `strict_file_modes = true`
remains the opt-out.

Bounds (what each one limits, exactly):

* MAX_DB_RECORDS: the total number of records the passwd database returns, and separately the
  group database returns; a larger answer refuses. The database call itself returns the whole
  answer first and cannot be interrupted, so this bounds the work after it, not the call.
* DECISION_BUDGET_S: seconds on a monotonic clock for one whole decision, checked between steps
  and per record; a decision that runs over refuses.

`cache` is a plain dict the caller creates for one collect pass. It keeps only the result of the
passwd scan (the expensive step) and refusals. A positive decision is never reused: the group
records are read again on every open, because membership can change.
"""

from __future__ import annotations

import grp
import os
import pwd
import stat
import time

MAX_DB_RECORDS = 20000
DECISION_BUDGET_S = 0.5

REASON_MODE = "mode"
REASON_GROUP = "group_lookup"


class _SystemDb:
    def euid(self) -> int:
        return os.geteuid()

    def egid(self) -> int:
        return os.getegid()

    def login_name(self) -> str:
        return pwd.getpwuid(os.geteuid()).pw_name

    def primary_gid(self) -> int:
        return pwd.getpwuid(os.geteuid()).pw_gid

    def group_record(self, gid: int) -> tuple[str, list[str]]:
        g = grp.getgrgid(gid)
        return g.gr_name, list(g.gr_mem)

    def all_groups(self) -> list[tuple[int, str, list[str]]]:
        return [(g.gr_gid, g.gr_name, list(g.gr_mem)) for g in grp.getgrall()]

    def all_passwd(self) -> list[tuple[int, int]]:
        return [(p.pw_uid, p.pw_gid) for p in pwd.getpwall()]


SYSTEM_DB = _SystemDb()


class _Refuse(Exception):
    pass


def _only_me(members, login: str) -> bool:
    return all(m == login for m in members)


def _prove(gid: int, db, cache: dict, clock) -> bool:
    deadline = clock() + DECISION_BUDGET_S

    def tick() -> None:
        if clock() > deadline:
            raise _Refuse

    if gid != db.egid() or db.primary_gid() != gid:
        return False
    login = db.login_name()
    name, members = db.group_record(gid)
    if name != login or not _only_me(members, login):
        return False
    tick()
    groups = db.all_groups()
    if len(groups) > MAX_DB_RECORDS:
        return False
    same = []
    for g_gid, g_name, g_members in groups:
        tick()
        if g_gid == gid:
            same.append((g_name, g_members))
    if len(same) != 1 or same[0][0] != login or not _only_me(same[0][1], login):
        return False
    key = ("passwd", gid)
    if key not in cache:
        cache[key] = _passwd_clear(gid, db, tick)
    return cache[key]


def _passwd_clear(gid: int, db, tick) -> bool:
    entries = db.all_passwd()
    if len(entries) > MAX_DB_RECORDS:
        return False
    euid = db.euid()
    for uid, pw_gid in entries:
        tick()
        if pw_gid == gid and uid != euid:
            return False
    return True


def private_group_ok(st, db=None, cache: dict | None = None, clock=time.monotonic) -> bool:
    """True only when the stat result's group is provably private to this user."""
    if cache is None:
        cache = {}
    try:
        db = SYSTEM_DB if db is None else db
        if stat.S_IMODE(st.st_mode) & stat.S_IWOTH:
            return False
        gid = st.st_gid
        if type(gid) is not int or type(st.st_uid) is not int or st.st_uid != db.euid():
            return False
        if cache.get(("deny", gid)):
            return False
        ok = _prove(gid, db, cache, clock)
    except (_Refuse, OSError, KeyError, ValueError, TypeError, AttributeError):  # fail closed
        ok = False
    if not ok:
        try:
            cache[("deny", st.st_gid)] = True
        except TypeError:
            pass
    return ok


def write_mode_reason(st, strict=False, db=None, cache=None, clock=time.monotonic) -> str | None:
    """None when the write bits are acceptable, else a fixed reason word (mode or group_lookup)."""
    mode = stat.S_IMODE(st.st_mode)
    if mode & stat.S_IWOTH:
        return REASON_MODE
    if not mode & stat.S_IWGRP:
        return None
    if strict:
        return REASON_MODE
    return None if private_group_ok(st, db, cache, clock) else REASON_GROUP


def here_mode_reason(st, strict=False, db=None, cache=None, clock=time.monotonic) -> str | None:
    """As write_mode_reason for the `here` records: any other-user bit refuses, group bits need a
    private group."""
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o007:
        return REASON_MODE
    if not mode & 0o070:
        return None
    if strict:
        return REASON_MODE
    return None if private_group_ok(st, db, cache, clock) else REASON_GROUP


def write_bits_ok(st, strict=False, db=None, cache=None, clock=time.monotonic) -> bool:
    return write_mode_reason(st, strict, db, cache, clock) is None


def here_bits_ok(st, strict=False, db=None, cache=None, clock=time.monotonic) -> bool:
    return here_mode_reason(st, strict, db, cache, clock) is None
