"""The pane refresh script copies the mod into a skills dir, backs up the old copy and validates.

Runs the real script against a temp skills dir with a fake `claude` (CLAUDE_BIN), so nothing under
the real ~/.claude is touched.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "install_pane.sh"
MOD = ROOT / "mods" / "claude-fafo"


def fake_claude(path: Path, rc: int = 0) -> Path:
    path.write_text(f'#!/bin/sh\necho "$@" >> "{path}.log"\nexit {rc}\n')
    path.chmod(0o755)
    return path


def run(tmp: Path, claude: Path, *extra: str, skills: Path | None = None):
    skills = skills or tmp / "skills"
    env = {**os.environ, "CLAUDE_BIN": str(claude), "HOME": str(tmp / "home")}
    return subprocess.run(
        ["bash", str(SCRIPT), "--skills-dir", str(skills), "--backup-dir", str(tmp / "bak"), *extra],
        check=False, capture_output=True, text=True, env=env, cwd=tmp, timeout=60,
    )


def test_fresh_install_copies_and_excludes_tests(tmp_path):
    r = run(tmp_path, fake_claude(tmp_path / "claude"))
    assert r.returncode == 0, r.stderr
    dest = tmp_path / "skills" / "fafo-pane"
    assert (dest / ".claude-plugin" / "plugin.json").is_file()
    assert (dest / "hooks" / "register.tsx").is_file()
    assert not list(dest.rglob("*.test.ts")) and not list(dest.rglob("*.test.tsx"))
    assert not any(p.is_symlink() for p in dest.rglob("*"))
    assert "plugin validate" in (tmp_path / "claude.log").read_text()


def test_refresh_replaces_stale_copy_and_backs_it_up(tmp_path):
    dest = tmp_path / "skills" / "fafo-pane"
    (dest / "hooks").mkdir(parents=True)
    (dest / "hooks" / "register.tsx").write_text("STALE")
    (dest / "old_only.txt").write_text("x")
    r = run(tmp_path, fake_claude(tmp_path / "claude"))
    assert r.returncode == 0, r.stderr
    assert (dest / "hooks" / "register.tsx").read_text() == (MOD / "hooks" / "register.tsx").read_text()
    assert not (dest / "old_only.txt").exists()
    backups = list((tmp_path / "bak").glob("fafo-pane-*/old_only.txt"))
    assert len(backups) == 1


def test_failed_validation_keeps_old_copy(tmp_path):
    dest = tmp_path / "skills" / "fafo-pane"
    dest.mkdir(parents=True)
    (dest / "keep.txt").write_text("old")
    r = run(tmp_path, fake_claude(tmp_path / "claude", rc=1))
    assert r.returncode != 0
    assert (dest / "keep.txt").read_text() == "old"
    assert not (dest / "hooks").exists()
    assert [p.name for p in (tmp_path / "skills").iterdir()] == ["fafo-pane"]


def test_refuses_symlinked_target_and_leaves_settings_alone(tmp_path):
    skills = tmp_path / "skills"
    skills.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    (skills / "fafo-pane").symlink_to(real)
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    r = run(tmp_path, fake_claude(tmp_path / "claude"), skills=skills)
    assert r.returncode != 0
    assert list(real.iterdir()) == []
    assert settings.read_text() == "{}"
