import { expect, test } from 'claude-code/testing'
import { buildLines } from './layout'
import { clean, parseViews } from './views'

// The one text scrub for the pane: every string read from views.json goes through clean().
// Hostile strings are built from code points so no raw control sits in the source.

const ch = (...cps: number[]) => String.fromCodePoint(...cps)
const ESC = ch(0x1b)
const BEL = ch(7)
const ST8 = ch(0x9c)

// True when text holds anything that is not printable: a control, format or separator
// character, a private-use or unassigned code point, a lone surrogate, or a non-plain space.
const UNSAFE = /[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}]|[^\S ]|\p{Zs}(?<! )/u
const unsafe = (s: string) => UNSAFE.test(s)

const SEQUENCES: Record<string, string> = {
  csi: `${ESC}[31;1m`,
  csi8: `${ch(0x9b)}31m`,
  oscBel: `${ESC}]0;payload${BEL}`,
  oscSt: `${ESC}]0;payload${ESC}\\`,
  oscSt8: `${ESC}]0;payload${ST8}`,
  osc8: `${ch(0x9d)}0;payload${ST8}`,
  link: `${ESC}]8;;http://example.invalid/${ESC}\\`,
  dcs: `${ESC}Pq payload${ESC}\\`,
  dcs8: `${ch(0x90)}q payload${ST8}`,
  apc: `${ESC}_payload${ESC}\\`,
  pm: `${ESC}^payload${ESC}\\`,
  sos: `${ESC}Xpayload${ESC}\\`,
  sos8: `${ch(0x98)}payload${ST8}`,
}

for (const [name, seq] of Object.entries(SEQUENCES)) {
  test(`sequence ${name} leaves no payload and does not join the text around it`, () => {
    const out = clean(`ab${seq}cd`)
    expect(out).toBe('ab cd')
  })
}

test('unterminated sequences are removed to the end', () => {
  for (const tail of [`${ESC}]0;never ends`, `${ESC}[31;`, `${ESC}Pq data`, ESC, `${ch(0x9b)}3`, `${ch(0x90)}xx`]) {
    expect(clean(`keep${tail}`)).toBe('keep')
  }
})

test('invisible and non-printable characters are replaced, never kept', () => {
  const groups: number[] = [
    0x202a, 0x202b, 0x202c, 0x202d, 0x202e, 0x2066, 0x2067, 0x2068, 0x2069, // bidi
    0x200b, 0x200c, 0x200d, 0x2060, 0xfeff, 0x00ad, // zero width and soft hyphen
    0x2028, 0x2029, // line and paragraph separators
    0x034f, 0x115f, 0x3164, 0xfe0f, 0xffa0, 0xe0041, 0xe0001, // fillers and tags
    0xe000, 0xf8ff, 0x0378, 0xfffe, // private use and unassigned
    0, 0x7f, 0x85, 9, 10, 13, // NUL, DEL, C1, tab, newline, return
    0xd800, 0xdfff, // lone surrogates
  ]
  for (const cp of groups) {
    const out = clean(`a${ch(cp)}b`)
    expect(out).toBe('a b')
  }
})

test('unicode spaces become plain spaces and real letters survive', () => {
  expect(clean(`a${ch(0xa0)}b${ch(0x2003)}c${ch(0x3000)}d`)).toBe('a b c d')
  const text = `caf${ch(0xe9)} ${ch(0x65e5, 0x672c)} ${ch(0x3b1, 0x3b2)} e${ch(0x301)} ${ch(0x1f600)}`
  expect(clean(text)).toBe(text.normalize('NFC')) // accents compose, nothing is lost
})

test('over-long hostile input is bounded and fast', () => {
  const started = Date.now()
  for (const unit of [`${ESC}]`, `${ESC}[`, `${ESC}P`, `${ESC}]0;x${ESC}`, ch(0), ch(0x202e)]) {
    const out = clean(unit.repeat(500_000), 50)
    expect(out.length).toBeLessThanOrEqual(50)
    expect(unsafe(out)).toBe(false)
  }
  expect(Date.now() - started).toBeLessThan(3000)
})

test('seeded fuzz: random strings never leave an unsafe character', () => {
  let seed = 194
  const next = () => {
    seed = (Math.imul(seed, 1103515245) + 12345) & 0x7fffffff
    return seed
  }
  const pool = [
    ...Array.from({ length: 0x30 }, (_, i) => i),
    ...Array.from({ length: 0x21 }, (_, i) => 0x7f + i),
    0x1b, 0x9b, 0x9c, 0x90, 0x9d, 0x202e, 0x2066, 0x200b, 0x2028, 0x2029, 0x034f, 0xfe0f, 0xe000,
    0xd800, 0xdbff, 0xdc00, 0xe9, 0x65e5, 0x1f600, 0xa0, 0x5b, 0x5d, 0x5c, 0x61, 0x62, 0x20, 0x3b,
  ]
  let checked = 0
  for (let n = 0; n < 3000; n++) {
    const len = next() % 300
    let s = ''
    for (let i = 0; i < len; i++) s += String.fromCharCode(pool[next() % pool.length] as number)
    for (const cap of [1, 5, 40, 160]) {
      const out = clean(s, cap)
      expect(out.length).toBeLessThanOrEqual(cap)
      expect(unsafe(out)).toBe(false)
    }
    const full = clean(s, 4000)
    expect(clean(full, 4000)).toBe(full)
    checked++
  }
  expect(checked).toBe(3000)
})

test('a views.json whose every text field is hostile renders no unsafe character', () => {
  const hostileText = (i: number) => `a${ESC}[2Jb${ESC}]0;t${BEL}c${ch(0x202e)}d${ch(0xd800)}e${ch(0x90)}q${ST8}f t${i}`
  let n = 0
  const h = () => hostileText(n++)
  const child = () => ({ pid: 11, agent: h(), cmd: h(), cpu: h(), rss: h(), stale: false, age: h(), session_id: h(), reason: h() })
  const doc = {
    schema: 2, generated: 1_000_000, status: h(), age_s: 1, banner: h(), message: h(), hint: h(),
    health: [{ name: h(), status: h(), age: h() }],
    host: { load: h(), cpu: h(), mem: h(), gpu: h() },
    sessions: [{
      session_id: 'sid-own-0001', name: h(), address: h(), pid: 7, agent: h(), project: h(), task: h(),
      state: h(), branch: h(), elapsed: h(), cpu: h(), rss: h(), stale: false, age: h(),
      children: [child()], label: h(), cpu_total: h(), rss_total: h(), issue: h(), helper_text: h(),
      collapsed_names: [h()],
    }],
    unattached: [child()],
    llm: { models: [{ name: h(), vram: h(), context: h(), expires: h() }], queue: 0, inflight: [], gpu: h(), stale: false },
    runners: [{ name: h(), state: h(), repo: h(), job: h(), step: h(), age: h() }],
    quota: [{ name: h(), text: h(), spark: h(), level: 'ok', stale: false }],
    attention: [{ severity: 'crit', kind: h(), text: h(), age: 0 }],
    session_index: [{ session_id: 'sid-own-0001', name: h(), pid: 7, project: h(), state: h(), address: h() }],
  }
  const r = parseViews(JSON.stringify(doc))
  if (!r.ok) throw new Error('fixture does not parse')
  const seen: string[] = []
  const walk = (v: unknown): void => {
    if (typeof v === 'string') seen.push(v)
    else if (Array.isArray(v)) v.forEach(walk)
    else if (v && typeof v === 'object') for (const [k, x] of Object.entries(v)) { seen.push(k); walk(x) }
  }
  walk(r.views)
  expect(seen.length).toBeGreaterThan(40)
  for (const s of seen) expect(unsafe(s)).toBe(false)
  const shown = { views: r.views, ownId: 'sid-own-0001', nowMs: 1_000_000_000, goodAtMs: 1_000_000_000, note: null }
  const text = buildLines(shown, 100, 40).map(l => l.text).join(' ')
  expect(text.length).toBeGreaterThan(10)
  expect(unsafe(text)).toBe(false)
})

// ---- boundaries and combining marks (#194, round 1 review) ----

// The corpus (sanitize_corpus.test.ts) is shared with tests/test_sanitize_boundaries.py: both runtimes must agree exactly.
import { corpus } from './sanitize_corpus.test'

test('the shared parity corpus gives the same text as the collector', () => {
  const cases: { name: string; input: string; cap: number; expected: string }[] = corpus
  expect(cases.length).toBeGreaterThanOrEqual(15)
  for (const c of cases) expect([c.name, clean(c.input, c.cap)]).toEqual([c.name, c.expected])
})

test('negative: a pane that joins across a removed run would be caught', () => {
  expect(clean(`ALLOW${ESC}[31mED`)).not.toBe('ALLOWED')
  expect(clean(`ALLOW${ESC}[31mED`)).toBe('ALLOW ED')
})

test('split approval and status words stay apart through views.json', () => {
  const doc = {
    schema: 2, generated: 1_000_000, status: `OK${ESC}[0mREADY`, age_s: 1, banner: '', message: '', hint: '',
    health: [], host: {}, sessions: [{
      session_id: 'sid-own-0001', name: `ALLOW${ESC}[31mED`, address: 'a', pid: 7, agent: 'claude',
      project: 'p', task: `waiting for APPROVAL${ESC}[31mED`, state: 'busy', branch: 'b', elapsed: '1m', cpu: '1%',
      rss: '1M', stale: false, age: '1s', children: [], label: 'x', cpu_total: '1%', rss_total: '1M',
      issue: '', helper_text: '', collapsed_names: [],
    }],
    unattached: [], llm: { models: [], queue: 0, inflight: [], gpu: '', stale: false }, runners: [], quota: [],
    attention: [], session_index: [],
  }
  const r = parseViews(JSON.stringify(doc))
  if (!r.ok) throw new Error('fixture does not parse')
  const text = JSON.stringify(r.views)
  expect(text).toContain('ALLOW ED')
  expect(text).toContain('APPROVAL ED')
  expect(text).toContain('OK READY')
  expect(text).not.toContain('ALLOWED')
})

test('combining marks: runs are capped at two, leading and orphan marks are dropped', () => {
  const m = ch(0x338)
  for (const n of [1, 2, 3, 8, 500]) expect(clean(`x${m.repeat(n)}`)).toBe(`x${m.repeat(Math.min(n, 2))}`)
  expect(clean(`${ch(0x301)}${ch(0x338)}abc`)).toBe('abc')
  expect(clean(`a ${ch(0x301)}b`)).toBe('a b')
  expect(clean(`a${ESC}[0m${ch(0x301)}b`)).toBe('a b')
})

test('legitimate accents and scripts are kept', () => {
  expect(clean(`cafe${ch(0x301)}`)).toBe(`caf${ch(0xe9)}`)
  const deva = ch(0x939, 0x93f, 0x928, 0x94d, 0x926, 0x940)
  const thai = ch(0xe17, 0xe35, 0xe48)
  expect(clean(deva)).toBe(deva)
  expect(clean(thai)).toBe(thai)
})

test('ten million characters of hostile input stay fast', () => {
  const started = Date.now()
  for (const unit of [`a${ch(0x338).repeat(9)}`, ch(0x338), `${ESC}[`, 'a ']) {
    const big = unit.repeat(Math.floor(10_000_000 / unit.length))
    const out = clean(big, 160)
    expect(out.length).toBeLessThanOrEqual(160)
  }
  expect(Date.now() - started).toBeLessThan(3000)
})

test('truncation is by code point: no lone surrogate at any cap', () => {
  const e = ch(0x1f600)
  expect(clean(e, 1)).toBe(e)
  for (const cap of [1, 2, 3, 5, 8]) {
    for (const s of [e.repeat(10), `a${e.repeat(10)}`, `ab${e}${ESC}[0m${e}`]) {
      const out = clean(s, cap)
      expect(Array.from(out).length).toBeLessThanOrEqual(cap)
      expect(unsafe(out)).toBe(false)
    }
  }
})
