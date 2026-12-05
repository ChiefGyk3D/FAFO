"""Read-only disk walker safety and accounting."""
import os
from unittest.mock import patch

from fafo.sources.disk import scan_tree


def test_symlink_and_hardlink(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "file").write_bytes(b"123456")
    os.link(root / "file", root / "hard")
    outside = tmp_path / "outside"
    outside.write_bytes(b"x" * 1000)
    (root / "link").symlink_to(outside)
    result = scan_tree(root, 100, 10)
    assert result["bytes"] == 6
    assert not result["inexact"]


def test_entry_limit_is_inexact(tmp_path):
    for i in range(3):
        (tmp_path / str(i)).write_bytes(b"x")
    assert scan_tree(tmp_path, 1, 10)["inexact"]


def test_unreadable_directory_is_counted(tmp_path):
    (tmp_path / "sub").mkdir()
    real_open = os.open
    def deny(path, *args, **kwargs):
        if path == "sub":
            raise PermissionError()
        return real_open(path, *args, **kwargs)
    with patch("fafo.sources.disk.os.open", side_effect=deny):
        result = scan_tree(tmp_path, 100, 10)
    assert result["unreadable"] == 1
    assert result["inexact"]


def test_mount_boundary(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "file").write_bytes(b"123")
    real_fstat = os.fstat
    def fake_fstat(fd):
        st = real_fstat(fd)
        if os.readlink(f"/proc/self/fd/{fd}") == str(tmp_path / "sub"):
            values = list(st)
            values[2] = st.st_dev + 1
            return os.stat_result(values)
        return st
    with patch("fafo.sources.disk.os.fstat", side_effect=fake_fstat):
        assert scan_tree(tmp_path, 100, 10)["bytes"] == 0


def test_wide_tree_caps_descriptors_and_closes_them(tmp_path, monkeypatch):
    import fafo.sources.disk as disk
    monkeypatch.setattr(disk, 'MAX_OPEN_DIRS', 4, raising=False)
    for i in range(12):
        (tmp_path / str(i)).mkdir()
        (tmp_path / str(i) / 'file').write_text('x')
    before = len(os.listdir('/proc/self/fd'))
    result = disk.scan_tree(tmp_path, 100, 10)
    assert result['inexact']
    assert len(os.listdir('/proc/self/fd')) == before
