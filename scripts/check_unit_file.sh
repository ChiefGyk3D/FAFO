#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# User-unit check: `systemd-analyze --user verify` on one unit file, and no output at all.
# Usage: scripts/check_unit_file.sh UNIT_FILE RUNTIME_DIR
# RUNTIME_DIR is an existing directory the caller owns; the clean-install check passes one inside its work
# directory. The user manager uses it as XDG_RUNTIME_DIR, and its bus socket path (RUNTIME_DIR/bus) must fit
# in 108 bytes. Nothing is created under /tmp and nothing is removed here.
# %h and the ExecStart path resolve against $HOME, so run it with the HOME the unit will see.
# systemd-analyze exits 0 for an unknown key and only prints a warning, so any output is a failure.
# User scope, so host system units and system-only targets are not loaded: a user unit must not depend on them.
# Read-only: verify does not start, enable or reload any unit, and it touches no running service.
set -u
set -o pipefail

die() { printf 'check_unit_file: %s\n' "$*" >&2; exit 1; }

[ "$#" -eq 2 ] || die "usage: $0 UNIT_FILE RUNTIME_DIR"
unit=$1
rt=$2
[ -f "$unit" ] || die "not a file: $unit"
[ -d "$rt" ] || die "not a directory: $rt"
unit=$(cd "$(dirname -- "$unit")" && printf '%s/%s' "$PWD" "$(basename -- "$unit")") || die "cannot resolve unit path"
rt=$(cd "$rt" && printf '%s' "$PWD") || die "cannot resolve runtime directory"
[ $(( ${#rt} + 4 )) -lt 108 ] || die "runtime directory path too long for the user bus socket"
command -v systemd-analyze > /dev/null 2>&1 || die "systemd-analyze not found on PATH"

out=$(XDG_RUNTIME_DIR=$rt timeout 60 systemd-analyze --user verify "$unit" < /dev/null 2>&1)
rc=$?
if [ "$rc" -ne 0 ] || [ -n "$out" ]; then
    [ -n "$out" ] && printf '%s\n' "$out" | head -n 20 >&2
    die "unit file check failed (exit $rc): $(basename -- "$unit")"
fi
printf 'unit file ok: %s\n' "$(basename -- "$unit")"
