import { expect, test } from 'claude-code/testing'

// Shared corpus for the text scrub: tests/test_sanitize_boundaries.py (sanitize_text) and
// sanitize.test.tsx (clean) both load it, and both runtimes must return exactly `expected` for
// `input` at `cap`. Everything after the marker below is plain JSON (the Python test parses it),
// written with \u escapes so no raw control sits in the file. The one test at the end only keeps
// the runner from calling a test-less file a failure. Named *.test.ts so the installer leaves it
// out of the pane.
export const corpus = [
  {
    "name": "csi splits a word",
    "input": "ALLOW\u001b[31mED",
    "cap": 160,
    "expected": "ALLOW ED"
  },
  {
    "name": "osc splits a word",
    "input": "AP\u001b]0;t\u0007PROVED",
    "cap": 160,
    "expected": "AP PROVED"
  },
  {
    "name": "zero width splits a word",
    "input": "ALLOW\u200bED",
    "cap": 160,
    "expected": "ALLOW ED"
  },
  {
    "name": "bidi splits a word",
    "input": "OK\u202eFAIL",
    "cap": 160,
    "expected": "OK FAIL"
  },
  {
    "name": "controls collapse to one space",
    "input": "a\u0000\u0000\u0001b",
    "cap": 160,
    "expected": "a b"
  },
  {
    "name": "spaces collapse and trim",
    "input": "  lead   and\u00a0\u00a0trail  ",
    "cap": 160,
    "expected": "lead and trail"
  },
  {
    "name": "unterminated sequence",
    "input": "keep\u001b]0;never ends",
    "cap": 160,
    "expected": "keep"
  },
  {
    "name": "cap applies after cleanup",
    "input": "abcdef",
    "cap": 3,
    "expected": "abc"
  },
  {
    "name": "eight stacked marks are capped at two",
    "input": "x\u0338\u0338\u0338\u0338\u0338\u0338\u0338\u0338",
    "cap": 160,
    "expected": "x\u0338\u0338"
  },
  {
    "name": "leading marks are dropped",
    "input": "\u0301\u0338abc",
    "cap": 160,
    "expected": "abc"
  },
  {
    "name": "marks after a space are dropped",
    "input": "a \u0301\u0338b",
    "cap": 160,
    "expected": "a b"
  },
  {
    "name": "marks after a placeholder are dropped",
    "input": "a\u001b[0m\u0301\u0338b",
    "cap": 160,
    "expected": "a b"
  },
  {
    "name": "marks after a removed control are dropped",
    "input": "a\u0000\u0338\u0338b",
    "cap": 160,
    "expected": "a b"
  },
  {
    "name": "accented latin is composed and kept",
    "input": "cafe\u0301 \u00e9 n\u0303",
    "cap": 160,
    "expected": "caf\u00e9 \u00e9 \u00f1"
  },
  {
    "name": "devanagari is kept",
    "input": "\u0939\u093f\u0928\u094d\u0926\u0940",
    "cap": 160,
    "expected": "\u0939\u093f\u0928\u094d\u0926\u0940"
  },
  {
    "name": "thai with vowel and tone mark is kept",
    "input": "\u0e17\u0e35\u0e48 \u0e01\u0e34\u0e19",
    "cap": 160,
    "expected": "\u0e17\u0e35\u0e48 \u0e01\u0e34\u0e19"
  },
  {
    "name": "arabic with two marks is kept",
    "input": "\u0643\u0651\u064e",
    "cap": 160,
    "expected": "\u0643\u064e\u0651"
  },
  {
    "name": "japanese and emoji are kept",
    "input": "\u65e5\u672c \ud83d\ude00",
    "cap": 160,
    "expected": "\u65e5\u672c \ud83d\ude00"
  },
  {
    "name": "astral character at the cap is kept whole",
    "input": "ab\ud83d\ude00\ud83d\ude00\ud83d\ude00",
    "cap": 3,
    "expected": "ab\ud83d\ude00"
  },
  {
    "name": "astral character alone at cap one",
    "input": "\ud83d\ude00\ud83d\ude00",
    "cap": 1,
    "expected": "\ud83d\ude00"
  },
  {
    "name": "astral run fills the cap by code point",
    "input": "\ud83d\ude00\ud83d\ude00\ud83d\ude00\ud83d\ude00\ud83d\ude00",
    "cap": 4,
    "expected": "\ud83d\ude00\ud83d\ude00\ud83d\ude00\ud83d\ude00"
  },
  {
    "name": "astral character after a removed run at the cap",
    "input": "a\u001b[0m\ud83d\ude00b",
    "cap": 3,
    "expected": "a \ud83d\ude00"
  }
]

test('the corpus is not empty', () => {
  expect(corpus.length).toBeGreaterThanOrEqual(15)
})
