"""The clean-install check fails when the installed entry point or the user unit is broken.

The tests run the real scripts with a fake pipx and stub `fafo` binaries, so no network, no real
install and no live systemd state is touched. systemd-analyze verify only reads the unit file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
CHECK = SCRIPTS / "clean_install_check.sh"
UNIT_CHECK = SCRIPTS / "check_unit_file.sh"
UNIT = ROOT / "examples" / "systemd" / "fafo.service"

FAKE_PIPX = """#!/bin/sh
# Test double for pipx: records its output directories, then installs $FAKE_FAFO_SRC into
# ${PIPX_BIN_DIR:-$HOME/.local/bin}, the way real pipx does.
[ "$1" = install ] || exit 2
printf 'PIPX_HOME=%s\\nPIPX_BIN_DIR=%s\\nPIPX_MAN_DIR=%s\\n' "$PIPX_HOME" "${PIPX_BIN_DIR:-}" "${PIPX_MAN_DIR:-}" >> "$FAKE_PIPX_LOG"
[ -n "$FAKE_FAFO_SRC" ] || exit 0
bin=${PIPX_BIN_DIR:-$HOME/.local/bin}
mkdir -p "$bin" && cp "$FAKE_FAFO_SRC" "$bin/fafo" && chmod 755 "$bin/fafo"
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


@pytest.fixture
def short_base():
    # The user bus socket path (runtime dir + /bus) must fit in 108 bytes, so the work directory
    # is kept short here; pytest's tmp_path is too long for the unit check's runtime directory.
    d = Path(tempfile.mkdtemp(prefix="fh"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


def fake_pipx_env(tmp_path: Path, fafo_src: Path | None, base: Path) -> dict:
    home = base / "home"
    fakebin = write_exec(tmp_path / "fakebin" / "pipx", FAKE_PIPX)
    env = base_env(home)
    env["PATH"] = f"{fakebin.parent}{os.pathsep}{env['PATH']}"
    env["FAKE_PIPX_LOG"] = str(tmp_path / "pipx.log")
    env["FAKE_FAFO_SRC"] = str(fafo_src) if fafo_src else ""
    return env


def pipx_values(tmp_path: Path, key: str) -> list:
    lines = (tmp_path / "pipx.log").read_text(encoding="utf-8").splitlines()
    return [ln.split("=", 1)[1] for ln in lines if ln.startswith(key + "=")]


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


def test_clean_install_passes_with_good_entry_point(tmp_path, short_base):
    env = fake_pipx_env(tmp_path, good_fafo(tmp_path), short_base)
    res = run_clean_install(tmp_path, env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "== ok" in res.stdout and "doctor exit=0" in res.stdout


def test_clean_install_work_dir_is_under_home_share_and_removed(tmp_path, short_base):
    env = fake_pipx_env(tmp_path, good_fafo(tmp_path), short_base)
    res = run_clean_install(tmp_path, env)
    assert res.returncode == 0, res.stdout + res.stderr
    pipx_homes = pipx_values(tmp_path, "PIPX_HOME")
    assert pipx_homes, "fake pipx was never called"
    root = short_base / "home" / ".local" / "share" / "fafo-dev"
    for p in pipx_homes:
        assert Path(p).is_relative_to(root), p
        assert not Path(p).exists(), "work directory was not removed"
    assert root.is_dir() and list(root.glob("fafo-clean-install.*")) == []


def test_clean_install_pins_pipx_dirs_inside_work_dir(tmp_path, short_base):
    # an inherited PIPX_BIN_DIR or PIPX_MAN_DIR must not send the install outside the work directory
    env = fake_pipx_env(tmp_path, good_fafo(tmp_path), short_base)
    outside = tmp_path / "outside"
    env["PIPX_BIN_DIR"] = str(outside / "bin")
    env["PIPX_MAN_DIR"] = str(outside / "man")
    res = run_clean_install(tmp_path, env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert not outside.exists(), "install wrote outside the work directory"
    root = short_base / "home" / ".local" / "share" / "fafo-dev"
    for key in ("PIPX_HOME", "PIPX_BIN_DIR", "PIPX_MAN_DIR"):
        values = pipx_values(tmp_path, key)
        assert values, key
        assert all(Path(v).is_relative_to(root) for v in values), (key, values)


def test_clean_install_fails_when_pipx_installs_no_entry_point(tmp_path, short_base):
    env = fake_pipx_env(tmp_path, None, short_base)
    res = run_clean_install(tmp_path, env)
    assert res.returncode != 0
    assert "console script missing" in res.stderr


def test_clean_install_fails_when_fafo_version_fails(tmp_path, short_base):
    env = fake_pipx_env(tmp_path, write_exec(tmp_path / "src" / "fafo", BAD_VERSION_FAFO), short_base)
    res = run_clean_install(tmp_path, env)
    assert res.returncode != 0
    assert "fafo --version failed" in res.stderr


def test_clean_install_fails_when_doctor_prints_traceback(tmp_path, short_base):
    env = fake_pipx_env(tmp_path, write_exec(tmp_path / "src" / "fafo", TRACEBACK_FAFO), short_base)
    res = run_clean_install(tmp_path, env)
    assert res.returncode != 0
    assert "doctor output refused" in res.stderr


# ---- clean_install_check.sh: user unit -----------------------------------------------------


def test_clean_install_passes_with_shipped_unit(tmp_path, short_base):
    env = fake_pipx_env(tmp_path, good_fafo(tmp_path), short_base)
    res = run_clean_install(tmp_path, env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "unit file ok" in res.stdout


def test_clean_install_fails_when_unit_is_broken(tmp_path, short_base):
    env = fake_pipx_env(tmp_path, good_fafo(tmp_path), short_base)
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


def runtime_dir(tmp_path: Path) -> Path:
    rt = tmp_path / "rt"
    rt.mkdir(exist_ok=True)
    return rt


def run_unit_check(tmp_path, env, unit_text):
    unit = tmp_path / "fafo.service"
    unit.write_text(unit_text, encoding="utf-8")
    return run(["bash", str(UNIT_CHECK), str(unit), str(runtime_dir(tmp_path))], env, timeout=60)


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


def test_unit_check_uses_user_scope(tmp_path):
    # a user unit may not depend on a system-only target: system-mode verify accepts this, user mode rejects it
    text = SHIPPED.replace("[Unit]\n", "[Unit]\nRequires=multi-user.target\n", 1)
    assert "Requires=multi-user.target" in text
    res = run_unit_check(tmp_path, unit_env(tmp_path), text)
    assert res.returncode != 0
    assert "unit file check failed" in res.stderr


def test_unit_check_needs_a_runtime_dir_argument(tmp_path):
    unit = tmp_path / "fafo.service"
    unit.write_text(SHIPPED, encoding="utf-8")
    res = run(["bash", str(UNIT_CHECK), str(unit)], unit_env(tmp_path), timeout=60)
    assert res.returncode != 0
    assert "usage" in res.stderr


def test_unit_check_refuses_a_runtime_path_too_long_for_the_bus_socket(tmp_path):
    long_rt = tmp_path / ("r" * 110)
    long_rt.mkdir()
    unit = tmp_path / "fafo.service"
    unit.write_text(SHIPPED, encoding="utf-8")
    res = run(["bash", str(UNIT_CHECK), str(unit), str(long_rt)], unit_env(tmp_path), timeout=60)
    assert res.returncode != 0
    assert "runtime directory path too long for the user bus socket" in res.stderr


def scripts_code_lines(text: str) -> list:
    return [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def uses_tmp(text: str) -> bool:
    return any("/tmp" in ln for ln in scripts_code_lines(text))


def test_scripts_never_use_tmp():
    for name in ("clean_install_check.sh", "check_unit_file.sh"):
        text = (SCRIPTS / name).read_text(encoding="utf-8")
        assert not uses_tmp(text), name


def test_tmp_guard_bites():
    # negative case: a code line that makes a directory under /tmp must be flagged
    assert uses_tmp("rt=$(mktemp -d -- /tmp/fafo-unit.XXXXXXXX)\n")
    assert not uses_tmp("# the work directory is never under /tmp\nmkdir -p x\n")


def test_unit_check_fails_without_systemd_analyze(tmp_path):
    empty = tmp_path / "emptypath"
    empty.mkdir()
    env = unit_env(tmp_path)
    env["PATH"] = str(empty)
    bash = shutil.which("bash")
    assert bash is not None
    unit = tmp_path / "fafo.service"
    unit.write_text(SHIPPED, encoding="utf-8")
    res = run([bash, str(UNIT_CHECK), str(unit), str(runtime_dir(tmp_path))], env, timeout=60)
    assert res.returncode != 0
    assert "systemd-analyze" in res.stderr


# ---- docs: the release steps name the user-scope verifier ----------------------------------


def clean_install_section(text: str) -> str:
    start = text.find("## Clean-install check")
    assert start != -1, "clean-install section missing"
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def bare_system_verify(section: str) -> bool:
    return "systemd-analyze verify" in section.replace("systemd-analyze --user verify", "")


def test_releasing_doc_names_user_scope_verify():
    section = clean_install_section((ROOT / "docs" / "RELEASING.md").read_text(encoding="utf-8"))
    assert "systemd-analyze --user verify" in section
    assert not bare_system_verify(section)


def test_doc_guard_bites():
    # negative case: a section that names only the system-mode verifier must be refused
    bad = "## Clean-install check\n\nrun systemd-analyze verify on the unit\n"
    assert bare_system_verify(clean_install_section(bad))
