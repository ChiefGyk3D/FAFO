"""scripts/install.sh: dry run by default, and it never rewrites an existing config.

Every run uses a temporary HOME and temporary XDG directories, with stub `pipx`, `systemctl`
and `fafo` commands first on PATH. Nothing touches the real home, the real config or systemd.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "scripts" / "install.sh"
EXAMPLE = ROOT / "config.example.toml"
UNIT = ROOT / "examples" / "systemd" / "fafo.service"

STUB = """#!/bin/sh
printf '%s %s\\n' "$(basename "$0")" "$*" >> "$STUB_LOG"
exit "${STUB_EXIT:-0}"
"""

# A user config with comments and tables that config.example.toml does not have.
USER_CONFIG = b"""# my private fafo config - do not touch
show_args = ["exec"]   # trailing comment

[sources.runners]
# machine-specific table
hosts = ["runner-a", "runner-b"]
poll_interval = 7

[sources.custom_extra]
note = "keep   this   spacing"
"""


class Env:
    def __init__(self, base: Path) -> None:
        self.home = base / "home"
        self.xdg = base / "xdg-config"
        self.bin = base / "stubs"
        self.log = base / "stub.log"
        for d in (self.home, self.xdg, self.bin):
            d.mkdir()
        self.log.write_text("")
        for name in ("pipx", "systemctl"):
            self.stub(name)
        self.fafo_dir = self.home / ".local" / "bin"
        self.fafo_dir.mkdir(parents=True)
        self.stub("fafo", self.fafo_dir)
        self.config = self.xdg / "fafo" / "fafo.toml"
        self.unit = self.xdg / "systemd" / "user" / "fafo.service"

    def stub(self, name: str, where: Path | None = None) -> None:
        p = (where or self.bin) / name
        p.write_text(STUB)
        p.chmod(0o755)

    def env(self, **extra: str) -> dict:
        e = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_RUNTIME_DIR": str(self.home / "run"),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "STUB_LOG": str(self.log),
        }
        e.update(extra)
        return e

    def run(self, *args: str, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(INSTALL), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            stdin=subprocess.DEVNULL,
            env=self.env(**extra),
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def files(self) -> list[str]:
        return sorted(
            str(p.relative_to(self.xdg)) for p in self.xdg.rglob("*") if not p.is_dir()
        )


def rendered_unit(e: Env, bin_dir: Path | None = None) -> bytes:
    """The shipped unit with ExecStart pointing at the selected command and config."""
    old = "ExecStart=%h/.local/bin/fafo run\n"
    text = UNIT.read_text()
    assert old in text
    new = f"ExecStart={bin_dir or e.fafo_dir}/fafo run --config {e.config}\n"
    return text.replace(old, new).encode()


@pytest.fixture
def e(tmp_path: Path) -> Env:
    return Env(tmp_path)


def put_config(e: Env, body: bytes) -> None:
    e.config.parent.mkdir(parents=True)
    e.config.write_bytes(body)
    e.config.chmod(0o600)


def test_script_exists_and_is_executable_shell():
    assert INSTALL.is_file()
    assert INSTALL.read_text().startswith("#!/usr/bin/env bash")
    assert subprocess.run(["bash", "-n", str(INSTALL)], check=False).returncode == 0


def test_dry_run_is_the_default_and_changes_nothing(e: Env):
    r = e.run()
    assert r.returncode == 0, r.stderr
    assert "dry run" in r.stdout.lower()
    assert str(e.config) in r.stdout
    assert e.files() == []
    assert e.calls() == []


def test_dry_run_with_existing_config_writes_no_candidate(e: Env):
    put_config(e, USER_CONFIG)
    r = e.run()
    assert r.returncode == 0, r.stderr
    assert e.files() == ["fafo/fafo.toml"]
    assert e.config.read_bytes() == USER_CONFIG


def test_apply_on_a_clean_home_installs_everything(e: Env):
    r = e.run("--apply")
    assert r.returncode == 0, r.stderr
    assert e.config.read_bytes() == EXAMPLE.read_bytes()
    assert stat.S_IMODE(e.config.stat().st_mode) == 0o600
    assert stat.S_IMODE(e.config.parent.stat().st_mode) == 0o700
    assert e.unit.read_bytes() == rendered_unit(e)
    calls = e.calls()
    assert any(c.startswith("pipx install") and str(ROOT) in c for c in calls), calls
    assert "systemctl --user daemon-reload" in calls
    assert "fafo doctor" in calls
    # nothing that starts or enables the service
    assert not any("enable" in c or "start" in c for c in calls if c.startswith("systemctl"))
    assert not (e.config.parent / "fafo.toml.new").exists()


def test_existing_config_is_byte_identical_with_extra_tables_and_comments(e: Env):
    put_config(e, USER_CONFIG)
    before = e.config.stat()
    r = e.run("--apply")
    assert r.returncode == 0, r.stderr
    assert e.config.read_bytes() == USER_CONFIG
    after = e.config.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    # the candidate and a backup exist beside it
    new = e.config.parent / "fafo.toml.new"
    assert new.read_bytes() == EXAMPLE.read_bytes()
    assert stat.S_IMODE(new.stat().st_mode) == 0o600
    backups = list(e.config.parent.glob("fafo.toml.bak*"))
    assert len(backups) == 1 and backups[0].read_bytes() == USER_CONFIG
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    assert "[sources.runners]" in e.config.read_text()


def test_second_apply_keeps_an_unchanged_config_and_writes_no_extras(e: Env):
    assert e.run("--apply").returncode == 0
    first = e.config.read_bytes()
    assert e.run("--apply").returncode == 0
    assert e.config.read_bytes() == first
    assert e.files() == ["fafo/fafo.toml", "systemd/user/fafo.service"]


def test_unparseable_config_is_refused_and_nothing_is_touched(e: Env):
    bad = b"[sources.runners\nhosts = = oops\n"
    put_config(e, bad)
    for args in ((), ("--apply",)):
        r = e.run(*args)
        assert r.returncode != 0
        assert "not valid toml" in r.stderr.lower()
        assert e.config.read_bytes() == bad
        assert e.files() == ["fafo/fafo.toml"]
        assert e.calls() == []


def test_symlinked_config_is_not_followed_or_replaced(e: Env, tmp_path: Path):
    target = tmp_path / "real.toml"
    target.write_bytes(USER_CONFIG)
    e.config.parent.mkdir(parents=True)
    e.config.symlink_to(target)
    r = e.run("--apply")
    assert r.returncode == 0, r.stderr
    assert e.config.is_symlink()
    assert target.read_bytes() == USER_CONFIG


def test_non_regular_config_is_refused(e: Env):
    e.config.mkdir(parents=True)
    r = e.run("--apply")
    assert r.returncode != 0
    assert e.calls() == []


def test_existing_different_unit_is_not_overwritten(e: Env):
    e.unit.parent.mkdir(parents=True)
    e.unit.write_text("[Service]\nExecStart=/custom\n")
    r = e.run("--apply")
    assert r.returncode == 0, r.stderr
    assert e.unit.read_text() == "[Service]\nExecStart=/custom\n"
    assert (e.unit.parent / "fafo.service.new").read_bytes() == rendered_unit(e)


def test_doctor_failure_fails_the_install(e: Env):
    (e.fafo_dir / "fafo").write_text(
        "#!/bin/sh\necho \"fafo $*\" >> \"$STUB_LOG\"\nexit 3\n"
    )
    r = e.run("--apply")
    assert r.returncode != 0
    assert "doctor" in r.stderr.lower()


def test_pipx_failure_stops_before_config_or_unit(e: Env):
    r = e.run("--apply", STUB_EXIT="1")
    assert r.returncode != 0
    assert e.files() == []


def test_unknown_argument_is_a_usage_error(e: Env):
    r = e.run("--bogus")
    assert r.returncode == 2
    assert e.calls() == []


def test_help_exits_zero_and_touches_nothing(e: Env):
    r = e.run("--help")
    assert r.returncode == 0
    assert "--apply" in r.stdout
    assert e.files() == [] and e.calls() == []
    assert os.access(INSTALL, os.R_OK)


def test_two_applies_in_the_same_second_both_produce_candidate_and_backup(e: Env):
    # a frozen clock: `date` always prints the same stamp
    (e.bin / "date").write_text("#!/bin/sh\necho 20260101000000\n")
    (e.bin / "date").chmod(0o755)
    put_config(e, USER_CONFIG)
    assert e.run("--apply").returncode == 0
    r = e.run("--apply")
    assert r.returncode == 0, r.stderr
    backups = list(e.config.parent.glob("fafo.toml.bak*"))
    assert len(backups) == 2
    assert all(b.read_bytes() == USER_CONFIG for b in backups)
    assert e.config.read_bytes() == USER_CONFIG


def test_unit_uses_the_custom_config_dir_and_for_the_candidate_too(e: Env):
    assert e.run("--apply").returncode == 0
    line = f"ExecStart={e.fafo_dir}/fafo run --config {e.config}"
    assert line in e.unit.read_text().splitlines()
    # a differing existing unit keeps itself, and the candidate carries the same rendering
    e.unit.write_text("[Service]\nExecStart=/custom\n")
    assert e.run("--apply").returncode == 0
    assert line in (e.unit.parent / "fafo.service.new").read_text().splitlines()


def test_unit_uses_the_selected_pipx_bin_dir(e: Env, tmp_path: Path):
    other = tmp_path / "other-bin"
    other.mkdir()
    e.stub("fafo", other)
    r = e.run("--apply", PIPX_BIN_DIR=str(other))
    assert r.returncode == 0, r.stderr
    assert e.unit.read_bytes() == rendered_unit(e, other)
    assert f"fafo doctor" in e.calls()


@pytest.mark.parametrize("bad", ["with space", "pct%sign", 'quo"te', "dollar$x"])
def test_paths_the_unit_cannot_carry_are_rejected_loudly(tmp_path: Path, bad: str):
    e = Env(tmp_path)
    xdg = tmp_path / bad
    xdg.mkdir()
    for args in ((), ("--apply",)):
        r = subprocess.run(
            ["bash", str(INSTALL), *args],
            capture_output=True, text=True, check=False, timeout=60,
            stdin=subprocess.DEVNULL, env=e.env(XDG_CONFIG_HOME=str(xdg)),
        )
        assert r.returncode != 0
        assert "unit" in r.stderr.lower()
        assert list(xdg.rglob("*")) == []
        assert e.calls() == []
