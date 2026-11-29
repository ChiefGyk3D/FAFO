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

type Ctl = { reads: number; writes: number; sends: number; redacted: string[]; isOpen: boolean }

async function boot(
  $: Engine,
  on: On,
  opts: {
    messages?: (args: { last?: number }) => unknown
    redact?: (text: string) => unknown
    closeFails?: boolean
  } = {},
) {
  const clock = mock.clock(on, { now: NOW_S * 1000 })
  mock.env(on, { HOME: '/home/example', XDG_RUNTIME_DIR: '/run/user/1' })
  const ctl: Ctl = { reads: 0, writes: 0, sends: 0, redacted: [], isOpen: true }
  on('session.id', () => ({ value: OWN }))
  on('command.register', () => ({ value: { command: 'fafo' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.panes', () => ({ value: ctl.isOpen ? [{ id: 'fafo' }] : [] }) as never)
  on('turn.complete', (_, e) => ({ text: e.answer }))
  on('prompt.submit', (_, e) => ({ text: e.text }))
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

test('the typed prompt is the primary source: no transcript read is needed', async ($, on) => {
  await boot($, on, { messages: () => new Error('no transcript') })
  await send($, `fix ${SECRET} please`)
  const ui = await draw($)
  const t = await texts(ui)
  expect(t[0]).toBe('recap: fix [redacted] please')
  expect(t.join('\n').includes(SECRET)).toBe(false)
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
