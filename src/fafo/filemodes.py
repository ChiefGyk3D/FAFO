"""Judge a group-writable file on a user-private group (issue 151).

Only for files that hold no secret (Codex job files, the call ledger, the `here` records). The
token file, the snapshot and the usage cache never use this module.

A file with the group-write bit is accepted only when the group is private to this user: the
descriptor's gid is the effective gid, the group lists no other member, and no other passwd entry
has it as primary group. World-writable is never accepted. Any lookup failure refuses (fail
closed). The caller checks the owner and the file type; this module judges the mode bits only.

`cache` is a plain dict the caller creates for one collect pass; it is never kept across passes,
because group membership can change.
"""

from __future__ import annotations

import grp
import os
import pwd
import stat
from collections.abc import Iterator

MAX_PASSWD_SCAN = 10000  # passwd entries examined; a larger database refuses (fail closed)


class _SystemDb:
    def euid(self) -> int:
        return os.geteuid()

    def egid(self) -> int:
        return os.getegid()

    def username(self) -> str:
        return pwd.getpwuid(os.geteuid()).pw_name

    def members_of(self, gid: int) -> list[str]:
        return list(grp.getgrgid(gid).gr_mem)

    def passwd_gid_uids(self, gid: int) -> Iterator[int]:
        for entry in pwd.getpwall():
            if entry.pw_gid == gid:
                yield entry.pw_uid


SYSTEM_DB = _SystemDb()


def _lookup(gid: int, db) -> bool:
    if gid != db.egid():
        return False
    me = db.username()
    if any(m != me for m in db.members_of(gid)):
        return False
    for scanned, uid in enumerate(db.passwd_gid_uids(gid), 1):
        if scanned > MAX_PASSWD_SCAN:
            return False
        if uid != db.euid():
            return False
    return True


def private_group_ok(st, db=None, cache: dict | None = None) -> bool:
    """True only when the stat result's group is private to this user and not other-writable."""
    try:
        if stat.S_IMODE(st.st_mode) & stat.S_IWOTH:
            return False
        gid = st.st_gid
        if type(gid) is not int:
            return False
        if cache is not None and gid in cache:
            return cache[gid]
        ok = _lookup(gid, SYSTEM_DB if db is None else db)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):  # fail closed
        return False
    if cache is not None:
        cache[gid] = ok
    return ok


def write_bits_ok(st, strict: bool = False, db=None, cache: dict | None = None) -> bool:
    """The old rule (no group or world write bit), relaxed to allow group write on a private group."""
    mode = stat.S_IMODE(st.st_mode)
    if mode & stat.S_IWOTH:
        return False
    if not mode & stat.S_IWGRP:
        return True
    return not strict and private_group_ok(st, db, cache)


def here_bits_ok(st, strict: bool = False, db=None, cache: dict | None = None) -> bool:
    """The old rule (no group or other bits at all), relaxed to allow group bits on a private group.

    Any other-user bit is still refused."""
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o007:
        return False
    if not mode & 0o070:
        return True
    return not strict and private_group_ok(st, db, cache)
