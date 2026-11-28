"""The clean-install check fails when the installed entry point or the user unit is broken.

The tests run the real scripts with a fake pipx and stub `fafo` binaries, so no network, no real
install and no live systemd state is touched. systemd-analyze verify only reads the unit file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
CHECK = SCRIPTS / "clean_install_check.sh"
UNIT_CHECK = SCRIPTS / "check_unit_file.sh"
UNIT = ROOT / "examples" / "systemd" / "fafo.service"

FAKE_PIPX = """#!/bin/sh
# Test double for pipx: records PIPX_HOME, then installs $FAKE_FAFO_SRC as $HOME/.local/bin/fafo.
[ "$1" = install ] || exit 2
printf '%s\\n' "$PIPX_HOME" >> "$FAKE_PIPX_LOG"
[ -n "$FAKE_FAFO_SRC" ] || exit 0
mkdir -p "$HOME/.local/bin" && cp "$FAKE_FAFO_SRC" "$HOME/.local/bin/fafo" && chmod 755 "$HOME/.local/bin/fafo"
"""

GOOD_FAFO = """#!/bin/sh
case "$1" in
  --version) echo "fafo 0.0.0-test" ;;
  doctor) printf 'host ok no rows\\nclaude absent no rows\\n' ;;
  table) echo "table ok" ;;
  *) exit 2 ;;
esac
"""

BAD_VERSION_FAFO = GOOD_FAFO.replace('echo "fafo 0.0.0-test"', "exit 1")
TRACEBACK_FAFO = GOOD_FAFO.replace(
    "printf 'host ok no rows\\nclaude absent no rows\\n'",
    "printf 'Traceback (most recent call last):\\n'",
)


def write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def base_env(home: Path) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("XDG_", "PIPX_")) and k not in ("FAKE_FAFO_SRC", "FAKE_PIPX_LOG")
    }
    env["HOME"] = str(home)
    return env


def run(args, env, timeout=180):
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        env=env,
    )


def fake_pipx_env(tmp_path: Path, fafo_src: Path | None) -> dict:
    home = tmp_path / "home"
    fakebin = write_exec(tmp_path / "fakebin" / "pipx", FAKE_PIPX)
    env = base_env(home)
    env["PATH"] = f"{fakebin.parent}{os.pathsep}{env['PATH']}"
    env["FAKE_PIPX_LOG"] = str(tmp_path / "pipx.log")
    env["FAKE_FAFO_SRC"] = str(fafo_src) if fafo_src else ""
    return env


def make_wheel(tmp_path: Path) -> Path:
    wheel = tmp_path / "fafo-0.0.0-py3-none-any.whl"
    wheel.write_bytes(b"not a real wheel; the fake pipx never reads it")
    return wheel


def good_fafo(tmp_path: Path) -> Path:
    return write_exec(tmp_path / "src" / "fafo", GOOD_FAFO)


def run_clean_install(tmp_path, env, unit=None):
    args = ["bash", str(CHECK), str(make_wheel(tmp_path))]
    if unit is not None:
        args.append(str(unit))
    return run(args, env)


# ---- clean_install_check.sh: entry point and doctor ----------------------------------------


def test_clean_install_passes_with_good_entry_point(tmp_path):
    env = fake_pipx_env(tmp_path, good_fafo(tmp_path))
    res = run_clean_install(tmp_path, env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "== ok" in res.stdout and "doctor exit=0" in res.stdout


def test_clean_install_work_dir_is_under_home_share_and_removed(tmp_path):
    env = fake_pipx_env(tmp_path, good_fafo(tmp_path))
    res = run_clean_install(tmp_path, env)
    assert res.returncode == 0, res.stdout + res.stderr
    pipx_homes = (tmp_path / "pipx.log").read_text(encoding="utf-8").split()
    assert pipx_homes, "fake pipx was never called"
    root = tmp_path / "home" / ".local" / "share" / "fafo-dev"
    for p in pipx_homes:
        assert Path(p).is_relative_to(root), p
        assert not Path(p).exists(), "work directory was not removed"
    assert root.is_dir() and list(root.glob("fafo-clean-install.*")) == []


def test_clean_install_fails_when_pipx_installs_no_entry_point(tmp_path):
    env = fake_pipx_env(tmp_path, None)
    res = run_clean_install(tmp_path, env)
    assert res.returncode != 0
    assert "console script missing" in res.stderr


def test_clean_install_fails_when_fafo_version_fails(tmp_path):
    env = fake_pipx_env(tmp_path, write_exec(tmp_path / "src" / "fafo", BAD_VERSION_FAFO))
    res = run_clean_install(tmp_path, env)
    assert res.returncode != 0
    assert "fafo --version failed" in res.stderr


def test_clean_install_fails_when_doctor_prints_traceback(tmp_path):
    env = fake_pipx_env(tmp_path, write_exec(tmp_path / "src" / "fafo", TRACEBACK_FAFO))
    res = run_clean_install(tmp_path, env)
    assert res.returncode != 0
    assert "doctor output refused" in res.stderr


# ---- clean_install_check.sh: user unit -----------------------------------------------------


def test_clean_install_passes_with_shipped_unit(tmp_path):
    env = fake_pipx_env(tmp_path, good_fafo(tmp_path))
    res = run_clean_install(tmp_path, env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "unit file ok" in res.stdout


def test_clean_install_fails_when_unit_is_broken(tmp_path):
    env = fake_pipx_env(tmp_path, good_fafo(tmp_path))
    bad = tmp_path / "broken.service"
    bad.write_text(
        UNIT.read_text(encoding="utf-8").replace("ExecStart=%h/.local/bin/fafo run",
                                                 "ExecStart=%h/.local/bin/fafo-gone run"),
        encoding="utf-8",
    )
    res = run_clean_install(tmp_path, env, unit=bad)
    assert res.returncode != 0
    assert "unit file check failed" in res.stderr


# ---- check_unit_file.sh ---------------------------------------------------------------------


def unit_env(tmp_path: Path, with_binary: bool = True, executable: bool = True) -> dict:
    home = tmp_path / "home"
    if with_binary:
        binary = home / ".local" / "bin" / "fafo"
        write_exec(binary, GOOD_FAFO)
        if not executable:
            binary.chmod(0o644)
    return base_env(home)


def run_unit_check(tmp_path, env, unit_text):
    unit = tmp_path / "fafo.service"
    unit.write_text(unit_text, encoding="utf-8")
    return run(["bash", str(UNIT_CHECK), str(unit)], env, timeout=60)


SHIPPED = UNIT.read_text(encoding="utf-8")


def test_unit_check_passes_shipped_unit_with_installed_binary(tmp_path):
    res = run_unit_check(tmp_path, unit_env(tmp_path), SHIPPED)
    assert res.returncode == 0, res.stdout + res.stderr


def test_unit_check_fails_when_execstart_binary_missing(tmp_path):
    res = run_unit_check(tmp_path, unit_env(tmp_path, with_binary=False), SHIPPED)
    assert res.returncode != 0
    assert "unit file check failed" in res.stderr
    assert "not executable" in res.stdout + res.stderr


def test_unit_check_fails_when_binary_not_executable(tmp_path):
    res = run_unit_check(tmp_path, unit_env(tmp_path, executable=False), SHIPPED)
    assert res.returncode != 0


def test_unit_check_fails_on_unknown_directive(tmp_path):
    # systemd-analyze exits 0 for an unknown key and only warns; the check must still refuse it
    res = run_unit_check(tmp_path, unit_env(tmp_path), SHIPPED.replace("Restart=on-failure",
                                                                     "Restartt=on-failure"))
    assert res.returncode != 0
    assert "unit file check failed" in res.stderr
    assert "Unknown key" in res.stdout + res.stderr


def test_unit_check_fails_without_systemd_analyze(tmp_path):
    empty = tmp_path / "emptypath"
    empty.mkdir()
    env = unit_env(tmp_path)
    env["PATH"] = str(empty)
    bash = shutil.which("bash")
    assert bash is not None
    unit = tmp_path / "fafo.service"
    unit.write_text(SHIPPED, encoding="utf-8")
    res = run([bash, str(UNIT_CHECK), str(unit)], env, timeout=60)
    assert res.returncode != 0
    assert "systemd-analyze" in res.stderr
