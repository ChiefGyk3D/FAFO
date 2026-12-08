import { expect, mock, test } from 'claude-code/testing'
import type { Engine } from 'claude-code/testing'
import type { On } from 'claude-code'
import { buildLines, kindLabel, tidyCmd } from './layout'
import { parseViews } from './views'

const PLUGIN = 'fafo-pane'
const NOW_S = 1_000_000
const OWN = 'sid-own-0001'
const ESC = String.fromCharCode(27)
const BEL = String.fromCharCode(7)
const NUL = String.fromCharCode(0)
const BS = String.fromCharCode(8)

const paneProps = (cols: number, rows = 40) =>
  ({
    title: 'FAFO',
    isFocused: false,
    bodyColumns: cols,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: rows },
    view: {},
  }) as const

function node(n: number, extra: Record<string, unknown> = {}) {
  return {
    session_id: `sid-${n}`,
    name: `work-${n}`,
    address: `sid-${n}`,
    pid: 1000 + n,
    agent: 'claude',
    project: `proj-${n}`,
    project_rule: 'cwd-name',
    task: `task number ${n}`,
    state: 'busy',
    branch: 'main',
    worktree: '/work/example',
    elapsed: '1h02',
    cpu: '3%',
    rss: '120M',
    is_current: false,
    stale: false,
    age: '',
    children: [
      { pid: 5000 + n, agent: 'codex', cmd: `codex exec run-${n}`, cpu: '1%', rss: '40M', stale: false, age: '' },
    ],
    children_hidden: 0,
    ...extra,
  }
}

function views(over: Record<string, unknown> = {}) {
  return {
    schema: 2,
    generated: NOW_S,
    status: 'ok',
    age_s: 1,
    banner: null,
    message: '',
    health: [
      { name: 'claude', status: 'ok', age: '1s' },
      { name: 'runners', status: 'stale', age: '9s' },
    ],
    host: { load: '1.5', cpu: '10%', mem: '40%', gpu: '' },
    sessions: [node(1), node(2), node(3)],
    sessions_hidden: 0,
    unattached: [],
    llm: {
      models: [{ name: 'model-a', vram: '4G', context: '8k', expires: '4m' }],
      queue: 0,
      inflight: [],
      gpu: '50%',
      stale: false,
    },
    runners: [
      { name: 'r1', state: 'busy', repo: 'example/repo', workflow: 'ci', job: 'build', step: '3/7', elapsed: '2m', load: '1', mem: '1', disk: '1', stale: false },
    ],
    runners_hidden: 0,
    quota: [{ name: 'claude', text: '5h 41%' }],
    session_index: [
      { session_id: OWN, name: 'my-session', pid: 4242, project: 'example-proj', state: 'idle', address: OWN },
    ],
    ...over,
  }
}

const OWN_NODE = {
  session_id: OWN,
  name: 'mine',
  project: 'proj-x',
  task: 'fix it',
  pid: 77,
  state: 'waiting',
}
const OWN_BANNER = 'you are here: mine | proj-x | fix it | pid 77 | waiting'

type Ctl = {
  file: { value: string | Error }
  reads: { count: number; open: number; maxOpen: number; paths: string[] }
  spawned: string[]
  isPaneOpen: boolean
}

async function boot($: Engine, on: On, opts: { ownId?: string; delayMs?: number; first?: Error } = {}) {
  const clock = mock.clock(on, { now: NOW_S * 1000 })
  mock.env(on, { HOME: '/home/example', XDG_RUNTIME_DIR: '/run/user/1' })
  const ctl: Ctl = {
    file: { value: opts.first ?? JSON.stringify(views()) },
    reads: { count: 0, open: 0, maxOpen: 0, paths: [] },
    spawned: [],
    isPaneOpen: true,
  }
  on('session.id', () => ({ value: opts.ownId ?? OWN }))
  on('command.register', () => ({ value: { command: 'fafo' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.panes', () => ({ value: ctl.isPaneOpen ? [{ id: 'fafo' }] : [] }) as never)
  on('ui.close', () => {
    ctl.isPaneOpen = false
    return { value: undefined } as never
  })
  on('process.run', () => {
    ctl.spawned.push('run')
    return { deny: 'no process here' }
  })
  on('process.spawn', async function* () {
    ctl.spawned.push('spawn')
    return { deny: 'no process here' } as never
  })
  on('fs.read', async (_, e) => {
    ctl.reads.count += 1
    ctl.reads.paths.push(e.path)
    ctl.reads.open += 1
    ctl.reads.maxOpen = Math.max(ctl.reads.maxOpen, ctl.reads.open)
    try {
      if (opts.delayMs) await clock.sleep(opts.delayMs)
      if (ctl.file.value instanceof Error) return { deny: ctl.file.value.message }
      return { value: ctl.file.value }
    } finally {
      ctl.reads.open -= 1
    }
  })
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.settle()
  return { clock, ctl }
}

async function rawLines(ui: { findAll: (q: { type: string }) => Promise<{ text: string }[]> }) {
  const found = await ui.findAll({ type: 'Text' })
  return found.map(f => f.text)
}

// The identity and quota rows lead the head (own tests below); the older tests skip them.
const HEAD_ONLY = /^(THIS CHAT: |QUOTA )/
async function lines(ui: { findAll: (q: { type: string }) => Promise<{ text: string }[]> }) {
  return (await rawLines(ui)).filter(t => !HEAD_ONLY.test(t))
}

// The project headers are Buttons, drawn apart from the Text rows.
async function buttons(ui: { findAll: (q: { type: string }) => Promise<{ text: string }[]> }) {
  const found = await ui.findAll({ type: 'Button' })
  return found.map(f => f.text)
}

async function draw($: Engine, cols: number, rows = 40) {
  return $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'Pane',
    requestId: 'fafo',
    props: paneProps(cols, rows),
    viewport: { columns: cols + 4, rows: rows + 4 },
  })
}

async function load($: Engine, on: On, doc: unknown, opts: { delayMs?: number } = {}) {
  const r = await boot($, on, opts)
  r.ctl.file.value = typeof doc === 'string' ? doc : JSON.stringify(doc)
  await r.clock.advance(2000)
  return r
}

test('banner shows the own session found in sessions', async ($, on) => {
  await load($, on, views({ sessions: [node(1), node(2, OWN_NODE)] }))
  const ui = await draw($, 120)
  expect((await lines(ui))[0]).toBe(OWN_BANNER)
  await ui.unmount()
})

test('banner falls back to session_index when sessions lacks the own id', async ($, on) => {
  await load($, on, views())
  const ui = await draw($, 120)
  expect((await lines(ui))[0]).toBe('you are here: my-session | example-proj | ? | pid 4242 | idle')
  await ui.unmount()
})

test('banner is exactly unknown session when the own id is nowhere', async ($, on) => {
  await load($, on, views({ session_index: [] }))
  const ui = await draw($, 120)
  expect((await lines(ui))[0]).toBe('unknown session')
  await ui.unmount()
})

test('unknown session also when the own id is empty', async ($, on) => {
  const { ctl, clock } = await boot($, on, { ownId: '' })
  ctl.file.value = JSON.stringify(views())
  await clock.advance(2000)
  const ui = await draw($, 120)
  expect((await lines(ui))[0]).toBe('unknown session')
  await ui.unmount()
})

test('own session is first with a marker, children indented under their session', async ($, on) => {
  await load($, on, views({ sessions: [node(1), node(2), node(3, OWN_NODE)] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  const rows = all.filter(t => /work-|mine/.test(t) && !t.startsWith('you are here'))
  expect(rows[0]).toMatch(/^> mine /)
  expect(rows[1]).toMatch(/^ {2}work-1 /)
  expect(rows[2]).toMatch(/^ {2}work-2 /)
  const at = all.findIndex(t => /^ {2}work-1 /.test(t))
  expect(all[at + 1]).toMatch(/^ {4}codex exec run-1/)
  await ui.unmount()
})

test('collapsed helpers show as one summary row under their session', async ($, on) => {
  const sessions = [
    node(1, { collapsed: 16, collapsed_names: ['sleep x6', 'bash x4', 'cat x3', 'tail x1', ESC + '[31m'] }),
    node(2),
  ]
  await load($, on, views({ sessions }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  const at = all.findIndex(t => /^ {2}work-1 /.test(t))
  expect(all[at + 1]).toMatch(/^ {4}codex exec run-1/)
  expect(all[at + 2]).toBe('    +16 helpers (sleep x6, bash x4, cat x3)')
  expect(all.filter(t => t.includes('helpers'))).toHaveLength(1)
  await ui.unmount()
})

test('a views file without the collapsed fields still draws', async ($, on) => {
  await load($, on, views({ sessions: [node(1, { collapsed: 'many', collapsed_names: 'x' })] }))
  const ui = await draw($, 120)
  expect((await lines(ui)).some(t => t.includes('helpers'))).toBe(false)
  await ui.unmount()
})

test('stale rows are dimmed and carry an age tag', async ($, on) => {
  await load($, on, views({ sessions: [node(1, { stale: true, age: '30s' }), node(2)] }))
  const ui = await draw($, 120)
  const stale = await ui.find({ type: 'Text', text: /work-1/ })
  expect(stale?.text).toContain('[30s]')
  expect(stale?.props.dimColor).toBe(true)
  const fresh = await ui.find({ type: 'Text', text: /work-2/ })
  expect(fresh?.props.dimColor).toBe(false)
  await ui.unmount()
})

const llmOf = (name: string, model: string, over: Record<string, unknown> = {}) => ({
  name,
  label: true,
  age: '1s',
  models: [{ name: model, vram: '4G', context: '8k', expires: '4m' }],
  queue: 2,
  inflight: [],
  gpu: '',
  stale: false,
  ...over,
})

test('every LLM server is drawn with its own name, models and stale dimming', async ($, on) => {
  const a = llmOf('gpu-box', 'model-a')
  const b = llmOf('laptop', 'model-b', { stale: true, age: '2m' })
  await load($, on, views({ llm: a, llms: [a, b] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.some(t => /^LLM gpu-box .*queue 2/.test(t))).toBe(true)
  expect(all.some(t => /model-a/.test(t))).toBe(true)
  const head = await ui.find({ type: 'Text', text: /^LLM laptop/ })
  expect(head?.text).toContain('last good 2m')
  expect(head?.props.dimColor).toBe(true)
  const fresh = await ui.find({ type: 'Text', text: /^LLM gpu-box/ })
  expect(fresh?.props.dimColor).toBe(false)
  expect(all.some(t => /model-b/.test(t))).toBe(true)
  await ui.unmount()
})

test('a file with only the old llm field still shows one LLM block', async ($, on) => {
  const doc = views() as Record<string, unknown>
  delete doc.llms
  await load($, on, doc)
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.filter(t => t.startsWith('LLM')).length).toBe(1)
  expect(all.some(t => /model-a/.test(t))).toBe(true)
  await ui.unmount()
})

test('a read error keeps the last good views with an age tag', async ($, on) => {
  const { ctl, clock } = await load($, on, views({ sessions: [node(1, OWN_NODE)] }))
  ctl.file.value = new Error('ENOENT: no such file')
  await clock.advance(4000)
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all[0]).toBe(OWN_BANNER)
  expect(all.some(t => /^views\.json not found \(data 4s old\)$/.test(t))).toBe(true)
  expect(all.some(t => t.startsWith('> mine'))).toBe(true)
  await ui.unmount()
})

test('garbage JSON keeps the last good views', async ($, on) => {
  const { ctl, clock } = await load($, on, views({ sessions: [node(1, OWN_NODE)] }))
  ctl.file.value = '{"schema": 2, ' + NUL + 'garbage'
  await clock.advance(2000)
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all[0]).toBe(OWN_BANNER)
  expect(all.some(t => t.startsWith('views.json is not valid JSON'))).toBe(true)
  expect(all.some(t => t.startsWith('> mine'))).toBe(true)
  await ui.unmount()
})

test('a wrong top-level shape and an oversized file keep the last good', async ($, on) => {
  const { ctl, clock } = await load($, on, views({ sessions: [node(1, OWN_NODE)] }))
  ctl.file.value = '[1, 2, 3]'
  await clock.advance(2000)
  let ui = await draw($, 120)
  expect((await lines(ui)).some(t => t.startsWith('views.json has the wrong shape'))).toBe(true)
  await ui.unmount()
  ctl.file.value = ' '.repeat(2 * 1024 * 1024 + 1)
  await clock.advance(2000)
  ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.some(t => t.startsWith('views.json too large'))).toBe(true)
  expect(all[0]).toBe(OWN_BANNER)
  await ui.unmount()
})

const qrow = (name: string, level: string | undefined, over: Record<string, unknown> = {}) => ({
  name,
  text: '5h 41%',
  stale: false,
  ...(level ? { level, windows: [{ name: '5h', text: '41%', level }] } : {}),
  ...over,
})

test('quota rows are colored by level from the file and stale rows stay dimmed', async ($, on) => {
  await load(
    $,
    on,
    views({
      quota: [
        qrow('qa', 'ok'),
        qrow('qb', 'warn'),
        qrow('qc', 'crit'),
        qrow('qd', 'crit', { stale: true }),
        qrow('qe', undefined),
        qrow('qf', 'crit', { level: 'ok', windows: [{ level: 'ok' }, { level: 'warn' }] }),
        qrow('qg', 'hostile-red', { windows: [{ level: '#ff0000' }], level: 'x' }),
      ],
    }),
  )
  const ui = await draw($, 120)
  const get = async (n: string) => (await ui.find({ type: 'Text', text: new RegExp(`^QUOTA ${n} `) }))?.props
  expect(await get('qa')).toMatchObject({ dimColor: false })
  expect((await get('qa'))?.color).toBeUndefined()
  expect(await get('qb')).toMatchObject({ color: 'warning', dimColor: false })
  expect(await get('qc')).toMatchObject({ color: 'error', dimColor: false })
  expect(await get('qd')).toMatchObject({ dimColor: true })
  expect((await get('qd'))?.color).toBeUndefined()
  expect(await get('qe')).toMatchObject({ dimColor: true })
  expect(await get('qf')).toMatchObject({ color: 'warning' })
  expect(await get('qg')).toMatchObject({ dimColor: true })
  expect((await get('qg'))?.color).toBeUndefined()
  await ui.unmount()
})

test('Claude quota shows reset times and shared warning level', async ($, on) => {
  const text = 'five_hour 60% resets 2h10m  weekly 85% resets 3d'
  await load($, on, views({ quota: [{ name: 'claude', text, stale: false, level: 'crit', windows: [
    { name: 'five_hour', text: '60% resets 2h10m', level: 'warn' },
    { name: 'weekly', text: '85% resets 3d', level: 'crit' },
  ] }] }))
  const ui = await draw($, 120)
  const row = await ui.find({ type: 'Text', text: /^QUOTA claude / })
  expect(row?.props).toMatchObject({ color: 'error', dimColor: false })
  expect(row?.props.children).toContain(text)
  await ui.unmount()
})

test('a codex row exported from the flat source colors from its windows alone', async ($, on) => {
  const codex = {
    name: 'codex',
    text: '5h 41  5h_resets_in_s 600  wk 91',
    stale: false,
    windows: [
      { name: '5h', text: '41%', level: 'ok' },
      { name: 'wk', text: '91%', level: 'crit' },
    ],
  }
  await load($, on, views({ quota: [codex] }))
  const ui = await draw($, 120)
  const p = (await ui.find({ type: 'Text', text: /^QUOTA codex / }))?.props
  expect(p).toMatchObject({ color: 'error', dimColor: false })
  await ui.unmount()
})

test('malformed rows are ignored without throwing', async ($, on) => {
  const doc = views({
    sessions: [null, 7, 'x', node(1, { pid: 'abc', children: 'nope', cpu: { a: 1 } }), node(2, OWN_NODE)],
    health: 'bad',
    unattached: [{ name: 5, procs: [null], sessions: 'x' }],
    llm: 'bad',
    llms: [1, null, 'x'],
    runners: [1, null],
    quota: [[], { name: 3 }],
  })
  await load($, on, doc)
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all[0]).toBe(OWN_BANNER)
  expect(all.some(t => /work-1/.test(t))).toBe(true)
  await ui.unmount()
})

test('never a good read: collector not running', async ($, on) => {
  const { clock } = await boot($, on, { first: new Error('ENOENT') })
  await clock.advance(2000)
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all[0]).toBe('unknown session')
  expect(all[1]).toBe('collector not running')
  await ui.unmount()
})

test('the down hint from the file shows as one line', async ($, on) => {
  await load($, on, views({ hint: 'down: ollama, last ok 3m', sessions: [node(1, OWN_NODE)] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.filter(t => t === 'down: ollama, last ok 3m')).toHaveLength(1)
  await ui.unmount()
})

test('the down hint stays beside the collector warning when the file is old, hint first', async ($, on) => {
  await load($, on, views({ generated: NOW_S - 100, hint: 'down: ollama, last ok 3m', sessions: [node(1, OWN_NODE)] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  const h = all.indexOf('down: ollama, last ok 3m')
  const c = all.findIndex(t => t.startsWith('collector not running'))
  expect(h).toBeGreaterThanOrEqual(0)
  expect(c).toBeGreaterThan(h)
  await ui.unmount()
})

test('no hint and an old file adds no down line', async ($, on) => {
  await load($, on, views({ generated: NOW_S - 100, hint: '', sessions: [node(1, OWN_NODE)] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.some(t => t.startsWith('down:'))).toBe(false)
  expect(all.some(t => t.startsWith('collector not running'))).toBe(true)
  await ui.unmount()
})

test('an empty down hint shows nothing', async ($, on) => {
  await load($, on, views({ hint: '', sessions: [node(1, OWN_NODE)] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.some(t => t.startsWith('down:'))).toBe(false)
  await ui.unmount()
})

test('the down hint is scrubbed and cut to the pane width', async ($, on) => {
  await load($, on, views({ hint: `down: a${ESC}[31m${BEL}b, ` + 'x'.repeat(300), sessions: [node(1, OWN_NODE)] }))
  const ui = await draw($, 60)
  const all = await lines(ui)
  const row = all.find(t => t.startsWith('down: a'))
  expect(row).toBeDefined()
  expect(row!.length).toBeLessThanOrEqual(60)
  expect(row!.includes(ESC) || row!.includes(BEL)).toBe(false)
  await ui.unmount()
})

test('a file older than 60 s says the collector is not running and dims the rows', async ($, on) => {
  await load($, on, views({ generated: NOW_S - 100, sessions: [node(1, OWN_NODE)] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.some(t => /^collector not running \(last update 102s ago\)$/.test(t))).toBe(true)
  const row = await ui.find({ type: 'Text', text: /^> mine/ })
  expect(row?.props.dimColor).toBe(true)
  await ui.unmount()
})

test('status no-collector from the file says collector not running', async ($, on) => {
  await load($, on, views({ status: 'no-collector', sessions: [] }))
  const ui = await draw($, 120)
  expect((await lines(ui)).some(t => t === 'collector not running')).toBe(true)
  await ui.unmount()
})

test('a schema other than 2 is named and the last good stays', async ($, on) => {
  const { ctl, clock } = await load($, on, views({ sessions: [node(1, OWN_NODE)] }))
  ctl.file.value = JSON.stringify({ ...views(), schema: 4 })
  await clock.advance(2000)
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.some(t => t.startsWith('views.json schema 4 not supported (need 2 or 3)'))).toBe(true)
  expect(all[0]).toBe(OWN_BANNER)
  await ui.unmount()
})

test('schema 3 is accepted', async ($, on) => {
  await load($, on, views({ schema: 3, sessions: [node(1, OWN_NODE)] }))
  const ui = await draw($, 120)
  expect((await lines(ui))[0]).toBe(OWN_BANNER)
  await ui.unmount()
})

test('unknown session names a truncated index and how many entries are hidden', async ($, on) => {
  await load($, on, views({ session_index: [], session_index_truncated: true, index_hidden: 12, session_index_count: 12 }))
  const ui = await draw($, 120)
  expect((await lines(ui))[0]).toBe('unknown session (index truncated, 12 hidden)')
  await ui.unmount()
})

test('unknown session stays exact when the index is not truncated', async ($, on) => {
  await load($, on, views({ session_index: [], session_index_truncated: false, index_hidden: 0 }))
  const ui = await draw($, 120)
  expect((await lines(ui))[0]).toBe('unknown session')
  await ui.unmount()
})

test('no line exceeds the pane width at any width', async ($, on) => {
  const long = 'x'.repeat(300)
  const many = Array.from({ length: 30 }, (_, i) =>
    node(i + 1, { task: long, project: long, name: long, children: [node(1).children[0], node(1).children[0]] }),
  )
  await load($, on, views({ sessions: [...many, node(40, OWN_NODE)] }))
  for (const cols of [144, 120, 80, 60, 40, 24]) {
    for (const rows of [12, 40]) {
      const ui = await draw($, cols, rows)
      const all = await lines(ui)
      expect(all.length).toBeGreaterThan(2)
      expect(all.length).toBeGreaterThan(rows) // nothing is cut: the engine scrolls the tree
      for (const t of all) {
        expect([...t].length).toBeLessThanOrEqual(cols)
      }
      await ui.unmount()
    }
  }
})

test('rows beyond the visible rows are all drawn, the engine scrolls them, the current session stays first', async ($, on) => {
  const many = Array.from({ length: 30 }, (_, i) => node(i + 1))
  await load($, on, views({ sessions: [...many, node(40, OWN_NODE)] }))
  const ui = await draw($, 100, 14)
  const all = await lines(ui)
  expect(all.length + (await buttons(ui)).length).toBeGreaterThan(14)
  expect(all.some(t => t.startsWith('> mine'))).toBe(true)
  expect(all.some(t => /^\+\d+ more/.test(t))).toBe(false)
  expect((await buttons(ui)).some(t => /\+\d+ more/.test(t))).toBe(false)
  await ui.unmount()
})

test('narrow widths drop columns by priority, wide widths show them', async ($, on) => {
  await load($, on, views({ sessions: [node(1, OWN_NODE)] }))
  const wide = await draw($, 144)
  const w = (await lines(wide)).find(t => t.startsWith('> mine')) ?? ''
  expect(w).toContain('proj-x')
  expect(w).toContain('fix it')
  expect(w).toContain('77')
  await wide.unmount()
  const narrow = await draw($, 30)
  const n = (await lines(narrow)).find(t => t.startsWith('> mine')) ?? ''
  expect(n).toContain('mine')
  expect(n).toContain('waiting')
  expect(n).not.toContain('fix it')
  await narrow.unmount()
})

test('control characters and escape sequences are stripped from every string', async ($, on) => {
  const bad = (s: string) => `${ESC}[31m${s}${ESC}]0;title${BEL}${NUL}${BS}${ESC}[2J`
  const sess = node(2, {
    ...OWN_NODE,
    name: bad('mine'),
    project: bad('proj-x'),
    task: bad('fix it'),
    state: bad('waiting'),
    children: [{ pid: 9, agent: 'codex', cmd: bad('run'), cpu: '1%', rss: '1M', stale: false, age: '' }],
  })
  await load($, on, views({ sessions: [sess], health: [{ name: bad('claude'), status: 'ok', age: '1s' }] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.length).toBeGreaterThan(3)
  expect(all[0]).toBe(OWN_BANNER)
  for (const t of all) {
    expect([...t].some(ch => ch.charCodeAt(0) < 32 || (ch.charCodeAt(0) >= 127 && ch.charCodeAt(0) < 160))).toBe(false)
  }
  expect(all.some(t => t.includes('title'))).toBe(false)
  expect(all.some(t => t.includes('[31m'))).toBe(false)
  await ui.unmount()
})

test('markup in a string is drawn as plain text', async ($, on) => {
  const task = '<Text color="red">**x**</Text>'
  await load($, on, views({ sessions: [node(2, { ...OWN_NODE, task })] }))
  const ui = await draw($, 120)
  expect((await lines(ui))[0]).toBe(`you are here: mine | proj-x | ${task} | pid 77 | waiting`)
  await ui.unmount()
})

test('no process is started over a session of refreshes and pane toggles', async ($, on) => {
  const { ctl, clock } = await boot($, on)
  await clock.advance(10_000)
  expect(ctl.reads.count).toBeGreaterThan(2)
  await $.command.run({ command: 'fafo', args: '' } as never)
  await clock.advance(10_000)
  expect(ctl.spawned).toEqual([])
})

test('refresh reads every 2 s, one at a time, and stops when the pane closes', async ($, on) => {
  const { ctl, clock } = await boot($, on, { delayMs: 5000 })
  await clock.advance(10_000)
  expect(ctl.reads.maxOpen).toBe(1)
  expect(ctl.reads.count).toBeGreaterThan(1)
  await $.command.run({ command: 'fafo', args: '' } as never)
  await clock.advance(10_000)
  const frozen = ctl.reads.count
  await clock.advance(20_000)
  expect(ctl.reads.count).toBe(frozen)
})

test('the default path is under XDG_RUNTIME_DIR', async ($, on) => {
  const { ctl } = await boot($, on)
  expect(ctl.reads.paths[0]).toBe('/run/user/1/fafo/views.json')
})

test('a relative viewsPath is refused with a note, never read', { options: { viewsPath: 'views.json' } }, async ($, on) => {
  const { ctl, clock } = await boot($, on)
  await clock.advance(2000)
  expect(ctl.reads.count).toBe(0)
  const ui = await draw($, 120)
  expect((await lines(ui)).some(t => t.startsWith('viewsPath not allowed'))).toBe(true)
  await ui.unmount()
})

test('an absolute viewsPath is used as given', { options: { viewsPath: '/srv/example/views.json' } }, async ($, on) => {
  const { ctl } = await boot($, on)
  expect(ctl.reads.paths[0]).toBe('/srv/example/views.json')
})

test('a ~/ viewsPath expands against HOME', { options: { viewsPath: '~/state/views.json' } }, async ($, on) => {
  const { ctl } = await boot($, on)
  expect(ctl.reads.paths[0]).toBe('/home/example/state/views.json')
})

test('the /fafo command reopens a closed pane and reading resumes', async ($, on) => {
  const { ctl, clock } = await boot($, on)
  await $.command.run({ command: 'fafo', args: '' } as never)
  await clock.advance(10_000)
  const closedAt = ctl.reads.count
  await clock.advance(10_000)
  expect(ctl.reads.count).toBe(closedAt)
  await $.command.run({ command: 'fafo', args: '' } as never)
  await clock.advance(6000)
  expect(ctl.reads.count).toBeGreaterThan(closedAt)
})

const REFUSED: [string, string][] = [
  ['home traversal', '~/../../etc/passwd'],
  ['absolute traversal', '/home/example/../../etc/passwd'],
  ['traversal ending in views.json', '~/../../etc/views.json'],
  ['absolute traversal ending in views.json', '/home/example/../views.json'],
  ['dot dot in the middle', '~/x/..//views.json'],
  ['snapshot name', '/home/example/.local/state/fafo/snapshot.json'],
  ['key file name', '/home/example/.ssh/id_example'],
  ['control character', '/home/example/fa' + String.fromCharCode(10) + 'fo/views.json'],
  ['nul', '/home/example/fafo/views.json' + String.fromCharCode(0)],
  ['dot component', '/home/example/./fafo/views.json'],
  ['empty component', '/home/example//fafo/views.json'],
  ['trailing slash', '/home/example/fafo/views.json/'],
  ['too long', '/home/example/' + 'a/'.repeat(600) + 'views.json'],
  ['wrong name in home', '~/views.json.bak'],
]

for (const [label, path] of REFUSED) {
  test(`viewsPath refused with a fixed status and no read: ${label}`, { options: { viewsPath: path } }, async ($, on) => {
    const { ctl, clock } = await boot($, on)
    await clock.advance(6000)
    expect(ctl.reads.count).toBe(0)
    const ui = await draw($, 120)
    const all = await lines(ui)
    expect(all.some(t => t.startsWith('viewsPath not allowed'))).toBe(true)
    expect(all.some(t => t.includes('passwd') || t.includes('snapshot'))).toBe(false)
    await ui.unmount()
  })
}

test('valid paths still work: absolute views.json and a ~/ path', async ($, on) => {
  const { ctl } = await boot($, on)
  expect(ctl.reads.count).toBeGreaterThan(0)
})

test('a ~/ path under home with nested folders is read', { options: { viewsPath: '~/a/b/views.json' } }, async ($, on) => {
  const { ctl } = await boot($, on)
  expect(ctl.reads.paths[0]).toBe('/home/example/a/b/views.json')
})

test('a file name other than views.json is refused even when absolute and clean', { options: { viewsPath: '/srv/example/views.json.old' } }, async ($, on) => {
  const { ctl } = await boot($, on)
  expect(ctl.reads.count).toBe(0)
})

// Header color per provider. buildLines is pure, so these read its lines directly.
function headerColor(sessions: unknown[], ownId: string = OWN): string | undefined {
  const parsed = parseViews(JSON.stringify(views({ sessions, session_index: [] })))
  if (!parsed.ok) throw new Error('fixture did not parse')
  const lines = buildLines(
    { views: parsed.views, ownId, nowMs: NOW_S * 1000, goodAtMs: NOW_S * 1000, note: null },
    120,
    40,
  )
  return lines[0]?.color
}

test('the header takes the color of the own provider from the table', () => {
  expect(headerColor([node(2, { ...OWN_NODE, agent: 'claude' })])).toBe('claude')
  expect(headerColor([node(2, { ...OWN_NODE, agent: 'codex' })])).toBe('suggestion')
})

test('an unknown provider keeps the default header color', () => {
  expect(headerColor([node(2, { ...OWN_NODE, agent: 'mystery' })])).toBe('claude')
})

test('a color string from the file never reaches the header', () => {
  expect(headerColor([node(2, { ...OWN_NODE, agent: '#ff0000' })])).toBe('claude')
  expect(headerColor([node(2, { ...OWN_NODE, agent: 'red' })])).toBe('claude')
})

// The exporter writes child rows without a session id (ProcNode has none), so a child never
// matches the own id in a real file and carries no provider color. Only sessions do.
test('a child row from the export never sets the header provider color', () => {
  const child = {
    pid: 9,
    agent: 'codex',
    cmd: 'codex exec',
    cpu: '1%',
    rss: '1M',
    stale: false,
    age: '',
  }
  expect(headerColor([node(2, { session_id: 'sid-2', children: [child] })])).toBeUndefined()
})

// ---- project groups: collapsed Sessions block ---------------------------------------------

function pnode(n: number, extra: Record<string, unknown> = {}) {
  const flagged = Array.isArray(extra.issue_children) ? (extra.issue_children as unknown[]) : []
  return node(n, {
    // the collector keeps a flagged process in `children` too, so an open project lists it once
    children: [...node(n).children, ...flagged],
    project: 'alpha',
    label: `work-${n}`,
    cpu_total: '3%',
    rss_total: '410M',
    issue: '',
    issue_children: [],
    collapsed: 5,
    collapsed_names: ['sleep x5'],
    helper_text: '5 helpers',
    ...extra,
  })
}

const RUNAWAY = {
  pid: 9001,
  agent: 'claude',
  cmd: 'python /work/example/loop.py',
  cpu: '96%',
  rss: '51M',
  stale: false,
  age: '',
  reason: 'cpu 96%',
}

function pviews(over: Record<string, unknown> = {}) {
  const sessions = [
    pnode(1, { state: 'busy', issue: 'python 96%', issue_children: [RUNAWAY] }),
    pnode(2, { state: 'idle' }),
    pnode(3, { state: 'idle' }),
    pnode(4, { project: 'beta', state: 'idle' }),
  ]
  return views({
    sessions,
    projects: [
      { name: 'alpha', summary: '3 sessions: 1 busy, 2 idle', total: 3, issue: true, pids: [1001, 1002, 1003], hidden: 0 },
      { name: 'beta', summary: '1 session: idle', total: 1, issue: false, pids: [1004], hidden: 0 },
    ],
    ...over,
  })
}

test('a Codex session line shows model and tokens, and only when some session has them', async ($, on) => {
  const { ctl, clock } = await load($, on, pviews({
    sessions: [
      pnode(1, { agent: 'codex', state: 'busy', model: 'gpt-5 high', tokens: '1.3M tok ctx 21%' }),
      pnode(2, { state: 'idle' }),
    ],
    projects: [{ name: 'alpha', summary: '2 sessions: 1 busy, 1 idle', total: 2, issue: false, pids: [1001, 1002], hidden: 0 }],
  }))
  const ui = await draw($, 160)
  const codex = (await lines(ui)).find(t => /^ {2}work-1 /.test(t)) ?? ''
  expect(codex).toContain('gpt-5 high')
  expect(codex).toContain('1.3M tok ctx 21%')
  await ui.unmount()
  ctl.file.value = JSON.stringify(pviews()) // one boot only: the harness refuses a second
  await clock.advance(2000)
  const plain = (await lines(await draw($, 160))).join('\n')
  expect(plain).not.toContain(' tok ')
})

test('project headers, one line per session, and only the offending child', async ($, on) => {
  await load($, on, pviews())
  const ui = await draw($, 140)
  await ui.press({ key: 'project-0' }) // the default-open project, folded by the person
  const all = await lines(ui)
  expect(await buttons(ui)).toEqual([
    '▸ alpha  3 sessions: 1 busy, 2 idle  !',
    '▸ beta  1 session: idle',
  ])
  const at = all.findIndex(t => /^ {2}work-1 /.test(t))
  expect(all[at]).toMatch(/^ {2}work-1 .*! python 96%.*5 helpers/)
  expect(all[at + 1]).toBe('      python  pid 9001  96%  51M  <- cpu 96%')
  expect(all[at + 2]).toMatch(/^ {2}work-2 /)
  expect(all.some(t => t.includes('codex exec run'))).toBe(false)
  await ui.unmount()
})

test('pressing a project header expands it and pressing again collapses it', async ($, on) => {
  await load($, on, pviews())
  const ui = await draw($, 140)
  await ui.press({ key: 'project-0' }) // alpha starts open, so this folds it
  expect((await lines(ui)).some(t => t.includes('codex exec run-2'))).toBe(false)
  await ui.press({ key: 'project-1' }) // beta starts collapsed
  const open = await lines(ui)
  expect((await buttons(ui))[0]).toMatch(/^▸ alpha/)
  expect((await buttons(ui))[1]).toMatch(/^▾ beta/)
  expect(open.some(t => t.includes('codex exec run-4'))).toBe(true)
  expect(open.some(t => t.includes('codex exec run-2'))).toBe(false)
  await ui.press({ key: 'project-0' }) // the person's choice wins over the default, both ways
  const both = await lines(ui)
  expect((await buttons(ui))[0]).toMatch(/^▾ alpha/)
  expect(both.some(t => t.includes('codex exec run-2'))).toBe(true)
  expect(both.some(t => t === '    +5 helpers (sleep x5)')).toBe(true)
  await ui.unmount()
})

test('the own session is marked and every session is drawn when rows run short', async ($, on) => {
  const sessions = [pnode(1, { issue: 'python 96%', issue_children: [RUNAWAY] })]
  for (let i = 2; i <= 9; i += 1) sessions.push(pnode(i, { state: 'idle' }))
  sessions.push(pnode(10, { ...OWN_NODE, pid: 1010, project: 'alpha', label: 'mine' }))
  const projects = [
    { name: 'alpha', summary: '10 sessions', total: 10, issue: true, pids: [1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008, 1009, 1010], hidden: 0 },
  ]
  await load($, on, views({ sessions, projects }))
  const ui = await draw($, 120, 12)
  const all = await lines(ui)
  expect(all.some(t => /^> mine /.test(t))).toBe(true)
  expect(all.some(t => /! python 96%/.test(t))).toBe(true)
  expect((await buttons(ui)).some(t => /more sessions/.test(t))).toBe(false)
  expect(all.filter(t => /^ {2}work-\d+ |^> mine /.test(t)).length).toBe(10)
  await ui.unmount()
})

test('a file without projects draws the flat list with its children as before', async ($, on) => {
  await load($, on, views({ sessions: [node(1), node(2)] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all.some(t => /^ {4}codex exec run-1/.test(t))).toBe(true)
  expect(all.some(t => t.startsWith('▸') || t.startsWith('▾'))).toBe(false)
  await ui.unmount()
})

test('project fields from a hostile file are scrubbed and capped', async ($, on) => {
  const evil = ESC + '[31mred' + ESC + ']0;pwn' + BEL + 'x'
  const sessions = [
    pnode(1, { issue: evil, label: evil, issue_children: [{ ...RUNAWAY, cmd: evil, reason: evil }] }),
    pnode(2, { issue_children: 'nope', cpu_total: 5, rss_total: null }),
  ]
  const projects = [
    { name: evil, summary: evil + 'y'.repeat(500), total: 'many', issue: 'yes', pids: [1001, 'x', null, 1002, 99999], hidden: -3 },
    'not an object',
  ]
  await load($, on, views({ sessions, projects }))
  const ui = await draw($, 100)
  const all = await lines(ui)
  const text = all.join('\n')
  expect(text).not.toContain(ESC)
  expect(text).not.toContain(BEL)
  expect(all.every(t => t.length <= 100)).toBe(true)
  await ui.unmount()
})

test('no project line exceeds the pane width at any width', async ($, on) => {
  await load($, on, pviews())
  for (const w of [20, 40, 60, 80, 120, 200]) {
    const ui = await draw($, w)
    const all = await lines(ui)
    expect(all.every(t => t.length <= w)).toBe(true)
    expect(all.some(t => t.includes('python'))).toBe(true)
    await ui.unmount()
  }
})

test('the down hint and the own banner stay with project groups', async ($, on) => {
  await load($, on, pviews({ hint: 'down: ollama, last ok 3m', sessions: [pnode(1, OWN_NODE), pnode(2)] }))
  const ui = await draw($, 120)
  const all = await lines(ui)
  expect(all[0]).toBe(OWN_BANNER)
  expect(all[1]).toBe('down: ollama, last ok 3m')
  expect(all.some(t => /^ {2}work-2 /.test(t) && !t.includes('!'))).toBe(true)
  await ui.unmount()
})

test('flagged sessions beyond the visible rows are all drawn, none is dropped', async ($, on) => {
  const sessions = [pnode(1, { ...OWN_NODE, pid: 1001, project: 'alpha', label: 'mine' })]
  for (let i = 2; i <= 12; i += 1) {
    sessions.push(pnode(i, { issue: 'python 96%', issue_children: [RUNAWAY, RUNAWAY] }))
  }
  const projects = [
    { name: 'alpha', summary: '12 sessions', total: 12, issue: true, busy: 0, pids: sessions.map(s => s.pid), hidden: 0 },
  ]
  await load($, on, views({ sessions, projects }))
  const ui = await draw($, 120, 10)
  const all = await lines(ui)
  expect(all.length + (await buttons(ui)).length).toBeGreaterThan(10)
  expect(all.some(t => /^> mine /.test(t))).toBe(true)
  expect(all.filter(t => /^ {2}work-\d+ /.test(t)).length).toBe(11)
  expect((await buttons(ui)).some(t => /more sessions/.test(t))).toBe(false)
  await ui.unmount()
})

test('the project busy count is kept when the file is parsed', () => {
  const parsed = parseViews(JSON.stringify(pviews({
    projects: [{ name: 'alpha', summary: 's', total: 3, issue: false, busy: 2, pids: [1001], hidden: 0 }],
  })))
  expect(parsed.ok && parsed.views.projects?.[0]?.busy).toBe(2)
})

test('two projects that share a displayed name expand on their own', async ($, on) => {
  const sessions = [pnode(1, { project: 'same' }), pnode(2, { project: 'same' })]
  const projects = [
    { name: 'same', key: 'aaaa11112222', summary: '1 session: idle', total: 1, issue: false, busy: 0, pids: [1001], hidden: 0 },
    { name: 'same', key: 'bbbb11112222', summary: '1 session: idle', total: 1, issue: false, busy: 0, pids: [1002], hidden: 0 },
  ]
  await load($, on, views({ sessions, projects }))
  const ui = await draw($, 140)
  await ui.press({ key: 'project-1' })
  const heads = await buttons(ui)
  expect(heads[0]).toMatch(/^▾ same/) // the busiest on a tie: the first, open by default
  expect(heads[1]).toMatch(/^▾ same/)
  await ui.press({ key: 'project-0' })
  const after = await buttons(ui)
  expect(after[0]).toMatch(/^▸ same/)
  expect(after[1]).toMatch(/^▾ same/)
  const all = await lines(ui)
  expect(all.some(t => t.includes('codex exec run-1'))).toBe(false)
  expect(all.some(t => t.includes('codex exec run-2'))).toBe(true)
  await ui.unmount()
})

// ---- default expansion, reveal, placeholders, keyboard ---------------------------------------

function threeProjects(ownProject: string | null) {
  const sessions = [
    pnode(1, { project: 'alpha', state: 'busy' }),
    pnode(2, { project: 'beta', state: 'busy' }),
    pnode(3, { project: 'beta', state: 'busy' }),
    pnode(4, { project: 'gamma', state: 'idle' }),
  ]
  if (ownProject !== null) {
    const at = sessions.findIndex(s => s.project === ownProject)
    sessions[at] = pnode(at + 1, { ...OWN_NODE, project: ownProject, pid: 1000 + at + 1, label: 'mine' })
  }
  const projects = [
    { name: 'alpha', key: 'k-alpha', summary: '1 session: busy', total: 1, issue: false, busy: 1, pids: [1001], hidden: 0 },
    { name: 'beta', key: 'k-beta', summary: '2 sessions: busy', total: 2, issue: false, busy: 2, pids: [1002, 1003], hidden: 0 },
    { name: 'gamma', key: 'k-gamma', summary: '1 session: idle', total: 1, issue: false, busy: 0, pids: [1004], hidden: 0 },
  ]
  return views({ sessions, projects })
}

async function openStates(ui: Parameters<typeof buttons>[0]) {
  return (await buttons(ui)).map(t => t.slice(0, 1))
}

test('only the project of the current session starts open', async ($, on) => {
  await load($, on, threeProjects('gamma'))
  const ui = await draw($, 140)
  expect(await openStates(ui)).toEqual(['▸', '▸', '▾'])
  const all = await lines(ui)
  expect(all.some(t => t.includes('codex exec run-4'))).toBe(true)
  expect(all.some(t => t.includes('codex exec run-1'))).toBe(false)
  expect(all.some(t => t.includes('codex exec run-2'))).toBe(false)
  await ui.unmount()
})

test('without a match for the own session the busiest project starts open', async ($, on) => {
  await load($, on, threeProjects(null))
  const ui = await draw($, 140)
  expect(await openStates(ui)).toEqual(['▸', '▾', '▸'])
  await ui.unmount()
})

test('a file without project lists is unchanged by the default', async ($, on) => {
  await load($, on, views())
  const ui = await draw($, 140)
  expect((await buttons(ui)).length).toBe(0)
  await ui.unmount()
})

test('the person closing the default project and opening another both stick across refreshes', async ($, on) => {
  const r = await load($, on, threeProjects('gamma'))
  const ui = await draw($, 140)
  await ui.press({ key: 'project-2' })
  await ui.press({ key: 'project-0' })
  expect(await openStates(ui)).toEqual(['▾', '▸', '▸'])
  await r.clock.advance(2000)
  expect(await openStates(ui)).toEqual(['▾', '▸', '▸'])
  await ui.unmount()
})

test('the own project header asks for the keyboard ring and no Button is cut off', async ($, on) => {
  const sessions = [pnode(1, { ...OWN_NODE, project: 'alpha', pid: 1001, label: 'mine' })]
  for (let i = 2; i <= 9; i += 1) sessions.push(pnode(i, { state: 'idle' }))
  const projects = [
    { name: 'alpha', key: 'k-alpha', summary: '9 sessions', total: 9, issue: false, busy: 0, pids: sessions.map(s => s.pid), hidden: 0 },
  ]
  await load($, on, views({ sessions, projects }))
  const ui = await draw($, 120, 8)
  const found = (await ui.findAll({ type: 'Button' })) as unknown as { text: string; props?: Record<string, unknown> }[]
  expect(found.some(f => f.props?.autoFocus === true)).toBe(true)
  expect(found.some(f => f.props?.hotkey !== undefined)).toBe(false)
  expect((await lines(ui)).filter(t => /^ {2}work-\d+ /.test(t)).length).toBe(8)
  await ui.unmount()
})

test('sessions the collector left out are a plain note, not a reveal Button', async ($, on) => {
  await load($, on, pviews({ sessions_hidden: 7 }))
  const ui = await draw($, 140)
  expect((await lines(ui)).some(t => t === '  +7 more sessions not in the file')).toBe(true)
  expect((await buttons(ui)).some(t => /not in the file/.test(t))).toBe(false)
  await ui.unmount()
})

test('a run of masked placeholders reads as the process name, other words stay', async ($, on) => {
  const kid = (cmd: string) => ({ pid: 77, agent: 'codex', cmd, cpu: '1%', rss: '1M', stale: false, age: '' })
  await load($, on, views({
    sessions: [],
    unattached: [{ name: 'codex', procs: [kid('codex <arg> <arg> <arg>'), kid('codex exec <arg> <arg>')], sessions: [], hidden: 0 }],
  }))
  const ui = await draw($, 140)
  const all = await lines(ui)
  expect(all.some(t => t.includes('<arg>'))).toBe(false)
  expect(all.some(t => /^ {2}codex +77 /.test(t))).toBe(true)
  expect(all.some(t => /^ {2}codex exec +77 /.test(t))).toBe(true)
  await ui.unmount()
})

test('tidyCmd only removes placeholders and keeps the program word', () => {
  expect(tidyCmd('codex <arg> <arg>')).toBe('codex')
  expect(tidyCmd('codex exec <arg>')).toBe('codex exec')
  expect(tidyCmd('tool --level=<arg>')).toBe('tool --level=<arg>')
  expect(tidyCmd('')).toBe('')
})

// ---- review fixes: own session past the display cap, and the toggle record limit ---------------

test('the own session listed only in the index opens its project, not the busiest', async ($, on) => {
  const base = threeProjects(null) as Record<string, unknown>
  const index = [{ session_id: OWN, name: 'mine', pid: 4999, project: 'gamma', state: 'idle', address: OWN }]
  await load($, on, { ...base, session_index: index })
  const ui = await draw($, 140)
  expect(await openStates(ui)).toEqual(['▸', '▸', '▾'])
  await ui.unmount()
})

test('a project already recorded can always be toggled back, even at the record limit', async ($, on) => {
  const projects = Array.from({ length: 200 }, (_, i) => ({
    name: `p${i}`, key: `k${i}`, summary: '0 sessions', total: 0, issue: false, busy: 0, pids: [], hidden: 0,
  }))
  await load($, on, views({ sessions: [], projects }))
  const ui = await draw($, 140, 400)
  for (let i = 0; i < 200; i += 1) await ui.press({ key: `project-${i}` })
  const heads = await openStates(ui)
  expect(heads.length).toBe(200)
  // p0 started open (first on a tie), the first press closed it; pressing it again must reopen it
  await ui.press({ key: 'project-0' })
  expect((await openStates(ui))[0]).toBe(heads[0] === '▾' ? '▸' : '▾')
  await ui.unmount()
})

// ---- #173/#174: scrolling, key hint, only the default project open, readable process kinds ------

test('buildLines opens only the default project at first render', () => {
  const parsed = parseViews(JSON.stringify(threeProjects('gamma')))
  expect(parsed.ok).toBe(true)
  if (!parsed.ok) return
  const out = buildLines(
    { views: parsed.views, ownId: OWN, nowMs: NOW_S * 1000, goodAtMs: NOW_S * 1000, note: null }, 140, 400)
  const heads = out.filter(l => l.press !== undefined)
  expect(heads.map(l => [l.press, l.open])).toEqual([['k-alpha', false], ['k-beta', false], ['k-gamma', true]])
  expect(out.some(l => l.text.includes('codex exec run-4'))).toBe(true)
  expect(out.some(l => l.text.includes('codex exec run-1'))).toBe(false)
  expect(out.some(l => l.text.includes('codex exec run-2'))).toBe(false)
  // a small budget does cut the list in buildLines (the pane never passes one)...
  const tiny = buildLines(
    { views: parsed.views, ownId: OWN, nowMs: NOW_S * 1000, goodAtMs: NOW_S * 1000, note: null }, 140, 4)
  expect(tiny.length).toBeLessThanOrEqual(4)
  expect(tiny.filter(l => l.press !== undefined).length).toBeLessThan(3)
})

test('a key hint row names the keys that move, fold and scroll', async ($, on) => {
  await load($, on, threeProjects('gamma'))
  const ui = await draw($, 140, 6)
  expect((await lines(ui)).some(t => /Tab: next project.*Enter: open or fold.*arrows, PgUp\/PgDn: scroll/.test(t))).toBe(true)
  await ui.unmount()
})

test('a tiny viewport still draws every project header, the engine scrolls the rest', async ($, on) => {
  await load($, on, threeProjects('gamma'))
  const ui = await draw($, 140, 4)
  expect((await openStates(ui)).length).toBe(3)
  const heads = await buttons(ui)
  for (const name of ['alpha', 'beta', 'gamma']) expect(heads.some(t => t.includes(name))).toBe(true)
  await ui.unmount()
})

test('a file without projects draws no key hint', async ($, on) => {
  await load($, on, views())
  const ui = await draw($, 140)
  expect((await lines(ui)).some(t => /PgUp/.test(t))).toBe(false)
  await ui.unmount()
})

test('process rows show node, python, shell or helper, never the word other', async ($, on) => {
  const kid = (pid: number, cmd: string, agent = 'other') =>
    ({ pid, agent, cmd, cpu: '1%', rss: '1M', stale: false, age: '' })
  const sessions = [pnode(1, { ...OWN_NODE, project: 'alpha', pid: 1001, label: 'mine', children: [
    kid(11, 'node /srv/x/server.js'), kid(12, '/usr/bin/python3 tool.py'), kid(13, 'bash -c run'),
    kid(14, 'mystery --flag'), kid(15, 'codex exec go', 'codex'),
  ] })]
  const projects = [
    { name: 'alpha', key: 'k-alpha', summary: '1 session', total: 1, issue: false, busy: 0, pids: [1001], hidden: 0 },
  ]
  await load($, on, views({ sessions, projects }))
  const ui = await draw($, 140)
  const all = await lines(ui)
  expect(all.some(t => /\b11\b.*\bnode\b/.test(t))).toBe(true)
  expect(all.some(t => /\b12\b.*\bpython\b/.test(t))).toBe(true)
  expect(all.some(t => /\b13\b.*shell/.test(t))).toBe(true)
  expect(all.some(t => /\b14\b.*helper/.test(t))).toBe(true)
  expect(all.some(t => /\b15\b.*codex$/.test(t))).toBe(true)
  expect(all.some(t => /\bother\b/.test(t))).toBe(false)
  await ui.unmount()
})

// ---- identity, quota order, unattached headings (#178) -----------------------------------

function ownProjects() {
  const sessions = [pnode(1, { ...OWN_NODE, project: 'alpha', pid: 1001, label: 'mine' }), pnode(2, { project: 'beta', pid: 1002 })]
  const projects = [
    { name: 'beta', key: 'k-beta', summary: '1 session', total: 1, issue: false, busy: 0, pids: [1002], hidden: 0 },
    { name: 'alpha', key: 'k-alpha', summary: '1 session', total: 1, issue: false, busy: 0, pids: [1001], hidden: 0 },
  ]
  return { sessions, projects }
}

test('the first row names this chat project, bold, and the quota rows follow the head order', async ($, on) => {
  await load($, on, views({ ...ownProjects(), quota: [{ name: 'claude', text: 'wk 19%' }, { name: 'codex', text: 'wk 44%' }] }))
  const ui = await draw($, 120)
  const all = await rawLines(ui)
  expect(all[0]).toBe('THIS CHAT: alpha')
  expect((await ui.find({ type: 'Text', text: /^THIS CHAT: / }))?.props).toMatchObject({ bold: true })
  // identity, quota rows, then the banner; each quota row once
  expect(all.slice(1, 3)).toEqual(['QUOTA claude wk 19%', 'QUOTA codex wk 44%'])
  expect(all[3]).toBe('you are here: mine | alpha | fix it | pid 1001 | waiting')
  expect(all.filter(t => t.startsWith('QUOTA ')).length).toBe(2)
  expect(all.some(t => t.includes('/home/'))).toBe(false)
  await ui.unmount()
})

test('only the project header holding this chat carries the marker', async ($, on) => {
  await load($, on, views({ ...ownProjects() }))
  const ui = await draw($, 120)
  const heads = await buttons(ui)
  expect(heads.filter(t => t.includes('★')).length).toBe(1)
  expect(heads.find(t => t.includes('★'))).toMatch(/^[▾▸] ★ alpha/)
  expect(heads.find(t => /beta/.test(t))).not.toContain('★')
  await ui.unmount()
})

test('no marker and no identity row when the own chat is nowhere', async ($, on) => {
  await load($, on, views({ ...ownProjects(), session_index: [], sessions: [pnode(2, { project: 'beta', pid: 1002 })] }))
  const ui = await draw($, 120)
  expect((await buttons(ui)).some(t => t.includes('★'))).toBe(false)
  expect((await rawLines(ui)).some(t => t.startsWith('THIS CHAT:'))).toBe(false)
  await ui.unmount()
})

test('a collector that is down dims the quota rows and the row budget still holds', async ($, on) => {
  await load($, on, views({ ...ownProjects(), generated: NOW_S - 600 }))
  const ui = await draw($, 120)
  expect((await ui.find({ type: 'Text', text: /^QUOTA claude/ }))?.props).toMatchObject({ dimColor: true })
  await ui.unmount()
})

test('the quota rows sit in the head, so a small row budget keeps them and trims the body', () => {
  const parsed = parseViews(JSON.stringify(views({ ...ownProjects() })))
  if (!parsed.ok) throw new Error('fixture does not parse')
  const shown = { views: parsed.views, ownId: OWN, nowMs: NOW_S * 1000, goodAtMs: NOW_S * 1000, note: null }
  const out = buildLines(shown, 100, 7).map(l => l.text)
  expect(out.length).toBeLessThanOrEqual(7)
  expect(out[0]).toMatch(/^THIS CHAT: /)
  expect(out.filter(t => t.startsWith('QUOTA ')).length).toBe(1)
})

test('an unattached group the collector calls other is headed UNATTACHED, never OTHER', async ($, on) => {
  const kid = { pid: 4321, agent: 'other', cmd: 'mystery --flag', cpu: '1%', rss: '1M', stale: false, age: '' }
  await load($, on, views({
    ...ownProjects(),
    unattached: [{ name: 'other', procs: [kid], sessions: [], hidden: 0 }, { name: '', procs: [kid], sessions: [], hidden: 0 }, { name: 'codex', procs: [kid], sessions: [], hidden: 0 }],
  }))
  const ui = await draw($, 120)
  const all = await rawLines(ui)
  expect(all.filter(t => t === 'UNATTACHED').length).toBe(2)
  expect(all).toContain('codex')
  expect(all.some(t => /^other$/i.test(t))).toBe(false)
  await ui.unmount()
})

test('the flat list also heads leftovers UNATTACHED and shows no other agent word', async ($, on) => {
  const kid = { pid: 4321, agent: 'other', cmd: 'mystery --flag', cpu: '1%', rss: '1M', stale: false, age: '' }
  const sess = node(9, { agent: 'other' })
  await load($, on, views({ unattached: [{ name: 'other', procs: [kid], sessions: [sess], hidden: 0 }] }))
  const ui = await draw($, 120)
  const all = await rawLines(ui)
  expect(all).toContain('UNATTACHED')
  expect(all.some(t => /\bother\b/i.test(t))).toBe(false)
  await ui.unmount()
})

// ---- project blocks: MAIN, OTHER AI and CI -------------------------------------------------

const AI_ROW = { kind: 'ollama', text: 'gemma:12b', state: 'busy', stale: false }
const CI_ROW = { kind: 'runner', text: 'runner-1  ci  build  step 2/5  1m', state: 'busy', stale: false }

function blockProject(over: Record<string, unknown> = {}) {
  return {
    name: 'alpha', summary: '3 sessions: 1 busy, 2 idle', total: 3, issue: false, busy: 1,
    pids: [1001, 1002, 1003], hidden: 0, main: 'claude',
    other_ai: [AI_ROW], other_ai_summary: 'ollama 1 busy', other_ai_hidden: 0,
    ci: [CI_ROW], ci_summary: '1 job running', ci_hidden: 0,
    ...over,
  }
}

function blockViews(project: Record<string, unknown>) {
  const sessions = [pnode(1, { state: 'busy' }), pnode(2), pnode(3)]
  return views({ sessions, projects: [project] })
}

test('an open project draws MAIN, OTHER AI and CI in that order, the header counts each', async ($, on) => {
  await load($, on, blockViews(blockProject()))
  const ui = await draw($, 140)
  const all = await rawLines(ui)
  const at = (t: string) => all.findIndex(l => l.trim() === t)
  expect(at('MAIN claude')).toBeGreaterThan(-1)
  expect(at('MAIN claude')).toBeLessThan(at('OTHER AI'))
  expect(at('OTHER AI')).toBeLessThan(at('CI'))
  expect(all.some(l => /^ {4}ollama {2}gemma:12b {2}busy/.test(l))).toBe(true)
  expect(all.some(l => /^ {4}runner {2}runner-1/.test(l))).toBe(true)
  expect(all.findIndex(l => /^ {4}work-1 /.test(l))).toBeGreaterThan(at('MAIN claude'))
  expect((await buttons(ui))[0]).toBe('▾ alpha  3 sessions: 1 busy, 2 idle  |  other AI: ollama 1 busy  |  CI: 1 job running')
  await ui.unmount()
})

test('a block with no rows draws no label', async ($, on) => {
  await load($, on, blockViews(blockProject({ ci: [], ci_summary: '' })))
  const ui = await draw($, 140)
  const all = await rawLines(ui)
  expect(all.some(l => l.trim() === 'CI')).toBe(false)
  expect(all.some(l => l.trim() === 'OTHER AI')).toBe(true)
  await ui.unmount()
})

test('a collapsed project draws counts in its header but no block', async ($, on) => {
  await load($, on, blockViews(blockProject()))
  const ui = await draw($, 140)
  await ui.press({ key: 'project-0' }) // fold it
  const all = await rawLines(ui)
  expect(all.some(l => ['MAIN claude', 'OTHER AI', 'CI'].includes(l.trim()))).toBe(false)
  expect((await buttons(ui))[0]).toContain('other AI: ollama 1 busy  |  CI: 1 job running')
  await ui.unmount()
})

test('a project without blocks draws no MAIN label, and another AI process is not a session child', async ($, on) => {
  const kid = (o: Record<string, unknown>) => ({ pid: 5100, agent: 'codex', cmd: 'codex exec side-run', cpu: '1%', rss: '40M', stale: false, age: '', ...o })
  const sessions = [pnode(1, { children: [kid({ other_ai: true })] }), pnode(2), pnode(3)]
  await load($, on, views({ sessions, projects: [blockProject({ other_ai: [], other_ai_summary: '', ci: [], ci_summary: '' })] }))
  const ui = await draw($, 140)
  const all = await rawLines(ui)
  expect(all.some(l => l.trim().startsWith('MAIN'))).toBe(false)
  expect(all.some(l => l.includes('side-run'))).toBe(false)
  await ui.unmount()
})

test('block fields from a hostile file are scrubbed and capped; old files parse with empty blocks', () => {
  const evil = ESC + '[31mred' + ESC + ']0;pwn' + BEL + 'x'
  const rowsIn = Array.from({ length: 40 }, () => ({ kind: evil, text: evil, state: evil, stale: 'x' }))
  const doc = JSON.stringify({
    schema: 2, generated: NOW_S, status: 'ok',
    projects: [{ name: 'a', summary: 's', total: 1, pids: [], other_ai: rowsIn, ci: 'nope', other_ai_summary: evil, other_ai_hidden: -4 }, { name: 'old', summary: 's', total: 1, pids: [] }],
  })
  const parsed = parseViews(doc)
  expect(parsed.ok).toBe(true)
  if (!parsed.ok) return
  const [a, old] = parsed.views.projects ?? []
  expect(a?.otherAi.length).toBe(16)
  expect(JSON.stringify(a)).not.toContain(ESC)
  expect(JSON.stringify(a)).not.toContain(BEL)
  expect(a?.ci).toEqual([])
  expect(a?.otherAiHidden).toBe(0)
  expect(old?.otherAi).toEqual([])
  expect(old?.ciSummary).toBe('')
  expect(old?.main).toBe('')
})

test('when rows run short the attached blocks go before any session line', () => {
  const v = parseViews(JSON.stringify({ ...blockViews(blockProject()), schema: 2 }))
  expect(v.ok).toBe(true)
  if (!v.ok) return
  const shown = { views: v.views, ownId: null, nowMs: NOW_S * 1000, goodAtMs: NOW_S * 1000, note: null }
  const full = buildLines(shown, 140, 60).map(l => l.text)
  expect(full.some(t => t.trim() === 'OTHER AI')).toBe(true)
  const tight = buildLines(shown, 140, 18)
  const text = tight.map(l => l.text)
  expect(text.some(t => t.trim() === 'OTHER AI')).toBe(false)
  expect(text.some(t => t.includes('work-1'))).toBe(true)
  expect(text.some(t => /other AI or CI blocks/.test(t))).toBe(true)
})

test('a child process of the claude agent that no program rule matches is labeled helper, not blank', () => {
  const kid = (cmd: string) => ({ pid: 9, agent: 'claude', cmd, cpu: '1%', rss: '1M', stale: false, age: '', sessionId: '', reason: '', otherAi: false })
  expect(kindLabel(kid('mystery --flag'))).toBe('helper')
  expect(kindLabel(kid('node x.js'))).toBe('node')
})

test('a child with an empty cmd and agent other never renders the word other (#178)', async ($, on) => {
  const kid = { pid: 4321, agent: 'other', cmd: '', cpu: '1%', rss: '1M', stale: false, age: '' }
  await load($, on, views({ unattached: [{ name: 'other', procs: [kid], sessions: [], hidden: 0 }] }))
  const ui = await draw($, 120)
  const all = await rawLines(ui)
  expect(all.some(t => /\bother\b/i.test(t))).toBe(false)
  expect(all.some(t => t.includes('4321'))).toBe(true)
  await ui.unmount()
})

test('a runner whose job is in a project CI block shows a pointer, not the job fields (#182)', async ($, on) => {
  await load($, on, views({
    runners: [
      { name: 'r1', state: 'busy', repo: 'example/alpha', step: '3/7', elapsed: '2m', stale: false, project: 'alpha' },
      { name: 'r2', state: 'busy', repo: 'example/zeta', step: '1/4', elapsed: '1m', stale: false, project: '' },
    ],
  }))
  const ui = await draw($, 120)
  const all = await rawLines(ui)
  const r1 = all.find(t => t.includes('r1')) ?? ''
  const r2 = all.find(t => t.includes('r2')) ?? ''
  expect(r1).toContain('job under alpha CI')
  expect(r1).not.toContain('example/alpha')
  expect(r1).not.toContain('3/7')
  expect(r2).toContain('example/zeta')
  expect(r2).not.toContain('under')
  await ui.unmount()
})
