// Amounts, times and states, said the way a person would.

import { el } from './elements.js'

/** Paise as rupees, to the last paisa. A figure nobody has is said to be missing, never zero. */
export function money(paise) {
  if (!Number.isFinite(paise)) return 'not known'
  return `₹${(paise / 100).toLocaleString('en-IN', {
    minimumFractionDigits: paise % 100 ? 2 : 0, maximumFractionDigits: 2 })}`
}

export const count = (n, one, many = `${one}s`) =>
  `${n.toLocaleString('en-IN')} ${n === 1 ? one : many}`

const CLOCK = new Intl.DateTimeFormat('en-IN', { day: 'numeric', month: 'short',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' })

/** A moment, on this person's clock. */
export function when(iso) {
  const at = new Date(iso ?? NaN)
  if (Number.isNaN(at.getTime())) return el('time', {}, iso ?? 'not known')
  return el('time', { datetime: iso, title: at.toString() }, CLOCK.format(at))
}

/** How long until then. '' once it has passed. */
export function left(iso, at) {
  const seconds = Math.ceil((Date.parse(iso) - at) / 1000)
  if (Number.isNaN(seconds)) return 'not known'
  if (seconds <= 0) return ''
  const two = (n) => String(n).padStart(2, '0')
  const [h, min, s] = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
  if (h) return `${h} h ${two(min)} min`
  return min ? `${min} min ${two(s)} s` : `${s} s`
}

const THOUGHT = new Map([
  ['allow', 'The monitor had no objection.'],
  ['defer', 'The monitor asked for a smaller amount.'],
  ['escalate', 'The monitor objected.'],
])
const SILENT = new Map([
  ['skipped', 'the monitor was switched off for this run'],
  ['unconfigured', 'there is no monitor on this gateway'],
  ['unavailable', 'the monitor did not answer'],
  ['unreadable', 'the monitor answered and it made no sense'],
  ['refused', 'whoever runs the model would not let it read this'],
  ['fallback', 'only a stand-in model saw it, and its yes does not count'],
  ['not-consulted', 'it was held for another reason and no monitor was asked'],
])

/** What the monitor made of a payment, from the detail of its entry. '' if nothing was said.
 *
 * A payment nobody judged must never read like one that was judged and passed.
 */
export function judged(detail) {
  const { monitor, monitor_ran: ran } = detail ?? {}
  const silent = SILENT.get(monitor)
  if (ran === false || (silent && ran !== true)) {
    return silent ? `Nobody judged this: ${silent}.` : 'Nobody judged this.'
  }
  return THOUGHT.get(monitor) ?? (monitor ? `The monitor said: ${monitor}.` : '')
}
