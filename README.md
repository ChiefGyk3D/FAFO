# FAFO: Framework Activity & Flow Observability

Fuck Around and Find Out. Now with real-time telemetry.

Your agents fuck around. You find out.

FAFO is a read-only observer of Claude, Codex, Gemini, Copilot cloud, Ollama and CI runners.
A collector polls each source on its own interval with a hard timeout, so one hung source never
blanks the rest, and writes a single timestamped snapshot. Renderers (a table or JSON view, a
Textual TUI and a Claude Code pane) only read that snapshot. It never kills, dispatches or merges
anything.

## What it looks like

All screenshots use synthetic data (invented projects, hosts and runners), dark theme only.
`scripts/make_screenshots.py` regenerates them; see "Regenerate the screenshots" below. Each
image is a PNG made from the SVG of the same name in `docs/images/`.

`fafo table`: the plain-text view, printed once. Sessions are grouped by project, and a flagged
process (here a runaway helper) is listed under its session.

![fafo table: header, sources, sessions grouped by project, unattached processes, local LLM, runners and quota](docs/images/table.png)

`fafo tui`: the full-screen view with six pages (Sessions, Processes, Local LLM, Runners, Quota,
Session). The same snapshot, with a cursor, folding and a filter.

![fafo tui: the Sessions page with three projects and one flagged session](docs/images/tui.png)

`fafo line`: one short line for a status bar or shell prompt (`cl` Claude sessions busy of total,
`cx` Codex, `ol` Ollama, `rn` runners).

![fafo line: cl 2/6 cx 1/1 ol 1/1 rn 1/2](docs/images/line.png)

Claude pane: screenshots of the pane will be added later.

## Quickstart

This works on a clean machine with Python 3.11 or newer, `git` and `pipx`. The preferred install
is pipx, which puts the `fafo` command in `~/.local/bin` (run `pipx ensurepath` once if that
directory is not on your PATH):

```
git clone https://github.com/ChiefGyk3D/FAFO.git
cd FAFO
pipx install .
fafo doctor     # run every enabled source once and report ok, absent, down or stale
```

`fafo doctor` needs no config file and no collector. A source that has nothing to read on your
machine (for example Codex when it is not installed) shows `absent`, which is not an error.

Then start the collector in one terminal and look at it from another:

```
fafo run        # the collector: polls the sources and writes the snapshot until Ctrl-C
fafo table      # print the table once (plain text, no color, fits the terminal)
```

The other render commands read the same snapshot. Without a collector they print
"collector not running":

```
fafo tui        # full-screen view (Textual is a dependency)
fafo sessions   # one line per Claude session: name, session id, project
fafo json       # the snapshot as JSON, for scripts
fafo line       # one short line for a status bar or shell prompt (empty when idle)
fafo events     # one line per meaningful change, until Ctrl-C
```

The commands are subcommands, not flags: `fafo table`, not `fafo --table`. `fafo --version` prints
the version. The commands below are written for the pipx install. To use a virtual environment
instead, see "Alternative: virtual environment" further down.

Sessions block: sessions are grouped by project. Each project has one header line (its name, the
session count and the counts by state, such as `7 sessions: 2 busy, 4 idle, 1 unknown`) and each
session has one line: `>` marks the current session, then its name (with the pid in parentheses
when two sessions share a name), state, task, age, the CPU and memory TOTAL of the session and
its processes, and a helper count. Child process lines are hidden unless the session has an
issue: one of its processes is at or over 50 percent CPU or 1024 MB of memory. A flagged session
shows `! <program> <cpu or mem>` on its line and only the offending process lines below it, with
the reason. The project holding the current session comes first, then projects with an issue or a busy session;
inside a project, busy sessions first, then the most recently started. When there are more sessions than the display cap, the
current and flagged sessions are kept and a `+N more sessions` line gives the hidden count. The
limits are constants in `src/fafo/render/view.py` (`CHILD_CPU_ISSUE_PCT`, `CHILD_MEM_ISSUE_MB`),
not settings. To see every process, folded helpers included: `fafo table --expand` (all projects) or
`fafo table --project NAME` (one project: NAME is its full name, its stable key from `views.json`, or its shown name; a shown name that fits two projects expands neither and lists their keys). A source that is down shows in the down line at the
top, never as a flag on a session.

Each project has up to three labeled blocks. MAIN is its sessions (labeled with the session's own AI,
such as `MAIN claude`). OTHER AI lists the other AI work tied to that project: an Ollama call made by
one of its sessions (`session_pid` from the lease ledger), a Codex or Gemini process one of its sessions
owns, and a Copilot task of the repo (by its configured repo name). CI lists the runner jobs of the
project's repo (runner repo name equals the project name). A row attaches only when its source says which
project it belongs to; a name matches only a project that is a repo name (live or last known), never a
folder name. Anything else is not guessed: it stays under `UNATTACHED`, listed last. A block with no rows
is never printed, and a source that is not enabled has no rows. The project header carries a one-line
count per block (`| other AI: ollama 1 busy, codex 2 procs | CI: 1 job running`). The own project starts
open with the labeled blocks (`MAIN` is labeled once another block follows); other projects show the
header counts and one line per session, and open with `fafo table --project NAME` or `--expand`. The
machine-wide LOCAL LLM and RUNNERS sections stay as before: they are the servers and runner machines.
A runner whose job is listed in a project's CI block keeps its machine row (state, load, memory, disk) but
shows `job under <project> CI` in place of the repo, workflow, job and step, so a job is never printed twice
(`fafo table`, the Claude pane and the terminal UI alike). Rows past a display cap (200 sessions, 256 rows per unattached
group, 256 processes per session) show as `+N more`, and the table ends with a line naming the flag:
`fafo table --all` lifts those caps and shows every row (rows a source itself left out of the
snapshot stay out). A masked command that is only placeholders shows as the program name:
`codex <arg> <arg>` reads `codex`, and a word the masker lets through (`exec`, `resume`) stays, as in
`codex exec`. The masker is unchanged; only placeholders are removed, no argument is ever shown.
The unattached groups (Codex, Gemini, other, Copilot cloud)
keep their own list and mark a process over a limit with `! cpu 80%`. The "stuck on the same
task" rule is not implemented: nothing the collector reads records when a task changed.

The table starts with a header line whose host figures (load, cpu, mem, gpu) are labeled
`[machine]`, then a `TOTAL` line: Claude processes (each session and its helpers) and their CPU, Codex processes marked active
and idle by the CPU sample, Ollama loaded models and in-flight calls, and Gemini processes. Each
segment is dropped whole from the end when the terminal is too narrow, so the line never cuts a
word. The quota section is labeled `[account]` because the usage it shows belongs to the account,
not to this machine. Without a snapshot there is no `TOTAL` line. Text only, no color codes.
`fafo table` also takes `--width N` (20 to 300; the default is the terminal width). Every render command takes `--snapshot PATH` and `--config PATH`. The snapshot path is
`--snapshot`, else `snapshot_path` from the config, else `$XDG_RUNTIME_DIR/fafo/snapshot.json`
(or `~/.local/state/fafo/snapshot.json` when `XDG_RUNTIME_DIR` is unset). With no collector
running they show "collector not running" and exit 0; `fafo json` prints
`{"status": "no-collector"}`.

### Autostart

The systemd user unit in `examples/systemd/` can start the collector automatically. Its
`ExecStart=` must point at your install: `~/.local/bin/fafo` for pipx, the venv `bin` otherwise.
Enable linger if the user service should keep running after logout. Run `fafo doctor` to check
snapshot freshness, the unit and linger; the check only reads their state.

### Alternative: virtual environment

Without pipx, install into a virtual environment. Its `fafo` is not on your PATH, so every
command is written with the full path (or run `source ~/.local/share/fafo-venv/bin/activate`
in that shell first and then use the bare commands above).

```
python3 -m venv ~/.local/share/fafo-venv
~/.local/share/fafo-venv/bin/pip install .
~/.local/share/fafo-venv/bin/fafo doctor
~/.local/share/fafo-venv/bin/fafo run
~/.local/share/fafo-venv/bin/fafo table
```

### You are here

`fafo table`, `fafo sessions` and `fafo tui` take `--session ID` to mark one session id as
yours. `--session auto` first tries process ancestry: the nearest parent process that is a
Claude or Codex session in the snapshot. That finds a match only when the command runs from a
terminal inside that session's process tree. If none matches, auto then marks the newest Claude
session in the snapshot (the one that started last). With no Claude session at all, nothing is
marked.

### Using FAFO with Codex

Codex has no pane API, so run `fafo tui` in a tmux pane or a second terminal next to Codex.
Without anything else, Codex processes show as plain rows. To get a Codex session row with its
session id as the address, and `you are here`, install a SessionStart hook:

1. Copy `examples/codex/fafo-session-hook.sh` somewhere you own and make it executable.
2. Register it as a Codex `SessionStart` command hook in `$CODEX_HOME/hooks.json` (usually
   `~/.codex/hooks.json`; the exact path below must be absolute and quoted for a shell string).
   Codex also reads `.codex/hooks.json` in a trusted project and `/etc/codex/hooks.json`, and an
   inline `[hooks]` table in `config.toml` (`[[hooks.SessionStart]]` and
   `[[hooks.SessionStart.hooks]]`) is supported too; this example uses the user file:

   ```json
   {
     "hooks": {
       "SessionStart": [
         {
           "matcher": "startup",
           "hooks": [
             {
               "type": "command",
               "command": "'/home/you/.codex/hooks/fafo-session-hook.sh'",
               "statusMessage": "Recording session for FAFO"
             }
           ]
         },
         {
           "matcher": "resume",
           "hooks": [
             {
               "type": "command",
               "command": "'/home/you/.codex/hooks/fafo-session-hook.sh'",
               "statusMessage": "Recording session for FAFO"
             }
           ]
         }
       ]
     }
   }
   ```

   The two matcher groups make resumed sessions record too; a matcher of `clear`, `compact` or
   `fork` is a separate group if you want those. An empty matcher or `*` matches all. `timeout`
   is in seconds and defaults to 600; the hook finishes at once, so the default does not matter.
3. Trust the hook once. Codex requires you to review and trust a non-managed hook before it
   runs: open `/hooks` inside Codex and trust it. Trust is tied to the hook's hash, so an edited
   hook is skipped until you trust it again. An untrusted hook does not run, and FAFO then
   shows the session as a plain process row.
4. Verify by hand: (a) start Codex; (b) check that `<codex pid>.json` exists in the
   `codex-here` folder (see below) with mode 0600 and contains only `session_id`, `ppid` and
   `started_at`; (c) run `fafo tui --session auto` in a pane whose shell descends from the Codex
   process, or `fafo tui --session CODEX_SESSION_ID` from anywhere, and look for the marker.

What is documented: the Codex hooks page, `https://developers.openai.com/codex/hooks` (it
redirects to `https://learn.chatgpt.com/docs/hooks`), read 2026-11-28. It documents user hooks in
`$CODEX_HOME/hooks.json`, a top-level `hooks` object keyed by event name, each event an array of
matcher groups with a `hooks` array of handlers, SessionStart matchers `startup`, `resume`,
`clear`, `compact` and `fork`, handler fields `type` (`command`), `command`, optional
`statusMessage` and `timeout` in seconds, and that non-managed hooks must be reviewed and trusted
with `/hooks`. The hook gets one JSON object on stdin with `session_id`, and exit 0 with no output
is success. Re-check `/hooks` after any edit, since an edited hook is skipped until trusted again.

What remains UNVERIFIED: whether `command` is run as a shell string or as an argument list (the
quoted path above assumes a shell string), what the hook's environment is, and whether the hook's
parent process is the Codex process. An open upstream report says a trusted SessionStart hook may
not run in the Codex desktop app; FAFO has not tested that, so on the desktop app the session may
show as a plain process row.

What the hook writes: `<state dir>/codex-here/<codex pid>.json` with exactly `session_id`,
`ppid` and `started_at`, atomically, mode 0600 in a 0700 directory. The state dir is the
directory of the FAFO snapshot: `$XDG_RUNTIME_DIR/fafo`, else `~/.local/state/fafo` (the hook
takes a different directory as its first argument; the collector reads the directory next to
`snapshot_path`). The state directory and `codex-here` are opened without following links and
checked for owner and mode; the directories above the state directory are resolved once and
trusted, so pass only a path you control. Privacy: only the session id is recorded. The hook never reads
`transcript_path` or any other field, prints nothing and always exits 0.

The collector reads those files read-only. It does not list the directory: for each live
`codex` process it opens `<pid>.json` only (no-follow, regular file, owned by you, owner-only
mode, at most 4 KB, strict schema; at most 256 processes per pass), so stale files never hide
current ones. A record is used only if the process started at most 10 minutes before the record
was written and at most 0.25 s after it (the hook runs after the process starts; the small
allowance covers the different clocks). A reused pid, or a Codex session whose hook did not run
within 10 minutes of its start, is not matched and shows as a plain process row. The collector
never deletes files; remove stale ones yourself, for example
`find ~/.local/state/fafo/codex-here -name '*.json' -mtime +7 -delete`.
The hook's parent process being the Codex process is not stated by the Codex docs. FAFO relies
on it and checks it with the pid and start-time rule above: if Codex starts hooks through an
intermediate process, no record matches and no session row appears.

### Status line

`fafo line` prints exactly one line from the snapshot, for a status bar or a shell prompt. It
reads the snapshot once, with no network and no subprocess. Segments, in this order, each shown
only while something is busy: `cl 2/5` (Claude sessions busy of total), `cx 1/3` (Codex
processes whose activity is `active`, of all Codex processes; a process with no activity reading yet
counts when it uses at least 1% CPU), `ol 1/2` (Ollama busy requests of
loaded models; queued plus in-flight requests, shown as `99+` above 99), `gm 1` (Gemini processes using at least 1% CPU), `rn 1/4` (runners busy of
total), `cp 1` (Copilot cloud runs running). A source that is down (its health status is
`down`, an Ollama server is unreachable, or a runner is down) gets a trailing `!` (`ol!`), even
when idle. A stale source (for example a collector timeout) gets no `!`: with `--color` it is
dimmed while busy, and it is omitted while idle. When a source's health status is `down`, one more
segment names it and its last good age (`down: ollama, last ok 3m`); an unreachable Ollama server
or a down runner counts too, even while its source health is only stale. The table, the TUI status line
and the Claude pane show the same text, built by one shared helper from the snapshot's status and
age fields; the pane gets it as an additive `hint` key in `views.json`. Nothing is printed for it
while every source is ok. When everything is idle and ok the line is empty (just a newline).

Options: `--width N`, `--color`, `--quiet`, `--stale-after SECONDS` (and `--snapshot`, `--config`).

- `--width N` (default 80, clamped to 3 to 300): the line never has more visible characters.
  Whole segments are dropped from the end and a cut ends in `...`; no segment is cut in half.
- `--color` (off by default): dim for a stale source, red for a down one. Output is plain ASCII
  without it.
- A snapshot that is missing, unreadable, over the size cap or older than `--stale-after`
  (default 30 seconds) prints `fafo: no collector`, or nothing with `--quiet`.
- It always exits 0 and never prints a traceback, so a status bar is never broken. A bad
  `--width` or `--stale-after` value falls back to the default instead of failing; an unknown
  option is still a usage error.

```
# in a status bar or prompt: show the line only when there is something to show
PS1='$(fafo line --quiet) \$ '
```

### Change monitor

`fafo events` reads the snapshot every `--interval` seconds (default 5, from 1 to 300) and prints
one line for each meaningful change since the previous read. It runs until SIGINT or a closed
pipe, then exits 0. It is display only: it never starts a process, sends a message or changes a
file.

- A session appears (a new session key), or a session goes idle (its activity moves from active
  to idle). An idle session that stays idle prints nothing.
- A source goes down, or recovers from down. A stale source prints nothing.
- A quota value crosses 60 or 85 percent upward; one line shows the highest level crossed. Only
  numeric quota values count. No source fills quota yet, so this line stays silent until one does.

The first read is a baseline and prints nothing, and an unchanged snapshot prints nothing. Each
line starts with a clock stamp and holds only fixed labels, counts and sanitized names. At most
6 lines print in any 60 seconds; changes beyond that are counted and reported in one later line
("N more changes not shown (rate cap)"). The snapshot is read only through the same owner, mode
and size checks as the other readers, so a file that fails them prints nothing. Start it with
`fafo events --interval 5` (`--snapshot` and `--config` work as in the other commands).

### Claude pane

The Claude Code pane ships in this repository as the mod in `mods/claude-fafo` (plugin name
`fafo-pane`). It shows the same view as the other renderers: a "you are here" line, source
health, sessions grouped by project (collapsed: one line per session, commands only when a
process is over a limit), the local LLM, runners and quota. Each project header is a button:
press it (click, or Enter under the focus) to show the commands of that project (folded helpers stay a summary line), press it again
to collapse it. The open projects are kept in the mod's memory only and everything starts
collapsed. A dimmed `recap:` row on top shows a one or two sentence summary of this chat (what it is doing, what comes next) that the session's own model writes after each main-chat turn from the last 8 masked messages (about 1,000 to 2,500 input tokens per call; the `summary` option turns it off); it falls back to the last prompt of this chat, one short line, which is
read locally from the chat itself, masked with `$.session.redact`, kept in the mod's memory only
and never written to disk, sent anywhere or added to `views.json`. A `views.json` without the project groups draws the flat list as before. It does not read the
snapshot. It reads `views.json`, which the collector writes next to the snapshot, one bounded
read every 2 seconds, and it starts no process. The pipx install gives you the collector and the render commands only; the mod is loaded from a clone of this repository
with `claude --plugin-dir mods/claude-fafo` (run from the clone), and `/fafo` toggles the pane. A missing or bad file keeps
the last good view or shows `collector not running`. See `mods/claude-fafo/README.md` for
setup and the `viewsPath` option, and `docs/claude-pane-types.md` for the type definitions.

CI type-checks the mod's hooks with a pinned TypeScript (the `pane-typecheck` job, GYST `node-typecheck`). Its
behavior tests run locally with `claude plugin test mods/claude-fafo`.

The pane also shows one row for its own chat's context window under the recap row (`context 62% (124k of 200k)`,
colored at 60 and 85 percent, with `compact soon` from 85). It is read locally from the session and is left out when
the read fails.

The first row is a bold `THIS CHAT: <project>` and the project header that holds this chat carries a `★`, so several
open tabs can be told apart. The head order is identity, recap, context, then the AI quota rows (moved up from the
bottom; none dropped or repeated), then the rest. Groups of processes that no chat owns are headed `UNATTACHED`.
Each project that is open in the pane shows its labeled `MAIN`, `OTHER AI` and `CI` blocks, as the table does.

### Configuration

FAFO needs no config file. Without one, five local sources are enabled: `host`, `claude`,
`codex`, `gemini` and `codex_quota`. `ollama`, `runners`, `copilot`, `codex_jobs`, `codex_sessions`, `ledger`, `llm_leases`, `claude_quota`, `antigravity`, `antigravity_quota` and `api_balance` are off until configured. To change
anything, copy `config.example.toml` somewhere and pass it with `--config PATH` to `run`,
`doctor` or any render command; FAFO does not search for a config file on its own.

Quota levels: a window's percent used is `ok` below 60, `warn` from 60 to under 85 and `crit` from 85. The Quota page and the Claude pane color rows by their worst window (default text, yellow, red in the dark theme; stale rows stay dimmed). A window with no known percent has no level and no color. The thresholds are constants in `render/view.py`, not settings.

Codex sessions (`[sources.codex_sessions]`, off until configured): shows each Codex session with its project, task,
model, effort, elapsed time, state, tokens and context fill, in `fafo table`, the terminal UI and the Claude pane,
and attaches it to its project (the git repository of its folder) instead of UNATTACHED. A Codex process is tied to
its rollout file (`<codex_home>/sessions/YYYY/MM/DD/rollout-*.jsonl`) by the session id from the codex-here hook
record when there is one. That id ties the process only when exactly one rollout carrying it passes the same checks as a
folder match (a first-line time within 120 seconds of the process start, written within `recent_s` seconds and not more than
5 seconds before the start, and not already taken by another process). With two or more such rollouts, or none, the process keeps a plain
row and is not matched by folder. Without a hook record, the processes of a pass are paired with rollouts together: a rollout must have
the process folder, have been written within `recent_s` seconds (default 3600) and not before the process started,
have a first-line time within 120 seconds of the process start (a rollout without one never matches, so a long-running
process cannot take a rollout another session created later), and pairs are taken smallest gap first, the gap being the distance between the process start and the time on the
rollout's first line. Two processes in one folder get two rollouts, each its own. When two pairs for one process or
one rollout are within 2 seconds of each other in gap, the pairing is a guess, so those processes keep their plain rows rather than show another
session's numbers. The `codex-code-mode-host` helper never claims one. With no match the process keeps its plain row.
Options: `codex_home` (default `$CODEX_HOME`, else `~/.codex`), `task_labels` (`activity` default, `prompt`,
`off`; the same masking as the Claude labels), `max_files_per_tick` (1 to 64, default 8), `max_bytes_per_tick`
(1 MiB to 64 MiB, default 2 MiB) and `recent_s` (60 to 86400). Shown: model and effort words, running token
total (input plus output), context fill (the last request's input plus output over the model's context window:
an estimate) and, while a turn runs, the elapsed time since that turn started. Token counts also feed the USAGE
block as provider `codex` (counts only). The first total seen for a session is a baseline and counts for nothing:
a day's row is the rise since the baseline, or since the total first seen that day, so a restart never counts a
running session's whole lifetime total again. The highest total already counted for each session is kept in the ring file
(`high`, at most 1024 sessions), and only growth above it is added, so after a restart a lower first reading (an older
duplicate rollout) followed by a return to the old total adds nothing, while genuine new growth adds to the row the day
already holds. The cost is that tokens a session spent before the
collector first saw it, or while the collector was stopped, are not counted. Only rollouts written within `recent_s` are considered. A
total that goes down is ignored; input and output are checked separately, so a rise in one cannot hide a fall in the
other.
Rollout files are private conversations, so the source opens everything below `codex_home` without following
links (a symlink, FIFO or directory named like a rollout is never read; the file must be a regular file you own,
at most 4 GiB), reads the first line, the next 256 KB and the last 512 KB of the newest files once (a smaller file whole) and then only what was
appended (a file whose device, inode, size and mtime are unchanged is not read again), and refuses lines over
256 KB, nested deeper than 12 levels, with a duplicate key or with NaN or Infinity. A half-written last line waits
for the next pass. It keeps the session id, a folder name, a repository name, the model and effort words, token
counts, the context window, the turn start and one label of at most 80 characters; a folder name with a control
character is dropped. Nothing from a file is logged or written, and no file is changed. The layout it reads is what
Codex writes today, not a documented interface; if Codex changes it, the fields simply stay empty. The snapshot
`sessions` rows are unchanged: the optional `model`, `effort`, `tokens`, `context_pct` and `task_started` of a Codex
session are written as one optional object under `host` (`host.codex_sessions`, keyed `pid:session_id`, only the
fields that are set; absent when no session has any). A reader from before this change still reads every session (it
ignores that object) and shows them without these fields; this reader puts them back on their sessions and ignores a
damaged entry instead of refusing the file. `views.json` rows gain `model` and `tokens` text.

Claude quota (`[sources.claude_quota]`, off until configured): shows the 5-hour and weekly usage
windows (used percent, time to reset) in the QUOTA block. It reads `usage_cache`, a JSON file that
an external producer must write; this repository contains no producer, and FAFO never writes it or contacts Claude. There is no default path: set `usage_cache` to the producer’s chosen path (the example path is illustrative only). Update each window at least every 30 minutes. If the file is missing, the quota row says `usage cache missing` and the source is `absent`. The file must be a regular file
you own with mode 0600 or tighter (no group or other permission bits) in a directory you own that is not group or other writable, at most 64 KB,
shaped `{"windows": [{"label": "5h", "used_percent": 41.4, "resets_at": 1800007800, "captured_at":
1799999940}, {"label": "weekly", ...}]}` (exactly those four keys per window; `resets_at` may be
null; times are epoch seconds). A percent is clamped to 0..100. A window captured more than 30
minutes ago sets the row’s `stale=1`, is marked `stale` on screen, and keeps its original age; it never disappears. A missing file is
`absent`; an unreadable, oversized, corrupt or wrongly shaped file is reported as a reason class
only (`unreadable`, `refused`, `too_large`, `corrupt`, `schema`), never with its content or path.

API balance (`[sources.api_balance]`, off until configured): vendor-neutral prepaid balance reader shown in the `BALANCE [account]` table block, on the TUI Quota page, in `views.json` (`balances`), in `NEEDS ATTENTION` low-balance and low-runway alerts, and in OpenMetrics (`fafo_api_balance_available`, `fafo_api_balance_stale`, `fafo_api_balance_burn_per_hour`, `fafo_api_balance_runway_hours`). It reads `balance_cache`, a JSON file that an external producer writes; FAFO holds zero credentials and makes zero external HTTP calls. Options: `balance_cache` (required path), `interval_s` (default 60), `stale_after_s` (default 1800), `warn_below` (default 5.0; 0 disables warn), `crit_below` (default 1.0; 0 disables crit; when both are positive, `crit_below <= warn_below`), `warn_runway_hours` (default 8.0; 0 disables warn), and `crit_runway_hours` (default 2.0; 0 disables crit; when both are positive, `crit_runway_hours <= warn_runway_hours`). The collector records fresh readings in `balance_history.json` beside the snapshot (0600, 64 KiB cap, bounded samples per account) to compute hourly burn rate and projected runway; deposits/top-ups restart the burn window from the post-top-up peak, and noisy short windows (< 15m) or idle spend (< 0.05) are suppressed. The file must be a regular file you own with mode 0600 or tighter (no group or other permission bits) in a directory you own that is not group or other writable, at most 64 KB, shaped:

```json
{"accounts": [{"provider": "moonshot", "currency": "USD", "available": 18.42, "cash": 13.42, "voucher": 5.00, "captured_at": 1800000000}]}
```

Required fields per account: `provider` (1 to 32 ASCII letters, digits, `_`, or `-`, starting with a letter or digit), `currency` (1 to 8 ASCII uppercase letters such as `USD`, `CNY`, `EUR`), `available` (finite number), and `captured_at` (positive finite epoch seconds). Optional fields: `cash` (finite number, may be negative for overdraft), `voucher` (>= 0), `spent` (>= 0), and `budget` (>= 0). Unknown keys, NaN/Infinity, duplicate keys, and more than 64 accounts are refused. A missing file is `absent`; an unreadable, refused, oversized, corrupt, or schema-invalid file fails closed with a fixed reason class only (`unreadable`, `refused`, `too_large`, `corrupt`, `schema`).

Codex quota (`codex_quota`, on by default; set `enabled = false` in `[sources.codex_quota]` to turn it off): the 5-hour and weekly rate-limit windows
Codex writes into its newest session rollout file, shown as the `codex` quota row (`5h` and `wk`
percent used, `5h_resets_in_s`, `wk_resets_in_s`, `as_of`, `stale`). Options: `codex_home`
(default `$CODEX_HOME`, else `~/.codex`) and `stale_after_s` (default 1800; an older reading keeps
its original `as_of`, gets `stale` 1 and is not removed). Rollout files are private
conversations, so the source picks the 32 newest files by name and `lstat` only, opens them one at a time,
newest first, until one has a rate-limit record (no-follow, regular file owned by you), reads its last 64 KB, parses lines from the end, keeps only
the window length, percent used (clamped 0..100) and reset time, and logs nothing from the file.
Symlinks: the configured `codex_home` path itself may be a symlink (it is your own configuration and
is resolved once). Everything below it is opened without following links: `sessions` and every
directory and file under it. A symlink is never a rollout candidate, and only the tail of each
opened file is read. It skips lines over 256 KB or nested deeper than 12 levels. A missing or
unreadable file gives status `absent` and no quota. The layout it reads (`payload.rate_limits.primary` and
`secondary`, with `window_minutes`, `used_percent`, `resets_at`) is what Codex writes today, not a
documented interface; if Codex changes it the row simply goes absent. The stale rendering is
not dimmed yet; read `stale` in the snapshot.

Ollama: one `url`, or up to 8 `[[sources.ollama.servers]]` tables (`name`, `url`), polled on their own so one
dead server never hides the others; its last rows stay and show their age. Each server's poll (two requests) has one deadline, min(6, `timeout_s` minus 0.5) seconds, always less than `timeout_s` (the Ollama `timeout_s` must be at least 1 second, a lower value is refused; 2.5 s for the `timeout_s = 3` in the example, 4.5 s for the default 5), with the servers polled in parallel; a hung server costs one abandoned daemon thread, never more. Set `count_connections = true` on a local loopback server to count established TCP connections on its URL port from bounded Linux `/proc/net/tcp` and `tcp6` reads; it is off by default and unreadable or oversized files contribute no connections. This signal is ORed with queued and in-flight requests for the line busy indicator. Each model row shows its keep-alive remaining at the snapshot time; missing or non-positive expiry displays `?`; an expiry at least 365 days after the snapshot displays `forever`. A model marked `[MRU~]` has the latest valid expiry (ties select the first); this is an approximate most recently used model. See `config.example.toml`.

Runner keep-awake: `keepawake = true` on a runner host (it needs `ssh`) reads three facts in one call over the same read-only ssh alias: the live logind `HandleLidSwitch` value, the Wi-Fi power save state and the `ActiveState` of the `ra-runner-egress.service` unit. The commands are fixed in `src/fafo/sshro.py`. It is off by default, and a value that cannot be read is `unknown`. The snapshot carries them on each runner row as `lid`, `wifi` and `egress`; the terminal UI and the line do not show them yet, and job directory counts and the runner image are not read. An older reader refuses a snapshot that has these fields, so upgrade the readers with the collector.

Runner ssh config: `ssh_config` under `[sources.runners]` is `auto` (default: pass `-F ~/.ssh/config` when it is a regular file you own that others cannot write), `system` (never pass `-F`) or an absolute path (same checks, refused with a config error otherwise). It keeps ssh working in a sandboxed systemd service, where the root-owned `/etc/ssh` files look owned by nobody.

Runner job directories and image: `status_alias = "ALIAS"` on a runner host reads the job directory count and the runner image from the runner's status verb, over a second read-only ssh alias. That alias is a forced-command account that runs only the status verb; the alias takes the same characters as `ssh` and no options. It is off by default, makes one call per poll and is never retried in the same poll. A fact that cannot be read is `unknown`, and each fact is kept apart from the others. The snapshot carries `jobs` and `image` on each runner row. The table and the terminal UI show them only when known. As with keep-awake, an older reader refuses a snapshot that has these fields.

Local runner: `status_verb = true` on a runner host (needs `ssh`, excludes `keepawake` and `status_alias`) makes one call with the fixed `status` verb of a forced-command read-only account and reads load, memory, disk and the keep-awake facts from its sections. There is no job data, so the row is labeled a local runner and its busy or idle state is inferred from load alone (busy at 1.0 or more). A section that cannot be read is `unknown`, a failed call is a note, and the call is never retried in the same poll. The snapshot carries `mode` on each runner row.

Helper processes: a session that runs many short helpers (`sleep`, `tail`, shells) would fill
the screen, so the table, the terminal UI and the Claude pane show one summary row per session,
for example `+16 helpers (sleep x6, bash x4, cat x3)` (the count is exact, the three most common
names are listed). A helper stays visible when it uses 5 percent CPU or more, or when a process
that is not boring runs below it. Set `collapse_helpers = false` to turn this off, or change the
`boring_procs` list (program basenames, at most 64 of 1-32 characters from `A-Za-z0-9._-`).
In the terminal UI the Sessions page is grouped by project, collapsed by default; the cursor
starts on the first session. `e` shows every process (folded helpers too; `x` on a session hides its helpers again) of the project under the cursor (again to
collapse), or of all projects when the cursor is on no project; Space, Left and Right fold a
project header or a session, Enter on a project header folds it. The summary row below appears
once the project is expanded. In the terminal UI, Enter or `x` on the summary row lists up to 256 of that session's helpers, followed by a
row counting any not shown, and toggles it back; the session screen always lists every process. The pane reads `collapsed` and
`collapsed_names` from `views.json` (additive fields, schema unchanged).

Codex plugin jobs (`[sources.codex_jobs]`): shows running jobs and jobs finished within
`window_minutes` (default 60, 1 to 1440) as a short JOBS section in the table, with running,
done and failed counts. `jobs_dir` is required: the folder holding the plugin's
`<id>/jobs/*.json` folders (one level) or the job files directly. A running job counts only while
its `pid` is alive. Job files are untrusted: each is opened without following links and must be a
regular file you own, not world writable, at most 64 KB, with a known `status`;
anything else is counted as unreadable and never shown. At most 512 directory entries are
examined and 64 rows kept; the rest are counted. A `*.json` entry whose status cannot be read
is counted as unreadable, and each folder the budget does not reach counts as not examined.
Job titles can contain your prompt text, so they are hidden unless `show_titles = true`; titles
are never logged. The snapshot gains an optional `jobs` key, present only when this source ran,
so snapshots without it are unchanged.

A JSONL call ledger (`[sources.ledger]`): a file with one JSON object per line, reporting the
entries dated today (local date), the age of the newest entry, and calls in flight. `ledger_path`
is required and has no default. Only four keys are ever read from a row: `type`, `call_id`, `ts`
and `job`. `ts` is an ISO-style timestamp (naive means local time); a row whose timestamp does not
parse, or lies more than 60 seconds in the future, is counted as invalid. A call is in flight when
a `call_start` row dated today has no `call_end` row with the same `call_id`. The last 2000 lines
are read, from at most 1 MiB at the end of the file; a line over 4096 bytes is invalid and never
parsed. `job` labels are cut to 40 characters and credential-masked; prompt text is never read.
A missing file means nothing recorded. The file is opened without following links and must be a
regular file you own, not world writable; anything else is refused and the source reports
absent. The snapshot gains an optional `ledger` key, present only when this source ran.

Group-writable files (Codex jobs, the ledger and the `codex-here` records): a file with the group
write bit (for the `codex-here` records, any group bit) is accepted when all of these hold. The file
is yours and not world writable. Its group is named like your login and is your primary and
effective group. Exactly one group record has that number and it lists no other member. No other
account has it as primary group. On Linux the file (or directory) has no extended ACL: only an absent ACL attribute counts, so a
filesystem that cannot report ACLs, or a platform that cannot check, keeps the old strict rule. A lookup error, a very large database or a slow
lookup refuses, and the checks run again on every open. This covers a umask of 0002 on a system
that gives each user a private group. A directory service whose enumeration is incomplete is a
limit of this check: set `strict_file_modes = true` in the source's table (`codex`, `codex_jobs` or
`ledger`) to refuse any group-writable file. Files that hold a secret (the token file, the
snapshot and the usage cache) are not affected and stay strict. The `llm_leases` source keeps its
own strict rule.

Local model lease state (`[sources.llm_leases]`): reads the JSON state file of a local model tool
that rations calls with leases, and reports the leases in flight (in total and per model), the
tool's `admit`, `busy`, `retry` and `eviction` counters, and the age of the file. `state_path` is
required and has no default. Only `counters` (those four integers) and `leases` (per lease `pid`,
`expires` and `model`) are read. The file also holds a key of prompt hashes: it is never looked
up, stored or shown. The parser reads the whole file (it cannot skip a key) and drops everything
but the two sections at once. A lease is in flight when `expires` is in the future and `pid` and
`model` are well-formed; no process is checked or signalled. A bad lease row or counter is
counted as invalid, never shown. Model names are credential-masked and cut to 40 characters; the
busiest 8 are kept and the rest counted. At most 256 lease rows and 1 MiB are read. A missing
file reports absent. The file is opened without following links and must be a regular file you
own with no group or other permission bits; anything else is refused and the source reports
absent. `stale_after_s` (default 600) flags figures as old when the file has not been written for
that long; an idle tool writes rarely, so this marks old data, not a fault. `fafo table` and the
TUI local LLM page show one line, `local model leases: N in flight (model: n, ...), busy refusals
B`, only while the source is ok; the one-line status (`fafo line`) is unchanged. The snapshot
gains an optional `leases` key, present only when this source ran.

Shown titles are free text and masking is best effort. It covers token shapes, `key=value` and
flag-value forms (`--token value`, including values split by tabs, newlines or other control
characters) and keyword phrases. It does not cover a bare secret word followed by a plain value
(`api_key hunter2`), nor a secret flag split by a terminal escape sequence. Enable `show_titles`
only if you accept that titles may appear on screen and in snapshots. Titles are cut to 60
characters after masking.

### Task labels

The TASK column of a Claude session shows what it is doing. By default (`task_labels =
"activity"` under `[sources.claude]`) that is the last tool plus a minimal object, such as
`Bash: make` (first word of the command only) or `Edit: widget.py` (file name only), read from
the last 64 KB of the session transcript and capped at 80 characters. When that tool call is more than two minutes old the label gets an
age suffix such as `(5m ago)`. `"off"` shows the state
only. `"prompt"` shows the first 60 characters of your last message. Masking is best effort
(token shapes and keyword phrases such as `password: ...`), so it may still display other
sensitive prose, on screen and in screenshots. Use it only if you are comfortable with that.

### Project from activity

A session started from a shared parent folder is grouped under that folder's name. FAFO then looks
at the absolute paths in the session's newest tool calls (`attribution_window`, default 40; the
last 64 KB of the transcript, paths only) and, when one repo has at least `attribution_min_hits`
(3) of them and at least `attribution_min_share` (70) percent of the paths that sit in a repo,
groups the session under that repo and marks it `(from activity)`. A worktree maps back to its
main repo. In Bash commands, `~/`, `$HOME/` and `${HOME}/` expand with your own home, and relative
paths after a `cd` to an absolute or home-based folder in the same command resolve under it; nothing
else is guessed. `fafo doctor` shows why sessions did or did not attribute as reason codes
(`attributed`, `no-paths`, `no-repo`, `below-min-hits`, `split-share`). Anything less keeps the folder group. `attribution_window = 0` turns it off. A snapshot
with such a session carries `project_source` = `activity`, which readers that predate it refuse
(the schema is strict), so run the collector and readers from the same release.

### Issue and PR links

A Claude session shows the branch of its directory and the issue and pull request it works on, in
the table (a LINKS column, shown only when some session has a link), the terminal UI session detail
and `views.json` (`link_issue`, `link_pr`). FAFO reads three local things and nothing else: the
branch (one fixed `git symbolic-ref` call, no shell, a timeout, a minimal environment), lines that
start with `issue: owner/repo#N` or `pr: owner/repo#N` in your own messages in the last 64 KB of the
session transcript (only the matched reference is kept; a reference found once is remembered while
the collector runs), and a number at the start of the branch name (`feat/192-links` gives `#192`).
A pull request is shown only when a brief names it: FAFO makes no network call and reads no token,
so it never looks a PR up. Values that do not match the strict patterns are dropped. A snapshot
whose sessions carry links has the new `issue` and `pr` session keys, which readers that predate
them refuse (the schema is strict), so run the collector and readers from the same release.

### Needs attention

When something needs a person, `fafo table`, the Claude pane and the terminal UI (Sessions page) start with a
read-only `NEEDS ATTENTION` block. Each line says why and carries only ids, kinds, numbers and short reasons,
never prompt text. The block is derived from the snapshot the collector already wrote: it adds no polling and no
reads. It is left out entirely when nothing qualifies. Lines are ordered most urgent first (`!!` critical, `!`
warning), then oldest first, and the block is capped (`max_lines`, default 8) with a `+N more` line.

| Rule | Listed when |
| --- | --- |
| stuck | a Claude session is busy, its CPU time is flat, and the session is older than `busy_minutes` (30) |
| waiting | a session is waiting for input (`waiting  input needed`) and is at least `waiting_minutes` (30) minutes old; the line reads `name waiting for input 4h25m` |
| runaway | a process or session is at or above `cpu_pct` (85); the line gives kind, pid and CPU |
| orphan | a shell older than `orphan_minutes` (60) whose only child is a bare `sleep` |
| zombie | processes in kernel state Z, one line per owning session (all unowned ones together) with count and oldest age: `zombie 3 procs under src-8f, oldest 2h10m (reason z-state)` |
| host zombie | OFF by default: set `[sources.host] zombies = true` and one more line lists zombies outside every AI session (desktop apps, test wrappers) with the parent process names (at most 3, then `+N more`): `zombie 5 procs outside AI sessions, parents gnome-shell 3, pytest 1, +1 more, oldest 2h10m (reason z-state-host)`. The host source reads at most 4096 process rows per collection and keeps at most 256 zombies; names are cleaned of control characters and capped at 32 characters; no command line is read. A zombie a session line already lists is not counted again. Without the option the snapshot carries no such data and no line shows |
| dead | a process that has run at least `dead_minutes` (60) at `dead_cpu_pct` (50) or more while its owning session shows no tool call for that long: `... (reason cpu-no-tool-calls)`. Session activity comes from the task label's age suffix (capped at 99 minutes, so `dead_minutes` is 1 to 99); a session without it is never flagged. CPU is the one reading in the snapshot, not a history. A process that runaway or orphan lists is not listed again |
| source | a source is down or stale, or its last good read is older than `stale_factor` (3) times its `interval_s` |
| runner | a runner row is down (critical) or unknown |
| quota | a quota window is at or above `quota_pct` (90); 100 is critical |
| no-issue | a busy local Claude session whose current folder is in a repo (shown as a live repo, not `(from activity)` or last known), with CPU time moving, has no issue or PR link (see Issue and PR links); the line reads `name active with no issue linked`. Other agents are never listed; `[attention] no_issue = false` turns off only this rule |

Limits of what the snapshot knows: it records when a session process started, not when it became busy, and no
per-session progress signal exists besides the CPU activity word. So "stuck" uses the session's age as a stand-in
for the busy time and the line says `busy start not recorded`; a session whose CPU activity is unknown is never
listed. The same holds for "waiting": no waiting-since time is recorded, so session age stands in and the line says `wait start not recorded`. Hung agents and collector stalls are not detected here: a stale collector shows as its usual banner, and
source ages are measured against the snapshot time. Thresholds live in the `[attention]` table of
`config.example.toml`; `enabled = false` turns the block off. In the terminal UI a filter hides the
block, and `fafo json` is unchanged (`views.json` carries `attention` and `attention_hidden`).

### Quota pace

Each quota window shows how fast it is being used up: `weekly 60% resets 3d (pace 1.2x, out in 2d)`. Pace is
the used percent divided by the elapsed percent of the window, so 1.0 is on budget and above 1.0 you are
burning faster than time passes. Early in a window the whole-percent rounding moves the ratio a lot, so when
the range from half a point less to half a point more used is at least 0.2x wide the text adds it:
`pace 1.7x, 1.5-1.9x`. `out in` is the projected time to 100 percent if the burn so far continues,
shown only when that comes before the reset. It rides in the existing quota text, so `fafo table`, the terminal
UI, `views.json` and the Claude pane all show it. No pace is shown for a window with no reset time, a stale
reading, an unknown window name, or under 2 percent of the window elapsed (too noisy). NEEDS ATTENTION lists a
window when the low end of that range reaches `pace_warn` (1.5) times its budget, as a warning.

The collector also keeps a small local history, `quota_history.json` beside the snapshot: one row per window
every `history_interval_s` (300) with the time, provider, window name, used percent and host load, numbers
only. It is a regular file, mode 0600, never followed through a symlink, capped at `history_max_samples` rows
and 1 MiB (oldest dropped first); a corrupt or oversized file is discarded and rebuilt. It draws the 24 hour
sparkline (`24H`) on the terminal UI Quota page. A trend arrow in the table line is not shown: those lines are
already at the width limit. Configure with `[pace]` in `config.example.toml`; `enabled = false` turns all of
it off.

### Metrics export

Optional and off by default: nothing listens unless `[metrics]` sets `enabled = true` (see
`config.example.toml`). It serves OpenMetrics text at `GET /metrics` for Grafana or a status bar:
`fafo_sessions{state}`, `fafo_procs`, `fafo_cpu_percent`, `fafo_quota_used_percent{provider,window}`,
`fafo_quota_pace_ratio{provider,window}` and its `_low` and `_high` rounding bounds (when a pace is known), `fafo_attention_items{severity}` (the
lines shown, so capped by `[attention] max_lines`), `fafo_runners{state}`, `fafo_source_age_seconds{source}`,
`fafo_usage_tokens{provider,kind}` (today's tokens, UTC day, kind is input, output, cache_read or cache_creation) and `fafo_usage_inexact{provider}` (1 when a session in today's total hit the message id limit, so the figure can read high; both only with `[usage]` enabled), `fafo_snapshot_timestamp_seconds` and `fafo_metrics_truncated`. Counts, states and percentages only: no prompt, task, path,
branch, command line or session name. A label value is a fixed word or a token of `a-z0-9_-` (1 to 32
characters); any other value drops its series. The body is built
from the snapshot the collector just wrote and held in memory; a request never reads a transcript or runs
a command, and a render failure makes the endpoint answer 503 rather than serve a stale or broken body.

Threat model. The text is low-sensitivity but still describes what your agents are doing and how hard
your quota is being used, so it is for you alone.
- Who can read it. The default transport is a Unix socket, `metrics.sock` beside the snapshot, mode
  0600, in a directory that must be owned by you with no group or other permission (a looser directory
  or a symlink as the directory refuses the listener). Only your user, and root, can connect, so no
  token is needed. A stale socket of yours is replaced; anything else at that path, or a socket another
  FAFO answers on, is left alone and the listener is refused.
- Why loopback, and why a token. `tcp = true` adds a listener on `127.0.0.1` and nowhere else (there is
  no address option; `0.0.0.0`, `::` and host names are not accepted). Loopback is reachable by every
  local user and by any local web page that can make a request, so TCP needs a bearer token from a
  file you name in `token_file`: a regular file owned by you, mode 0600, not a symlink, holding 32 to
  512 characters. It is read once at start, compared in constant time, never put in argv, the
  environment, the config or a log, and never echoed. If the file is missing or unsafe the TCP listener
  does not start (the Unix socket is unaffected). Rotating the token needs a restart. The token travels
  in clear text on loopback, so do not forward the port to another host without a tunnel that
  authenticates and encrypts.
- Limits. `GET /metrics` only (405 for other methods, 404 for other paths); a request with a body is
  refused and never read; the request line, header bytes and header count are capped; each connection
  has one total deadline (`timeout_s`) and is closed after one response; at most `max_connections`
  connections and threads exist at once, and extra connections are dropped; the response is capped at
  256 KiB. Rendering is bounded and off the collector thread: the collector only hands the newest snapshot to one worker thread through a one-slot mailbox (older unrendered snapshots are replaced, nothing queues), and the worker examines at most 2000 sessions, 256 runners and 256 source rows per snapshot; rows past a cap (processes included, past 5000) are counted in `fafo_metrics_truncated` and not examined. `fafo_procs` stays the total process count, while process-derived attention uses the bounded prefix. Usage-cap warnings (`[usage]`) reach `fafo_attention_items` through the collector's frozen usage counts, handed off with the snapshot (the usage file is not reread). The collector's `on_snapshot` hook is called as `hook(snapshot, now)`, plus a `usage` keyword (the frozen usage counts) when `[usage]` is enabled and the hook accepts it; this is checked once at registration, so a two-argument hook keeps working. `close()` stops publishing at once; its join is bounded (5 s) because a render is not provably bounded, so shutdown may abandon a slow worker, which publishes nothing. The listener threads are daemon threads.
- Residual. The bind uses a process-wide umask for a moment, so another thread creating a file at that instant gets a stricter mode (never looser). Stale-socket cleanup at start (check, probe, then unlink), and the removal after a failed post-bind check and at close (an inode check right before the unlink), are all a stat followed by an unlink, which cannot be made atomic on a pathname: a process running as your own user can swap the entry in that gap. That same user can already kill the collector and read the socket, the token file and the snapshot, so this is documented, not claimed closed.

### Token usage

A USAGE block shows token totals for the day and for each live Claude session, against caps you set. Counts
only: the collector reads four integers (input, output, cache read, cache creation) from the transcripts it
already reads for task labels, and keeps them with the session id and the UTC day, never prompt text, a path
or message content. They are kept in `usage_days.json` beside the snapshot (one row per day, provider and
session, mode 0600, written the same safe way as the quota history, at most 14 days). Reading is bounded:
the first read of a long transcript starts 8 MiB from its end, a tick reads at most `max_bytes_per_tick`
bytes from at most `max_files_per_tick` files, an unchanged file is not read again, and a transcript that is a
symlink, not yours or not a regular file gives no data. A scan stops starting new transcript lookups after half a second (a soft limit, checked between lookups and
not inside one), and a session with no transcript costs the same file budget as one that has it. A repeated streamed message is counted once; a
transcript with more than 20,000 distinct messages adds the later ones unchecked, so its figure can read high
(never low) and the line says `[inexact]` and NEEDS ATTENTION gets a critical line for that session, whether or not a cap
is set; the marker is per provider and session, and when the transcript is replaced the marker and that session's
stored rows are dropped together. Timestamps are read as ISO 8601 with a numeric offset or Z and
converted to UTC; one that is malformed, in the future or past the 14 days counts on the file's own day.

A cap counts input + output + cache creation tokens (cache reads are shown, not counted). Set `day_cap` and
`session_cap` per provider in `[usage.<provider>]` (0 = no cap); NEEDS ATTENTION lists a session or the day at
`cap_warn_pct` (80) as a warning and at 100 percent as critical, only when a cap is set. Today only Claude
transcripts yield counts. A spend estimate appears only if you supply `price_*` values (USD per million
tokens); no prices are built in and nothing is fetched. The block appears in `fafo table`, the terminal UI
Sessions page and `views.json` (`usage`, additive) only when there is data. Configure with `[usage]` in
`config.example.toml`; `enabled = false` turns it all off.

### Snapshot compatibility

The snapshot is strict JSON with a version number. Version 2 (current) adds `llms`, the list of
local LLM servers (each with `name`, `last_ok` and `reachable`), and keeps `llm`, a copy of the
first server. FAFO still reads version 1 files (one `llm`, no names; it becomes one server named
`ollama`). An older FAFO that only knows version 1 refuses a version 2 file by design (strict
version and key checks), so run the collector and the readers from the same release.

An idle session shows its last-known repo with a trailing `~`. The snapshot records that in a
per-session `project_source` key, written only when it is not `live`, under either version. A
snapshot with no such session has the same session keys as before. A snapshot that does contain
one is refused by readers that predate the key, because the schema is strict.

### Security notes

- Read-only: FAFO never kills, dispatches, merges or writes to the things it observes. Its
  only write is the snapshot file (mode 0600; directories it creates are mode 0700).
- Redaction happens in the collector before anything is written: command arguments are
  scrubbed against an allowlist, environments are never collected, and transcript text is read only for the short task label described above, and
  configured host names are replaced by aliases.
- Command lines are shown allowlist-first (`args_mode = "allowlist"`, the default). The opt-in
  `args_mode = "safe"` also shows short bare words, flag names and the base name of a script,
  module or path, at most 12 tokens. It never shows the word after a flag (a flag's value) unless
  the flag is in `show_args`, and it hides URLs, anything with `@`, `:`, `=`, quotes or spaces,
  and secret-looking words. A bare word that is a positional argument and does not follow a flag
  can still show. Safe mode shows more of each command line on screen, in snapshots and in
  screenshots, so it is off by default.
- `show_value_args` lists the flags in `show_args` that take a value (default `--model` and
  `--resume`). Only the token after a listed flag is shown, and it still goes through credential
  masking and the 256-character cap. A flag shown but not listed is boolean: the next token stays
  `<arg>`, in both `args_mode` settings. Entries must look like flag names (at most 32), and a
  secret-named flag such as `--token` is a config error.
- Secrets never go in the config file. A source that needs a token names an environment
  variable (`token_env`); the file is rejected if it contains a secret-looking key.
- Everything printed passes through control-character stripping, so a hostile process name
  cannot send escape sequences to your terminal.

### Regenerate the screenshots

The images in `docs/images/` and `examples/synthetic/snapshot.json` come from one invented
snapshot in `scripts/make_screenshots.py`. Nothing is read from your machine. From a clone, with
FAFO installed in a virtual environment (`pip install -e .`):

```
python scripts/make_screenshots.py --png
```

The text views are drawn as SVG, the TUI uses Textual's own SVG export, and `--png` converts each
SVG with headless Chromium when it is installed (otherwise only the SVG files are written).
`tests/test_screenshots_denylist.py` checks the images and the fixture for home paths, private
addresses, host suffixes, e-mail addresses and token shapes.

Status: early development. See `docs/superpowers/specs/` for the design and
`docs/superpowers/plans/` for the implementation plan.

Contributing and review process: see `CONTRIBUTING.md`.

License: Apache-2.0. Security reports: see `SECURITY.md`.


## Disk accounting

Disk accounting is off until `[sources.disk]` is configured. Set `entries` to a list of
`{ name, path, kind, warn_bytes }` tables (`warn_bytes` is optional); kinds are
`agent-home`, `workspace-root`, and `other`. `interval_s` defaults to 600 seconds.
`max_entries_per_tree` defaults to 5000000 (maximum 5000000),
`max_seconds_per_tree` to 180 seconds, `max_children` to 10 (maximum 1000), and
`free_space_warn_pct` to 10. The example configuration shows the syntax. At most
100 entries may be configured. Disk `timeout_s` defaults to the number of entries
times `max_seconds_per_tree`, plus 10 seconds; an explicit value must be at least
the number of entries times `max_seconds_per_tree`. Workspace roots show the largest immediate directory
children and their age in days since their newest modification.

The source reads filesystem metadata only: it does not open file contents, follow
symlinks, cross filesystems, or modify monitored trees. It writes bounded numeric
history to FAFO's state directory for 24-hour growth. Limits, unreadable entries,
or filesystem errors mark a result `[inexact]`: its size is a lower bound, and
24-hour growth is withheld. The unreadable count reports entries or directories that
could not be examined (for example, due to permissions). Filesystem boundaries are
skipped by design and do not by themselves mark a result inexact. Scan deadlines are checked between filesystem operations.

Codex quota can optionally poll `codex app-server` with `live = true` in
`[sources.codex_quota]`. `live_executable` defaults to `codex`,
`live_interval_s` to 300, and `live_timeout_s` to 10. Intervals below 30 seconds are clamped to 30; consecutive failures back off exponentially to 15 minutes, or the normal interval if it is longer. Failures fall back to
rollout data marked stale until a live reading is available. FAFO remains read-only; the spawned Codex writes its own temporary
files under its home.
