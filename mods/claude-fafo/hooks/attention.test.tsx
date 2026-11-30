import { expect, test } from 'claude-code/testing'
import { buildLines } from './layout'
import { parseViews } from './views'

// The NEEDS ATTENTION block: the collector writes `attention` (severity, kind, text, age) and
// `attention_hidden` in views.json (additive keys). These tests are pure: parseViews and
// buildLines read and draw the document, no engine is needed.

const NOW_S = 1_000_000
const OWN = 'sid-own-0001'
const ESC = String.fromCharCode(27)
const BEL = String.fromCharCode(7)

const doc = (over: Record<string, unknown> = {}) => ({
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
  ...over,
})

function parsed(over: Record<string, unknown> = {}) {
  const r = parseViews(JSON.stringify(doc(over)))
  if (!r.ok) throw new Error('fixture does not parse')
  return r.views
}

const crit = { severity: 'crit', kind: 'runner', text: 'runner runner-a down', age: 0 }
const warn = { severity: 'warn', kind: 'runaway', text: 'runaway node pid 77 cpu 92%', age: 10 }

function draw(over: Record<string, unknown> = {}, width = 100) {
  const views = parsed(over)
  return buildLines({ views, ownId: OWN, nowMs: NOW_S * 1000, goodAtMs: NOW_S * 1000, note: null }, width, 40)
}

// parseViews

test('attention rows and the hidden count are read', () => {
  const v = parsed({ attention: [crit, warn], attention_hidden: 3 })
  expect(v.attention).toEqual([
    { crit: true, text: 'runner runner-a down' },
    { crit: false, text: 'runaway node pid 77 cpu 92%' },
  ])
  expect(v.attentionHidden).toBe(3)
})

test('a file without the keys (an older collector) parses to an empty block', () => {
  const v = parsed()
  expect(v.attention).toEqual([])
  expect(v.attentionHidden).toBe(0)
})

test('an empty list parses to an empty block', () => {
  const v = parsed({ attention: [], attention_hidden: 0 })
  expect(v.attention).toEqual([])
  expect(v.attentionHidden).toBe(0)
})

test('hostile attention values are scrubbed, cut and bounded', () => {
  const long = 'x'.repeat(500)
  const rows = [
    { severity: 'crit', text: `bad${ESC}[31m${BEL}text` },
    { severity: 'warn', text: long },
    { severity: 'warn', text: '' }, // empty text is dropped
    { severity: 'warn', text: 7 }, // not a string is dropped
    'not an object',
    null,
  ]
  const v = parsed({ attention: rows, attention_hidden: -4 })
  expect(v.attention.map(a => a.text.includes(ESC) || a.text.includes(BEL))).toEqual([false, false])
  expect(v.attention[0]?.text).toBe('bad text') // the CSI goes, the bell becomes a space
  expect(v.attention[1]?.text.length).toBe(160)
  expect(v.attentionHidden).toBe(0)
})

test('only the first 32 attention rows are kept; a bad hidden count is 0, a fraction is floored', () => {
  const many = Array.from({ length: 40 }, (_, i) => ({ severity: 'warn', text: `row ${i}` }))
  expect(parsed({ attention: many }).attention.length).toBe(32)
  expect(parsed({ attention: [warn], attention_hidden: 'x' }).attentionHidden).toBe(0)
  expect(parsed({ attention: [warn], attention_hidden: 2.9 }).attentionHidden).toBe(2)
})

test('a severity other than crit reads as a warning', () => {
  const v = parsed({ attention: [{ severity: 'bogus', text: 'a' }, { text: 'b' }] })
  expect(v.attention.map(a => a.crit)).toEqual([false, false])
})

// buildLines

test('the block has a heading, one row per item in the severity color, and nothing else', () => {
  const lines = draw({ attention: [crit, warn], attention_hidden: 0 })
  const at = lines.findIndex(l => l.text === 'NEEDS ATTENTION')
  expect(at >= 0).toBe(true)
  expect(lines[at]?.bold).toBe(true)
  expect(lines[at]?.color).toBe('warning')
  expect(lines[at + 1]?.text).toBe('  runner runner-a down')
  expect(lines[at + 1]?.color).toBe('error')
  expect(lines[at + 2]?.text).toBe('  runaway node pid 77 cpu 92%')
  expect(lines[at + 2]?.color).toBe('warning')
  expect(lines.some(l => /^ {2}\+\d+ more$/.test(l.text))).toBe(false)
})

test('hidden items add a +N more row, dimmed', () => {
  const lines = draw({ attention: [crit], attention_hidden: 4 })
  const at = lines.findIndex(l => l.text === 'NEEDS ATTENTION')
  expect(lines[at + 2]?.text).toBe('  +4 more')
  expect(lines[at + 2]?.dim).toBe(true)
})

test('an empty block draws no heading and no row', () => {
  for (const over of [{}, { attention: [], attention_hidden: 0 }, { attention_hidden: 5 }]) {
    const lines = draw(over)
    expect(lines.some(l => l.text.includes('NEEDS ATTENTION'))).toBe(false)
    expect(lines.some(l => l.text.includes('more') && l.text.startsWith('  +'))).toBe(false)
  }
})

test('rows are cut to the pane width', () => {
  const lines = draw({ attention: [{ severity: 'warn', text: 'y'.repeat(150) }] }, 30)
  for (const l of lines) expect(l.text.length).toBeLessThanOrEqual(30)
})

test('the block sits before the sources row', () => {
  const lines = draw({ attention: [crit], health: [{ name: 'claude', status: 'ok', age: '1s' }] })
  const texts = lines.map(l => l.text)
  const head = texts.indexOf('NEEDS ATTENTION')
  const sources = texts.findIndex(t => t.startsWith('claude ok'))
  expect(head >= 0 && sources > head).toBe(true)
})
