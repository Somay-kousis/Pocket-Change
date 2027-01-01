// Every string in every answer, replaced by one that wants to be something else.
//
// The answers are the recorded ones, so a field the gateway has today is in here without anybody
// having to remember it.

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { begin, open, problem, question, quiet, said, settle, stranger } from './page.js'
import { start } from '../console.js'

let running

const MARKUP = '"><img src=x onerror="stolen()"><script>stolen()</script>'
  + '<a href="javascript:stolen()">here</a>'

/** The same shape, with every string (and every name in `names`) turned hostile. */
function poison(value, { keep = [], names = false } = {}) {
  if (typeof value === 'string') return MARKUP
  if (Array.isArray(value)) return value.map((one) => poison(one, { names }))
  if (!value || typeof value !== 'object') return value
  return Object.fromEntries(Object.entries(value).map(([name, one]) => [
    names ? `${name}${MARKUP}` : name,
    keep.includes(name) ? one : poison(one, { names: names || name === 'cart' })]))
}

/** Nothing on the page was made from a string: no element but ours, no listener, no address. */
function clean(page) {
  assert.equal(page.all('img, iframe, object, embed, style, svg').length, 0)
  assert.equal(page.all('script').length, 1)
  for (const element of page.all('*')) {
    for (const { name, value } of element.attributes) {
      assert.ok(!name.startsWith('on') && name !== 'style', `${name} on ${element.tagName}`)
      if (name === 'href' || name === 'src') assert.match(value, /^(#|\/)/, value)
    }
  }
  assert.doesNotMatch(page.text('body'), /undefined|\[object|NaN/)
}

async function console_(answers, hash) {
  const page = open('app.html', quiet(answers), { hash })
  running = await begin(start)
  for (const closed of page.all('details')) closed.open = true
  await settle()
  return page
}

const LISTS = {
  '#waiting .card': ['GET /approvals', { pending: said('GET /approvals').pending.flatMap((item) => [
    { ...poison(item, { keep: ['kind'] }), approval_id: `${item.kind}-${MARKUP}` },
    { ...poison(item), approval_id: `odd-${item.kind}` }]) }],
  '#unfinished li': ['GET /unsettled', poison(said('GET /unsettled'))],
  '#trail .entries li': ['GET /audit', { ...said('GET /audit'),
    entries: said('GET /audit').entries.map((e, seq) => ({ ...poison(e), seq })) }],
  '#suppliers tbody tr': ['GET /counterparties', poison(said('GET /counterparties'))],
  '#agents tbody tr': ['GET /agents', poison(said('GET /agents'))],
  '#policies tbody tr': ['GET /standing', poison(said('GET /standing'))],
  '#about li': ['GET /status', { ...poison(said('GET /status')), frozen: true }],
}

for (const [where, [route, answer]] of Object.entries(LISTS)) {
  test(`${route}: every field is text on the page`, async () => {
    const view = where.match(/^#\w+/)[0].replace('#about', '#run')
    const page = await console_({ [route]: answer }, view)
    assert.ok(page.all(where).length, 'nothing was drawn')
    assert.ok(page.all(where).some((e) => e.textContent.includes(MARKUP)), 'it is not text')
    clean(page)
  })
}

test('the names in a cart are text as well', async () => {
  const page = await console_({ 'GET /approvals': { pending: [question({
    cart: { [MARKUP]: 1, lines: [{ [MARKUP]: { [MARKUP]: [MARKUP] } }] } })] } }, '#waiting')
  assert.ok(page.all('.card dt').some((dt) => dt.textContent === MARKUP))
  clean(page)
})

test('an answer to a decision, and a refusal, are text', async () => {
  const answers = [
    poison(said('approved')), problem(409, { denied: MARKUP }), problem(409, MARKUP)]
  for (const answer of answers) {
    const page = await console_({ 'GET /approvals': { pending: [question()] },
      [`POST /approvals/${question().approval_id}`]: answer }, '#waiting')
    await page.press(page.all('.card button').find((b) => b.textContent === 'Approve'))
    assert.ok(page.one('.card [role=status]').textContent.includes(MARKUP))
    clean(page)
  }
})

test('a refusal to sign in is text', async () => {
  const page = await console_({
    'GET /session': stranger, 'POST /session': problem(401, { denied: MARKUP }) })
  page.one('[name=credential]').value = 'a-credential-of-length'
  page.one('#sign-in').requestSubmit()
  await settle()
  assert.ok(page.one('#sign-in .trouble').textContent.includes(MARKUP))
  clean(page)
})

test('what the gateway says about its chain is text', async () => {
  const broken = { ok: false, entries: 1, broken_at: MARKUP, proves: MARKUP }
  for (const verdict of [poison(said('GET /audit/verify')), broken]) {
    const page = await console_({ 'GET /audit/verify': verdict }, '#trail')
    await page.press('#check-chain')
    await settle()
    assert.ok(page.one('#chain').textContent.includes(MARKUP))
    clean(page)
  }
})
