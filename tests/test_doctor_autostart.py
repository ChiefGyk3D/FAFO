"""Autostart diagnostics use only controlled fake commands."""
from pathlib import Path

import pytest

from fafo import cli


def fake(path: Path, body: str) -> None:
    path.write_text('#!/bin/sh\n' + body + '\n', encoding='utf-8')
    path.chmod(0o755)


@pytest.mark.parametrize(('enabled', 'active', 'linger', 'expected'), [
    ('enabled', 'active', 'yes', 'unit=installed enabled=yes active=yes linger=yes'),
    ('disabled', 'inactive', 'no', 'unit=installed enabled=no active=no linger=no'),
    ('not-found', 'inactive', 'no', 'unit=not installed enabled=no active=no linger=no'),
    ('masked', 'inactive', 'yes', 'unit=installed enabled=no active=no linger=yes'),
    ('static', 'active', 'yes', 'unit=installed enabled=no active=yes linger=yes'),
])
def test_autostart_states(tmp_path, monkeypatch, capsys, enabled, active, linger, expected):
    fake(tmp_path / 'systemctl', f'''case "$2" in
        is-enabled) echo {enabled}; case {enabled} in enabled|static) exit 0;; not-found) exit 4;; *) exit 1;; esac;;
        is-active) echo {active}; case {active} in active) exit 0;; inactive|failed) exit 3;; *) exit 4;; esac;;
    esac''')
    fake(tmp_path / 'loginctl', f'echo Linger={linger}')
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('USER', 'testuser')
    cli._print_autostart(tmp_path / 'missing')
    out = capsys.readouterr().out
    assert 'snapshot=missing or stale' in out
    assert expected in out
    if enabled != 'enabled':
        assert 'cp fafo.service ~/.config/systemd/user/' in out


@pytest.mark.parametrize('mode', ['timeout', 'garbage', 'empty', 'missing'])
def test_autostart_failure_is_unknown(tmp_path, monkeypatch, capsys, mode):
    if mode != 'missing':
        fake(tmp_path / 'systemctl', 'exec /bin/sleep 3' if mode == 'timeout' else ('echo garbage' if mode == 'garbage' else 'exit 1'))
        fake(tmp_path / 'loginctl', 'echo Linger=yes')
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('USER', 'testuser')
    cli._print_autostart(tmp_path / 'missing')
    out = capsys.readouterr().out
    assert 'autostart: unknown (no systemd user session)' in out
    assert 'garbage' not in out


def test_doctor_includes_autostart(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path))
    cli.main(['doctor'], factories={})
    assert 'collector autostart' in capsys.readouterr().out


def test_fresh_snapshot_and_unexpected_exit_status(tmp_path, monkeypatch, capsys):
    import time

    from fafo.model import Snapshot
    from fafo.store import write_snapshot

    fake(tmp_path / 'systemctl', 'case "$2" in is-enabled) echo enabled; exit 4;; is-active) echo active; exit 0;; esac')
    fake(tmp_path / 'loginctl', 'echo Linger=yes')
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('USER', 'testuser')
    path = tmp_path / 'snapshot.json'
    write_snapshot(path, Snapshot(version=2, taken=time.time(), host={}))
    cli._print_autostart(path)
    out = capsys.readouterr().out
    assert 'snapshot=fresh' in out
    assert 'unit=installed enabled=yes active=yes linger=yes' in out
