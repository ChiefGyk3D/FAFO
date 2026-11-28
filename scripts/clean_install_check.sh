#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Clean-install check: pipx-install a built wheel into a throwaway venv, run the CLI and check the user unit.
# Usage: scripts/clean_install_check.sh PATH/TO/fafo-X.Y.Z-py3-none-any.whl [PATH/TO/fafo.service]
# The unit defaults to examples/systemd/fafo.service. Its ExecStart is %h/.local/bin/fafo, which is where
# pipx puts the command by default, so the check runs with HOME set to the throwaway home.
# The work directory is made with mktemp -d under ~/.local/share/fafo-dev (never /tmp) and is the only
# thing this script removes. PIPX_HOME and all state go inside it.
# `fafo doctor` must exit 0 or 1, report `host ok` and print no traceback (scripts/check_doctor_output.py).
set -u
set -o pipefail

die() { printf 'clean_install_check: %s\n' "$*" >&2; exit 1; }

[ "$#" -ge 1 ] && [ "$#" -le 2 ] || die "usage: $0 WHEEL [UNIT]"
wheel=$1
[ -f "$wheel" ] || die "not a file: $wheel"
case $wheel in *.whl) ;; *) die "not a wheel: $wheel" ;; esac
wheel=$(cd "$(dirname -- "$wheel")" && printf '%s/%s' "$PWD" "$(basename -- "$wheel")") || die "cannot resolve wheel path"

here=$(cd "$(dirname -- "$0")" && pwd) || die "cannot resolve script directory"
unit=${2:-$here/../examples/systemd/fafo.service}
[ -f "$unit" ] || die "not a unit file: $unit"

work_root=$HOME/.local/share/fafo-dev
mkdir -p -- "$work_root" || die "cannot create $work_root"
work=$(mktemp -d -- "$work_root/fafo-clean-install.XXXXXXXX") || die "mktemp failed"
[ -n "$work" ] && [ -d "$work" ] || die "no work directory"

cleanup() {
    rc=$?
    # Remove only the directory mktemp made: non-empty, inside the work root, with our prefix.
    case $work in
        "$work_root"/fafo-clean-install.?*) [ -d "$work" ] && rm -r -- "$work" ;;
        *) printf 'clean_install_check: refusing to remove %s\n' "$work" >&2 ;;
    esac
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

state=$work/state
mkdir -p -- "$state" || die "cannot create state dir"
export XDG_RUNTIME_DIR=$state
export XDG_STATE_HOME=$state
export XDG_CONFIG_HOME=$state/config
export PIPX_HOME=$work/pipx
export HOME=$work/home
# pipx output directories pinned inside the work directory, not inherited from the caller's environment.
export PIPX_BIN_DIR=$HOME/.local/bin
export PIPX_MAN_DIR=$HOME/.local/share/man
mkdir -p -- "$HOME" "$XDG_CONFIG_HOME" || die "cannot create home"
snapshot=$state/snapshot.json
# The unit check's runtime directory: inside the work directory, so it is removed with it.
runtime=$work/rt
mkdir -p -- "$runtime" || die "cannot create runtime dir"

step() {
    printf '== %s\n' "$*"
}

step "pipx install wheel"
# pipx builds its own venv under PIPX_HOME and puts the console script in $HOME/.local/bin (pipx default).
timeout 600 pipx install --pip-args=--disable-pip-version-check "$wheel" < /dev/null \
    || die "pipx install failed"

fafo=$HOME/.local/bin/fafo
[ -x "$fafo" ] || die "console script missing: $fafo"

step "fafo --version"
timeout 30 "$fafo" --version < /dev/null || die "fafo --version failed"
step "user unit file"
timeout 60 "$here/check_unit_file.sh" "$unit" "$runtime" < /dev/null || die "unit file check failed"
step "fafo doctor"
# Exit 0 or 1 only (1: some source is down or stale), a `host ok` line, no traceback; the rule lives in
# check_doctor_output.py. Output goes to a file inside the work directory, then is shown.
doctor_out=$work/doctor.out
timeout 120 "$fafo" doctor < /dev/null > "$doctor_out" 2>&1
rc=$?
cat -- "$doctor_out"
printf 'doctor exit=%s\n' "$rc"
timeout 30 python3 -I "$here/check_doctor_output.py" "$rc" "$doctor_out" < /dev/null \
    || die "fafo doctor output refused"
step "fafo table"
timeout 30 "$fafo" table --snapshot "$snapshot" < /dev/null || die "fafo table failed"
step "ok"
