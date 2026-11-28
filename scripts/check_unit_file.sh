#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# User-unit check: `systemd-analyze verify` on one unit file, and no output at all.
# Usage: scripts/check_unit_file.sh UNIT_FILE
# %h and the ExecStart path resolve against $HOME, so run it with the HOME the unit will see.
# systemd-analyze exits 0 for an unknown key and only prints a warning, so any output is a failure.
# Read-only: verify does not start, enable or reload any unit, and it touches no running service.
set -u
set -o pipefail

die() { printf 'check_unit_file: %s\n' "$*" >&2; exit 1; }

[ "$#" -eq 1 ] || die "usage: $0 UNIT_FILE"
unit=$1
[ -f "$unit" ] || die "not a file: $unit"
unit=$(cd "$(dirname -- "$unit")" && printf '%s/%s' "$PWD" "$(basename -- "$unit")") || die "cannot resolve unit path"
command -v systemd-analyze > /dev/null 2>&1 || die "systemd-analyze not found on PATH"

out=$(timeout 60 systemd-analyze verify "$unit" < /dev/null 2>&1)
rc=$?
if [ "$rc" -ne 0 ] || [ -n "$out" ]; then
    [ -n "$out" ] && printf '%s\n' "$out" | head -n 20 >&2
    die "unit file check failed (exit $rc): $(basename -- "$unit")"
fi
printf 'unit file ok: %s\n' "$(basename -- "$unit")"
