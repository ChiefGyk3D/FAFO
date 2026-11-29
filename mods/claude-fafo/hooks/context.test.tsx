import { expect, mock, test } from 'claude-code/testing'
import type { Engine } from 'claude-code/testing'
import type { On } from 'claude-code'
import { CRIT_AT, WARN_AT, contextLine, contextRow, contextText, levelFor, tokens } from './context'
import { buildLines } from './layout'
import { parseViews } from './views'

const PLUGIN = 'fafo-pane'
const NOW_S = 1_000_000
const OWN = 'sid-own-0001'

const breakdown = (totalTokens: number, rawMaxTokens: number, extra: Record<string, unknown> = {}) => ({
  categories: [],
  totalTokens,
  maxTokens: rawMaxTokens,
  rawMaxTokens,
  autocompactSource: 'model-default',
  percentage: 0,
  gridRows: [],
  ...extra,
})

const usageOf = (b: unknown) => ({ startedAt: 0, rateLimits: [], context: { window: 1_000_000, breakdown: b } })

const doc = {
  schema: 2,
  generated: NOW_S,
  status: 'ok',
  age_s: 1,
  banner: null,
  message: '',
  health: [],
  host: { load: '1', cpu: '1%', mem: '1%', gpu: '' },
  sessions: [],
  sessions_hidden: 0,
  unattached: [],
  llm: { models: [], queue: 0, inflight: [], gpu: '', stale: false },
  runners: [],
  runners_hidden: 0,
  quota: [],
  session_index: [{ session_id: OWN, name: 'mine', pid: 7, project: 'proj-x', state: 'idle', address: OWN }],
}

type Usage = { value: unknown } | { deny: string }

async function boot($: Engine, on: On, usage: { current: Usage }, opts: { ownId?: string | null } = {}) {
  const clock = mock.clock(on, { now: NOW_S * 1000 })
  mock.env(on, { HOME: '/home/example', XDG_RUNTIME_DIR: '/run/user/1' })
  const ownId = opts.ownId === undefined ? OWN : opts.ownId
  const calls = { usage: 0, args: [] as unknown[], spawned: 0 }
  on('session.id', () => (ownId === null ? { deny: 'no id' } : { value: ownId }) as never)
  on('command.register', () => ({ value: { command: 'fafo' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.panes', () => ({ value: [{ id: 'fafo' }] }) as never)
  on('process.run', () => {
    calls.spawned += 1
    return { deny: 'no process here' }
  })
  on('fs.read', () => ({ value: JSON.stringify(doc) }))
  on('session.usage', (_, e) => {
    calls.usage += 1
    calls.args.push(e)
    return usage.current as never
  })
  on('turn.complete', (_, e) => ({ text: e.answer }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.settle()
  return { clock, calls }
}

async function rows($: Engine) {
  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'Pane',
    requestId: 'fafo',
    props: { title: 'FAFO', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} } as never,
    viewport: { columns: 84, rows: 44 },
  })
  const found = await ui.findAll({ type: 'Text' })
  await ui.unmount()
  // The identity and quota rows lead the head; these tests look at the rows after them.
  return found.map(f => f.text).filter(t => !/^(THIS CHAT: |QUOTA )/.test(t))
}

// pure helper

test('percent is used over the compaction window, rounded', () => {
  const r = contextRow(breakdown(124_000, 200_000))
  expect(r?.percent).toBe(62)
  expect(r?.used).toBe(124_000)
  expect(r?.window).toBe(200_000)
})

test('window is rawMaxTokens, which may be smaller than the model window', () => {
  expect(contextRow(breakdown(50_000, 100_000, { maxTokens: 1_000_000 }))?.percent).toBe(50)
})

test('three levels with the quota thresholds', () => {
  expect(WARN_AT).toBe(60)
  expect(CRIT_AT).toBe(85)
  expect(levelFor(0)).toBe('ok')
  expect(levelFor(59)).toBe('ok')
  expect(levelFor(60)).toBe('warn')
  expect(levelFor(84)).toBe('warn')
  expect(levelFor(85)).toBe('crit')
  expect(levelFor(130)).toBe('crit')
})

test('text: compact soon only at crit, never a clear hint', () => {
  const ok = contextText(contextRow(breakdown(124_000, 200_000))!)
  expect(ok).toBe('context 62% (124k of 200k)')
  const crit = contextText(contextRow(breakdown(180_000, 200_000))!)
  expect(crit).toBe('context 90% (180k of 200k) compact soon')
  for (const t of [ok, crit]) expect(t).not.toMatch(/clear/i)
  expect(contextText(contextRow(breakdown(70_000, 100_000))!)).not.toMatch(/compact/)
})

test('token formatting', () => {
  expect(tokens(900)).toBe('900')
  expect(tokens(124_400)).toBe('124k')
  expect(tokens(1_000_000)).toBe('1m')
  expect(tokens(1_500_000)).toBe('1.5m')
})

test('missing, zero, negative or non-numeric window gives no row', () => {
  expect(contextRow(undefined)).toBeNull()
  expect(contextRow(null)).toBeNull()
  expect(contextRow('x')).toBeNull()
  expect(contextRow({ totalTokens: 10 })).toBeNull()
  expect(contextRow(breakdown(10, 0, { maxTokens: 0 }))).toBeNull()
  expect(contextRow(breakdown(10, -5, { maxTokens: -5 }))).toBeNull()
  expect(contextRow(breakdown(10, Number.NaN, { maxTokens: Number.NaN }))).toBeNull()
  expect(contextRow(breakdown(10, Infinity, { maxTokens: Infinity }))).toBeNull()
})

test('NaN, negative or missing used tokens give no row', () => {
  expect(contextRow(breakdown(Number.NaN, 200_000))).toBeNull()
  expect(contextRow(breakdown(-1, 200_000))).toBeNull()
  expect(contextRow({ rawMaxTokens: 200_000 })).toBeNull()
})

test('over the window still reports, past 100 percent at crit', () => {
  const r = contextRow(breakdown(220_000, 200_000))
  expect(r?.percent).toBe(110)
  expect(r?.level).toBe('crit')
})

function shownViews() {
  const parsed = parseViews(JSON.stringify(doc))
  if (!parsed.ok) throw new Error('fixture does not parse')
  return parsed.views
}

test('contextLine carries the level color and null gives no line', () => {
  expect(contextLine(null)).toBeNull()
  expect(contextLine(contextRow(breakdown(10_000, 200_000))!)).toEqual({ text: 'context 5% (10k of 200k)', color: undefined })
  expect(contextLine(contextRow(breakdown(130_000, 200_000))!)?.color).toBe('warning')
  expect(contextLine(contextRow(breakdown(180_000, 200_000))!)?.color).toBe('error')
})

test('row order is recap, then context, then the banner; context leads when there is no recap', () => {
  const ctx = contextLine(contextRow(breakdown(124_000, 200_000)))
  const base = { views: shownViews(), ownId: OWN, nowMs: NOW_S * 1000, goodAtMs: NOW_S * 1000, note: null }
  const skip = (l: { text: string }) => !/^(THIS CHAT: |QUOTA )/.test(l.text)
  const both = buildLines({ ...base, recap: 'fix the thing', context: ctx }, 80, 40).filter(skip).map(l => l.text)
  expect(both[0]).toBe('recap: fix the thing')
  expect(both[1]).toBe('context 62% (124k of 200k)')
  expect(both[2]).toMatch(/^you are here/)
  const alone = buildLines({ ...base, context: ctx }, 80, 40).filter(skip).map(l => l.text)
  expect(alone[0]).toBe('context 62% (124k of 200k)')
  expect(alone[1]).toMatch(/^you are here/)
  const none = buildLines({ ...base }, 80, 40).map(l => l.text)
  expect(none.some(t => t.startsWith('context'))).toBe(false)
})

test('the context row counts against the row budget at every budget', () => {
  const ctx = contextLine(contextRow(breakdown(124_000, 200_000)))
  const base = { views: shownViews(), ownId: OWN, nowMs: NOW_S * 1000, goodAtMs: NOW_S * 1000, note: null }
  for (let rows = 3; rows <= 12; rows++) {
    const out = buildLines({ ...base, recap: 'x', context: ctx }, 80, rows)
    expect(out.length).toBeLessThanOrEqual(rows)
  }
})

// engine

test('row shows at session.start in the level color', async ($, on) => {
  const usage = { current: { value: usageOf(breakdown(124_000, 200_000)) } as Usage }
  const { calls } = await boot($, on, usage)
  expect(calls.args).toEqual([{ breakdown: 'summary' }])
  const t = await rows($)
  expect(t[0]).toBe('context 62% (124k of 200k)')
  expect(t[1]).toMatch(/^you are here/)
})

test('turn.complete refreshes the row, crit adds compact soon', async ($, on) => {
  const usage = { current: { value: usageOf(breakdown(124_000, 200_000)) } as Usage }
  const { clock, calls } = await boot($, on, usage)
  usage.current = { value: usageOf(breakdown(180_000, 200_000)) }
  await $.turn.complete({ answer: 'ok', durationMs: 1, isAborted: false, turnId: 't1', reason: 'answer' } as never)
  await clock.settle()
  expect(calls.usage).toBe(2)
  expect((await rows($))[0]).toBe('context 90% (180k of 200k) compact soon')
})

test('a subagent turn.complete does not refresh the context', async ($, on) => {
  const usage = { current: { value: usageOf(breakdown(124_000, 200_000)) } as Usage }
  const { clock, calls } = await boot($, on, usage)
  const before = calls.usage
  await $.turn.complete({ answer: 'ok', durationMs: 1, isAborted: false, turnId: 't9', agentId: 'sub-1', reason: 'answer' } as never)
  await clock.settle()
  expect(calls.usage).toBe(before)
  await $.turn.complete({ answer: 'ok', durationMs: 1, isAborted: false, turnId: 't10', reason: 'answer' } as never)
  await clock.settle()
  expect(calls.usage).toBe(before + 1)
})

test('a failing call shows no row and does not break the pane', async ($, on) => {
  const usage = { current: { deny: 'no usage' } as Usage }
  await boot($, on, usage)
  const t = await rows($)
  expect(t[0]).toMatch(/^you are here/)
  expect(t.some(x => x.startsWith('context'))).toBe(false)
})

test('a missing window shows no row', async ($, on) => {
  const usage = { current: { value: usageOf(breakdown(10, 0, { maxTokens: 0 })) } as Usage }
  await boot($, on, usage)
  expect((await rows($)).some(x => x.startsWith('context'))).toBe(false)
})

test('a later failure removes a row shown before', async ($, on) => {
  const usage = { current: { value: usageOf(breakdown(124_000, 200_000)) } as Usage }
  const { clock } = await boot($, on, usage)
  expect((await rows($))[0]).toBe('context 62% (124k of 200k)')
  usage.current = { deny: 'gone' }
  await $.turn.complete({ answer: 'ok', durationMs: 1, isAborted: false, turnId: 't2', reason: 'answer' } as never)
  await clock.settle()
  expect((await rows($)).some(x => x.startsWith('context'))).toBe(false)
})

test('no row when the pane does not know its own session (another chat)', async ($, on) => {
  const usage = { current: { value: usageOf(breakdown(124_000, 200_000)) } as Usage }
  await boot($, on, usage, { ownId: null })
  expect((await rows($)).some(x => x.startsWith('context'))).toBe(false)
})

test('no process is started to read the context', async ($, on) => {
  const usage = { current: { value: usageOf(breakdown(124_000, 200_000)) } as Usage }
  const { calls } = await boot($, on, usage)
  await rows($)
  expect(calls.spawned).toBe(0)
})
