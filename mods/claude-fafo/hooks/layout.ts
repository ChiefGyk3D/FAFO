// Turns parsed views into plain text lines that fit a width. Pure: no engine calls.
// Every line is cut to the width in terminal cells, so the pane never overflows.
import { findOwn } from './views'
import type { Attached, Child, Group, Project, QuotaRow, QuotaLevel, Sess, Views } from './views'

// `press` marks a project header: the pane draws it as a Button that toggles that project (`open`
// is its state, `focus` asks for the keyboard ring to start there). `all` marks the Button that
// reveals the rows the pane left out, or folds them back (hotkey a).
export type Line = {
  text: string
  color?: string
  dim?: boolean
  bold?: boolean
  press?: string
  open?: boolean
  focus?: true
  all?: true
}

export const ALL_HOTKEY = 'a'

// Leads the project header that holds this chat, so it is easy to find among many projects.
export const OWN_MARK = '★'

// The pane scrolls with the engine's keys; the project headers are Buttons on the focus ring.
export const KEY_HINT = 'Tab: next project | Enter: open or fold | arrows, PgUp/PgDn: scroll'

export type Shown = {
  views: Views | null
  ownId: string | null
  nowMs: number
  goodAtMs: number | null
  // One short sanitized sentence about the last refresh, or null when it went well.
  note: string | null
  // Project keys the person opened or closed (pane state). They win over the default, which is
  // that only the project of the current session is open (see defaultProject).
  expanded?: ReadonlySet<string>
  // The last prompt of this chat, already redacted and shortened; null or empty draws no row.
  recap?: string | null
  // The context fill row of this chat (text and theme color); drawn after the recap row.
  context?: { text: string; color?: string } | null
  collapsed?: ReadonlySet<string>
  // The person asked for every row: no row budget, the pane scrolls.
  showAll?: boolean
}

const ELLIPSIS = '…'
const STALE_AFTER_S = 60

function cellWidth(ch: string): number {
  const c = ch.codePointAt(0) ?? 0
  if (c >= 0x300 && c <= 0x36f) return 0
  if (
    (c >= 0x1100 && c <= 0x115f) ||
    (c >= 0x2e80 && c <= 0xa4cf) ||
    (c >= 0xac00 && c <= 0xd7a3) ||
    (c >= 0xf900 && c <= 0xfaff) ||
    (c >= 0xfe30 && c <= 0xfe6f) ||
    (c >= 0xff00 && c <= 0xff60) ||
    (c >= 0xffe0 && c <= 0xffe6) ||
    (c >= 0x1f300 && c <= 0x1f64f) ||
    (c >= 0x1f900 && c <= 0x1f9ff) ||
    (c >= 0x20000 && c <= 0x3fffd)
  ) {
    return 2
  }
  return 1
}

export function width(text: string): number {
  let w = 0
  for (const ch of text) w += cellWidth(ch)
  return w
}

export function fit(text: string, max: number): string {
  if (max <= 0) return ''
  if (width(text) <= max) return text
  if (max === 1) return ELLIPSIS
  let out = ''
  let w = 0
  for (const ch of text) {
    const cw = cellWidth(ch)
    if (w + cw > max - 1) break
    out += ch
    w += cw
  }
  return out + ELLIPSIS
}

function pad(text: string, w: number): string {
  const cut = fit(text, w)
  return cut + ' '.repeat(Math.max(0, w - width(cut)))
}

type Col = { key: string; min: number; max: number; flex?: boolean }

// Columns are listed in priority order: the first is always kept, each later one
// only while it still fits. A flex column may be squeezed down to its minimum.
function pickColumns(defs: Col[], cells: Record<string, string>[], avail: number) {
  const out: { key: string; w: number }[] = []
  let used = 0
  for (const [i, d] of defs.entries()) {
    let longest = d.min
    for (const row of cells) longest = Math.max(longest, width(row[d.key] ?? ''))
    const natural = Math.min(d.max, longest)
    const room = avail - used - (i === 0 ? 0 : 1)
    if (i === 0) {
      out.push({ key: d.key, w: Math.max(1, Math.min(natural, avail)) })
      used += out[0]?.w ?? 0
    } else if (natural <= room) {
      out.push({ key: d.key, w: natural })
      used += natural + 1
    } else if (d.flex && room >= d.min) {
      out.push({ key: d.key, w: room })
      used += room + 1
    }
  }
  return out
}

function render(cols: { key: string; w: number }[], cell: Record<string, string>): string {
  return cols
    .map(c => pad(cell[c.key] ?? '', c.w))
    .join(' ')
    .trimEnd()
}

// Header text color per provider, keyed by the agent name the collector writes. Theme text
// colors only: the pane draws no fills. The key is looked up here and the file's string is
// never used as a color, so an unknown or hostile value gets the default header color.
const PROVIDER_COLOR = new Map<string, string>([
  ['claude', 'claude'],
  ['codex', 'suggestion'],
])
const HEADER_COLOR = 'claude'

function headerColor(agent: string | undefined): string {
  return (agent === undefined ? undefined : PROVIDER_COLOR.get(agent)) ?? HEADER_COLOR
}

const STATE_COLOR: Record<string, string> = {
  busy: 'success',
  waiting: 'warning',
  error: 'error',
}

// Quota text color per level, theme names only (no fills). A stale row is dimmed and takes
// no level color: its number is old. ok is plain; an unknown level stays dimmed as before.
const QUOTA_COLOR: Record<QuotaLevel, string | undefined> = {
  ok: undefined,
  warn: 'warning',
  crit: 'error',
}

function quotaStyle(q: QuotaRow): Pick<Line, 'color' | 'dim'> {
  if (q.stale || q.level === null) return { dim: true }
  return { color: QUOTA_COLOR[q.level], dim: false }
}

const sessCols: Col[] = [
  { key: 'name', min: 6, max: 18 },
  { key: 'state', min: 5, max: 8 },
  { key: 'age', min: 3, max: 8 },
  { key: 'project', min: 6, max: 16 },
  { key: 'task', min: 10, max: 30, flex: true },
  { key: 'pid', min: 3, max: 8 },
  { key: 'elapsed', min: 5, max: 8 },
  { key: 'cpu', min: 3, max: 6 },
  { key: 'rss', min: 3, max: 7 },
  { key: 'agent', min: 5, max: 8 },
  { key: 'branch', min: 6, max: 14 },
]

const procCols: Col[] = [
  { key: 'cmd', min: 8, max: 40, flex: true },
  { key: 'pid', min: 3, max: 8 },
  { key: 'cpu', min: 3, max: 6 },
  { key: 'rss', min: 3, max: 7 },
  { key: 'agent', min: 5, max: 8 },
  { key: 'age', min: 3, max: 8 },
]

function sessCell(s: Sess, mark: string): Record<string, string> {
  return {
    name: mark + (s.name || s.sessionId || '?'),
    state: s.state,
    age: s.stale ? `[${s.age || 'stale'}]` : '',
    project: s.project,
    task: s.task,
    pid: s.pid === null ? '' : String(s.pid),
    elapsed: s.elapsed,
    cpu: s.cpu,
    rss: s.rss,
    agent: s.agent === 'other' ? '' : s.agent,
    branch: s.branch,
  }
}

// A masked command line without its `<arg>` placeholders: `codex <arg> <arg>` reads `codex`. Only
// removes text (a word the collector hid stays hidden); the program word is always kept.
export function tidyCmd(cmd: string): string {
  const words = cmd.split(' ')
  const first = words[0] ?? ''
  return [first, ...words.slice(1).filter(w => w !== '<arg>')].join(' ')
}

// What kind of process a row is, in a word. The collector labels only claude, codex and gemini;
// everything else arrives as `other`, which says nothing, so the label comes from the program.
const SHELLS = new Set(['sh', 'bash', 'zsh', 'fish', 'dash', 'ash', 'ksh'])
export function kindLabel(c: Child): string {
  if (c.agent === 'codex' || c.agent === 'gemini') return c.agent
  const exe = exeName(c.cmd).toLowerCase()
  if (exe === 'node' || exe === 'nodejs' || exe === 'bun' || exe === 'deno') return 'node'
  if (/^python[0-9.]*$/.test(exe)) return 'python'
  if (SHELLS.has(exe)) return 'shell'
  return 'helper'
}

function procCell(c: Child): Record<string, string> {
  return {
    cmd: tidyCmd(c.cmd) || (c.agent === 'other' ? kindLabel(c) : c.agent),
    pid: c.pid === null ? '' : String(c.pid),
    cpu: c.cpu,
    rss: c.rss,
    agent: kindLabel(c),
    age: c.stale ? `[${c.age || 'stale'}]` : '',
  }
}

// The first word of a command, without its directory: `python` for `/usr/bin/python x.py`.
function exeName(cmd: string): string {
  const first = cmd.split(' ')[0] ?? ''
  return first.slice(first.lastIndexOf('/') + 1) || 'process'
}

const lineCols: Col[] = [
  { key: 'name', min: 6, max: 24 },
  { key: 'flag', min: 4, max: 18 },
  { key: 'state', min: 5, max: 8 },
  { key: 'task', min: 10, max: 30, flex: true },
  { key: 'elapsed', min: 3, max: 8 },
  { key: 'model', min: 8, max: 18 },
  { key: 'tokens', min: 8, max: 17 },
  { key: 'cpu', min: 5, max: 9 },
  { key: 'rss', min: 3, max: 7 },
  { key: 'helpers', min: 9, max: 12 },
]

function lineCell(s: Sess, mark: string): Record<string, string> {
  return {
    name: mark + (s.label || s.name || s.sessionId || '?'),
    flag: s.issue ? `! ${s.issue}` : '',
    state: s.state || 'unknown',
    task: s.task,
    elapsed: s.elapsed,
    cpu: s.cpuTotal ? `cpu ${s.cpuTotal}` : '',
    rss: s.rssTotal,
    helpers: s.helperText,
    model: s.model,
    tokens: s.tokens,
  }
}

function issueLine(c: Child, w: number): Line {
  const pid = c.pid === null ? '' : `  pid ${c.pid}`
  const text = `      ${exeName(c.cmd)}${pid}  ${c.cpu}  ${c.rss}  <- ${c.reason}`
  return { text: fit(text, w), color: 'error', dim: c.stale }
}

// The project list entry holding the own chat, or null. findOwn also reads the session index, so
// a chat past the display cap still finds its project: by its pid in a project's list, else by
// the project name the index row carries.
function ownProject(views: Views, ownId: string | null): Project | null {
  const projects = views.projects
  if (projects === null) return null
  const own = findOwn(views, ownId)
  if (!own) return null
  return (
    (own.pid !== null ? projects.find(p => p.pids.includes(own.pid as number)) : undefined) ??
    (own.project !== '' ? projects.find(p => p.name === own.project) : undefined) ??
    null
  )
}

// The key of the project that starts open: the one holding the own session (found by the session
// id, then its pid in a project's list). Without a match (the id is not in `sessions`, or the file
// has no project lists) the project with the most busy sessions, the first one on a tie.
export function defaultProject(views: Views, ownId: string | null): string | null {
  const projects = views.projects
  if (projects === null || projects.length === 0) return null
  const keyOf = (p: Project) => p.key || p.name
  const home = ownProject(views, ownId)
  if (home) return keyOf(home)
  let best = projects[0]
  for (const p of projects) if (best && p.busy > best.busy) best = p
  return best ? keyOf(best) : null
}

type Entry = {
  lines: Line[]
  keep: boolean
  isSession: boolean
  own: boolean
  project: number
  attached?: true
}

// The one-line project header: the name and MAIN summary, then a count per block that has rows
// (`| other AI: ollama 1 busy | CI: 2 jobs running`). Same text as view.project_header.
export function projectHeader(p: Project): string {
  const parts = [`${p.name}  ${p.summary}${p.issue ? '  !' : ''}`]
  if (p.otherAiSummary !== '') parts.push(`other AI: ${p.otherAiSummary}`)
  if (p.ciSummary !== '') parts.push(`CI: ${p.ciSummary}`)
  return parts.join('  |  ')
}

// A labeled block of attached rows; no rows draws nothing, not even the label.
function attachedLines(label: string, rows: Attached[], hidden: number, w: number): Line[] {
  if (rows.length === 0) return []
  const out: Line[] = [{ text: fit(`  ${label}`, w), bold: true, dim: true }]
  for (const r of rows) {
    const text = `    ${r.kind}  ${r.text}${r.state !== '' ? '  ' + r.state : ''}`
    out.push({ text: fit(text, w), dim: r.stale, color: r.state === 'busy' ? STATE_COLOR.busy : undefined })
  }
  if (hidden > 0) out.push({ text: fit(`    +${hidden} more`, w), dim: true })
  return out
}

// Sessions grouped by project: a header (a Button), one line per session, and child lines only
// for a flagged session, or every child once the person expanded the project. When the lines
// do not fit `room`, plain session lines are dropped from the end first; project headers, the
// own session and flagged sessions are kept, and a `+N more sessions` line says how many.
function projectBody(views: Views, projects: Project[], ownId: string | null, w: number,
  isOpen: (key: string) => boolean, focusKey: string | null, room: number, tail: number): Line[] {
  const byPid = new Map<number, Sess>()
  for (const s of views.sessions) if (s.pid !== null) byPid.set(s.pid, s)
  const listed = projects.flatMap(p => p.pids.map(pid => byPid.get(pid)).filter((s): s is Sess => !!s))
  const flagAny = listed.some(s => s.issue !== '')
  const codexAny = listed.some(s => s.model !== '' || s.tokens !== '')
  const defs = lineCols.filter(c => (flagAny || c.key !== 'flag') && (codexAny || (c.key !== 'model' && c.key !== 'tokens')))
  const avail = Math.max(1, w - 2)
  const sc = pickColumns(defs, listed.map(s => lineCell(s, '')), avail)
  const pc = pickColumns(procCols, listed.flatMap(s => s.children).map(procCell), Math.max(1, w - 4))

  const entries: Entry[] = []
  const mine = ownProject(views, ownId)
  for (const [pi, p] of projects.entries()) {
    const members = p.pids.map(pid => byPid.get(pid)).filter((s): s is Sess => !!s)
    const open = isOpen(p.key || p.name)
    const glyph = open ? '▾' : '▸'
    const head = `${glyph} ${p === mine ? OWN_MARK + ' ' : ''}${projectHeader(p)}`
    entries.push({
      lines: [{
        text: fit(head, w),
        bold: true,
        color: p.issue ? 'error' : undefined,
        press: p.key || p.name,
        open,
        ...((p.key || p.name) === focusKey ? { focus: true as const } : {}),
      }],
      keep: true,
      isSession: false,
      own: false,
      project: pi,
    })
    // MAIN is labeled only when another block follows; alone it needs no label and no indent.
    const labeled = open && (p.otherAi.length > 0 || p.ci.length > 0)
    if (labeled && members.length > 0) {
      entries.push({
        lines: [{ text: fit(`  MAIN${p.main !== '' ? ' ' + p.main : ''}`, w), bold: true, dim: true }],
        keep: true, isSession: false, own: false, project: pi,
      })
    }
    for (const s of members) {
      const isOwn = ownId !== null && s.sessionId === ownId
      const out: Line[] = [{
        text: fit((labeled ? (isOwn ? '  > ' : '    ') : (isOwn ? '> ' : '  ')) + render(sc, lineCell(s, '')), w),
        color: isOwn ? 'claude' : s.issue ? 'error' : STATE_COLOR[s.state],
        bold: isOwn,
        dim: s.stale,
      }]
      const kidIndent = labeled ? '      ' : '    '
      const kids = (open ? s.children : s.issueChildren).filter(c => !c.otherAi)
      for (const c of kids) {
        out.push(c.reason !== ''
          ? issueLine(c, w)
          : { text: fit(kidIndent + render(pc, procCell(c)), w), dim: c.stale || s.stale })
      }
      if (open && s.childrenHidden > 0) out.push({ text: fit(`${kidIndent}+${s.childrenHidden} more`, w), dim: true })
      if (open && s.collapsed > 0) {
        const names = s.collapsedNames.length > 0 ? ` (${s.collapsedNames.join(', ')})` : ''
        out.push({ text: fit(`${kidIndent}+${s.collapsed} helpers${names}`, w), dim: true })
      }
      entries.push({ lines: out, keep: isOwn || s.issue !== '', isSession: true, own: isOwn, project: pi })
    }
    if (open) {
      for (const lines of [
        attachedLines('OTHER AI', p.otherAi, p.otherAiHidden, w),
        attachedLines('CI', p.ci, p.ciHidden, w),
      ]) {
        if (lines.length > 0) entries.push({ lines, keep: false, isSession: false, own: false, project: pi, attached: true })
      }
    }
  }
  let total = entries.reduce((n, e) => n + e.lines.length, 0)
  let dropped = 0
  let droppedAttached = 0
  const over = () => total + tail + (dropped > 0 ? 1 : 0) + (droppedAttached > 0 ? 1 : 0) > room
  // From the end, one rule at a time, until it fits: plain sessions, then the child lines of
  // flagged sessions, then flagged sessions (never the own one), then project headers left empty.
  const pass = (fn: (e: Entry) => boolean) => {
    for (let i = entries.length - 1; i >= 0 && over(); i--) {
      const e = entries[i]
      if (e && e.lines.length > 0) fn(e)
    }
  }
  pass(e => {
    if (e.attached !== true) return false
    total -= e.lines.length
    droppedAttached += 1
    e.lines = []
    return true
  })
  pass(e => {
    if (!e.isSession || e.keep) return false
    total -= e.lines.length
    dropped += 1
    e.lines = []
    return true
  })
  pass(e => {
    if (!e.isSession || e.own || e.lines.length < 2) return false
    total -= e.lines.length - 1
    e.lines = e.lines.slice(0, 1)
    return true
  })
  pass(e => {
    if (!e.isSession || e.own) return false
    total -= e.lines.length
    dropped += 1
    e.lines = []
    return true
  })
  pass(e => {
    if (e.isSession || entries.some(o => o.isSession && o.project === e.project && o.lines.length > 0)) return false
    total -= e.lines.length
    e.lines = []
    return true
  })
  const out = entries.flatMap(e => e.lines)
  // Rows the pane dropped can be revealed (the all Button); sessions the collector left out of the
  // file cannot, so they stay a plain dim line.
  if (dropped > 0) out.push({ text: fit(`  +${dropped} more sessions`, w), all: true })
  if (droppedAttached > 0) out.push({ text: fit(`  +${droppedAttached} other AI or CI blocks`, w), all: true })
  if (views.sessionsHidden > 0) {
    out.push({ text: fit(`  +${views.sessionsHidden} more sessions not in the file`, w), dim: true })
  }
  return out
}

// The heading of an unattached group. The collector names the leftovers `other` (or leaves the
// name empty); those are processes no chat owns, so the heading says that instead.
export function groupHeading(g: Group): string {
  const name = g.name.trim()
  return name === '' || name.toLowerCase() === 'other' ? 'UNATTACHED' : name
}

// Unattached groups: their sessions and loose processes, with the issue marker on a process
// that is over a limit.
function groupLines(groups: Group[], w: number): Line[] {
  const sc = pickColumns(sessCols, groups.flatMap(g => g.sessions).map(s => sessCell(s, '')), Math.max(1, w - 2))
  const pc = pickColumns(procCols, groups.flatMap(g => g.procs).map(procCell), Math.max(1, w - 4))
  const out: Line[] = []
  for (const g of groups) {
    out.push({ text: fit(groupHeading(g), w), bold: true })
    for (const s of g.sessions) {
      out.push({ text: fit('  ' + render(sc, sessCell(s, '')), w), color: STATE_COLOR[s.state], dim: s.stale })
    }
    for (const c of g.procs) {
      out.push(c.reason !== ''
        ? { ...issueLine(c, w), text: fit('  ' + render(pc, procCell(c)) + `  ! ${c.reason}`, w) }
        : { text: fit('  ' + render(pc, procCell(c)), w), dim: c.stale })
    }
    if (g.hidden > 0) out.push({ text: fit(`  +${g.hidden} more`, w), dim: true })
  }
  return out
}

function bodyLines(views: Views, ownId: string | null, w: number,
  isOpen: (key: string) => boolean = () => false, focusKey: string | null = null,
  room = Number.MAX_SAFE_INTEGER): Line[] {
  const groups: Group[] = views.unattached.filter(g => g.procs.length + g.sessions.length > 0)
  if (views.projects !== null && views.projects.length > 0) {
    const tail = groups.reduce((n, g) => n + 1 + g.sessions.length + g.procs.length + (g.hidden > 0 ? 1 : 0), 0)
    const head: Line[] = [
      { text: fit('SESSIONS', w), bold: true },
      { text: fit(KEY_HINT, w), dim: true },
    ]
    return [...head, ...projectBody(views, views.projects, ownId, w, isOpen, focusKey, room - head.length, tail),
      ...groupLines(groups, w)]
  }
  const all: Sess[] = [...views.sessions]
  const own = ownId ? all.findIndex(s => s.sessionId === ownId) : -1
  if (own > 0) all.unshift(...all.splice(own, 1))

  const sessRows = [...all, ...groups.flatMap(g => g.sessions)]
  const avail = Math.max(1, w - 2)
  const sc = pickColumns(sessCols, sessRows.map(s => sessCell(s, '')), avail)
  const allProcs = [...all.flatMap(s => s.children), ...groups.flatMap(g => g.procs)]
  const pc = pickColumns(procCols, allProcs.map(procCell), Math.max(1, w - 4))

  const out: Line[] = []
  const session = (s: Sess) => {
    const isOwn = ownId !== null && s.sessionId === ownId
    const mark = isOwn ? '> ' : '  '
    out.push({
      text: fit(mark + render(sc, sessCell(s, '')), w),
      color: isOwn ? 'claude' : STATE_COLOR[s.state],
      bold: isOwn,
      dim: s.stale,
    })
    for (const c of s.children) {
      out.push({ text: fit('    ' + render(pc, procCell(c)), w), dim: c.stale || s.stale })
    }
    if (s.childrenHidden > 0) {
      out.push({ text: fit(`    +${s.childrenHidden} more`, w), dim: true })
    }
    if (s.collapsed > 0) {
      const names = s.collapsedNames.length > 0 ? ` (${s.collapsedNames.join(', ')})` : ''
      out.push({ text: fit(`    +${s.collapsed} helpers${names}`, w), dim: true })
    }
  }
  if (all.length > 0) out.push({ text: fit('SESSIONS', w), bold: true })
  for (const s of all) session(s)
  if (views.sessionsHidden > 0) {
    out.push({ text: fit(`  +${views.sessionsHidden} more sessions`, w), dim: true })
  }
  for (const g of groups) {
    out.push({ text: fit(groupHeading(g), w), bold: true })
    for (const s of g.sessions) session(s)
    for (const c of g.procs) {
      out.push({ text: fit('  ' + render(pc, procCell(c)), w), dim: c.stale })
    }
    if (g.hidden > 0) out.push({ text: fit(`  +${g.hidden} more`, w), dim: true })
  }
  return out
}

function extraLines(views: Views, w: number): Line[] {
  const out: Line[] = []
  for (const l of views.llms) {
    const head = [
      l.label && l.name ? `LLM ${l.name}` : 'LLM',
      l.stale && l.age ? `last good ${l.age}` : '',
      l.queue === null ? '' : `queue ${l.queue}`,
      `in-flight ${l.inflight}`,
      l.gpu ? `gpu ${l.gpu}` : '',
    ]
      .filter(Boolean)
      .join(' | ')
    out.push({ text: fit(head, w), bold: true, dim: l.stale })
    for (const m of l.models.slice(0, 3)) {
      const t = [m.name, m.vram, m.context ? `ctx ${m.context}` : '', m.expires ? `exp ${m.expires}` : '']
      out.push({ text: fit('  ' + t.filter(Boolean).join(' '), w), dim: l.stale })
    }
  }
  if (views.runners.length > 0) {
    out.push({ text: fit('RUNNERS', w), bold: true })
    for (const r of views.runners.slice(0, 4)) {
      // A job already under a project's CI block is not repeated here, only pointed at.
      const t = (r.project !== ''
        ? [r.name, r.state, `job under ${r.project} CI`, r.elapsed]
        : [r.name, r.state, r.repo, r.step, r.elapsed]
      ).filter(Boolean).join(' ')
      out.push({ text: fit('  ' + t, w), dim: r.stale })
    }
  }
  return out
}

// The AI quota rows. They sit in the head, right under the context row.
function quotaLines(views: Views, w: number, stale: boolean): Line[] {
  return views.quotaRows.map(q => {
    const style = quotaStyle(q)
    return { text: fit('QUOTA ' + q.text, w), ...style, ...(stale ? { dim: true } : {}) }
  })
}

function ageText(s: number): string {
  return `${Math.max(0, Math.round(s))}s`
}

export function buildLines(shown: Shown, w: number, budget: number): Line[] {
  const { views, ownId } = shown
  const rowsMax = shown.showAll === true ? Number.MAX_SAFE_INTEGER : budget
  const head: Line[] = []
  const found = views ? findOwn(views, ownId) : null
  // Which chat this pane belongs to comes first, so a person with many tabs sees it at once.
  if (found && views) {
    const home = ownProject(views, ownId)
    head.push({ text: fit(`THIS CHAT: ${found.project || home?.name || '?'}`, w), bold: true, color: headerColor(found.agent) })
  }
  if (shown.recap) head.push({ text: fit(`recap: ${shown.recap}`, w), dim: true })
  if (shown.context) head.push({ text: fit(shown.context.text, w), color: shown.context.color })
  const sinceGood =
    shown.goodAtMs === null ? 0 : Math.max(0, (shown.nowMs - shown.goodAtMs) / 1000)
  const genAge = views && views.generated !== null ? shown.nowMs / 1000 - views.generated : null
  const collectorDown =
    views !== null && (views.status === 'no-collector' || (genAge !== null && genAge > STALE_AFTER_S))
  if (views) head.push(...quotaLines(views, w, collectorDown))

  if (found) {
    const pid = found.pid === null ? '?' : String(found.pid)
    const text = `you are here: ${found.name || '?'} | ${found.project || '?'} | ${found.task || '?'} | pid ${pid} | ${found.state || '?'}`
    head.push({ text: fit(text, w), bold: true, color: headerColor(found.agent) })
  } else {
    const note =
      views && views.indexTruncated ? ` (index truncated, ${views.indexHidden} hidden)` : ''
    head.push({ text: fit('unknown session' + note, w), bold: true, dim: true })
  }

  if (!views) {
    head.push({ text: fit('collector not running', w), color: 'warning' })
    if (shown.note) head.push({ text: fit(shown.note, w), dim: true })
    return head.slice(0, rowsMax)
  }

  // the down hint goes first, so a cut keeps it, and stays beside the collector warning
  if (views.hint !== '') head.push({ text: fit(views.hint, w), color: 'warning', dim: collectorDown })
  if (collectorDown) {
    const last =
      views.status === 'no-collector' || genAge === null
        ? ''
        : ` (last update ${ageText(genAge)} ago)`
    head.push({ text: fit(`collector not running${last}`, w), color: 'warning' })
  }
  if (shown.note) {
    head.push({
      text: fit(`${shown.note} (data ${ageText(sinceGood)} old)`, w),
      color: 'warning',
    })
  }

  // NEEDS ATTENTION: read-only, first after the warnings above; omitted when empty
  if (views.attention.length > 0) {
    head.push({ text: fit('NEEDS ATTENTION', w), bold: true, color: 'warning', dim: collectorDown })
    for (const a of views.attention) {
      head.push({ text: fit('  ' + a.text, w), color: a.crit ? 'error' : 'warning', dim: collectorDown })
    }
    if (views.attentionHidden > 0) head.push({ text: fit(`  +${views.attentionHidden} more`, w), dim: true })
  }

  const h = views.health.map(s => `${s.name} ${s.status}${s.age ? ' ' + s.age : ''}`)
  if (h.length > 0) head.push({ text: fit(h.join(' | '), w), dim: collectorDown })
  if (views.host.length > 0) head.push({ text: fit(views.host.join(' '), w), dim: collectorDown })

  const stale = collectorDown
  const room = rowsMax - head.length
  const home = views.projects === null ? null : defaultProject(views, ownId)
  const isOpen = (key: string) =>
    shown.collapsed?.has(key) === true ? false : shown.expanded?.has(key) === true || key === home
  const body = bodyLines(views, ownId, w, isOpen, home, room).map(l =>
    stale ? { ...l, dim: true } : l,
  )
  let lines: Line[]
  if (body.length <= room) {
    lines = [...head, ...body]
    const extra = extraLines(views, w).map(l => (stale ? { ...l, dim: true } : l))
    const left = rowsMax - lines.length
    if (left >= 2) {
      const take = extra.slice(0, left)
      lines.push(...take)
    }
  } else {
    const keep = Math.max(0, room - 1)
    const hidden = body.length - keep
    lines = [...head, ...body.slice(0, keep), { text: fit(`+${hidden} more`, w), all: true }]
  }
  lines = lines.slice(0, Math.max(1, rowsMax))
  if (shown.showAll === true) lines.push({ text: fit('show fewer rows', w), all: true })
  return lines
}
