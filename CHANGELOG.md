# Changelog


- Disk accounting: increase the default scan time per tree to 180 seconds; disk rows no longer appear as quota providers, and the DISK header appears once.
All notable changes to FAFO are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html); while the major version is 0, any
release may change behavior, and the notes say so.

## [Unreleased]

### Added

- Quota pace shows a rounding range early in a window, `pace 1.7x, 1.5-1.9x`, when it is at least 0.2x wide; NEEDS ATTENTION lists a pace window only when the low end reaches `pace_warn`; metrics gain `fafo_quota_pace_ratio_low` and `_high` (#263).

- `fafo doctor` reports collector snapshot freshness and read-only systemd autostart and linger diagnostics (#248).

- Ollama model rows show keep-alive expiry relative to the snapshot time; unknown expiry displays `?`, and expiry at least 365 days away displays `forever` (#250).

- Ollama (#102): optional local TCP connection busy detection and an approximate most-recently-used model marker based on expiry.

- Optional background Codex app-server quota polling with rollout fallback.

- Disk accounting (#241): show bounded disk sizes, workspace children, free space, warnings and metrics from the read-only disk source. Its default timeout covers each configured entry's scan budget plus 10 seconds; explicit timeouts below the combined scan budget are rejected.

### Fixed

- Show missing Claude quota caches and flag stale quota rows while retaining shared quota levels and reset times.

- Codex live quota (#255): include request duration in reset countdowns and mark rollout fallback stale.
- Usage timestamps (#247): interpret offsets with explicit time zones, and run the hung Ollama poll exit test against the current checkout.
- Codex quota (#239): scan up to 32 newest rollouts to find a rate-limit record behind null-only files; stale readings remain visible.

## [0.1.0] - 2026-12-02

First release. FAFO is a read-only observer: it never kills, dispatches or merges anything. While the
major version is 0, any release may change behavior; the notes for each release say so.

### Added

- Host-wide zombies (#225), off by default: `[sources.host] zombies = true` makes the host source read one bounded process table (4096 rows, 256 zombies kept) and NEEDS ATTENTION shows one line for zombies outside every AI session, naming at most three parent processes (`zombie 5 procs outside AI sessions, parents gnome-shell 3, pytest 1, oldest 2h10m (reason z-state-host)`). Names are cleaned and capped. The data sits under `host.zombies` (a free-form object, so older readers are unaffected).
- Codex sessions (#228): new source `codex_sessions` (off until configured) shows each Codex session with project, task, model, effort, elapsed time, state, tokens and context fill, in the table (MODEL and TOKENS columns when a session has them), the terminal UI (columns and session detail) and the Claude pane, and attaches the session under its project (git repository of its folder, else the repository name in the rollout) instead of UNATTACHED. A Codex process is tied to its rollout by the codex-here session id when exactly one plausible rollout carries it (plausible means the same time checks as a folder match, and not already taken); with two or more, or none, the process keeps a plain row and is not matched by folder. A process with no hook record is tied by the closest recent rollout with the same folder; no match leaves the plain process row. Read-only and bounded, in the style of the usage reader: no-follow descriptor opens below `codex_home`, regular file owned by you, tail and incremental reads keyed by device, inode, size and mtime, per-pass file and byte caps, strict JSON per line (duplicate keys, NaN, over-long or deep lines refused, a half-written last line waits), control characters dropped, nothing logged. Options `codex_home`, `task_labels` (`activity`, `prompt`, `off`), `max_files_per_tick`, `max_bytes_per_tick`, `recent_s`. `Session` gains optional `model`, `effort`, `tokens`, `context_pct` and `task_started` (snapshot version unchanged). They are not written in the session row, which older readers check key by key and would refuse; they ride in one optional object under `host` (`host.codex_sessions`, keyed `pid:session_id`, absent while no session has any), so an un-upgraded reader still shows every session, without them. This reader moves them back onto their sessions and ignores a damaged entry rather than refusing the file. Codex token totals feed the USAGE block as provider `codex` (counts only; a row only grows). The first total seen for a session is a baseline and counts for nothing (so a restart never counts a lifetime total, and a 60 day old rollout adds no row for today), only rollouts written within `recent_s` are considered, and input and output are each required not to fall. Processes without a hook record are paired with rollouts together by smallest gap between the process start and the rollout's first-line time, one rollout per process; a near tie (within 2 seconds) is left as a plain process row instead of a guess, and every process and rollout in such a tie is left out, so a tie cannot leave a false match for the remainder. After a restart the new token rise is added to the day's existing row for that session (it was a maximum of the two before, which undercounted). Review round 4: the highest running total already counted for each session is kept in the usage ring file (`high`, bounded to 1024 sessions, validated on read) and only growth above it is added, so a restart whose first reading is lower than the counted total (an older duplicate rollout) and that later returns to it no longer inflates the row. A process with no hook id is matched by folder only to a rollout whose first-line time is within 120 seconds of the process start (`MAX_START_GAP_S`); a rollout with no first-line time never matches, so a long-running process cannot take a later session's rollout. Review round 4b: a hook session id is checked like a folder match (first-line time within 120 seconds of the process start, rollout written recently and not before the start), and when two such rollouts claim one id the process keeps its plain row instead of taking the newest by mtime; the usage tick reads the clock once, so the rollouts chosen and the day the rise is added to cannot differ across UTC midnight. The per-pass byte cap now bounds every read (first line, early lines, tail); a file the cap could not finish is read on the next pass.
- Metrics export, token usage (#226): `fafo_usage_tokens{provider,kind}` (today's UTC-day totals per provider; kind is `input`, `output`, `cache_read` or `cache_creation`) and `fafo_usage_inexact{provider}` (1 when a session in that total hit the message id limit). Counts only, same label rule and 64-series cap as the other families; at most 8 providers and 6000 usage rows are examined (the cut is counted in `fafo_metrics_truncated`), totals cap at 10^15, and a session id never appears in the text. Present only when `[usage]` is enabled; the export stays off unless `[metrics]` enables it.
- Metrics export (#196), off by default: a `[metrics]` table turns on OpenMetrics text (`GET /metrics`) built from the snapshot just written: session, process, runner and attention counts, quota used percent and pace, source ages and the snapshot time. Counts, states and percentages only; label values are fixed words or `a-z0-9_-` tokens and any other value drops its series. Transport is a Unix socket (`metrics.sock` beside the snapshot, mode 0600, private directory checked on its descriptor, bind under a umask guard, only our own stale socket removed) and, optionally, `127.0.0.1` TCP that requires a bearer token read from a 0600 file you own (`token_file`; never argv, env or the config; constant-time compare; never logged). Strict GET-only server with request, header, time, connection and response caps, no keep-alive, never raises out of a thread and never blocks the collector tick. New modules `metrics.py` and `metrics_server.py`; `Config` gains `metrics` (None = off), and the collector gains an optional `on_snapshot` hook. Rendering is bounded (2000 sessions, 256 runners, 256 source rows; the cut is counted in `fafo_metrics_truncated`) and runs on one worker thread fed through a one-slot mailbox, so the collector only hands off. The response write never extends the connection deadline. Token usage is exported by #226. The `on_snapshot` hook contract is explicit (`SnapshotHook`): called with `(snapshot, now)` and, when `[usage]` is enabled, a `usage` keyword carrying the collector's frozen usage counts; whether the hook accepts `usage` is read once at registration (`inspect.signature`), and a two-argument hook is still called with two arguments. The CPU sample check tests for `None`, not truthiness (a 0 percent host exports `fafo_cpu_percent 0`). Review round 2: usage-cap attention now reaches `fafo_attention_items` (the collector hands its frozen usage counts to the hook with the snapshot); process rows past 5000 count in `fafo_metrics_truncated` (`fafo_procs` stays the total, process-derived attention uses the bounded prefix); `close()` invalidates the publisher so a late render publishes nothing and drops its snapshot, with a bounded 5 s join (a slow worker may be abandoned).
- Token usage and caps (#195): a USAGE block shows token totals per UTC day and per live Claude session against optional caps, read as integer counts only (input, output, cache read, cache creation) from the transcripts the collector already reads; never prompt text, paths or message content. Bounded and fail-closed (no-follow checked open, 8 MiB first-read tail, per-tick file and byte budgets, unchanged files not reread, repeated streamed messages counted once); day totals keep a 0600 ring (`usage_days.json`, at most 14 days) through the quota history's safe write path. New `[usage]` table: `cap_warn_pct`, per-provider `day_cap` and `session_cap` (0 = no cap) and an optional user-supplied price table for a spend estimate (no built-in prices, nothing fetched). NEEDS ATTENTION lists a session or the day at the warn percent and at 100 percent, only when a cap is set. `views.json` gains `usage` (additive). Claude pane mod unchanged. Review round 3: reaching the id limit raises one critical attention line per provider and session (cap or no cap); inexact markers are per (provider, session), pruned when no row is left, and cleared together with that session's stored rows when its transcript is replaced; duplicate ring rows read as one row with the larger value per field. Review round 2: day text is ASCII only, timestamps use a bounded ISO 8601 grammar converted to UTC, and ring rows outside the retention window (ahead of the clock too) are dropped on load and trim; the scan deadline is documented as soft (checked between lookups, not inside a blocking call). Review round 1: a failed transcript lookup spends the per-tick file budget and a 0.5 s per-tick deadline bounds discovery; timestamps must be real calendar days inside the retention window (else the file day); a file past 20,000 distinct message ids keeps its exact id set and adds later ids unchecked, so it can read high but never low, and is marked `[inexact]` (the marker clears when the file is replaced); the ring write throttle runs on the monotonic clock; a rewritten transcript (shrink, older mtime, or a ctime or mtime change with no growth) is read again from the tail.
- Attention (#219): NEEDS ATTENTION lists zombie processes (kernel state Z, read by the Claude source) as one line per owning session or per unowned group with the count and oldest age (`zombie 3 procs under src-8f, oldest 2h10m`), and processes that look alive but are not: running at least `dead_minutes` (60) at `dead_cpu_pct` (50) or more while the owning session shows no tool call for that long (read from the task label age suffix; a session without it is never flagged). Both carry a reason code (`z-state`, `cpu-no-tool-calls`) and a process runaway or orphan already lists is not listed twice. `Proc` gains `zombie` (additive; left out of the file when false, read as false when missing; older readers refuse a snapshot that carries a zombie row, as the schema is strict). Two new `[attention]` options.

### Fixed

- Pace history (#216): the leftover temp file cleanup now also requires that no live writer holds the file (each writer keeps a lock on its temp file while it writes), and removes only the file it opened and checked. File names and on-disk format are unchanged. Hardening tracked in the issue.
- Hardening (#217): `build_views` makes the numeric fields of session (project stamp time included), process, runner, server (loaded models, in-flight calls and queue included) and source-health rows total at its boundary (shared `_num` helper), so a value of the wrong type or range no longer stops `views.json` from refreshing; a row with an unusable pid (not an integer, or negative) is left out, a negative counter reads as unknown and other unusable numbers read as unknown.
- Harden terminal output (#194): one canonical text scrub (`sanitize_text`) now keeps printable text only, with an optional visible placeholder for removed runs, and the pane's `clean` applies the same rules to every string read from `views.json`. Quota sparklines go through it too. New tests walk every renderer with hostile text in every field of a snapshot, plus seeded fuzz tests on both sides. Review round 1: `sanitize_text` now replaces each removed run with a plain space by default (it deleted it before, so "ALLOW" + escape + "ED" read as "ALLOWED"), as the pane's `clean` already did, and collapses runs of spaces and trims the ends like `clean` (`collapse=False` keeps layout; redaction output and `fafo` command output use it). The redaction tokenizer still deletes, by explicit `mark=""`. Combining marks are limited in both runtimes: NFC first, a mark with no base (at the start or after a space) is dropped, and at most two marks stay per base character, so stacked marks cannot obscure text while accents, Devanagari and Thai keep working. A shared corpus (`hooks/sanitize_corpus.test.ts`) holds the cases both runtimes must answer identically. Behavior change: text that held a removed control inside a word now shows a space there. Review round 2: `redact_argv` decides (allowlist, executable name, flag shape) on the boundary form, so "--ver" + escape + "bose" is no longer "--verbose" and a value with removed data is no longer glued into a clean word; the deleted-join reading lives only in the credential mask and in a check that masks a token whose joined form looks like a credential (and the value after a joined secret-named flag). The pane's `clean` now cuts at the cap by code point, as the collector does, so an astral character is never split into a lone surrogate; astral cases joined the shared corpus. Review round 3 (High): a combining mark inside a key ("sk-" + mark + letters), a secret word or a long run could compose into an accented letter and keep the credential from matching, so `redact_argv` showed it while `mask_credentials` masked it. The mask-only reading now removes every combining mark as well as the other removed classes, before and after NFKC, and one function (`_credential_like`) decides for both paths; the reading is never used for display or allowlist equality. A split header word ("Authorization:", "Cookie:") or secret flag, by a removed run or a mark, now masks the value after it in safe mode. Tests put a mark at every position of known key prefixes, secret flags, header words, long runs and URLs with userinfo, and compare both paths. Review round 4 (High): a mark inside a header word ("Ba" + mark + "sic") or a flag name kept safe mode from masking the value after it, though `mask_credentials` masked it. `redact_argv` now classifies every token once, from three readings (boundary form for display and allowlist equality; glued with marks; glued without marks), and derives the "value follows" state from the OR of them, for every token. Header words now include Cookie, Proxy-Authorization and X-Api-Key. A token that reads as a secret name only through the broad substring match, and is plain letters once joined ("compa" + mark + "ss"), is shown as "compass" is; key=value, flags, digits and credential shapes stay masked.
- Needs-attention source rule (#220): the readers (`fafo table`, `sessions`, `json`, `tui` and `fafo-tui`) now use the config when `--config` is omitted: `$FAFO_CONFIG`, else `$XDG_CONFIG_HOME/fafo/fafo.toml`, else `~/.config/fafo/fafo.toml`, and built-in defaults, with no error, when that file does not exist. Before, a reader run without `--config` did not know each source's `interval_s`, so a healthy 30 second source such as `runners` was judged against the 2 second default and shown as stale at 6 seconds instead of 90. `--config` still wins. The collector (`fafo run`) is unchanged: it still reads only an explicit `--config`.
- Claude pane mod (#211): the `prompt.submit` hook now has a `.catch`, as the `ui.close` hook already did, so `claude plugin validate` no longer reports a gating hook without one. The hook only observes: if a hook below it fails, it is treated as absent and the prompt passes through unchanged, with no error text shown. Its TypeScript test was not run for this change.
- Runners (#157): every ssh call in one poll (host load, memory, disk and workers, keep-awake, status verb, status alias) now shares the one poll deadline. Each call gets only the time left, capped at the default ssh deadline, and is skipped with a per-host note when under a second remains, so one slow host can no longer overrun the poll. Nothing is retried in the same poll.

### Added

- Session links (#192): a Claude session now shows its git branch and the issue and PR it works on (table LINKS column when any session has a link, terminal UI session detail, `views.json` `link_issue` and `link_pr`). Local reads only: one fixed-argv `git symbolic-ref` call with a timeout, `issue: owner/repo#N` and `pr: owner/repo#N` lines in your messages in the transcript tail already read, and the number in a branch name such as `feat/192-links`. A PR is shown only when a brief names it; FAFO makes no network call and reads no token. NEEDS ATTENTION gains a no-issue rule: a busy local Claude session whose current folder is in a repo (a live repo, not one from activity or last known) with moving CPU and no issue or PR is listed as `name active with no issue linked`; `[attention] no_issue = false` turns off only that rule. Snapshot sessions gain optional `issue` and `pr` keys (older readers refuse a snapshot that carries them, as the schema is strict).
- Quota pace and burn forecast (#191): each quota window now reads like `weekly 60% resets 3d (pace 1.2x, out in 2d)` in the table, the terminal UI and `views.json` (the existing quota `text` fields, so the Claude pane shows it with no mod change). Pace is used percent over elapsed percent of the window (1.0 is on budget); `out in` is the projected time to 100 percent at the burn so far, shown only when it comes before the reset. A window with no reset time, a stale reading, an unknown name or under 2 percent elapsed has no pace. A small bounded history (`quota_history.json` beside the snapshot: numbers only, mode 0600, at most `history_max_samples` rows and 1 MiB, written at most every `history_interval_s`; a corrupt or oversized file is discarded and rebuilt) feeds a 24 hour sparkline column on the terminal UI Quota page (`views.json` quota rows gain `spark`, additive). NEEDS ATTENTION gains a pace rule (a warning at `pace_warn`, default 1.5 times). New `[pace]` config table. The trend arrow in the table line is not done: the line is already at the width limit.
- Needs-attention waiting rule (#204): a session whose state is waiting (input needed) for at least `waiting_minutes` (new `[attention]` key, default 30, range 1 to 10080) is listed as a warning, for example `src-a8 waiting for input 4h25m`. The snapshot has no waiting-since time, so session age stands in and the line says so. No prompt text.
- Attribution reads more of a Bash command (#203): `~/`, `$HOME/` and `${HOME}/` tokens expand with the session user's own home (`~user`, other variables and any `..` in an expanded token are refused), and relative tokens that follow a `cd` to an absolute or home-based directory in the same command resolve under it; nothing else is guessed and no shell runs. The thresholds are unchanged. `fafo doctor` adds `attribution=` reason counts (`attributed`, `no-paths`, `no-repo`, `below-min-hits`, `split-share`; codes only, no paths) to the claude line.
- NEEDS ATTENTION block (#190): a read-only block shown first in `fafo table`, the Claude pane and the terminal UI Sessions page. It lists what a person should look at, one line each with the reason: a busy session with flat CPU past `busy_minutes`, a runaway process or session (kind, pid, CPU), a shell older than `orphan_minutes` whose only child is a bare sleep, a source that is down, stale or older than 3x its interval, a runner that is down or unknown, and a quota window at or above 90 percent. Derived in one pure function from the snapshot already collected (no new polling), most urgent first, capped by `max_lines` with `+N more`, omitted when empty. Configure with the new `[attention]` table (`enabled = true` by default). `views.json` gains `attention` and `attention_hidden` (additive, schema stays 2). The Claude pane mod gains a small reader for them (`mods/`; its TypeScript tests were not run for this change).
- Runner ssh config (#199): `ssh_config` under `[sources.runners]` (`auto` default, `system`, or an absolute path) passes `-F ~/.ssh/config` when that file is a regular file you own and only you can write. This fixes every ssh call failing with exit 255 ("Bad owner or permissions on /etc/ssh/...") in a sandboxed systemd user service, where root-owned system files appear owned by nobody.
- Local runner mode (#172): `status_verb = true` on a `[[sources.runners.hosts]]` entry reads load, memory, disk and the keep-awake facts from one `status` call on a forced-command read-only ssh account. The row is labeled a local runner and its busy or idle state is inferred from load alone. Snapshot runner rows gain `mode` (additive).
- Project attribution from activity (#185): a session started from a shared parent folder is grouped under the
  repo its recent tool calls work on, marked `(from activity)`. Paths come from the newest tool calls in the
  transcript tail already read for the TASK label (paths only; a worktree maps back to its repo). A repo needs
  `attribution_min_hits` (3) paths and `attribution_min_share` (70) percent, else the folder group stays.
  `attribution_window` (40, 0 = off) sets the window; all three are options of `[sources.claude]`.
  `project_source` gains the value `activity` (older readers refuse such a snapshot, as the schema is strict).
- Projects have three labeled blocks (#182): MAIN (its sessions, labeled with the session's own AI), OTHER AI (an
  Ollama call from one of its sessions, a Codex or Gemini process one of its sessions owns, a Copilot task of the
  repo) and CI (runner jobs of the repo). Rows attach only when the source names the project (a session pid, an
  owning session, a configured repo name matching a live or last-known repo project, never a folder name); the rest
  stays `UNATTACHED`, listed last. An empty block is never drawn. The project header carries one count per block.
  `fafo table`, the Claude pane and the terminal UI draw it from the same `views.json` keys (additive, schema 2):
  `main`, `other_ai`, `ci` and their `*_summary` and `*_hidden` per project, `other_ai` on a process row and
  `project_key` and `project` (the project name) on a runner row. The own project comes first and starts open (`fafo table` too).

- Claude pane (#178): the first row is a bold `THIS CHAT: <project>`, and the project header that holds this chat
  carries a `★`, so several open tabs can be told apart. The head order is now identity, recap, context, then the
  AI quota rows, then the rest (the quota rows moved up from the bottom; none dropped or repeated).
- `scripts/make_screenshots.py` renders the README screenshots (`docs/images/`) from one invented snapshot
  (`examples/synthetic/snapshot.json`); a test scans the images and the fixture for real names and secrets.
  The README gains a "What it looks like" section and a clean-machine quickstart.
- Claude pane: the recap row now shows a one or two sentence summary of what the chat is doing and what comes
  next, like the built-in idle recap, which mods cannot read. After each main-chat turn (not subagent turns;
  debounced, single flight, a newer turn cancels an older call, `/clear` drops it) the mod asks the session's own
  model (`$.model.complete`, `haiku`, 100 output tokens, 20 s limit) with the last 8 text messages, each masked
  with `$.session.redact` and clipped to 600 characters (about 1,000 to 2,500 input tokens per call). The reply is
  cleaned, masked again and cut to about 220 characters; it stays in memory and goes nowhere but the session
  model. The last-prompt recap is the fallback when the call fails or is empty. New `summary` option, default on.
- The Claude pane shows a context row after the recap row for its own chat, `context 62% (124k of 200k)`, colored
  like the quota rows (warning from 60 percent, error from 85) with `compact soon` appended from 85. It reads
  `$.session.usage({ breakdown: 'summary' })` at `session.start` and each main-chat `turn.complete` (not subagent turns), locally, and is left out when
  the call fails or the window is unknown. It never suggests clearing.
- Claude pane: a dimmed `recap:` row at the top shows the last prompt of this chat as one short
  line. It comes from the prompt you type (`prompt.submit`, skipping command and meta prompts), with
  this chat's own transcript as a backup (read at start for a resumed chat, and after a turn when
  nothing was typed here). It is redacted with `$.session.redact`, stripped of escapes and control
  characters, and kept in memory only (never written, sent or added to `views.json`). A `/clear`
  or a failed redaction drops it; it falls back to the collector's task when the chat cannot be read.

### Changed

- Project blocks (#182): a runner whose job is in a project's CI block keeps its machine row in RUNNERS but shows
  `job under <project> CI` instead of the repo, workflow, job and step (table, pane, terminal UI); `views.json` still
  carries every field. Codex and Gemini processes owned by a session no longer count toward the session's process cap
  or its `+N more processes` line.
- Project blocks (#182): a Copilot cloud task whose repo is a session's project moves from the `copilot cloud`
  unattached group into that project's OTHER AI block; Codex and Gemini processes owned by a session are listed
  there instead of among the session's process lines (`shown_children` leaves them out; the rows stay in
  `views.json` with `other_ai` set). The project of the current session is now first in every surface.
- Claude pane (#178): an unattached group the collector calls `other`, or leaves unnamed, is headed `UNATTACHED`
  instead of `other` or `OTHER`, and a session row no longer prints `other` as its agent.
- Claude pane (#173, #174): the pane no longer cuts its own rows with a `+N more` Button (rows past it were
  unreachable); it draws every row and lets the engine scroll the tree. The `a` hotkey and the show-all Button
  are gone, and a dim hint row names the keys (Tab: next project, Enter: open or fold, arrows, PgUp/PgDn: scroll). Only the current project starts open,
  as before, now with a unit test on `buildLines`.
- Claude pane: process rows no longer say `other`; the kind comes from the program (`node`, `python`, `shell`,
  `helper`), and `codex` and `gemini` stay.

### Fixed

- The THIS CHAT recap and the prompt task label no longer show harness wrappers (#186): `pasted_content` tags and
  system-reminder style blocks are removed from prompt text and whitespace is collapsed before it is shown.
- Claude pane: the `ui.close` hook has a catch that still stops the refresh timer (#164).
- Unattached process rows in the table fill the ELAPSED column from the process start time (a row
  with no usable start shows `?`); the column is left out when no row in the block has a value.
- The Codex quota row in the table and the TUI Quota page reads like the Claude row (`weekly 42%
  resets 5d`) instead of printing the raw reading. The export schema is unchanged.
- `fafo doctor` counts quota, jobs and ledger rows in its summary (counts only), so a source that
  returns only those rows no longer prints `no rows`.
- `fafo doctor` summary also counts local model lease rows (leases in flight, and the busy
  counter when non-zero), counts only, and only when they are non-zero.
- `codex_quota` tries the 8 newest rollout files, newest first, until one has a rate-limit record,
  so a short run that wrote no record no longer hides the quota row. The walk, file checks and
  read caps are unchanged.
- The `TOTAL` line's Claude count now sums the same processes the sessions block shows: each Claude
  session's own process plus its helper processes. Helpers carry the `other` label, so the count
  read 0 while sessions were busy.

### Changed

- The Claude pane opens only the project of the current session (found by the session id and the
  session's pid in a project's list; without a match, the project with the most busy sessions).
  Every other project starts collapsed. A project the person opens or closes stays so for the
  session, whichever way the default would go.
- `+N more` lines in the pane are Buttons: pressing one (or the key `a`) draws every row and the
  pane scrolls; a `show fewer rows` Button folds it back. Sessions the collector left out of
  `views.json` stay a plain note. `/fafo` now opens the pane with the keyboard focus, and the
  header of the current project asks for the focus ring first (Tab walks the buttons, Enter
  presses).
- A masked command that is only `<arg>` placeholders shows as the program name in the table, the
  pane and the terminal UI (`codex <arg> <arg>` reads `codex`); `exec` and `resume` stay where the
  masker shows them. The masker is unchanged and no argument value is shown.

- The Sessions block is grouped by project and collapsed by default in the table, the terminal UI
  and the Claude pane: one header line per project (session count and counts by state), one line
  per session (state, task, age, CPU and memory totals of its processes, helper count), and child
  process lines only for a session with an issue (a process at 50 percent CPU or 1024 MB or more).
  `fafo table --expand` and `--project NAME` show every process, `e` does the same in the terminal
  UI, and each project header in the pane is a button that toggles it. Additive fields in
  `views.json` (`projects`, and per session `label`, `cpu_total`, `rss_total`, `issue`,
  `issue_children`); the schema is unchanged and a pane reads files without them.

### Added

- `fafo table --all` lifts the display caps (sessions, unattached rows, processes per session); the
  table ends with a line naming the flag whenever a cap left rows out.
- Group-writable files in a private single-member group are accepted by the `codex_jobs`, `ledger`
  and `codex` (`codex-here` records) sources. Checked: the file is yours and not world writable;
  the group is named like your login and is your primary and effective group; it is the only
  group record with that number and has no other member; no other account has it as primary
  group; on Linux the file or directory has no extended ACL (only an absent attribute counts; a
  filesystem that cannot report ACLs keeps the strict rule). Elsewhere the strict rule applies.
  A lookup error, a very large database or a slow lookup refuses. A directory service whose
  enumeration is incomplete is a limit of this check; `strict_file_modes = true` restores the old
  rule and covers it. Secret-bearing files are unchanged.
- `llm_leases` source (`[sources.llm_leases]`, off by default, `state_path` required): reads the
  JSON lease state of a local model tool and reports leases in flight (total and per model), the
  `admit`, `busy`, `retry` and `eviction` counters, and the file age. Only `counters` and each
  lease's `pid`, `expires` and `model` are read; the key of prompt hashes in the file is never
  looked up, stored or shown. The file must be a regular file you own with no group or other
  permission bits. `fafo table` and the TUI local LLM page show one line while the source is ok.
  The snapshot gains an optional `leases` key, present only when the source ran.
- A short hint line when a source is down, for example `down: ollama, last ok 3m`, in `fafo table`,
  the TUI status line, the Claude pane and `fafo line`. One shared helper builds it from the
  snapshot's status and age fields (no new reads); names are scrubbed and the text is cut to the
  width. Nothing is printed while every source is ok. The pane's `views.json` gains an additive
  `hint` key.
- Quota levels: percent used maps to `ok` (below 60), `warn` (60 to under 85) or `crit` (85 and
  above) in one helper, `quota_level` in `render/view.py`; the thresholds are constants in code.
  The TUI Quota page colors a row by its worst window (theme palette, no fills); a stale row stays
  dimmed. The Claude pane draws one QUOTA line per row in the matching theme color and reads the
  level from `views.json`, which gains additive `level` keys per quota window and row (and a
  `windows` list per row), absent when the percent is unknown. The schema version is unchanged.
  The event feed uses the same two thresholds. `fafo line` is unchanged: it carries no quota.
- `ledger` source (`[sources.ledger]`, off by default, `ledger_path` required): reads a JSONL call
  ledger and reports the entries dated today, the age of the newest entry, and calls in flight.
  The file is opened without following links and must be a regular file you own, not group or
  world writable. Only `type`, `call_id`, `ts` and `job` are read from each row. The snapshot gains
  an optional `ledger` key, present only when the source ran.
- `fafo table` prints a `TOTAL` line under the header (Claude processes and CPU, Codex active and
  idle, Ollama loaded models and in-flight calls, Gemini processes), and labels the host figures
  `[machine]` and the quota section `[account]`. Segments that do not fit the width are dropped whole.
  The Claude pane's `views.json` gains the same counts as an additive `totals` key (absent without a snapshot).
- Runner keep-awake facts, opt-in per runner host with `keepawake = true` (needs `ssh`): the
  live logind `HandleLidSwitch` value, the Wi-Fi power save state and the `ActiveState` of the
  `ra-runner-egress.service` unit. One fixed read-only ssh call, validated shapes, `unknown` when
  unreadable. Carried on each runner row in the snapshot as `lid`, `wifi` and `egress`. Older
  snapshots still read (as not checked). An older reader refuses a snapshot with these fields.
- Runner job directory count and runner image, read through an optional second read-only ssh
  alias (`status_alias`), off by default. One fixed verb, one call per poll, never retried in a
  poll. Carried as `jobs` and `image` on each runner row; shown in the table and the terminal UI
  only when known. Older snapshots read as not checked; an older reader refuses a snapshot with
  these fields, as for keep-awake.
- `fafo events`, a quiet change monitor. It prints one line per session that appears or goes
  idle, per source that goes down or recovers, and per quota threshold (60 or 85 percent)
  crossed upward. It prints nothing when nothing changes, is capped at 6 lines a minute, reads
  the snapshot only through the checked reader, and exits cleanly on SIGINT or a closed pipe.
- The Claude pane header takes a text color from the provider of the current session: Claude and Codex
  have their own, other providers keep the default. The colors come from a fixed table in the mod; a
  color string in `views.json` is never used. Dark theme text colors only, no fills.


### Changed

- Masker: wider invisible-character set, bounded sanitize_text input, narrower dash rule, exact cap handling.
- README: the Codex SessionStart hook registration format is now cited to the official Codex hooks
  page (`https://developers.openai.com/codex/hooks`, read 2026-11-28) instead of inferred. The example
  uses one matcher group per value (`startup`, `resume`). The caveats that remain unverified are
  stated: whether `command` runs as a shell string, the hook's environment and parent process, and
  an open upstream report that a trusted SessionStart hook may not run in the desktop app.
- `--session auto` falls back to the newest Claude session in the snapshot when no process
  ancestor matches. Display only: it marks that session as yours and triggers nothing.
- `fafo line` counts Codex workers by their activity field (`active` or `idle`, from
  CPU time over recent samples). A worker with no activity reading yet still uses the
  1% CPU rule, so `cx` counts are unchanged until a reading exists.
- The existing `codex_quota` source is on by default (decided 2026-11-28), with an opt-out:
  set `enabled = false` in `[sources.codex_quota]`. It reads only rate-limit numbers, never
  transcript text, and an absent Codex home is reported as `absent`, not as an error.
- Dependencies: setuptools pin updated.

### Foundation

- A collector (`fafo run`) that polls each source on its own interval with a hard timeout, keeps the
  last good row when a source goes stale, and writes one timestamped snapshot.
- Sources: Claude sessions (with project attribution and child processes), Codex, Gemini, Copilot
  cloud, one or several Ollama servers, and CI runners read over a read-only ssh helper and the
  GitHub REST API. Per-source configuration, with GitHub tokens read from a file or the environment.
- `fafo doctor`, which runs every enabled source once and reports ok, absent, down or stale.
- Renderers that only read the snapshot: `fafo table`, `fafo json`, `fafo sessions` and a Textual
  full-screen view (`fafo tui`) with six views and a dark theme.
- A Claude Code pane mod (`mods/claude-fafo`) that reads `views.json` and starts no process.
- Redaction of command lines and sanitizing of terminal text before anything is shown or written,
  and an opt-in mode that shows only safe arguments.
- A systemd user unit example, a performance note and a quickstart in the README.
- A release workflow that builds the sdist and wheel, attaches them with SBOMs and build provenance
  to the GitHub release, and can publish to PyPI through Trusted Publishing when enabled.
