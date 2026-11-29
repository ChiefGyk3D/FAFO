"""Judge a group-writable file on a user-private group (issue 151).

Only for files that hold no secret (Codex job files, the call ledger, the `here` records). The
token file, the snapshot and the usage cache never use this module.

What is checked. A file with the group-write bit (for the `here` records: any group bit) is
accepted only when every one of these holds:

* the file belongs to this user and the other-write bit is not set;
* its gid is an exact int, equal to the effective gid and to this user's primary gid;
* the direct group record for that gid has the same name as the login name and no member other
  than this user;
* enumerating all group records finds exactly one record with that gid, again with that name and
  no other member;
* no passwd entry other than this user has that gid as primary group;
* on Linux, the open descriptor carries no extended POSIX access ACL (the xattr
  `system.posix_acl_access`). Only ENODATA (the attribute is absent) counts as no ACL. Any other
  answer, including ENOTSUP and EOPNOTSUPP (a filesystem that cannot report ACLs, which may
  still enforce another mechanism), means the check could not be made: the group-write
  relaxation is not available and the strict rule applies. The same holds on a platform without
  the check (not Linux, or no os.getxattr). A default ACL on a directory only affects files
  created later and is not read.

A lookup error, a database larger than the cap, or a decision over its deadline refuses. A file
that the strict rule accepts (no group write) never needs this module's proof.

Limit. Completeness of a directory-service enumeration cannot be established from here: a
directory service that answers direct lookups but omits accounts from an enumeration is not
covered. `strict_file_modes = true` covers that case and is the opt-out.

Bounds (what each one limits, exactly):

* MAX_DB_RECORDS: the number of records one database answer may hold (checked separately for the
  group and passwd databases); a larger answer refuses.
* DECISION_BUDGET_S: seconds on a monotonic clock, counted from just before the first adapter
  call (the owner check) of one decision. The clock is read after every adapter call and once
  more before an accepting return; a read past the deadline refuses. It covers the adapter calls
  (owner, group, passwd and ACL reads) and nothing else: a single call cannot be interrupted, so
  time spent inside it is seen only when it returns.

`cache` is a plain dict the caller creates for one collect pass. It holds only refusals that come from the group itself (by gid), never a fact about one
file.
No positive decision is kept: the group records, the passwd entries and the ACL are read again on
every open, because membership and ACLs can change.
"""

from __future__ import annotations

import errno
import grp
import os
import pwd
import stat
import sys
import time

MAX_DB_RECORDS = 20000
DECISION_BUDGET_S = 0.5

ACL_XATTR = "system.posix_acl_access"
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

    def acl_checkable(self) -> bool:
        return sys.platform.startswith("linux") and hasattr(os, "getxattr")

    def has_extended_acl(self, fd: int) -> bool:
        """True when the descriptor has an access ACL attribute; OSError for any other failure."""
        try:
            os.getxattr(fd, ACL_XATTR)
        except OSError as exc:
            if exc.errno == errno.ENODATA:  # the only answer that proves there is no ACL
                return False
            raise  # including ENOTSUP: a filesystem that cannot report ACLs is not shown to have none
        return True


SYSTEM_DB = _SystemDb()


class _Refuse(Exception):
    pass


def _only_me(members, login: str) -> bool:
    return all(m == login for m in members)


def _gid_clear(gid: int, euid: int, db, call) -> bool:
    """The facts about the group itself (not about one file): safe to remember for the pass."""
    if gid != call(db.egid) or call(db.primary_gid) != gid:
        return False
    login = call(db.login_name)
    name, members = call(db.group_record, gid)
    if name != login or not _only_me(members, login):
        return False
    groups = call(db.all_groups)
    if len(groups) > MAX_DB_RECORDS:
        return False
    same = [(n, m) for g, n, m in groups if g == gid]
    if len(same) != 1 or same[0][0] != login or not _only_me(same[0][1], login):
        return False
    entries = call(db.all_passwd)
    if len(entries) > MAX_DB_RECORDS:
        return False
    return not any(pw_gid == gid and uid != euid for uid, pw_gid in entries)


def private_group_ok(st, db=None, cache: dict | None = None, clock=time.monotonic, fd=None) -> bool:
    """True when the descriptor's group passes every check listed in the module docstring.

    Only a refusal that comes from the group itself is remembered for the pass. Facts about this
    one file (its owner and mode, its ACL, a missing descriptor, a clock overrun while reading
    them) are judged again for every file."""
    if cache is None:
        cache = {}
    try:
        deadline = clock() + DECISION_BUDGET_S  # set before the first adapter call

        def call(fn, *args):
            result = fn(*args)
            if clock() > deadline:  # read after every adapter call
                raise _Refuse
            return result

        db = SYSTEM_DB if db is None else db
        if stat.S_IMODE(st.st_mode) & stat.S_IWOTH:
            return False
        gid = st.st_gid
        euid = call(db.euid)
        if type(gid) is not int or type(st.st_uid) is not int or st.st_uid != euid:
            return False
        if fd is None or not call(db.acl_checkable):
            return False
        if cache.get(("deny", gid)):
            return False
        try:
            clear = _gid_clear(gid, euid, db, call)
        except (_Refuse, OSError, KeyError, ValueError, TypeError, AttributeError):
            clear = False  # a failed group lookup or an overrun over the group databases
        if not clear:
            cache[("deny", gid)] = True
            return False
        if call(db.has_extended_acl, fd):
            return False
        call(lambda: None)  # the clock, once more before accepting
        return True
    except (_Refuse, OSError, KeyError, ValueError, TypeError, AttributeError):  # fail closed
        return False


def write_mode_reason(st, strict=False, db=None, cache=None, clock=time.monotonic, fd=None) -> str | None:
    """None when the write bits are acceptable, else a fixed reason word (mode or group_lookup)."""
    mode = stat.S_IMODE(st.st_mode)
    if mode & stat.S_IWOTH:
        return REASON_MODE
    if not mode & stat.S_IWGRP:
        return None
    if strict:
        return REASON_MODE
    return None if private_group_ok(st, db, cache, clock, fd) else REASON_GROUP


def here_mode_reason(st, strict=False, db=None, cache=None, clock=time.monotonic, fd=None) -> str | None:
    """As write_mode_reason for the `here` records: any other-user bit refuses, group bits need a
    private group."""
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o007:
        return REASON_MODE
    if not mode & 0o070:
        return None
    if strict:
        return REASON_MODE
    return None if private_group_ok(st, db, cache, clock, fd) else REASON_GROUP


def write_bits_ok(st, strict=False, db=None, cache=None, clock=time.monotonic, fd=None) -> bool:
    return write_mode_reason(st, strict, db, cache, clock, fd) is None


def here_bits_ok(st, strict=False, db=None, cache=None, clock=time.monotonic, fd=None) -> bool:
    return here_mode_reason(st, strict, db, cache, clock, fd) is None
