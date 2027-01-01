// A cart, or any other JSON, for a person to read.

import { el } from './elements.js'

/** Every key and every value as nested lists. Nothing is left out or cut short: what is missing
 * here would be approved without having been seen. */
export function outline(value) {
  if (value === undefined) return plain('not stated', 'none')
  if (value === null) return plain('nothing', 'none')
  if (typeof value === 'boolean') return plain(value ? 'yes' : 'no')
  if (typeof value !== 'object') return value === '' ? plain('empty', 'none') : plain(value)
  const parts = Object.entries(value)
  if (!parts.length) return plain('empty', 'none')
  if (Array.isArray(value)) {
    return el('ol', { class: 'outline' }, value.map((one) => el('li', {}, outline(one))))
  }
  return el('dl', { class: 'outline' }, parts.map(([key, one]) => (
    el('div', {}, el('dt', {}, key || 'no name'), el('dd', {}, outline(one))))))
}

const plain = (text, kind) => el('span', { class: kind }, text)
