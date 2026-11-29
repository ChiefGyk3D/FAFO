#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Refresh the FAFO pane mod copy under the Claude skills folder after a collector upgrade.
# Usage: scripts/install_pane.sh [--skills-dir DIR] [--backup-dir DIR]
#   --skills-dir  default ~/.claude/skills; the copy lands in DIR/fafo-pane
#   --backup-dir  default ${XDG_STATE_HOME:-~/.local/state}/fafo/pane-backups
# Env: CLAUDE_BIN overrides the `claude` command used for validation.
# Copy mode only: no symlinks (a symlinked target is refused). Test files (*.test.ts, *.test.tsx),
# node_modules and .git are left out. The new copy is staged next to the target and checked with
# `claude plugin validate` first; only then is the old copy moved to the backup dir (timestamped) and the
# new one put in place. On a failed validation the old copy stays untouched. It never touches
# settings.json or any other Claude config.
set -u
set -o pipefail

die() { printf 'install_pane: %s\n' "$*" >&2; exit 1; }

# Defaults only when their base is set; with HOME unset they stay empty and the check below refuses.
skills=
backups=
[ -z "${HOME:-}" ] || skills=$HOME/.claude/skills
if [ -n "${XDG_STATE_HOME:-}" ]; then backups=$XDG_STATE_HOME/fafo/pane-backups
elif [ -n "${HOME:-}" ]; then backups=$HOME/.local/state/fafo/pane-backups; fi
while [ "$#" -gt 0 ]; do
    case $1 in
        --skills-dir) [ "$#" -ge 2 ] || die "--skills-dir needs a value"; skills=$2; shift 2 ;;
        --backup-dir) [ "$#" -ge 2 ] || die "--backup-dir needs a value"; backups=$2; shift 2 ;;
        *) die "usage: $0 [--skills-dir DIR] [--backup-dir DIR]" ;;
    esac
done
[ -n "$skills" ] && [ -n "$backups" ] || die "HOME is not set; pass --skills-dir and --backup-dir"

here=$(cd "$(dirname -- "${BASH_SOURCE[0]}")" && pwd) || die "cannot resolve script dir"
src=$here/../mods/claude-fafo
[ -f "$src/.claude-plugin/plugin.json" ] || die "mod source not found: $src"
claude=${CLAUDE_BIN:-claude}
command -v "$claude" > /dev/null 2>&1 || die "claude not found on PATH"

mkdir -p -- "$skills" "$backups" || die "cannot create directories"
dest=$skills/fafo-pane
[ ! -L "$dest" ] || die "target is a symlink, refusing: $dest"

stage=$(mktemp -d -- "$skills/.fafo-pane.new.XXXXXX") || die "cannot create staging dir"
cleanup() { [ -n "${stage:-}" ] && [ -d "$stage" ] && rm -rf -- "$stage"; }
trap cleanup EXIT

(cd "$src" && tar -cf - --exclude='*.test.ts' --exclude='*.test.tsx' --exclude=node_modules --exclude=.git .) \
    | (cd "$stage" && tar -xf -) || die "copy failed"
# Capture find's output (stops at the first hit) rather than piping into grep -q: under pipefail a SIGPIPE
# on find would make the test fail open.
links=$(find "$stage" -type l -print -quit) || die "cannot scan staged copy for symlinks"
[ -z "$links" ] || die "source contains symlinks, refusing"

"$claude" plugin validate "$stage" < /dev/null || die "plugin validate failed; old copy kept"

if [ -e "$dest" ]; then
    bak=$backups/fafo-pane-$(date +%Y%m%d-%H%M%S)-$$
    mv -- "$dest" "$bak" || die "cannot back up old copy"
    printf 'old copy backed up to %s\n' "$bak"
fi
mv -- "$stage" "$dest" || die "cannot put new copy in place"
stage=
printf 'pane refreshed: %s\n' "$dest"
