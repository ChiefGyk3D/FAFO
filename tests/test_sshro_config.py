"""ssh_config option: `-F <~/.ssh/config>` so a sandboxed service ignores /etc/ssh files it sees as nobody."""

from __future__ import annotations

import os
import stat
from types import SimpleNamespace

import pytest

from fafo.sshro import SshError, SshHost, build_argv, resolve_ssh_config

UID = 1000
HOME = "/home/example"
CFG = f"{HOME}/.ssh/config"
EXPLICIT = "/srv/example/ssh_config"


def st(mode=stat.S_IFREG | 0o600, uid=UID):
    return SimpleNamespace(st_mode=mode, st_uid=uid)


def seam(table):
    def lstat(path):
        if path not in table:
            raise FileNotFoundError(path)
        return table[path]

    return {"home": HOME, "uid": UID, "lstat": lstat}


def argv_for(mode, table, host=None):
    return build_argv(host or SshHost(alias="runner-a"), "loadavg", ssh_config=mode, **seam(table))


def test_auto_passes_dash_f_with_home_config():
    argv = argv_for("auto", {CFG: st()})
    i = argv.index("-F")
    assert argv[i + 1] == CFG
    assert argv.index("runner-a") > i  # an option, before the target


@pytest.mark.parametrize(
    "table",
    [
        {},  # missing
        {CFG: st(mode=stat.S_IFREG | 0o660)},  # group writable
        {CFG: st(mode=stat.S_IFREG | 0o602)},  # world writable
        {CFG: st(mode=stat.S_IFLNK | 0o777)},  # symlink
        {CFG: st(uid=0)},  # wrong owner
        {CFG: st(mode=stat.S_IFDIR | 0o700)},  # not a regular file
    ],
)
def test_auto_without_a_safe_file_passes_no_dash_f(table):
    assert "-F" not in argv_for("auto", table)


def test_system_never_passes_dash_f():
    assert "-F" not in argv_for("system", {CFG: st()})


def test_explicit_path_used_when_safe():
    argv = argv_for(EXPLICIT, {EXPLICIT: st(mode=stat.S_IFREG | 0o644)})
    assert argv[argv.index("-F") + 1] == EXPLICIT


@pytest.mark.parametrize(
    "table",
    [
        {},
        {EXPLICIT: st(mode=stat.S_IFREG | 0o664)},
        {EXPLICIT: st(mode=stat.S_IFLNK | 0o777)},
        {EXPLICIT: st(uid=0)},
    ],
)
def test_explicit_path_unsafe_is_refused(table):
    with pytest.raises(SshError):
        argv_for(EXPLICIT, table)


@pytest.mark.parametrize("bad", ["relative/path", "-oProxyCommand=x", "", "/x" + chr(0) + "y", "System", 5])
def test_bad_mode_value_refused(bad):
    with pytest.raises((ValueError, SshError)):
        resolve_ssh_config(bad, **seam({}))


def test_ownership_follows_effective_uid_and_injected_uid(monkeypatch):
    other = UID + 4242
    s = seam({CFG: st(uid=other)})
    # An injected uid is the only one that counts, whatever the real process uid is.
    assert resolve_ssh_config("auto", **{**s, "uid": other}) == CFG
    assert resolve_ssh_config("auto", **s) is None  # the injected UID does not own the file
    # With no injected uid the effective uid is used, not the real uid.
    s.pop("uid")
    monkeypatch.setattr(os, "geteuid", lambda: other)
    monkeypatch.setattr(os, "getuid", lambda: UID)
    assert resolve_ssh_config("auto", **s) == CFG


def test_default_keeps_old_callers_working():
    argv = build_argv(SshHost(alias="runner-a"), "loadavg")
    assert argv[0] == "ssh" and argv[-1].startswith("cat ")


def test_real_filesystem_checks(tmp_path):
    f = tmp_path / "config"
    f.write_text("Host x\n")
    f.chmod(0o600)
    assert resolve_ssh_config(str(f)) == str(f)
    link = tmp_path / "link"
    os.symlink(f, link)
    with pytest.raises(SshError):
        resolve_ssh_config(str(link))
    f.chmod(0o620)
    with pytest.raises(SshError):
        resolve_ssh_config(str(f))
