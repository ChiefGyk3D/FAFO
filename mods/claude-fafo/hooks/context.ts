// Context window fill for the pane's own session. Pure: no engine calls.
// The numbers come from `$.session.usage({ breakdown: 'summary' })`, `context.breakdown`:
// `totalTokens` over `rawMaxTokens` (the compaction window). Same 60 and 85 thresholds as the
// quota rows. The row never hints at clearing: compact is the only advice.

export type ContextLine = { text: string; color?: string }

export type ContextLevel = 'ok' | 'warn' | 'crit'

export type ContextRow = {
  used: number
  window: number
  percent: number
  level: ContextLevel
}

export const WARN_AT = 60
export const CRIT_AT = 85

// Theme text colors, the same names the quota rows use. ok is plain.
const COLOR: Record<ContextLevel, string | undefined> = {
  ok: undefined,
  warn: 'warning',
  crit: 'error',
}

function positive(n: unknown): n is number {
  return typeof n === 'number' && Number.isFinite(n) && n > 0
}

export function levelFor(percent: number): ContextLevel {
  if (percent >= CRIT_AT) return 'crit'
  if (percent >= WARN_AT) return 'warn'
  return 'ok'
}

// Takes the breakdown as the engine returns it (shape not trusted). Null when the window is
// missing, zero or negative, or the used count is not a finite non-negative number.
export function contextRow(breakdown: unknown): ContextRow | null {
  if (typeof breakdown !== 'object' || breakdown === null) return null
  const b = breakdown as { totalTokens?: unknown; rawMaxTokens?: unknown; maxTokens?: unknown }
  const window = positive(b.rawMaxTokens) ? b.rawMaxTokens : b.maxTokens
  if (!positive(window)) return null
  const used = b.totalTokens
  if (typeof used !== 'number' || !Number.isFinite(used) || used < 0) return null
  const percent = Math.round((used / window) * 100)
  return { used, window, percent, level: levelFor(percent) }
}

export function tokens(n: number): string {
  if (n >= 1_000_000) return `${Number((n / 1_000_000).toFixed(1))}m`
  if (n >= 1000) return `${Math.round(n / 1000)}k`
  return String(Math.round(n))
}

export function contextText(r: ContextRow): string {
  const base = `context ${r.percent}% (${tokens(r.used)} of ${tokens(r.window)})`
  return r.level === 'crit' ? `${base} compact soon` : base
}

// The pane line for a row (text and theme color, cut to the width by buildLines), or null.
// layout.ts draws it right after the recap row and before the banner, inside the row budget.
export function contextLine(row: ContextRow | null): ContextLine | null {
  return row === null ? null : { text: contextText(row), color: COLOR[row.level] }
}
