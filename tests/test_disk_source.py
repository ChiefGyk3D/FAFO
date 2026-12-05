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
    entry = {'name': 'work', 'path': str(root), 'kind': 'workspace-root'}
    src = DiskSource([entry], tmp_path / 'state', max_children=1)
    ctx = Ctx(SourceCfg(), lambda: 100000, logging.getLogger())
    first = src.collect(ctx).quota['disk'][0]
    assert first['bytes'] == 10
    assert [c['name'] for c in first['children']] == ['large']
    assert first['free_bytes'] >= 0 and 0 <= first['free_pct'] <= 100
    assert first['delta_since_last'] is None and first['delta_24h'] is None
    (root / 'large' / 'data').write_bytes(b'x' * 12)
    src = DiskSource([entry], tmp_path / 'state', max_children=1)
    second = src.collect(Ctx(SourceCfg(), lambda: 186400, logging.getLogger())).quota['disk'][0]
    assert second['delta_since_last'] == 4 and second['delta_24h'] == 4
