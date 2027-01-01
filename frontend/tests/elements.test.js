import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import { later, open, settle } from './page.js'
import { el, fill, keyed, once, readable } from '../elements.js'

beforeEach(() => open('app.html'))

const MARKUP = '<img src=x onerror="stolen()"><script>stolen()</script>'

test('a string becomes text, whatever is in it', () => {
  const p = el('p', { title: MARKUP }, MARKUP, ['and ', [MARKUP]])
  assert.equal(p.children.length, 0)
  assert.equal(p.textContent, `${MARKUP}and ${MARKUP}`)
  assert.equal(p.getAttribute('title'), MARKUP)
  fill(p, MARKUP)
  assert.equal(p.children.length, 0)
})

test('nothing from the gateway can be a listener', () => {
  assert.throws(() => el('p', { onclick: 'stolen()' }))
})

test('what was left out leaves nothing behind', () => {
  const p = el('p', { hidden: false, title: undefined, id: null }, null, undefined, false, '', 'x')
  assert.equal(p.attributes.length, 0)
  assert.equal(p.childNodes.length, 1)
})

test('a number is a number, zero too, and an object is never [object Object]', () => {
  assert.equal(el('p', {}, 0).textContent, '0')
  assert.equal(el('p', {}, { nodeType: 1, a: 1 }).textContent, '{"nodeType":1,"a":1}')
  assert.equal(readable({ toString: 'x' }), '{"toString":"x"}')
  assert.equal(readable(null), '')
})

test('what nobody can see is written out', () => {
  // Turned around by a direction override, this reads as another name on the screen.
  assert.equal(readable('Acme \u202egnidarT'), 'Acme [U+202E]gnidarT')
  assert.equal(readable('a\u200bb\u0007\u{e0041}'), 'a[U+200B]b[U+0007][U+E0041]')
  assert.equal(readable('two\nlines\tand ₹ é 漢字 हिन्दी'), 'two\nlines\tand ₹ é 漢字 हिन्दी')
})

test('a list that is drawn again leaves alone what did not change', () => {
  const list = el('ol')
  document.body.append(list)
  const draw = (item) => el('li', {}, el('details', {}, el('summary', {}, item.say)))
  const key = (item) => item.id
  keyed(list, [{ id: 1, say: 'a' }, { id: 2, say: 'b' }], key, draw)
  const [first, second] = list.children
  first.querySelector('details').open = true
  second.querySelector('details').open = true

  keyed(list, [{ id: 3, say: 'new' }, { id: 1, say: 'a' }, { id: 2, say: 'changed' }], key, draw)
  assert.deepEqual([...list.children].map((li) => li.textContent), ['new', 'a', 'changed'])
  assert.equal(list.children[1], first)
  assert.equal(list.children[2].querySelector('details').open, true, 'it was open, and stays open')

  keyed(list, [{ id: 2, say: 'changed' }], key, draw)
  assert.deepEqual([...list.children].map((li) => li.textContent), ['changed'])
})

test('drawing a changed row again does not take the keyboard away from it', () => {
  const list = el('ol')
  document.body.append(list)
  const draw = (item) => el('li', {}, el('button', {}, item.say))
  keyed(list, [{ id: 1, say: 'a' }], (i) => i.id, draw)
  list.querySelector('button').focus()
  keyed(list, [{ id: 1, say: 'b' }], (i) => i.id, draw)
  assert.equal(document.activeElement.textContent, 'b')
})

test('a button at work is off without losing the keyboard, and does it once', async () => {
  const button = el('button', {}, 'go')
  document.body.append(button)
  const out = later()
  let times = 0
  button.addEventListener('click', once(button, () => { times += 1; return out.answer }))
  button.focus()
  button.click()
  button.click()
  assert.equal(times, 1)
  assert.equal(button.disabled, false, 'a browser takes the focus away from a disabled button')
  assert.equal(button.getAttribute('aria-disabled'), 'true')
  out.give()
  await settle()
  assert.equal(button.getAttribute('aria-disabled'), null)
  button.click()
  assert.equal(times, 2)
})
