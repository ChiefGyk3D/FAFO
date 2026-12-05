import logging

import pytest

from fafo.config import ConfigError, SourceCfg, load_config
from fafo.registry import build
from fafo.source import Ctx
from fafo.sources.disk import DiskSource


def config(tmp_path, body):
    p = tmp_path / 'config.toml'
    p.write_text(body)
    return load_config(p)


def test_config_and_registry(tmp_path):
    cfg = config(tmp_path, '[sources.disk]\nentries = [{name="work", path="/tmp", kind="workspace-root"}]\n')
    assert cfg.sources['disk'].interval_s == 600
    assert any(s.name == 'disk' for s in build(cfg, {}).sources)


@pytest.mark.parametrize('entry', [
    '{name="bad name", path="/tmp", kind="other"}',
    '{name="a", path="relative", kind="other"}',
    '{name="a", path="/tmp", kind="bad"}',
    '{name="a", path="/tmp", kind="other", warn_bytes=-1}',
])
def test_invalid_entries(tmp_path, entry):
    with pytest.raises(ConfigError):
        config(tmp_path, '[sources.disk]\nentries = [' + entry + ']\n')


def test_absent(tmp_path):
    src = DiskSource([{'name': 'missing', 'path': str(tmp_path / 'missing'), 'kind': 'other'}], tmp_path / 'state')
    result = src.collect(Ctx(SourceCfg(), lambda: 100000, logging.getLogger()))
    assert result.status == 'absent'


def test_children_free_and_growth(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    for name, size in [('small', 2), ('large', 8)]:
        (root / name).mkdir()
        (root / name / 'data').write_bytes(b'x' * size)
    (root / 'direct').write_bytes(b'123')
    entry = {'name': 'work', 'path': str(root), 'kind': 'workspace-root'}
    src = DiskSource([entry], tmp_path / 'state', max_children=1)
    ctx = Ctx(SourceCfg(), lambda: 100000, logging.getLogger())
    first = src.collect(ctx).quota['disk'][0]
    assert first['bytes'] == 13
    assert [c['name'] for c in first['children']] == ['large']
    assert first['free_bytes'] >= 0 and 0 <= first['free_pct'] <= 100
    assert first['delta_since_last'] is None and first['delta_24h'] is None
    (root / 'large' / 'data').write_bytes(b'x' * 12)
    src = DiskSource([entry], tmp_path / 'state', max_children=1)
    second = src.collect(Ctx(SourceCfg(), lambda: 186400, logging.getLogger())).quota['disk'][0]
    assert second['delta_since_last'] == 4 and second['delta_24h'] == 4


def test_child_scans_share_entry_budget(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    for i in range(3):
        child = root / str(i)
        child.mkdir()
        (child / 'file').write_text('x')
    src = DiskSource([{'name': 'work', 'path': str(root), 'kind': 'workspace-root'}], tmp_path / 'state', max_entries_per_tree=7)
    row = src.collect(Ctx(SourceCfg(), lambda: 100000, logging.getLogger())).quota['disk'][0]
    assert not row['inexact']
    assert row['bytes'] == 3


def test_history_invalidated_by_path_and_inexact_scan(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    (root / 'file').write_text('abc')
    entry = {'name': 'work', 'path': str(root), 'kind': 'other'}
    state = tmp_path / 'state'
    ctx = Ctx(SourceCfg(), lambda: 100000, logging.getLogger())
    DiskSource([entry], state).collect(ctx)
    assert DiskSource([entry], state, max_entries_per_tree=0).collect(ctx).quota['disk'][0]['delta_since_last'] is None
    assert DiskSource([entry], state).collect(ctx).quota['disk'][0]['delta_since_last'] is None
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'file').write_text('abcd')
    entry['path'] = str(other)
    assert DiskSource([entry], state).collect(ctx).quota['disk'][0]['delta_since_last'] is None


def test_history_is_bounded_per_entry_and_entries(tmp_path, monkeypatch):
    import json

    from fafo.sources import disk
    monkeypatch.setattr(disk, 'MAX_HISTORY_ENTRIES', 2, raising=False)
    monkeypatch.setattr(disk, 'MAX_HISTORY_SAMPLES', 2, raising=False)
    entries = [{'name': str(i), 'path': str(tmp_path), 'kind': 'other'} for i in range(3)]
    state = tmp_path / 'history'
    for now in range(100000, 100003):
        DiskSource(entries, state).collect(Ctx(SourceCfg(), lambda now=now: now, logging.getLogger()))
    rows = json.loads(state.read_text())['samples']
    assert len({tuple(r[1:4]) for r in rows}) <= 2
    assert len(rows) <= 4


def test_name_change_discards_old_baseline(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    entry = {'name': 'old', 'path': str(root), 'kind': 'other'}
    state = tmp_path / 'state'
    ctx = Ctx(SourceCfg(), lambda: 100000, logging.getLogger())
    DiskSource([entry], state).collect(ctx)
    entry['name'] = 'new'
    DiskSource([entry], state).collect(ctx)
    entry['name'] = 'old'
    assert DiskSource([entry], state).collect(ctx).quota['disk'][0]['delta_since_last'] is None


def test_children_share_original_deadline(tmp_path, monkeypatch):
    from fafo.sources import disk
    root = tmp_path / 'root'
    root.mkdir()
    (root / 'child').mkdir()
    real_scan = disk.scan_tree
    budgets = []
    def record(*args, **kwargs):
        budgets.append(kwargs['_budget'])
        return real_scan(*args, **kwargs)
    monkeypatch.setattr(disk, 'scan_tree', record)
    src = DiskSource([{'name': 'work', 'path': str(root), 'kind': 'workspace-root'}], tmp_path / 'state')
    src.collect(Ctx(SourceCfg(), lambda: 100000, logging.getLogger()))
    assert len(budgets) == 1


@pytest.mark.parametrize('name', ['Claude.Home', 'upper', 'a.b'])
def test_disk_names_match_metric_labels(tmp_path, name):
    if name == 'upper':
        name = 'UPPER'
    with pytest.raises(ConfigError):
        config(tmp_path, f'[sources.disk]\nentries = [{{name="{name}", path="/tmp", kind="other"}}]\n')


def test_root_stat_permission_error_is_inexact(tmp_path, monkeypatch):
    from fafo.sources import disk
    root = tmp_path / 'root'
    root.mkdir()
    monkeypatch.setattr(disk.Path, 'exists', lambda self: self != root)
    real = disk.os.lstat
    def deny(path, *args, **kwargs):
        if path == root:
            raise PermissionError('denied')
        return real(path, *args, **kwargs)
    monkeypatch.setattr(disk.os, 'lstat', deny)
    real_open = disk.os.open
    def deny_open(path, *args, **kwargs):
        if path == root:
            raise PermissionError('denied')
        return real_open(path, *args, **kwargs)
    monkeypatch.setattr(disk.os, 'open', deny_open)
    row = DiskSource([{'name': 'work', 'path': str(root), 'kind': 'other'}], tmp_path / 'state').collect(
        Ctx(SourceCfg(), lambda: 100000, logging.getLogger())).quota['disk'][0]
    assert row['status'] == 'ok' and row['inexact'] and row['unreadable'] == 1


def test_symlink_root_has_no_target_free_space(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(root, target_is_directory=True)
    row = DiskSource([{'name': 'work', 'path': str(link), 'kind': 'other'}], tmp_path / 'state').collect(
        Ctx(SourceCfg(), lambda: 100000, logging.getLogger())).quota['disk'][0]
    assert row['inexact'] and row['free_bytes'] is None and row['free_pct'] is None
