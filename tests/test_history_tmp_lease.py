"""History temp sweep (#216): a live writer holds a lease on its temp file, and the sweep unlinks
only the file it opened and locked. Counts and names only; no content."""

from __future__ import annotations

import fcntl
import os
import time

import pytest

import fafo.history as h

NAME = "quota_history.json"
TMP = f".{NAME}.123.0123456789ab.tmp"


def _old(path, seconds=7200):
    t = time.time() - seconds
    os.utime(path, (t, t), follow_symlinks=False)


def _dfd(path):
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY)


@pytest.fixture
def dfd(tmp_path):
    fd = _dfd(tmp_path)
    yield fd
    os.close(fd)


def test_held_lease_is_not_swept(tmp_path, dfd):
    f = tmp_path / TMP
    f.write_text("x")
    _old(f)
    with open(f, "rb") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        h._sweep_stale_tmp(dfd, NAME)
        assert f.exists()  # a live writer holds the lease: old by age, still not swept
    h._sweep_stale_tmp(dfd, NAME)
    assert not f.exists()  # lease released (writer gone): swept


def test_writer_holds_the_lease_while_it_writes(tmp_path, monkeypatch):
    """Live-writer race: the write is in progress, the clock says the temp file is an hour old,
    and a sweep from another writer runs at that moment. The temp file must survive."""
    seen = {}
    real_fsync = os.fsync
    far = time.time() + 2 * h.STALE_TMP_S
    monkeypatch.setattr(h, "_wall", lambda: far)

    def fsync_then_sweep(fd):
        other = _dfd(tmp_path)
        try:
            seen["before"] = sorted(n for n in os.listdir(tmp_path) if n.endswith(".tmp"))
            h._sweep_stale_tmp(other, NAME)
            seen["after"] = sorted(n for n in os.listdir(tmp_path) if n.endswith(".tmp"))
        finally:
            os.close(other)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync_then_sweep)
    h._write(tmp_path / NAME, b"{}")
    assert len(seen["before"]) == 1
    assert seen["after"] == seen["before"]  # live writer not swept
    assert (tmp_path / NAME).read_bytes() == b"{}"  # and its rename went through


def test_file_replaced_after_open_is_not_unlinked(tmp_path, dfd, monkeypatch):
    f = tmp_path / TMP
    f.write_text("old")
    _old(f)
    real = h._try_lease

    def swap_then_lease(fd):
        ok = real(fd)  # lease taken on the opened (old) file
        repl = tmp_path / "repl"
        repl.write_text("new")
        os.replace(repl, f)  # same name now points at a different inode
        return ok

    monkeypatch.setattr(h, "_try_lease", swap_then_lease)
    h._sweep_stale_tmp(dfd, NAME)
    assert f.read_text() == "new"  # different inode: left alone


def test_fifo_with_matching_name_is_skipped(tmp_path, dfd):
    f = tmp_path / TMP
    os.mkfifo(f)
    _old(f)
    h._sweep_stale_tmp(dfd, NAME)  # must not block and must not remove
    assert f.exists()


def test_symlink_with_matching_name_is_not_followed(tmp_path, dfd):
    target = tmp_path / "target"
    target.write_text("keep")
    _old(target)
    link = tmp_path / TMP
    link.symlink_to(target)
    h._sweep_stale_tmp(dfd, NAME)
    assert link.is_symlink() and target.read_text() == "keep"
