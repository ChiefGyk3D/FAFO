import type { EngineInterface, Register } from 'claude-code'

import { contextLine, contextRow } from './context'
import type { ContextRow } from './context'
import { buildLines } from './layout'
import { FILE_NAME, isAllowedPath, underHome } from './path'
import type { Shown } from './layout'
import {
  RECAP_ROWS,
  SUMMARY_DEBOUNCE_MS,
  SUMMARY_MAX,
  SUMMARY_MAX_TOKENS,
  SUMMARY_SYSTEM,
  SUMMARY_TIMEOUT_MS,
  boundedForRedact,
  lastPrompt,
  stripWrappers,
  lastTurns,
  oneLine,
  summaryPrompt,
} from './recap'
import type { Turn } from './recap'
import { MAX_BYTES, clean, findOwn, parseViews } from './views'
import type { Views } from './views'

const PANE = 'fafo'
const EVERY_MS = 2000

type Timer = { cancel: () => void }

// The pane reads one prepared file. It never starts a process: the collector does
// the sampling and writes views.json; this module only reads and draws it.
// State lives in module variables: a reload starts them over and session.start
// runs again, which is all this pane needs.
const state: {
  ownId: string | null
  timer: Timer | null
  isReading: boolean
  last: Views | null
  goodAtMs: number | null
  nowMs: number
  note: string | null
  configured: string
  // Projects the person opened or closed with the header Button. They win over the default (only
  // the project of the own session starts open) and last until the session ends.
  expanded: Set<string>
  // The last prompt of this chat, redacted and shortened. Memory only: never written or sent.
  recap: string | null
  // True when the transcript could not be read; the recap then falls back to the collector task.
  recapFailed: boolean
  // The model's one or two sentence summary of this chat; wins over `recap` while set. Memory only.
  summary: string | null
  // Turns the summary: the userConfig `summary` option (default on).
  isSummaryOn: boolean
  // Single flight: the newest request's number, its AbortController and its debounce timer.
  summarySeq: number
  summaryCtl: AbortController | null
  summaryTimer: Timer | null
  collapsed: Set<string>
  // Context fill of this chat's own session, with the session id it was read for; null when the
  // last read failed. The row is drawn only while the id is still the pane's own.
  context: { id: string; row: ContextRow } | null
} = {
  ownId: null,
  timer: null,
  isReading: false,
  last: null,
  goodAtMs: null,
  nowMs: 0,
  note: null,
  configured: '',
  expanded: new Set<string>(),
  recap: null,
  recapFailed: false,
  summary: null,
  isSummaryOn: true,
  summarySeq: 0,
  summaryCtl: null,
  summaryTimer: null,
  collapsed: new Set<string>(),
  context: null,
}

const MAX_EXPANDED = 200

// `wasOpen` is what the person saw: the press flips it and the choice sticks either way.
function toggleProject(name: string, wasOpen: boolean): void {
  // The limit stops new keys only; a key already recorded can always be toggled back.
  const known = state.expanded.has(name) || state.collapsed.has(name)
  if (!known && state.expanded.size + state.collapsed.size >= MAX_EXPANDED) return
  if (wasOpen) {
    state.expanded.delete(name)
    state.collapsed.add(name)
  } else {
    state.collapsed.delete(name)
    state.expanded.add(name)
  }
}

type Resolved = { path: string } | { refused: true } | { unset: true }

async function resolvePath($: EngineInterface): Promise<Resolved> {
  const configured = state.configured
  if (configured !== '') {
    if (configured.startsWith('/')) {
      return isAllowedPath(configured) ? { path: configured } : { refused: true }
    }
    if (configured.startsWith('~/')) {
      const home = await $.env.get('HOME')
      if (!home || !home.startsWith('/')) return { refused: true }
      const full = underHome(home, configured.slice(2))
      return full === null ? { refused: true } : { path: full }
    }
    return { refused: true }
  }
  const runtime = await $.env.get('XDG_RUNTIME_DIR')
  let candidate: string | null = null
  if (runtime && runtime.startsWith('/')) {
    candidate = underHome(runtime, `fafo/${FILE_NAME}`)
  } else {
    const home = await $.env.get('HOME')
    if (home && home.startsWith('/')) candidate = underHome(home, `.local/state/fafo/${FILE_NAME}`)
  }
  if (candidate === null) return { unset: true }
  return { path: candidate }
}

function failure(kind: string): string {
  return clean(`views.json ${kind}`, 80)
}

async function readOnce($: EngineInterface): Promise<void> {
  const resolved = await resolvePath($)
  if ('refused' in resolved) {
    state.note = 'viewsPath not allowed'
    return
  }
  if ('unset' in resolved) {
    state.note = failure('path not set (use an absolute viewsPath)')
    return
  }
  const path = resolved.path
  let text: string
  try {
    text = await $.fs.read(path, { as: 'text', length: MAX_BYTES + 1 })
  } catch (err) {
    const msg = err instanceof Error ? err.message : ''
    state.note = failure(/ENOENT|no such|not found|missing/i.test(msg) ? 'not found' : 'read failed')
    return
  }
  if (typeof text !== 'string' || text.length > MAX_BYTES) {
    state.note = failure('too large')
    return
  }
  const parsed = parseViews(text)
  if (parsed.ok) {
    state.last = parsed.views
    state.goodAtMs = await $.clock.now()
    state.note = null
  } else if (parsed.kind === 'schema') {
    state.note = failure(`schema ${parsed.schema} not supported (need 2 or 3)`)
  } else {
    state.note = failure(parsed.kind === 'parse' ? 'is not valid JSON' : 'has the wrong shape')
  }
}

async function refresh($: EngineInterface): Promise<void> {
  if (state.isReading) return
  state.isReading = true
  try {
    await readOnce($)
  } catch {
    state.note = failure('read failed')
  } finally {
    state.isReading = false
    state.nowMs = await $.clock.now()
    $.ui.invalidate('ui.render')
  }
}

// Local only: one `$.session.usage` call (summary breakdown estimates locally, no token-count
// requests). Any failure or unusable figure removes the row; it never throws into a hook.
async function refreshContext($: EngineInterface): Promise<void> {
  try {
    const id = state.ownId
    const usage = await $.session.usage({ breakdown: 'summary' })
    const row = contextRow(usage?.context?.breakdown)
    state.context = id !== null && row !== null ? { id, row } : null
  } catch {
    state.context = null
  }
  try {
    $.ui.invalidate('ui.render')
  } catch {
    // nothing to redraw
  }
}

// Shows `prompt` (typed text, not yet masked) as the recap; null clears it. Redaction comes
// first and a failure clears the recap, so older text never stays and raw text never shows.
async function setRecap($: EngineInterface, prompt: string | null): Promise<void> {
  if (prompt === null) {
    state.recap = null
    return
  }
  const typed = stripWrappers(prompt)
  if (typed === '') {
    state.recap = null
    state.recapFailed = true
    return
  }
  try {
    const masked = await $.session.redact(boundedForRedact(typed))
    state.recap = typeof masked === 'string' && masked !== '' ? oneLine(masked) : null
    state.recapFailed = state.recap === null
  } catch {
    state.recap = null
    state.recapFailed = true
  }
}

// Backup source: this chat's own transcript, read locally. Never throws.
async function recapFromTranscript($: EngineInterface): Promise<void> {
  try {
    const rows = await $.session.messages({ last: RECAP_ROWS })
    if (!Array.isArray(rows)) {
      state.recapFailed = true
      return
    }
    state.recapFailed = false
    await setRecap($, lastPrompt(rows))
  } catch {
    state.recapFailed = true
  }
}

// Drops the summary and cancels any call or timer still on its way (a newer request, /clear).
function dropSummary(): void {
  state.summarySeq += 1
  state.summaryTimer?.cancel()
  state.summaryTimer = null
  state.summaryCtl?.abort()
  state.summaryCtl = null
  state.summary = null
}

// One summary call for the newest main-chat turn. A newer request, a /clear or a failure
// leaves the older result off screen: a stale answer is dropped by its sequence number.
async function runSummary($: EngineInterface, seq: number, signal: AbortSignal): Promise<void> {
  const rows = await $.session.messages({ last: RECAP_ROWS })
  const masked: Turn[] = []
  for (const t of lastTurns(rows)) {
    try {
      const text = await $.session.redact(boundedForRedact(t.text))
      if (typeof text === 'string' && text !== '') masked.push({ role: t.role, text })
    } catch {
      // a message that cannot be masked is left out, never sent raw
    }
  }
  if (masked.length === 0 || seq !== state.summarySeq) return
  const r = await $.model.complete(
    { model: 'haiku', system: SUMMARY_SYSTEM, prompt: summaryPrompt(masked), maxTokens: SUMMARY_MAX_TOKENS, effort: 'low', timeoutMs: SUMMARY_TIMEOUT_MS },
    { signal },
  )
  if (seq !== state.summarySeq || signal.aborted || !r.isAnswered) return
  const out = await $.session.redact(boundedForRedact(r.text))
  if (seq !== state.summarySeq || signal.aborted) return
  const line = typeof out === 'string' ? oneLine(out, SUMMARY_MAX) : ''
  if (line === '') return
  state.summary = line
  $.ui.invalidate('ui.render')
}

// Debounced and single flight: each main-chat turn supersedes the one before it.
function scheduleSummary($: EngineInterface): void {
  if (!state.isSummaryOn) return
  // the new turn retires the older summary: the last prompt shows until the new result arrives
  dropSummary()
  $.ui.invalidate('ui.render')
  const seq = state.summarySeq
  const ctl = new AbortController()
  state.summaryCtl = ctl
  state.summaryTimer = $.clock.after(SUMMARY_DEBOUNCE_MS, () => {
    state.summaryTimer = null
    runSummary($, seq, ctl.signal).catch((e: unknown) => {
      void e // the call failed: the last-prompt recap stays
    })
  })
}

function recapText(): string | null {
  if (state.summary) return state.summary
  if (state.recap) return state.recap
  if (!state.recapFailed || !state.last) return null
  const task = findOwn(state.last, state.ownId)?.task
  return task ? oneLine(task) : null
}

function start($: EngineInterface): void {
  if (state.timer) return
  state.timer = $.clock.every(EVERY_MS, () => {
    void refresh($)
  })
  void refresh($)
}

function stop(): void {
  state.timer?.cancel()
  state.timer = null
}

export const register: Register = (on, options) => {
  state.configured = typeof options.viewsPath === 'string' ? options.viewsPath.trim() : ''
  state.isSummaryOn = options.summary !== false

  on('session.start', async ($, e, next) => {
    try {
      state.ownId = await $.session.id()
    } catch {
      state.ownId = null
    }
    dropSummary()
    state.recap = null
    state.recapFailed = false
    // a resumed chat already has a transcript
    await recapFromTranscript($)
    // the task fallback is for a turn's read; at start the banner already shows the task
    state.recapFailed = false
    await $.command.register({ name: 'fafo', description: 'Show or hide the FAFO pane' })
    await $.ui.open({ id: PANE, title: 'FAFO' })
    start($)
    await refreshContext($)
    return next(e)
  })

  on('command.run', { command: 'fafo' }, async $ => {
    const panes = await $.ui.panes()
    if (panes.some(p => p.id === PANE)) {
      await $.ui.close({ id: PANE })
      stop()
      return { text: 'FAFO pane closed.' }
    }
    // The person typed /fafo, so the pane may take the keys: Tab walks the buttons, Enter presses.
    await $.ui.open({ id: PANE, title: 'FAFO', focus: true })
    start($)
    return { text: 'FAFO pane opened.' }
  })

  // The typed prompt is the primary source. Observe only: the event passes down unchanged.
  on('prompt.submit', async ($, e, next) => {
    try {
      if (e.isMeta !== true && e.command === undefined && e.text.trim() !== '') {
        state.ownId = await $.session.id().catch(() => state.ownId)
        await setRecap($, e.text)
        $.ui.invalidate('ui.render')
      }
    } catch {
      state.recap = null
    }
    return next(e)
  }).catch(() => {
    // observe only: on any failure the hook is treated as absent, so the prompt passes through
    // unchanged; the error text is not used or shown
    return undefined
  })

  // /clear ends the session with reason clear and fires no session.start: drop the old recap.
  on('session.end', async ($, e, next) => {
    if (e.reason === 'clear') {
      dropSummary()
      state.recap = null
      state.recapFailed = false
      $.ui.invalidate('ui.render')
    }
    return next(e)
  })

  // Backup: a turn that ended with no recap yet (nothing typed here, a chat that was resumed).
  // Subagent turns (agentId set) are not a new turn of this chat: no context read for them.
  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined) await refreshContext($)
    if (e.agentId === undefined) scheduleSummary($)
    if (e.agentId === undefined && state.recap === null) {
      await recapFromTranscript($)
      $.ui.invalidate('ui.render')
    }
    return next(e)
  })

  on('ui.close', { id: PANE }, async ($, e, next) => {
    const closed = await next(e)
    stop()
    return closed
  }).catch(() => {
    // the close failed below: still stop the refresh timer so the pane state stays consistent
    stop()
    return undefined
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button } = $.ui.resolve(e)
    const props = e.props as { bodyColumns?: number }
    const cols = [props.bodyColumns, e.viewport?.columns].filter(
      (n): n is number => typeof n === 'number' && Number.isFinite(n) && n > 0,
    )
    const w = Math.max(10, Math.min(...cols, 240))
    const ctx = state.context !== null && state.context.id === state.ownId ? state.context.row : null
    const lines = buildLines({
        views: state.last,
        ownId: state.ownId,
        nowMs: state.nowMs,
        goodAtMs: state.goodAtMs,
        note: state.note,
        expanded: state.expanded,
        recap: recapText(),
        context: contextLine(ctx),
        collapsed: state.collapsed,
      }, w, Number.MAX_SAFE_INTEGER)

    return (
      <Box flexDirection="column">
        {lines.map((line, i) =>
          line.press !== undefined ? (
            <Button
              key={`project-${lines.slice(0, i).filter(l => l.press !== undefined).length}`}
              plain
              autoFocus={line.focus}
              onPress={() => {
                toggleProject(line.press ?? '', line.open === true)
                $.ui.invalidate('ui.render')
              }}
            >
              {line.text}
            </Button>
          ) : (
          <Text
            color={line.color}
            dimColor={line.dim === true}
            bold={line.bold === true}
            wrap="truncate-end"
          >
            {line.text}
          </Text>
          ),
        )}
      </Box>
    )
  })
}
