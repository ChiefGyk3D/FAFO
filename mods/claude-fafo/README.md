# FAFO pane for Claude Code

A Claude Code mod that shows the FAFO view in the sidebar: who is doing what across your
agent sessions, runners and local LLM. It only reads one prepared file. It never starts a
process.

The plugin name is `fafo-pane` (the folder is `mods/claude-fafo`). Claude Code's validator
refuses third-party plugin names that start with `claude-`.

## Load it

```
claude --plugin-dir mods/claude-fafo
```

The pane opens at session start (id `fafo`, title FAFO). `/fafo` toggles it. A pane opened
by the mod seats from 144 columns; below that, run `/fafo` once to seat it at any width.

## What it reads

`views.json`, schema 2 or 3 (any other number is refused), written atomically by the FAFO collector next to its snapshot
(`fafo.render.export.write_views`). Every 2 seconds the mod does one bounded text read
(at most 2 MiB, one read in flight at a time) and stops when the pane closes.

Where the file is, in order:

1. The `viewsPath` option, if set. It must be an absolute path, or `~/` followed by a path
   under your home folder. The last part must be exactly `views.json`, the path must be
   at most 1024 characters, and it may not contain `..`, `.`, empty parts or control
   characters. Anything else shows `viewsPath not allowed` and nothing is read.
2. `$XDG_RUNTIME_DIR/fafo/views.json`
3. `~/.local/state/fafo/views.json`

This matches the collector's default. If you pointed the collector somewhere else, set
`viewsPath` in the plugin's config row (`/config`) or in settings under
`pluginConfigs["fafo-pane"].options.viewsPath`. A relative path is refused the same way.

## What it shows

- First row, bold: `THIS CHAT: <project>`, the project of this chat (the same lookup that picks the open project),
  so you can tell tabs apart at a glance. The project header in the list that holds this chat carries a `★`
  after its fold arrow. With no match for this chat, neither shows. Then, in this order: the recap, the context
  row, the AI quota rows (`QUOTA <name> ...`), then the rest.
- A dimmed `recap: <text>` row under the identity row. By default it is a one or two sentence summary of what
  this chat is doing and what comes next, written by your session's own model (`$.model.complete`, alias
  `haiku`, low effort, capped at 100 output tokens and a 20 s limit) after each main-chat turn (never
  subagent turns; debounced 1.5 s, one call at a time, a newer turn cancels an older call). Input: the last 8 text
  messages of this chat (no tool output), each masked with `$.session.redact` and clipped to 600
  characters, about 1,000 to 2,500 input tokens and under 100 output tokens per call (an estimate, not measured). The reply is
  masked again, stripped of escapes and cut to about 220 characters. It is kept in memory only and goes nowhere
  but the session model. When the call fails, is empty or is off, the row falls back to the last prompt. Turn it
  off with the `summary` option (`pluginConfigs["fafo-pane"].options.summary = false`, default on).
  The fallback is the last prompt you typed in this chat, one line
  of at most about 100 characters with an ellipsis. The mod takes the prompt you type
  (`prompt.submit`; command and meta prompts are skipped) and, as a backup for a resumed chat, reads
  its own chat locally (`$.session.messages`) at start; a `/clear` resets it. It masks credentials with `$.session.redact`, then
  strips escapes and control characters. The text stays in the mod's memory and on screen: it is
  never written to disk, never sent anywhere and never added to `views.json`. Subagent turns do
  not change it. If this chat has no prompt yet, there is no row; if the chat cannot be read, the
  row shows the collector's `task` for this session, else nothing.
- Top line: `you are here: <name> | <project> | <task> | pid <pid> | <state>`, found by the
  session id from `$.session.id()` in `sessions` (then `session_index`). No match shows
  exactly `unknown session`, or `unknown session (index truncated, N hidden)` when the file says its session index was cut.
- A health line (per source status and age), then host load. When a source is down, one line above
  it reads `down: <source>, last ok <age>` (from the `hint` key of `views.json`); nothing shows while
  every source is ok.
- Sessions grouped by project, the project holding this chat first. Each project has a header button
  (`▸ name  7 sessions: 2 busy, 4 idle, 1 unknown`, with a trailing `!` when a session has an issue, then
  `| other AI: ollama 1 busy | CI: 1 job running` for each block that has rows). An open project with
  another block draws labeled blocks: `MAIN <agent>` (its sessions), `OTHER AI` (an Ollama call, Codex or
  Gemini process, or Copilot task tied to the project) and `CI` (runner jobs of the project's repo). A
  block with no rows is not drawn, and a row the collector cannot tie to a project stays under
  `UNATTACHED`. When rows run short the OTHER AI and CI blocks are cut before any session line
  (`+N other AI or CI blocks`). A file without the block keys draws as before. Session lines: and one line per session: the current one marked `>`,
  name (the pid in parentheses when two share a name), state, task, age, CPU and memory totals and a helper
  count. Commands are hidden unless a session has an issue (a process at 50 percent CPU or 1024 MB or more):
  the line then shows `! <program> <cpu or mem>` and only the offending command is listed under it, with the
  reason. Press a project header (click, or Enter under the focus) to list the commands of that project (folded
  helper programs stay one summary line, because `views.json` leaves their rows out) and
  press it again to collapse. Only the project of the current session starts open (found by its session
  id, then its pid in a project's list; with no match, the project with the most busy sessions);
  every other project starts collapsed. What you open or close wins over that default and lasts for
  the session; it lives in the mod only. The pane always draws every row and the engine scrolls the tree
  (wheel, or PgUp/PgDn and the arrows while the pane has the keys; only Tab walks the project headers), so no row is out of reach; a dim hint
  row under `SESSIONS` names the keys (`Tab: next project | Enter: open or fold | arrows, PgUp/PgDn: scroll`). Sessions the collector left out of `views.json` show
  as a plain `not in the file` note, because the pane cannot reveal what it was never given. A `views.json` without `projects` draws the flat list with each
  session's commands under it, as before. Then unattached groups, then LLM (one block per server, labeled with its name when there are several; a server that stopped answering is dimmed with its last good age), and runners when there is room. Quota moved up under the context row: one `QUOTA` line per row, colored by the `level` the collector writes (plain below 60 percent used, warning from 60, error from 85; a row with no level is dimmed). Stale rows are
  dimmed with an age tag.
- Context row: under the recap row (or under the identity row, with no recap), `context 62% (124k of 200k)` shows how full this chat's context window is, in the same
  colors as the quota rows (plain below 60 percent, warning from 60, error from 85). From 85 percent it adds `compact soon`.
  It never suggests clearing. The figures come from one `$.session.usage({ breakdown: 'summary' })` call (used tokens over
  the compaction window), refreshed at `session.start` and `turn.complete`. The call estimates locally: no network, no
  file written, nothing from `views.json`. If the call fails or the window is unknown, the row is left out.
- Process rows end in a kind word: `node`, `python`, `shell` or `helper` (from the program, since the
  collector labels only claude, codex and gemini and sends `other` for the rest); `codex` and `gemini` stay.
- Unattached groups the collector names `other` (or leaves unnamed) are headed `UNATTACHED`: they are processes no
  chat owns. `codex`, `gemini` and `copilot cloud` keep their names. A session row never shows `other` as its agent.
- Columns are dropped by priority as the pane narrows and text is cut with an ellipsis. Nothing is wider
  than the pane.

## Keyboard

The pane is operable by keyboard through the mod API: the project headers are Buttons.
Give the pane the keys with the engine's focus chord or a click (`ctrl+x tab` in the terminal), or
by running `/fafo` to open it (that open asks for the focus). Then Tab walks the buttons, Enter
presses the one under the ring (open or fold a project), and PgUp/PgDn, Home/End, the arrows (which scroll, they do not move the ring) and the
wheel scroll the whole pane, which is always drawn in full. The ring starts on the header of the current project (`autoFocus`). The mod cannot move
the focus into an open pane by itself: `$.ui.focus` works only while the pane already holds the
keys, and `ui.open({ focus })` is a request the surface refuses while text is in the composer. A
pane opened at session start therefore does not take the keys (it would steal the prompt); that is
the API's rule and the mod does not work around it.

## It never blanks

A missing file, read error, bad JSON, wrong shape, oversized file or schema other than 2 or 3
keeps the last good view on screen with a one line note and its age. With no good read yet
it shows `collector not running`. A file whose `generated` time is over 60 seconds old shows
`collector not running (last update Ns ago)` over dimmed rows.

## Safety

Every string from the file has control characters and ANSI/OSC sequences stripped and is
length capped. Rows are shape checked, malformed rows are skipped, rows are capped (200
sessions, 256 children each). Strings are drawn as plain text only. Dark theme only: no
fills, only theme text colors and dimming.

## Refresh the installed copy

The pipx install updates the collector only. To refresh the pane copy under `~/.claude/skills/fafo-pane`
after an upgrade, run from a checkout of this repository:

```
bash scripts/install_pane.sh
```

It copies the mod (no symlinks, no `*.test.ts` or `*.test.tsx`), stages it, runs `claude plugin validate`
on the staged copy, then moves the old copy to `~/.local/state/fafo/pane-backups/` and puts the new one in
place. A failed validation keeps the old copy. It never touches `settings.json`. Options: `--skills-dir DIR`
and `--backup-dir DIR`; `CLAUDE_BIN` names the `claude` command.

## Tests

```
claude plugin test mods/claude-fafo
claude plugin validate mods/claude-fafo
```
