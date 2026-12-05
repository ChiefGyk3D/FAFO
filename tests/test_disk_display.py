from fafo.attention import AttentionPolicy, compute_attention
from fafo.metrics import render_metrics
from fafo.model import Snapshot, SNAPSHOT_VERSION
from fafo.render.view import build_views
from fafo.render.table import format_table
from fafo.render.tui import build_sessions_page


def snapshot(rows=None):
    return Snapshot(version=SNAPSHOT_VERSION, taken=100000, host={}, quota={} if rows is None else {'disk': rows})


def row(**kw):
    return dict({'name': 'work', 'kind': 'workspace-root', 'status': 'ok', 'bytes': 101,
                 'warn_bytes': 100, 'free_bytes': 20, 'free_pct': 9, 'free_space_warn_pct': 10,
                 'inexact': False, 'delta_24h': None, 'children': []}, **kw)


def test_disk_attention_thresholds():
    items = compute_attention(snapshot([row()]), 100000, AttentionPolicy())
    assert len([i for i in items if i.kind == 'disk']) == 2
    items = compute_attention(snapshot([row(bytes=100, free_pct=10)]), 100000, AttentionPolicy())
    assert not [i for i in items if i.kind == 'disk']


def test_disk_metrics_labels_and_unknown_growth():
    text = render_metrics(snapshot([row(), row(name='bad"name')]), 100000)
    assert 'fafo_disk_bytes{name="work",kind="workspace-root"} 101' in text
    assert 'fafo_disk_inexact{name="work"} 0' in text
    assert 'fafo_disk_free_bytes{name="work"} 20' in text
    assert 'fafo_disk_growth_bytes_24h{name="work"}' not in text
    assert 'bad"name' not in text
    assert 'fafo_disk_growth_bytes_24h{name="work"} -2' in render_metrics(snapshot([row(delta_24h=-2)]), 100000)


def test_disk_render_absent_and_sanitized():
    off = build_views(snapshot(), 100000)
    assert not off.disk
    assert 'DISK' not in format_table(off)
    assert not any('DISK' in str(i.a) for i in build_sessions_page(off, set(), '').items)
    v = build_views(snapshot([row(name='bad\x1b[31mname', children=[{'name': 'child\nname', 'bytes': 40, 'age_s': 172800}])]), 100000)
    text = format_table(v)
    assert 'DISK' in text and '2d' in text
    assert '\x1b' not in text and 'child\nname' not in text
    assert any('DISK' in str(i.a) for i in build_sessions_page(v, set(), '').items)


def test_doctor_disk_counts_only(tmp_path, capsys):
    from fafo import cli
    from fafo.source import SourceResult

    class Disk:
        name = 'disk'
        def collect(self, ctx):
            return SourceResult(quota={'disk': [row(name='private-name', children=[{'name': 'private-child'}])]})

    config = tmp_path / 'fafo.toml'
    config.write_text('[sources.disk]\nentries = [{name="work", path="/tmp", kind="other"}]\n')
    code = cli.main(['doctor', '--config', str(config)], factories={'disk': lambda s, c, e: Disk()})
    output = capsys.readouterr().out
    assert code == 0
    assert 'disk bytes=101 free_bytes=20 children=1' in output
    assert 'private-name' not in output and 'private-child' not in output
