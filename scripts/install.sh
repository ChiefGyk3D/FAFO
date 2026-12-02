#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Install FAFO from this checkout: pipx install, a private config, the systemd user unit, then doctor.
# Usage: scripts/install.sh [--apply] [--help]
# Dry run by default: without --apply it prints what it would do and changes nothing.
#
# Config rules (the config is yours):
#   - No config yet: config.example.toml is copied to the config path, mode 0600, never over a file.
#   - A config exists: it is NEVER overwritten, rewritten or merged, so every table and comment
#     you wrote stays byte for byte. The example is written beside it as fafo.toml.new and a
#     backup copy is kept as fafo.toml.bak.TIMESTAMP.RANDOM, so you can diff and merge by hand.
#   - A config that is not valid TOML stops the script before anything else happens.
# The same no-overwrite rule applies to the systemd user unit (candidate: fafo.service.new).
# The unit's ExecStart is rendered as "<command dir>/fafo run --config <config path>" for the
# paths this run uses; paths with characters outside A-Za-z0-9_./@+,:=- are refused.
# The unit is installed and the user manager reloaded; it is not enabled or started. Do that with:
#   systemctl --user enable --now fafo
# Paths: config $XDG_CONFIG_HOME/fafo/fafo.toml (default ~/.config), unit
# $XDG_CONFIG_HOME/systemd/user/fafo.service, command ${PIPX_BIN_DIR:-~/.local/bin}/fafo.
set -u
set -o pipefail

die() { printf 'install: %s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }

apply=0
case ${1-} in
    "") ;;
    --apply) apply=1; [ "$#" -eq 1 ] || { printf 'usage: %s [--apply]\n' "$0" >&2; exit 2; } ;;
    --help|-h)
        sed -n '2,/^set -u/p' "$0" | sed -e '/^set -u/d' -e 's/^# \{0,1\}//'
        exit 0 ;;
    *) printf 'usage: %s [--apply]\n' "$0" >&2; exit 2 ;;
esac
[ "$#" -le 1 ] || { printf 'usage: %s [--apply]\n' "$0" >&2; exit 2; }

here=$(cd "$(dirname -- "$0")" && pwd) || die "cannot resolve script directory"
repo=$(cd "$here/.." && pwd) || die "cannot resolve checkout"
example=$repo/config.example.toml
unit_src=$repo/examples/systemd/fafo.service
[ -f "$example" ] || die "missing $example"
[ -f "$unit_src" ] || die "missing $unit_src"
[ -n "${HOME-}" ] && [ -d "$HOME" ] || die "HOME is not set to a directory"

cfg_home=${XDG_CONFIG_HOME:-$HOME/.config}
case $cfg_home in /*) ;; *) die "XDG_CONFIG_HOME must be an absolute path" ;; esac
cfg_dir=$cfg_home/fafo
cfg=$cfg_dir/fafo.toml
unit_dir=$cfg_home/systemd/user
unit=$unit_dir/fafo.service
bin_dir=${PIPX_BIN_DIR:-$HOME/.local/bin}

# is_toml FILE: exit 0 only when the file parses as TOML (python3 tomllib, stdlib since 3.11).
is_toml() {
    python3 -I -c 'import sys, tomllib
with open(sys.argv[1], "rb") as f:
    tomllib.load(f)' "$1" >/dev/null 2>&1
}

command -v python3 >/dev/null 2>&1 || die "python3 not found"
is_toml "$example" || die "the shipped $example does not parse; refusing to continue"

# Preflight (read-only, also in the dry run): decide the config action.
if [ -L "$cfg" ] || [ -e "$cfg" ]; then
    # A symlink is never followed for writing; it is read only to prove it is a valid file.
    [ -f "$cfg" ] || die "$cfg exists but is not a regular file; not touching it"
    is_toml "$cfg" || die "$cfg is not valid TOML; fix or move it, nothing was changed"
    if cmp -s -- "$cfg" "$example"; then cfg_action=same; else cfg_action=keep; fi
else
    cfg_action=create
fi

# The unit's ExecStart is rendered for the command directory and config path this run uses.
# Systemd would split or expand spaces, % and $ in that line, so only plain path characters
# are accepted; anything else stops the script before a change.
plain='^[A-Za-z0-9_./@+,:=-]+$'
[[ $bin_dir =~ $plain ]] || die "the unit cannot carry the command directory '$bin_dir' (allowed: A-Z a-z 0-9 _ . / @ + , : = -)"
[[ $cfg =~ $plain ]] || die "the unit cannot carry the config path '$cfg' (allowed: A-Z a-z 0-9 _ . / @ + , : = -)"
template_line='ExecStart=%h/.local/bin/fafo run'
unit_exec="ExecStart=$bin_dir/fafo run --config $cfg"
unit_text=
found=0
while IFS= read -r line || [ -n "$line" ]; do
    if [ "$line" = "$template_line" ]; then line=$unit_exec; found=1; fi
    unit_text+=$line$'\n'
done < "$unit_src"
[ "$found" -eq 1 ] || die "the unit template has no '$template_line' line: $unit_src"

if [ -L "$unit" ] || [ -e "$unit" ]; then
    [ -f "$unit" ] || die "$unit exists but is not a regular file; not touching it"
    if printf '%s' "$unit_text" | cmp -s -- "$unit" -; then unit_action=same; else unit_action=keep; fi
else
    unit_action=create
fi

if [ "$apply" -eq 0 ]; then
    say "FAFO install: dry run (nothing is changed; add --apply to do it)"
    say "  1. pipx install --force $repo"
    case $cfg_action in
        create) say "  2. create $cfg from config.example.toml (mode 0600)" ;;
        same)   say "  2. keep $cfg (identical to the example)" ;;
        keep)   say "  2. keep $cfg untouched; write the example to $cfg.new and a backup $cfg.bak.TIMESTAMP.RANDOM" ;;
    esac
    case $unit_action in
        create) say "  3. install the user unit to $unit, then systemctl --user daemon-reload" ;;
        same)   say "  3. keep $unit (identical); systemctl --user daemon-reload" ;;
        keep)   say "  3. keep $unit untouched; write $unit.new; systemctl --user daemon-reload" ;;
    esac
    say "  4. run $bin_dir/fafo doctor"
    exit 0
fi

command -v pipx >/dev/null 2>&1 || die "pipx not found"
command -v systemctl >/dev/null 2>&1 || die "systemctl not found"

umask 077
stamp=$(date +%Y%m%d%H%M%S) || die "date failed"

say "== pipx install"
pipx install --force -- "$repo" </dev/null || die "pipx install failed"

say "== config"
mkdir -p -m 0700 -- "$cfg_dir" || die "cannot create $cfg_dir"
case $cfg_action in
    create)
        # noclobber makes the redirect O_EXCL: it fails rather than replace a file that appeared meanwhile.
        ( set -C; cat -- "$example" > "$cfg" ) || die "cannot create $cfg (appeared meanwhile?)"
        say "created $cfg"
        ;;
    same) say "kept $cfg (identical to the example)" ;;
    keep)
        # mktemp makes a unique 0600 name, so two runs in the same second never collide.
        bak=$(mktemp -- "$cfg.bak.$stamp.XXXXXX") || die "cannot create a backup file beside $cfg"
        cat -- "$cfg" > "$bak" || die "cannot write backup $bak"
        tmp=$(mktemp -- "$cfg_dir/.fafo.toml.new.XXXXXX") || die "mktemp failed"
        cat -- "$example" > "$tmp" && mv -f -- "$tmp" "$cfg.new" || { rm -f -- "$tmp"; die "cannot write $cfg.new"; }
        say "kept $cfg untouched; candidate $cfg.new, backup $bak"
        ;;
esac

say "== systemd user unit"
mkdir -p -m 0700 -- "$cfg_home/systemd" "$unit_dir" 2>/dev/null || mkdir -p -- "$unit_dir" || die "cannot create $unit_dir"
case $unit_action in
    create)
        ( set -C; printf '%s' "$unit_text" > "$unit" ) || die "cannot create $unit"
        say "installed $unit" ;;
    same) say "kept $unit (identical)" ;;
    keep)
        tmp=$(mktemp -- "$unit_dir/.fafo.service.new.XXXXXX") || die "mktemp failed"
        printf '%s' "$unit_text" > "$tmp" && mv -f -- "$tmp" "$unit.new" || { rm -f -- "$tmp"; die "cannot write $unit.new"; }
        say "kept $unit untouched; candidate $unit.new" ;;
esac
systemctl --user daemon-reload </dev/null || die "systemctl --user daemon-reload failed"

say "== doctor"
doc=$bin_dir/fafo
[ -x "$doc" ] || die "$doc not found after install"
"$doc" doctor </dev/null
rc=$?
# doctor exits 0 (all fine) or 1 (a source warns); anything else is a failure.
case $rc in
    0|1) ;;
    *) die "fafo doctor failed with exit $rc" ;;
esac
say "done. Enable the collector with: systemctl --user enable --now fafo"
