// Parsing and sanitizing of views.json (schema 2). Pure functions: no engine calls.
// The file is written by the collector, which already sanitizes, but nothing here
// trusts it: shapes are checked, rows that are malformed are dropped, strings are
// stripped of control characters and escape sequences and capped.

export const SCHEMAS: readonly number[] = [2, 3]
export const MAX_BYTES = 2 * 1024 * 1024
export const MAX_SESSIONS = 200
export const MAX_CHILDREN = 256
export const MAX_INDEX = 2000
export const MAX_GROUPS = 50
export const MAX_LIST = 100
export const MAX_HELPER_NAMES = 3
export const MAX_ISSUE_CHILDREN = 8
export const MAX_PROJECTS = 200
export const MAX_ATTACHED = 16

const CAP = 160

// The pane's one text scrub (same rules as sanitize_text in the collector). String sequences
// (OSC, DCS, SOS, PM, APC; 7-bit and 8-bit; ended by BEL or ST, or running to the end), CSI, and
// any other ESC pair. Each removed run becomes a space, so the text on both sides cannot join
// into something that looks legitimate.
const STRING_SEQ = /(?:\u001b[\]PX^_]|[\u0090\u0098\u009d\u009e\u009f])[\s\S]*?(?:\u0007|\u001b\\|\u009c|$)/g
const CSI = /(?:\u001b\[|\u009b)[0-?]*[ -/]*[@-~]?/g
const ESC_PAIR = /\u001b[\s\S]?/g
// Everything that is not printable: controls (C0, DEL, C1), format characters (bidi, zero
// width, soft hyphen, tags), lone surrogates, private use, unassigned, every space and
// separator (a plain space comes back), and characters that draw nothing (fillers, variation
// selectors). Built from a string so no raw separator character sits in the source.
const UNPRINTABLE = new RegExp(
  '[\\p{Cc}\\p{Cf}\\p{Cs}\\p{Co}\\p{Cn}\\p{Z}' +
    '\\u034f\\u115f\\u1160\\u17b4\\u17b5\\u180b-\\u180f\\u3164\\ufe00-\\ufe0f\\uffa0\\ufff0-\\ufff8' +
    '\\u{e0000}-\\u{e0fff}]',
  'gu',
)

// Combining marks (Mn, Mc, Me), the same policy as the collector's sanitize_text: a mark with no
// base (at the start, or after a space) is dropped, and at most two stay per base character.
// Accents and non-Latin scripts keep working. Both patterns are flat (no nested quantifier), so
// there is nothing to backtrack, and the input was cut to cap * 4 before they run.
const ORPHAN_MARKS = /^\p{M}+|(?<= )\p{M}+/gu
const MARK_RUN = /(\p{M}{2})\p{M}+/gu

export function clean(value: unknown, cap: number = CAP): string {
  if (typeof value !== 'string') return ''
  const stripped = value
    .slice(0, cap * 4)
    .replace(STRING_SEQ, ' ')
    .replace(CSI, ' ')
    .replace(ESC_PAIR, ' ')
    .replace(UNPRINTABLE, ' ')
    .normalize('NFC')
    .replace(ORPHAN_MARKS, '')
    .replace(MARK_RUN, '$1')
    .replace(/ {2,}/g, ' ')
    .trim()
  return byCodePoint(stripped, cap)
}

// Cut to `cap` code points, as the collector does, so an astral character is never split into a
// lone surrogate. One pass over text that is already bounded (cap * 4 units). Every surrogate in
// `stripped` is half of a valid pair (lone ones were replaced above), so a cut between code points
// cannot leave one.
function byCodePoint(text: string, cap: number): string {
  if (text.length <= cap) return text
  let end = 0
  for (let n = 0; n < cap && end < text.length; n++) {
    const c = text.charCodeAt(end)
    end += c >= 0xd800 && c <= 0xdbff && end + 1 < text.length ? 2 : 1
  }
  return text.slice(0, end)
}

export function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

export function pidOf(value: unknown): number | null {
  const n = num(value)
  return n !== null && Number.isInteger(n) && n >= 0 ? n : null
}

function obj(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}

function rows(value: unknown, max: number): Record<string, unknown>[] {
  if (!Array.isArray(value)) return []
  const out: Record<string, unknown>[] = []
  for (const item of value.slice(0, max)) {
    const o = obj(item)
    if (o) out.push(o)
  }
  return out
}

export type Child = {
  pid: number | null
  agent: string
  cmd: string
  cpu: string
  rss: string
  stale: boolean
  age: string
  sessionId: string
  // Why the collector flagged this process (over a cpu or memory limit); '' when it is healthy.
  reason: string
  // Another AI's process (codex, gemini) owned by a session: drawn in its project's OTHER AI block.
  otherAi: boolean
}

export type Sess = {
  sessionId: string
  name: string
  address: string
  pid: number | null
  agent: string
  project: string
  task: string
  state: string
  branch: string
  elapsed: string
  cpu: string
  rss: string
  stale: boolean
  age: string
  children: Child[]
  childrenHidden: number
  // Boring helper processes the collector folded into one summary (absent in older files).
  collapsed: number
  collapsedNames: string[]
  // Collapsed Sessions block fields (absent in older files, then '' and []).
  label: string
  cpuTotal: string
  rssTotal: string
  issue: string
  issueChildren: Child[]
  helperText: string
  // Codex rollout facts (absent in older files, then ''): `gpt-5 high`, `1.3M tok ctx 21%`.
  model: string
  tokens: string
}

// A row of a project's OTHER AI or CI block: kind is the source (ollama, codex, gemini, copilot,
// runner).
export type Attached = { kind: string; text: string; state: string; stale: boolean }

// One project's sessions, in display order, written by the collector (view.project groups).
export type Project = {
  name: string
  key: string // stable id from the collector; '' in files that predate it
  summary: string
  total: number
  issue: boolean
  busy: number
  pids: number[]
  hidden: number
  // The own session's AI (MAIN block label); '' in files that predate the blocks.
  main: string
  // OTHER AI and CI blocks: capped rows, a one-line count, rows past the cap. Empty = no block.
  otherAi: Attached[]
  otherAiSummary: string
  otherAiHidden: number
  ci: Attached[]
  ciSummary: string
  ciHidden: number
}

export type Group = { name: string; procs: Child[]; sessions: Sess[]; hidden: number }
export type Source = { name: string; status: string; age: string }
export type IndexRow = {
  sessionId: string
  name: string
  pid: number | null
  project: string
  state: string
}
export type Model = { name: string; vram: string; context: string; expires: string }
export type Llm = {
  name: string
  label: boolean
  models: Model[]
  queue: number | null
  inflight: number
  gpu: string
  stale: boolean
  age: string
}
export type Runner = {
  name: string
  state: string
  repo: string
  step: string
  elapsed: string
  stale: boolean
  // Name of the project whose CI block lists this runner's job; '' when it is in none.
  project: string
}

// Quota level written by the collector (view.quota_level): absent when the percent is unknown.
export type QuotaLevel = 'ok' | 'warn' | 'crit'
export type QuotaRow = { text: string; level: QuotaLevel | null; stale: boolean }

const LEVEL_RANK: Record<QuotaLevel, number> = { ok: 0, warn: 1, crit: 2 }

// Only the three known words count; any other value (a hostile file) is an unknown level.
export function levelOf(value: unknown): QuotaLevel | null {
  return value === 'ok' || value === 'warn' || value === 'crit' ? value : null
}

// The worst level over the row's windows; the row's own level when it lists none.
function rowLevel(q: Record<string, unknown>): QuotaLevel | null {
  const levels = rows(q.windows, MAX_LIST).flatMap(w => {
    const l = levelOf(w.level)
    return l ? [l] : []
  })
  if (levels.length === 0) return levelOf(q.level)
  return levels.reduce((a, b) => (LEVEL_RANK[b] > LEVEL_RANK[a] ? b : a))
}

// One NEEDS ATTENTION line from the collector's views (additive keys; older files carry none).
export type AttentionRow = { crit: boolean; text: string }

export type Views = {
  generated: number | null
  status: string
  hint: string // the down hint built in the collector's views; '' when no source is down
  health: Source[]
  host: string[]
  sessions: Sess[]
  sessionsHidden: number
  // null when the file predates project groups: the pane then draws the flat list as before.
  projects: Project[] | null
  unattached: Group[]
  llm: Llm | null // the first server (the field older files carry alone)
  llms: Llm[]
  runners: Runner[]
  quota: string[]
  quotaRows: QuotaRow[]
  attention: AttentionRow[]
  attentionHidden: number
  index: IndexRow[]
  indexTruncated: boolean
  indexHidden: number
}

const MAX_LLMS = 8

function llmOf(o: Record<string, unknown>): Llm {
  return {
    name: clean(o.name, 32),
    label: o.label === true,
    models: rows(o.models, MAX_LIST).map(m => ({
      name: clean(m.name, 40),
      vram: clean(m.vram, 12),
      context: clean(m.context, 12),
      expires: clean(m.expires, 12),
    })),
    queue: num(o.queue),
    inflight: Array.isArray(o.inflight) ? o.inflight.length : 0,
    gpu: clean(o.gpu, 16),
    stale: o.stale === true,
    age: clean(o.age, 12),
  }
}

function child(o: Record<string, unknown>): Child {
  return {
    pid: pidOf(o.pid),
    agent: clean(o.agent, 24),
    cmd: clean(o.cmd, 120),
    cpu: clean(o.cpu, 12),
    rss: clean(o.rss, 12),
    stale: o.stale === true,
    age: clean(o.age, 12),
    sessionId: clean(o.session_id, 80),
    reason: clean(o.reason, 40),
    otherAi: o.other_ai === true,
  }
}

function attached(o: Record<string, unknown>): Attached {
  return {
    kind: clean(o.kind, 16),
    text: clean(o.text, 160),
    state: clean(o.state, 24),
    stale: o.stale === true,
  }
}

function sess(o: Record<string, unknown>): Sess {
  return {
    sessionId: clean(o.session_id, 80),
    name: clean(o.name, 60),
    address: clean(o.address, 80),
    pid: pidOf(o.pid),
    agent: clean(o.agent, 24),
    project: clean(o.project, 60),
    task: clean(o.task, 120),
    state: clean(o.state, 24),
    branch: clean(o.branch, 60),
    elapsed: clean(o.elapsed, 16),
    cpu: clean(o.cpu, 12),
    rss: clean(o.rss, 12),
    stale: o.stale === true,
    age: clean(o.age, 12),
    children: rows(o.children, MAX_CHILDREN).map(child),
    childrenHidden: Math.max(0, Math.floor(num(o.children_hidden) ?? 0)),
    collapsed: Math.max(0, Math.floor(num(o.collapsed) ?? 0)),
    collapsedNames: Array.isArray(o.collapsed_names)
      ? o.collapsed_names
          .slice(0, MAX_HELPER_NAMES)
          .map(n => clean(n, 40))
          .filter(n => n !== '')
      : [],
    label: clean(o.label, 80),
    cpuTotal: clean(o.cpu_total, 12),
    rssTotal: clean(o.rss_total, 12),
    issue: clean(o.issue, 80),
    issueChildren: rows(o.issue_children, MAX_ISSUE_CHILDREN).map(child),
    helperText: clean(o.helper_text, 24),
    model: clean(o.model, 48),
    tokens: clean(o.tokens, 24),
  }
}

function projectOf(o: Record<string, unknown>): Project {
  return {
    name: clean(o.name, 60),
    key: clean(o.key, 32),
    summary: clean(o.summary, 100),
    total: Math.max(0, Math.floor(num(o.total) ?? 0)),
    issue: o.issue === true,
    busy: Math.max(0, Math.floor(num(o.busy) ?? 0)),
    pids: Array.isArray(o.pids)
      ? o.pids
          .slice(0, MAX_SESSIONS)
          .map(pidOf)
          .filter((p): p is number => p !== null)
      : [],
    hidden: Math.max(0, Math.floor(num(o.hidden) ?? 0)),
    main: clean(o.main, 24),
    otherAi: rows(o.other_ai, MAX_ATTACHED).map(attached),
    otherAiSummary: clean(o.other_ai_summary, 100),
    otherAiHidden: Math.max(0, Math.floor(num(o.other_ai_hidden) ?? 0)),
    ci: rows(o.ci, MAX_ATTACHED).map(attached),
    ciSummary: clean(o.ci_summary, 60),
    ciHidden: Math.max(0, Math.floor(num(o.ci_hidden) ?? 0)),
  }
}

export type ParseResult =
  | { ok: true; views: Views }
  | { ok: false; kind: 'parse' | 'shape' | 'schema'; schema: string }

export function parseViews(text: string): ParseResult {
  let doc: unknown
  try {
    doc = JSON.parse(text)
  } catch {
    return { ok: false, kind: 'parse', schema: '' }
  }
  const top = obj(doc)
  if (!top) return { ok: false, kind: 'shape', schema: '' }
  if (typeof top.schema !== 'number' || !SCHEMAS.includes(top.schema)) {
    const raw = typeof top.schema === 'number' ? String(top.schema) : '?'
    return { ok: false, kind: 'schema', schema: clean(raw, 12) }
  }
  const host = obj(top.host)
  // Newer files carry every server in `llms`; an older file has only `llm` (one server).
  const llmRows = Array.isArray(top.llms) ? rows(top.llms, MAX_LLMS) : [obj(top.llm)]
  const llms: Llm[] = llmRows.flatMap(o => (o ? [llmOf(o)] : []))
  const views: Views = {
    generated: num(top.generated),
    status: clean(top.status, 16),
    hint: clean(top.hint, 100),
    health: rows(top.health, MAX_LIST).map(o => ({
      name: clean(o.name, 24),
      status: clean(o.status, 16),
      age: clean(o.age, 12),
    })),
    host: host
      ? (['load', 'cpu', 'mem', 'gpu'] as const)
          .map(k => [k, clean(host[k], 24)] as const)
          .filter(([, v]) => v !== '')
          .map(([k, v]) => `${k} ${v}`)
      : [],
    sessions: rows(top.sessions, MAX_SESSIONS).map(sess),
    sessionsHidden: Math.max(0, Math.floor(num(top.sessions_hidden) ?? 0)),
    projects: Array.isArray(top.projects) ? rows(top.projects, MAX_PROJECTS).map(projectOf) : null,
    unattached: rows(top.unattached, MAX_GROUPS).map(g => ({
      name: clean(g.name, 40),
      procs: rows(g.procs, MAX_CHILDREN).map(child),
      sessions: rows(g.sessions, MAX_SESSIONS).map(sess),
      hidden: Math.max(0, Math.floor(num(g.hidden) ?? 0)),
    })),
    llm: llms[0] ?? null,
    llms,
    runners: rows(top.runners, MAX_LIST).map(r => ({
      name: clean(r.name, 32),
      state: clean(r.state, 16),
      repo: clean(r.repo, 48),
      step: clean(r.step, 48),
      elapsed: clean(r.elapsed, 12),
      stale: r.stale === true,
      project: clean(r.project, 48),
    })),
    quota: rows(top.quota, MAX_LIST)
      .map(q => `${clean(q.name, 24)} ${clean(q.text, 60)}`.trim())
      .filter(s => s !== ''),
    quotaRows: rows(top.quota, MAX_LIST)
      .map(q => ({
        text: `${clean(q.name, 24)} ${clean(q.text, 60)}`.trim(),
        level: rowLevel(q),
        stale: q.stale === true,
      }))
      .filter(r => r.text !== ''),
    attention: rows(top.attention, 32)
      .map(a => ({ crit: a.severity === 'crit', text: clean(a.text, 160) }))
      .filter(a => a.text !== ''),
    attentionHidden: Math.max(0, Math.floor(num(top.attention_hidden) ?? 0)),
    indexTruncated: top.session_index_truncated === true,
    indexHidden: Math.max(
      0,
      Math.floor(num(top.index_hidden) ?? 0) ||
        Math.floor((num(top.session_index_count) ?? 0) - rows(top.session_index, MAX_INDEX).length),
    ),
    index: rows(top.session_index, MAX_INDEX).map(r => ({
      sessionId: clean(r.session_id, 80),
      name: clean(r.name, 60),
      pid: pidOf(r.pid),
      project: clean(r.project, 60),
      state: clean(r.state, 24),
    })),
  }
  return { ok: true, views }
}

// The row of the session whose id is `id`: sessions first (children too, in case a
// row carries an id), the unattached groups, then the compact session index.
export type Found = {
  name: string
  project: string
  task: string
  pid: number | null
  state: string
  agent?: string
}

export function findOwn(views: Views, id: string | null): Found | null {
  if (!id) return null
  for (const s of views.sessions) {
    if (s.sessionId === id) return s
    for (const c of s.children) {
      if (c.sessionId === id) {
        return { name: c.cmd, project: s.project, task: '', pid: c.pid, state: '' }
      }
    }
  }
  for (const g of views.unattached) {
    for (const s of g.sessions) if (s.sessionId === id) return s
  }
  for (const r of views.index) {
    if (r.sessionId === id) return { ...r, task: '' }
  }
  return null
}
