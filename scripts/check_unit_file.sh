#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# User-unit check: `systemd-analyze --user verify` on one unit file, and no output at all.
# Usage: scripts/check_unit_file.sh UNIT_FILE
# %h and the ExecStart path resolve against $HOME, so run it with the HOME the unit will see.
# systemd-analyze exits 0 for an unknown key and only prints a warning, so any output is a failure.
# User scope, so host system units and system-only targets are not loaded: a user unit must not depend on them.
# Read-only: verify does not start, enable or reload any unit, and it touches no running service.
set -u
set -o pipefail

die() { printf 'check_unit_file: %s\n' "$*" >&2; exit 1; }

[ "$#" -eq 1 ] || die "usage: $0 UNIT_FILE"
unit=$1
[ -f "$unit" ] || die "not a file: $unit"
unit=$(cd "$(dirname -- "$unit")" && printf '%s/%s' "$PWD" "$(basename -- "$unit")") || die "cannot resolve unit path"
command -v systemd-analyze > /dev/null 2>&1 || die "systemd-analyze not found on PATH"

# The user manager needs a runtime directory that exists and has a short path (the user bus socket
# path must fit in 108 bytes). The caller's XDG_RUNTIME_DIR may be missing or long, so this check
# makes its own empty one under /tmp and removes it on exit. Nothing is written except systemd's
# own small state inside it.
rt=$(mktemp -d -- /tmp/fafo-unit.XXXXXXXX) || die "cannot make a runtime directory"
[ -n "$rt" ] && [ -d "$rt" ] || die "no runtime directory"
cleanup() {
    rc=$?
    case $rt in
        /tmp/fafo-unit.?*) [ -d "$rt" ] && rm -r -- "$rt" ;;
        *) printf 'check_unit_file: refusing to remove %s\n' "$rt" >&2 ;;
    esac
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

out=$(XDG_RUNTIME_DIR=$rt timeout 60 systemd-analyze --user verify "$unit" < /dev/null 2>&1)
rc=$?
if [ "$rc" -ne 0 ] || [ -n "$out" ]; then
    [ -n "$out" ] && printf '%s\n' "$out" | head -n 20 >&2
    die "unit file check failed (exit $rc): $(basename -- "$unit")"
fi
printf 'unit file ok: %s\n' "$(basename -- "$unit")"
