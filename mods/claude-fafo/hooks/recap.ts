// The recap line: the last prompt the person typed in THIS chat, shortened to one line.
// Pure helpers. The text lives in module memory and on screen only: it is never written to
// disk, never sent anywhere and never added to views.json or the collector.
import { clean } from './views'

export const RECAP_MAX = 100
// The most rows one transcript read looks at (the API's own limit). The typed prompt from
// prompt.submit is the primary source; this read is the backup for a resumed chat.
export const RECAP_ROWS = 4096
const REDACT_INPUT_CAP = 20000
const ELLIPSIS = '…'
// Rows the engine files as user messages but the person did not type.
const META = /^\s*<(command-|local-command|system-reminder|task-notification|bash-)/

type Row = { role?: unknown; text?: unknown; toolResults?: unknown }

// The newest row that is a real typed prompt: user role, some text, no tool results, not a
// command or meta row. Rows come oldest first.
export function lastPrompt(rows: unknown): string | null {
  if (!Array.isArray(rows)) return null
  for (let i = rows.length - 1; i >= 0; i--) {
    const r = rows[i] as Row | null
    if (!r || typeof r !== 'object' || r.role !== 'user') continue
    if (Array.isArray(r.toolResults) && r.toolResults.length > 0) continue
    if (typeof r.text !== 'string' || r.text.trim() === '' || META.test(r.text)) continue
    return r.text
  }
  return null
}

// redact() has already run on `masked`; this strips escapes and control characters and cuts
// the text to one short line. Empty in, empty out.
export function oneLine(masked: string, max: number = RECAP_MAX): string {
  const text = clean(masked, max * 4)
  if (text.length <= max) return text
  return text.slice(0, max - 1).trimEnd() + ELLIPSIS
}

export function boundedForRedact(text: string): string {
  return text.slice(0, REDACT_INPUT_CAP)
}
