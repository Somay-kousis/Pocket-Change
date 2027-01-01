// A cart is whatever JSON the agent sent, and a person decides from it.

import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import { open, words } from './page.js'
import { outline } from '../outline.js'

beforeEach(() => open('app.html'))

test('a cart is readable whatever its shape', () => {
  const shown = outline({
    'STA-A4-5': 40,
    lines: [{ sku: 'TNR-1', qty: 2, options: { colour: ['black', null] } }, 'loose text'],
    gift: false, note: '', nothing: {}, none: [],
  })
  const text = words(shown)
  for (const part of ['STA-A4-5', '40', 'lines', 'sku', 'TNR-1', 'qty', '2', 'options', 'colour',
    'black', 'nothing', 'loose text', 'gift', 'no', 'note', 'empty']) {
    assert.ok(text.includes(part), `${part} is missing from: ${text}`)
  }
})

test('nothing in it is left out, however deep or long it is', () => {
  let deep = 'at the bottom'
  for (let i = 0; i < 40; i += 1) deep = i % 2 ? { [`level ${i}`]: deep } : [deep]
  assert.ok(words(outline(deep)).includes('at the bottom'))
  const many = Object.fromEntries(Array.from({ length: 900 }, (_, i) => [`item ${i}`, i]))
  const text = words(outline(many))
  for (const i of [0, 450, 899]) assert.ok(text.includes(`item ${i}`))
  assert.ok(words(outline({ note: 'x'.repeat(8_000) })).includes('x'.repeat(8_000)))
})

test('a cart made of one thing, or of nothing, is still shown', () => {
  assert.equal(words(outline('just a string')), 'just a string')
  assert.equal(words(outline({})), 'empty')
  assert.equal(words(outline(undefined)), 'not stated')
  assert.equal(words(outline(null)), 'nothing')
  assert.equal(words(outline(0)), '0')
})
