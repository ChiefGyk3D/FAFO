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
])
def test_autostart_states(tmp_path, monkeypatch, capsys, enabled, active, linger, expected):
    fake(tmp_path / 'systemctl', f'case "$2" in is-enabled) echo {enabled}; [ {enabled} = enabled ];; is-active) echo {active}; [ {active} = active ] || exit 3;; esac')
    fake(tmp_path / 'loginctl', f'echo Linger={linger}')
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('USER', 'testuser')
    cli._print_autostart(tmp_path / 'missing')
    out = capsys.readouterr().out
    assert 'snapshot=missing or stale' in out
    assert expected in out
    if enabled != 'enabled':
        assert 'cp fafo.service ~/.config/systemd/user/' in out


@pytest.mark.parametrize('mode', ['timeout', 'garbage', 'missing'])
def test_autostart_failure_is_unknown(tmp_path, monkeypatch, capsys, mode):
    if mode != 'missing':
        fake(tmp_path / 'systemctl', 'exec /bin/sleep 3' if mode == 'timeout' else 'echo garbage')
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


def test_fresh_snapshot_and_failed_command(tmp_path, monkeypatch, capsys):
    import time

    from fafo.model import Snapshot
    from fafo.store import write_snapshot

    fake(tmp_path / 'systemctl', 'echo enabled; exit 1')
    fake(tmp_path / 'loginctl', 'echo Linger=yes')
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('USER', 'testuser')
    path = tmp_path / 'snapshot.json'
    write_snapshot(path, Snapshot(version=2, taken=time.time(), host={}))
    cli._print_autostart(path)
    out = capsys.readouterr().out
    assert 'snapshot=fresh' in out
    assert 'autostart: unknown' in out
