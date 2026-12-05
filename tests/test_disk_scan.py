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


def test_wide_tree_counts_exactly_and_closes_descriptors(tmp_path):
    for i in range(200):
        child = tmp_path / str(i)
        child.mkdir()
        (child / 'file').write_bytes(b'abc')
    before = len(os.listdir('/proc/self/fd'))
    result = scan_tree(tmp_path, 1000, 10)
    assert result['bytes'] == 600 and not result['inexact']
    assert len(os.listdir('/proc/self/fd')) == before


def test_depth_limit(tmp_path):
    from fafo.sources.disk import MAX_DEPTH
    path = tmp_path
    for _ in range(MAX_DEPTH + 1):
        path = path / 'd'
        path.mkdir()
    (path / 'file').write_text('x')
    assert scan_tree(tmp_path, 1000, 10)['inexact']


def test_exception_closes_descriptors(tmp_path, monkeypatch):
    import pytest

    from fafo.sources import disk
    (tmp_path / 'sub').mkdir()
    real = disk.os.scandir
    def fail(fd):
        if os.readlink(f'/proc/self/fd/{fd}') == str(tmp_path / 'sub'):
            raise RuntimeError('unexpected')
        return real(fd)
    before = len(os.listdir('/proc/self/fd'))
    monkeypatch.setattr(disk.os, 'scandir', fail)
    with pytest.raises(RuntimeError):
        scan_tree(tmp_path, 100, 10)
    assert len(os.listdir('/proc/self/fd')) == before


def test_generated_tree_matches_inode_ground_truth(tmp_path):
    for i in range(120):
        child = tmp_path / str(i) / 'nested'
        child.mkdir(parents=True)
        (child / 'file').write_bytes(b'x' * (i + 1))
    os.link(tmp_path / '0' / 'nested' / 'file', tmp_path / 'hard')
    seen = set()
    expected = 0
    for root, _, files in os.walk(tmp_path):
        for name in files:
            st = os.stat(os.path.join(root, name), follow_symlinks=False)
            key = (st.st_dev, st.st_ino)
            if key not in seen:
                seen.add(key)
                expected += st.st_size
    result = scan_tree(tmp_path, 1000, 10)
    assert result['bytes'] == expected and not result['inexact']


def test_deadline_is_shared_across_workspace_children(tmp_path, monkeypatch):
    from fafo.sources import disk

    for name in ('a', 'b', 'c'):
        child = tmp_path / name
        child.mkdir()
        (child / 'file').write_bytes(b'x')
    ticks = iter([0, 0, 1, 2, 3, 4, 5, 6, 7, 8])
    monkeypatch.setattr(disk.time, 'monotonic', lambda: next(ticks))
    result = scan_tree(tmp_path, 100, 3, _children=True)
    assert result['inexact']
    assert result['bytes'] < 3
    assert len(result['children']) < 3


def test_workspace_children_are_bounded_during_scan(tmp_path):
    for name, size in [('z', 4), ('a', 4), ('small', 1), ('big', 9)]:
        child = tmp_path / name
        child.mkdir()
        (child / 'file').write_bytes(b'x' * size)
    result = scan_tree(tmp_path, 100, 10, _children=True, _max_children=2)
    assert [(c['name'], c['bytes']) for c in result['children']] == [('big', 9), ('a', 4)]
    assert result['bytes'] == 18
