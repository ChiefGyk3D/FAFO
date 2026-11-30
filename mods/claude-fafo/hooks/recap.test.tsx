import { expect, mock, test } from 'claude-code/testing'
import type { Engine } from 'claude-code/testing'
import type { On } from 'claude-code'

const PLUGIN = 'fafo-pane'
const NOW_S = 1_000_000
const OWN = 'sid-own-0001'
const ESC = String.fromCharCode(27)
const SECRET = 'sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUV'

type Row = { role: 'user' | 'assistant'; text: string; toolUses: unknown[]; toolResults?: unknown[]; uuid?: string }
const user = (text: string): Row => ({ role: 'user', text, toolUses: [] })
const assistant = (text: string): Row => ({ role: 'assistant', text, toolUses: [] })
const toolResult = (): Row => ({ role: 'user', text: '', toolUses: [], toolResults: [{ tool_use_id: 'x', text: 'out', isError: false }] })

const viewsDoc = {
  schema: 2,
  generated: NOW_S,
  status: 'ok',
  age_s: 1,
  banner: null,
  message: '',
  health: [],
  host: { load: '1', cpu: '1%', mem: '1%', gpu: '' },
  sessions: [{ session_id: OWN, name: 'mine', pid: 77, agent: 'claude', project: 'proj-x', task: 'collector task', state: 'idle', children: [], children_hidden: 0 }],
  sessions_hidden: 0,
  unattached: [],
  runners: [],
  runners_hidden: 0,
  quota: [],
  session_index: [],
}

type Ctl = { failSubmit: boolean; reads: number; writes: number; sends: number; redacted: string[]; isOpen: boolean; calls: { prompt: string; system?: string; maxTokens?: number; timeoutMs?: number; model: string }[] }

async function boot(
  $: Engine,
  on: On,
  opts: {
    messages?: (args: { last?: number }) => unknown
    redact?: (text: string) => unknown
    closeFails?: boolean
    complete?: (prompt: string, n: number) => unknown
    options?: Record<string, unknown>
  } = {},
) {
  const clock = mock.clock(on, { now: NOW_S * 1000 })
  mock.env(on, { HOME: '/home/example', XDG_RUNTIME_DIR: '/run/user/1' })
  const ctl: Ctl = { failSubmit: false, reads: 0, writes: 0, sends: 0, redacted: [], isOpen: true, calls: [] }
  on('model.complete', (_, e) => {
    ctl.calls.push({ prompt: e.prompt, system: e.system, maxTokens: e.maxTokens, timeoutMs: e.timeoutMs, model: e.model })
    const v = opts.complete?.(e.prompt, ctl.calls.length)
    if (v instanceof Error) throw v
    if (v === undefined) return { value: { isAnswered: false, reason: 'api-error', status: 500, error: 'unknown', usage: { input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 } } } as never
    return Promise.resolve(v).then(x => ({ value: x })) as never
  })
  on('session.id', () => ({ value: OWN }))
  on('command.register', () => ({ value: { command: 'fafo' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.panes', () => ({ value: ctl.isOpen ? [{ id: 'fafo' }] : [] }) as never)
  on('turn.complete', (_, e) => ({ text: e.answer }))
  on('prompt.submit', (_, e) => {
    if (ctl.failSubmit) throw new Error('submit failed')
    return { text: e.text }
  })
  on('session.end', (_, e) => ({ sessionId: e.sessionId }))
  on('ui.close', () => {
    if (opts.closeFails) throw new Error('close failed')
    ctl.isOpen = false
    return { value: undefined } as never
  })
  on('fs.read', () => {
    ctl.reads += 1
    return { value: JSON.stringify(viewsDoc) }
  })
  on('fs.write', () => {
    ctl.writes += 1
    return { deny: 'no writes' } as never
  })
  on('http.fetch', () => {
    ctl.sends += 1
    return { deny: 'no network' } as never
  })
  if (opts.messages) {
    on('session.messages', (_, e) => {
      const v = opts.messages?.(e as { last?: number })
      if (v instanceof Error) throw v
      return { value: v } as never
    })
  }
  on('session.redact', (_, e) => {
    ctl.redacted.push(e.text)
    if (opts.redact) {
      const v = opts.redact(e.text)
      if (v instanceof Error) throw v
      return { value: v } as never
    }
    return { value: e.text.split(SECRET).join('[redacted]') } as never
  })
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.settle()
  await clock.advance(2000)
  return { clock, ctl }
}

async function turn($: Engine, agentId?: string) {
  await $.turn.complete({
    answer: 'done',
    durationMs: 1,
    isAborted: false,
    turnId: 't1',
    reason: 'answer',
    ...(agentId === undefined ? {} : { agentId }),
  } as never)
}

async function draw($: Engine) {
  return $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'Pane',
    requestId: 'fafo',
    props: { title: 'FAFO', isFocused: false, bodyColumns: 120, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} } as never,
    viewport: { columns: 124, rows: 44 },
  })
}

async function texts(ui: Awaited<ReturnType<typeof draw>>) {
  // The identity and quota rows lead the head; these tests look at the rows after them.
  return (await ui.findAll({ type: 'Text' })).map(f => f.text).filter(t => !/^(THIS CHAT: |QUOTA )/.test(t))
}

test('recap shows the last user prompt of this chat on the first row, one line', async ($, on) => {
  const rows = [user('first question'), assistant('answer'), user('please fix the flaky\ntest in the parser'), toolResult(), assistant('ok')]
  const { ctl } = await boot($, on, { messages: () => rows })
  await turn($)
  const ui = await draw($)
  const t = await texts(ui)
  expect(t[0]).toBe('recap: please fix the flaky test in the parser')
  expect(t[1]).toMatch(/^you are here:/)
  expect(ctl.writes).toBe(0)
  expect(ctl.sends).toBe(0)
  await ui.unmount()
})

test('recap skips tool results, command rows and meta rows', async ($, on) => {
  const rows = [
    user('real prompt'),
    user('<command-name>/clear</command-name>'),
    user('<system-reminder>hidden</system-reminder>'),
    toolResult(),
    user(''),
    assistant('reply'),
  ]
  await boot($, on, { messages: () => rows })
  await turn($)
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: real prompt')
  await ui.unmount()
})

test('a long prompt is cut to about 100 characters with an ellipsis', async ($, on) => {
  await boot($, on, { messages: () => [user('word '.repeat(80))] })
  await turn($)
  const ui = await draw($)
  const first = (await texts(ui))[0] ?? ''
  expect(first.startsWith('recap: word word')).toBe(true)
  expect(first.endsWith('…')).toBe(true)
  expect(first.length).toBeLessThanOrEqual('recap: '.length + 100)
  await ui.unmount()
})

test('no prompt yet: no recap row at all', async ($, on) => {
  await boot($, on, { messages: () => [assistant('hello')] })
  await turn($)
  const ui = await draw($)
  const t = await texts(ui)
  expect(t[0]).toMatch(/^you are here:/)
  expect(t.some(x => x.startsWith('recap'))).toBe(false)
  await ui.unmount()
})

test('a secret and an escape sequence in a prompt never reach the rendered tree', async ($, on) => {
  const prompt = `use ${SECRET} now ${ESC}[31mred${ESC}]0;title${String.fromCharCode(7)} end`
  const { ctl } = await boot($, on, { messages: () => [user(prompt)] })
  await turn($)
  const ui = await draw($)
  const t = await texts(ui)
  const all = t.join('\n')
  expect(all.includes(SECRET)).toBe(false)
  expect(all.includes('ABCDEFGHIJKL')).toBe(false)
  expect(all.includes(ESC)).toBe(false)
  expect(t[0]).toBe('recap: use [redacted] now red end')
  expect(ctl.redacted.length).toBe(1)
  expect(ctl.writes + ctl.sends).toBe(0)
  await ui.unmount()
})

test('guard bites: when redact fails the raw prompt is not shown, the collector task is', async ($, on) => {
  await boot($, on, { messages: () => [user(`token ${SECRET}`)], redact: () => new Error('redact down') })
  await turn($)
  const ui = await draw($)
  const t = await texts(ui)
  expect(t.join('\n').includes(SECRET)).toBe(false)
  expect(t[0]).toBe('recap: collector task')
  await ui.unmount()
})

test('messages unavailable: falls back to the collector task, else nothing', async ($, on) => {
  await boot($, on, { messages: () => new Error('no messages') })
  await turn($)
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: collector task')
  await ui.unmount()
})

test('a deny from messages also falls back to the task', async ($, on) => {
  await boot($, on, { messages: () => ({ deny: 'not allowed' }) })
  await turn($)
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: collector task')
  await ui.unmount()
})

test('a subagent turn does not change the recap', async ($, on) => {
  let rows: Row[] = [user('main prompt')]
  await boot($, on, { messages: () => rows })
  await turn($)
  rows = [user('subagent prompt')]
  await turn($, 'agent-9')
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: main prompt')
  await ui.unmount()
})

test('a failing hook never breaks the turn', async ($, on) => {
  await boot($, on, { messages: () => new Error('boom'), redact: () => new Error('boom') })
  await expect(turn($)).resolves.toBeUndefined()
})

test('a failing ui.close below still stops the refresh timer', async ($, on) => {
  const { clock, ctl } = await boot($, on, { closeFails: true })
  await $.command.run({ command: 'fafo', args: '' } as never).catch(() => undefined)
  await clock.advance(2000)
  const frozen = ctl.reads
  await clock.advance(20_000)
  expect(ctl.reads).toBe(frozen)
})

const send = ($: Engine, text: string, extra: Record<string, unknown> = {}) =>
  $.prompt.submit({ text, ...extra } as never)

test('a failing prompt.submit below leaves the pane working for the next prompt', async ($, on) => {
  const { ctl } = await boot($, on, { messages: () => new Error('no transcript') })
  ctl.failSubmit = true
  // The harness may reject the call or not: only the pane's own state is asserted (as the
  // ui.close test does). Whether the registration has a .catch is shown by `claude plugin validate`.
  await send($, 'first ask').catch(() => undefined)
  ctl.failSubmit = false
  await send($, 'second ask')
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: second ask')
  expect(ctl.writes).toBe(0)
  expect(ctl.sends).toBe(0)
  await ui.unmount()
})

test('the typed prompt is the primary source: no transcript read is needed', async ($, on) => {
  await boot($, on, { messages: () => new Error('no transcript') })
  await send($, `fix ${SECRET} please`)
  const ui = await draw($)
  const t = await texts(ui)
  expect(t[0]).toBe('recap: fix [redacted] please')
  expect(t.join('\n').includes(SECRET)).toBe(false)
  await ui.unmount()
})

test('harness wrappers are stripped from a typed prompt and the whitespace collapses (#186)', async ($, on) => {
  await boot($, on, {})
  await send($, '<pasted_content id="abc-123">fix the\n\n  parser</pasted_content><system-reminder>noise</system-reminder>')
  const ui = await draw($)
  const t = await texts(ui)
  expect(t[0]).toBe('recap: fix the parser')
  expect(t.join('\n').includes('pasted_content')).toBe(false)
  await ui.unmount()
})

test('a transcript prompt is stripped of wrappers too, and a wrapper-only row is skipped (#186)', async ($, on) => {
  const rows = [user('earlier ask'), user('<pasted_content id="n1">later ask</pasted_content>'), user('<system-reminder>x</system-reminder>')]
  await boot($, on, { messages: () => rows })
  await turn($)
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: later ask')
  await ui.unmount()
})

test('meta and command prompts do not change the recap', async ($, on) => {
  await boot($, on, {})
  await send($, 'real prompt')
  await send($, 'engine nudge', { isMeta: true })
  await send($, '/fafo', { command: { name: 'fafo', args: '' } })
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: real prompt')
  await ui.unmount()
})

test('a long tool turn cannot push the prompt out of the transcript read', async ($, on) => {
  const rows: Row[] = [user('the original ask')]
  for (let i = 0; i < 300; i++) rows.push(i % 2 ? assistant('step') : toolResult())
  await boot($, on, { messages: a => rows.slice(-(a.last ?? rows.length)) })
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: the original ask')
  await ui.unmount()
})

test('a resumed chat shows its last prompt at session start', async ($, on) => {
  await boot($, on, { messages: () => [user('earlier work'), assistant('ok')] })
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: earlier work')
  await ui.unmount()
})

test('a /clear (session.end clear) drops the old recap', async ($, on) => {
  await boot($, on, { messages: () => [assistant('hello')] })
  await send($, 'old chat prompt')
  await $.session.end({ reason: 'clear', sessionId: 'old' } as never)
  const ui = await draw($)
  const t = await texts(ui)
  expect(t.some(x => x.startsWith('recap'))).toBe(false)
  await ui.unmount()
})

test('a transcript with no prompt clears an older recap', async ($, on) => {
  let rows: Row[] = [user('first')]
  await boot($, on, { messages: () => rows })
  rows = [assistant('summary after compaction')]
  await $.session.end({ reason: 'clear', sessionId: 'old' } as never)
  await turn($)
  const ui = await draw($)
  expect((await texts(ui)).some(x => x.startsWith('recap'))).toBe(false)
  await ui.unmount()
})

test('a failed redaction never leaves the older prompt on screen', async ($, on) => {
  let fail = false
  await boot($, on, { messages: () => [assistant('x')], redact: t => (fail ? new Error('down') : t) })
  await send($, 'older prompt')
  fail = true
  await send($, `newer ${SECRET}`)
  const ui = await draw($)
  const t = await texts(ui)
  expect(t.join('\n').includes('older prompt')).toBe(false)
  expect(t.join('\n').includes(SECRET)).toBe(false)
  expect(t[0]).toBe('recap: collector task')
  await ui.unmount()
})

// ---- model summary (#177) ----
const usage = { input_tokens: 10, output_tokens: 10, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 }
const answer = (text: string) => ({ isAnswered: true, text, usage }) as never
const SUMMARY = "We're getting the pane clean. Next, merge the PRs."

async function settle(clock: { advance: (ms: number) => Promise<unknown>; settle: () => Promise<unknown> }) {
  await clock.advance(3000)
  await clock.settle()
}

test('a main turn asks the model for a summary and shows it as the recap', async ($, on) => {
  const rows = [user('make the pane scrollable'), assistant('done, PR is up'), user('ok merge it')]
  const { clock, ctl } = await boot($, on, { messages: () => rows, complete: () => answer(SUMMARY) })
  await turn($)
  await settle(clock)
  expect(ctl.calls.length).toBe(1)
  expect(ctl.calls[0]?.model).toBe('haiku')
  expect(ctl.calls[0]?.maxTokens).toBeLessThanOrEqual(120)
  expect(ctl.calls[0]?.timeoutMs).toBeGreaterThan(0)
  expect(ctl.calls[0]?.prompt).toContain('make the pane scrollable')
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe(`recap: ${SUMMARY}`)
  expect(ctl.writes + ctl.sends).toBe(0)
  await ui.unmount()
})

test('summary input: last 8 text messages, redacted, clipped, no tool output, no meta rows', async ($, on) => {
  const rows: Row[] = []
  for (let i = 0; i < 12; i++) rows.push(i % 2 ? assistant(`msg-${i} ${'x'.repeat(900)}`) : user(`msg-${i} ${SECRET}`))
  rows.push(toolResult(), user('<system-reminder>hidden</system-reminder>'))
  rows.push({ role: 'assistant', text: 'TOOLOUT', toolUses: [{ id: 'a' }] } as Row)
  const { clock, ctl } = await boot($, on, { messages: () => rows, complete: () => answer(SUMMARY) })
  await turn($)
  await settle(clock)
  const p = ctl.calls[0]?.prompt ?? ''
  expect(p.includes(SECRET)).toBe(false)
  expect(p.includes('hidden')).toBe(false)
  expect(p.includes('msg-3 ')).toBe(false)
  expect(p.includes('msg-11 ')).toBe(true)
  expect(p.includes('x'.repeat(700))).toBe(false)
  expect(p.length).toBeLessThan(8 * 700 + 800)
})

test('summary input never carries wrapper tags or reminder text (#186)', async ($, on) => {
  const rows: Row[] = [
    user('<pasted_content id="abc-123">fix the parser</pasted_content>'),
    assistant('looking'),
    user('<system-reminder>reminder noise</system-reminder>real follow up'),
    user('<system-reminder>only noise</system-reminder>'),
  ]
  const { clock, ctl } = await boot($, on, { messages: () => rows, complete: () => answer(SUMMARY) })
  await turn($)
  await settle(clock)
  const p = ctl.calls[0]?.prompt ?? ''
  expect(p.includes('pasted_content')).toBe(false)
  expect(p.includes('reminder noise')).toBe(false)
  expect(p.includes('only noise')).toBe(false)
  expect(p.includes('Person: fix the parser')).toBe(true)
  expect(p.includes('Person: real follow up')).toBe(true)
})

test('a reminder block before the typed text still yields the typed text (#186)', async ($, on) => {
  const rows = [user('<system-reminder>noise</system-reminder>real question')]
  await boot($, on, { messages: () => rows, complete: () => undefined })
  await turn($)
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: real question')
  await ui.unmount()
})

test('summary is cleaned, redacted again and clipped to about 220 characters', async ($, on) => {
  const dirty = `done ${SECRET} ${ESC}[31mred${ESC}[0m ${'word '.repeat(100)}`
  const { clock } = await boot($, on, { messages: () => [user('hi')], complete: () => answer(dirty) })
  await turn($)
  await settle(clock)
  const ui = await draw($)
  const first = (await texts(ui))[0] ?? ''
  expect(first.includes(SECRET)).toBe(false)
  expect(first.includes(ESC)).toBe(false)
  expect(first.endsWith('…')).toBe(true)
  expect(first.length).toBeLessThanOrEqual('recap: '.length + 220)
  await ui.unmount()
})

const FALLBACKS: [string, unknown][] = [
  ['not answered (api error)', undefined],
  ['an empty text', answer('   ')],
  ['an empty-reply result', { isAnswered: false, reason: 'empty-reply', usage } as never],
]
for (const [label, reply] of FALLBACKS) {
  test(`fallback to the last prompt: ${label}`, async ($, on) => {
    const { clock } = await boot($, on, { messages: () => [user('typed prompt')], complete: reply === undefined ? undefined : () => reply })
    await turn($)
    await settle(clock)
    const ui = await draw($)
    expect((await texts(ui))[0]).toBe('recap: typed prompt')
    await ui.unmount()
  })
}

test('a throwing model call falls back and never breaks the turn', async ($, on) => {
  const { clock } = await boot($, on, { messages: () => [user('typed prompt')], complete: () => new Error('x') })
  await expect(turn($)).resolves.toBeUndefined()
  await settle(clock)
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: typed prompt')
  await ui.unmount()
})

test('off by option: no model call, the last prompt shows', { options: { summary: false } }, async ($, on) => {
  const { clock, ctl } = await boot($, on, { messages: () => [user('typed prompt')], complete: () => answer(SUMMARY) })
  await turn($)
  await settle(clock)
  expect(ctl.calls.length).toBe(0)
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: typed prompt')
  await ui.unmount()
})

test('a subagent turn makes no model call', async ($, on) => {
  const { clock, ctl } = await boot($, on, { messages: () => [user('main')], complete: () => answer(SUMMARY) })
  await turn($, 'agent-9')
  await settle(clock)
  expect(ctl.calls.length).toBe(0)
})

test('debounced: two quick turns make one call', async ($, on) => {
  const { clock, ctl } = await boot($, on, { messages: () => [user('main')], complete: () => answer(SUMMARY) })
  await turn($)
  await clock.advance(200)
  await turn($)
  await settle(clock)
  expect(ctl.calls.length).toBe(1)
})

test('stale result never overwrites a newer one', async ($, on) => {
  let release: (v: unknown) => void = () => undefined
  const first = new Promise(r => { release = r })
  const { clock, ctl } = await boot($, on, {
    messages: () => [user('main')],
    complete: (_p, n) => (n === 1 ? first : answer('Newer summary.')),
  })
  await turn($)
  await settle(clock)
  expect(ctl.calls.length).toBe(1)
  await turn($)
  await settle(clock)
  expect(ctl.calls.length).toBe(2)
  release(answer('Stale summary.'))
  await clock.settle()
  const ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: Newer summary.')
  await ui.unmount()
})

test('a /clear drops the summary and a late result does not bring it back', async ($, on) => {
  let release: (v: unknown) => void = () => undefined
  const slow = new Promise(r => { release = r })
  const { clock } = await boot($, on, { messages: () => [assistant('hello')], complete: () => slow as never })
  await turn($)
  await settle(clock)
  await $.session.end({ reason: 'clear', sessionId: 'old' } as never)
  release(answer(SUMMARY))
  await clock.settle()
  const ui = await draw($)
  expect((await texts(ui)).some(x => x.startsWith('recap'))).toBe(false)
  await ui.unmount()
})

test('guard bites: when redact fails no model call is made with raw text', async ($, on) => {
  const { clock, ctl } = await boot($, on, { messages: () => [user(`token ${SECRET}`)], redact: () => new Error('down'), complete: () => answer(SUMMARY) })
  await turn($)
  await settle(clock)
  expect(ctl.calls.length).toBe(0)
  const ui = await draw($)
  expect((await texts(ui)).join('\n').includes(SECRET)).toBe(false)
  await ui.unmount()
})

test('a new turn retires the old summary: a failed new call shows the last prompt, not the old summary', async ($, on) => {
  const { clock } = await boot($, on, {
    messages: () => [user('typed prompt')],
    complete: (_p, n) => (n === 1 ? answer('Old summary.') : undefined),
  })
  await turn($)
  await settle(clock)
  let ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: Old summary.')
  await ui.unmount()
  await turn($)
  await settle(clock)
  ui = await draw($)
  expect((await texts(ui))[0]).toBe('recap: typed prompt')
  await ui.unmount()
})
