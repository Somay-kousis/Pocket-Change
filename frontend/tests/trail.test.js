// The audit, page by page.

import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  begin, has, later, noBooks, noLine, open,
  operator, problem, quiet, said, settle, visitor, words,
} from './page.js'
import { start } from '../console.js'

let running

const PAGE = 100
const entry = (seq, changes = {}) => ({
  seq, at: new Date(Date.UTC(2027, 0, 1, 9, 0, seq)).toISOString(), mandate_id: 'm1',
  actor: `agent ${seq}`, tool: 'pay', decision: 'allowed', reason: `reason ${seq}`,
  context: `context ${seq}`, amount_paise: 100 * seq, detail: {}, ...changes })
const log = (n, from = 0) => Array.from({ length: n }, (_, i) => entry(from + i))

/** GET /audit as the gateway does it: the newest part, oldest first. */
const serve = (entries) => ({ query }) => {
  const limit = Number(query.get('limit')), before = query.get('before')
  const part = entries.filter((e) => before === null || e.seq < Number(before))
  const newest = part.slice(-limit)
  return { intact: true, head: 'h', count: entries.length,
    older: part.length > limit ? newest[0].seq : null, entries: newest }
}

async function trail(entries, more = {}) {
  const answers = quiet({ 'GET /audit': serve(entries), ...more })
  const page = open('app.html', answers, { hash: '#trail' })
  running = await begin(start)
  page.rows = () => page.all('#trail .entries > li')
  page.seqs = () => page.rows().map((li) => Number(words(li).match(/#(\d+)/)[1]))
  page.only = (decision) => page.press(`#trail .chip[value="${decision}"]`)
  return page
}

// --- what a row says -------------------------------------------------------------

test('the newest is on top, with what was decided and why', async () => {
  const page = await trail([entry(0), entry(1, { decision: 'denied', reason: 'over its budget',
    amount_paise: 123_450, detail: { payee: 'Apex Stationers' } })])
  assert.deepEqual(page.seqs(), [1, 0])
  const text = words(page.rows()[0])
  has(text, 'denied', 'over its budget', '₹1,234.50', 'Apex Stationers', 'pay')
})

test('the real trail is drawn without a hole in it', async () => {
  const real = said('GET /audit')
  const page = await trail(real.entries)
  assert.equal(page.rows().length, real.count)
  assert.doesNotMatch(page.text('#trail'), /undefined|\[object|NaN|Invalid Date/)
  for (const e of real.entries) assert.ok(page.text('#trail').includes(e.reason), e.reason)
})

test('all four decisions have a word, and so has one nobody has heard of', async () => {
  const page = await trail(['allowed', 'denied', 'escalated', 'unsettled', 'postponed']
    .map((decision, seq) => entry(seq, { decision })))
  const text = page.rows().map((li) => words(li)).reverse()
  for (const [i, word] of ['allowed', 'denied', 'escalated', 'unsettled', 'postponed'].entries()) {
    assert.ok(text[i].includes(word), word)
  }
})

test('a payment that nobody judged says so, and one that was judged does not', async () => {
  const page = await trail([
    entry(0, { detail: { monitor: 'unavailable', monitor_ran: false } }),
    entry(1, { detail: { monitor: 'allow', monitor_ran: true } }),
    entry(2, { tool: 'mandate', detail: {} }),
  ])
  const [mandate, judged, not] = page.rows().map((li) => words(li))
  assert.match(not, /nobody judged this: the monitor did not answer/i)
  assert.doesNotMatch(judged, /nobody judged/i)
  assert.match(judged, /no objection/)
  assert.doesNotMatch(mandate, /monitor|judged/i)
})

test('one that was held for another reason is not said to have been judged', async () => {
  const held = said('GET /audit').entries.filter((e) => e.detail.held_because)
  const why = held.map((e) => e.detail.held_because)
  assert.ok(why.includes('payment') && why.includes('payee_total'), why.join())
  const page = await trail(held)
  for (const [i, li] of page.rows().reverse().entries()) {
    assert.match(words(li), why[i] === 'payment' ? /The monitor objected/
      : /Nobody judged this: it was held for another reason/)
  }
})

test('everyone a token was handed through is on the row, in order', async () => {
  const page = await trail([entry(0, { detail: { path: ['agent://broker', 'agent://payer'] } })])
  const row = page.rows()[0]
  assert.match(words(row), /agent:\/\/broker.*agent:\/\/payer/)
  const closed = [...row.children].filter((child) => child.tagName !== 'DETAILS')
  assert.ok(closed.some((child) => child.textContent.includes('agent://broker')),
    'it is only there once somebody opens the row')
})

test('a reduced payment shows both figures', async () => {
  const page = await trail([entry(0, { amount_paise: 50_000, detail: {
    requested_paise: 90_000, deferred_from_paise: 90_000, monitor: 'defer', monitor_ran: true } })])
  assert.match(words(page.rows()[0]), /₹500(?!\.).*₹900/)
})

async function opened(row) {
  row.querySelector('details').open = true
  await settle()
  return words(row.querySelector('details'))
}

test('everything that was written down can be opened', async () => {
  const page = await trail([entry(0, { context: 'because of the move',
    detail: { order_id: 'order_9', cart: { lines: [{ sku: 'STA-A4-5' }] }, judge: 'ai:model' } })])
  const more = await opened(page.rows()[0])
  has(more, 'because of the move', 'agent 0', 'm1', 'order_9', 'STA-A4-5', 'ai:model')
})

test('the mandate behind an entry can be stopped from there, by the operator', async () => {
  const mandate = 'ab'.repeat(64)
  const entries = [mandate, 'operator', 'unknown'].map((id, seq) => entry(seq, { mandate_id: id }))
  const page = await trail(entries, { 'POST /revoke': said('POST /revoke') })
  const [unknown, operator, payment] = page.rows()
  for (const row of page.rows()) await opened(row)
  assert.ok(!unknown.querySelector('form') && !operator.querySelector('form'))
  payment.querySelector('[name=reason]').value = 'odd orders'
  payment.querySelector('form').requestSubmit()
  await settle()
  assert.deepEqual(page.asked('POST /revoke')[0].body,
    { mandate_id: mandate, reason: 'odd orders' })

  const demo = await trail(entries, { 'GET /session': visitor })
  await opened(demo.rows()[2])
  assert.ok(!demo.rows()[2].querySelector('form'))
})

// --- page by page ----------------------------------------------------------------

test('older entries are fetched a page at a time, until there are none', async () => {
  const page = await trail(log(250))
  assert.equal(page.rows().length, PAGE)
  assert.equal(page.seqs()[0], 249)
  assert.match(page.text('#how-much'), /100 of 250/)

  await page.press('#older')
  await settle()
  assert.deepEqual(page.asked('GET /audit').at(-1).query.get('before'), '150')
  assert.equal(page.rows().length, 200)
  await page.press('#older')
  await settle()
  assert.deepEqual(page.seqs(), Array.from({ length: 250 }, (_, i) => 249 - i))
  assert.ok(!page.shown('#older'))
})

test('what is new is put on top, and the older pages stay', async () => {
  const entries = log(150)
  const page = await trail(entries)
  await page.press('#older')
  await settle()
  page.rows()[3].querySelector('details').open = true
  const same = page.rows()[3]
  entries.push(...log(2, 150))
  await running.look()
  assert.deepEqual(page.seqs(), Array.from({ length: 152 }, (_, i) => 151 - i))
  assert.equal(page.rows()[5], same)
  assert.ok(same.querySelector('details').open)
})

test('more came in than fits on a page: it starts again instead of leaving a hole', async () => {
  const entries = log(40)
  const page = await trail(entries)
  entries.push(...log(300, 40))
  await running.look()
  const seqs = page.seqs()
  assert.deepEqual(seqs, Array.from({ length: PAGE }, (_, i) => 339 - i))
  assert.ok(page.shown('#older'))
})

test('a gateway that started again with empty books is another trail', async () => {
  const entries = log(5)
  const page = await trail(entries)
  const after = { at: '2027-01-02T00:00:00Z', reason: 'after the restart' }
  entries.splice(0, 5, ...log(6).map((e) => ({ ...e, ...after })))
  await running.look()
  assert.deepEqual(page.seqs(), [5, 4, 3, 2, 1, 0])
  assert.doesNotMatch(page.text('#trail'), /reason \d/)
})

test('a page that arrives after a fresh start is not put under the wrong trail', async () => {
  const entries = log(150)
  const page = await trail(entries)
  const slow = later(), old = serve(entries)
  page.answers['GET /audit'] = (request) =>
    (request.query.get('before') ? slow.answer : serve(entries)(request))
  const more = page.press('#older')
  const before = old({ query: new URLSearchParams('limit=100&before=50') })
  entries.splice(0, 150, ...log(3).map((e) => ({ ...e, at: '2027-01-02T00:00:00Z' })))
  await running.look()
  slow.give(before)
  await more
  await settle()
  assert.deepEqual(page.seqs(), [2, 1, 0])
})

test('two presses on older do not fetch the same page twice', async () => {
  const page = await trail(log(250))
  const asked = page.asked('GET /audit').length
  page.one('#older').click()
  page.one('#older').click()
  await settle()
  assert.equal(page.asked('GET /audit').length, asked + 1)
  assert.equal(page.rows().length, 200)
})

// --- one kind --------------------------------------------------------------------

test('one kind of decision can be shown alone', async () => {
  const page = await trail(['allowed', 'unsettled', 'denied']
    .map((decision, seq) => entry(seq, { decision })))
  await page.only('unsettled')
  assert.deepEqual(page.seqs(), [1])
  assert.equal(page.one('#trail .chip[value=unsettled]').getAttribute('aria-pressed'), 'true')
  assert.equal(page.one('#trail .chip[value=""]').getAttribute('aria-pressed'), 'false')
  await page.only('')
  assert.deepEqual(page.seqs(), [2, 1, 0])
})

test('none of that kind on this page does not mean that there are none', async () => {
  const page = await trail(log(250))
  await page.only('denied')
  assert.equal(page.rows().length, 0)
  assert.match(page.text('#how-much'), /none of the 100.*older/i)
  assert.ok(page.shown('#older'))
})

// --- when it cannot be read ------------------------------------------------------

test('a trail that could not be read is not an empty one', async () => {
  const page = await trail([], { 'GET /audit': noBooks })
  assert.match(page.text('#trail .trouble'), /could not be read.*cannot reach its own records/)
  assert.doesNotMatch(page.text('#trail'), /nothing (has been|is|was)/i)
})

test('a trail with nothing in it says that', async () => {
  const page = await trail([])
  assert.match(page.text('#how-much'), /nothing has been written/i)
})

test('when older ones cannot be read, those that are here stay', async () => {
  const entries = log(150)
  const page = await trail(entries)
  page.answers['GET /audit'] = problem(500, null)
  await page.press('#older')
  await settle()
  assert.equal(page.rows().length, PAGE)
  assert.match(page.text('#trail .trouble'), /could not be read/)
  assert.ok(page.shown('#older') && !page.one('#older').disabled)
})

// --- the chain -------------------------------------------------------------------

test('the chain is checked on request, and the gateway says what that proves', async () => {
  const page = await trail([entry(0)], { 'GET /audit/verify': said('GET /audit/verify') })
  await page.press('#check-chain')
  await settle()
  const text = page.text('#chain')
  assert.ok(text.includes(said('GET /audit/verify').proves))
  assert.ok(text.includes(`${said('GET /audit/verify').entries} entries`), text)
  assert.ok(text.includes('pocketchange.local/audit/'), 'the signed head, to keep')
})

test('a chain that is broken is not reported as anything else', async () => {
  const page = await trail([entry(0)], { 'GET /audit/verify': { ok: false, entries: 5, head: 'h',
    broken_at: 'entry 3 does not follow entry 2', proves: 'nothing - the chain is broken' } })
  await page.press('#check-chain')
  await settle()
  assert.match(page.text('#chain'), /broken.*entry 3 does not follow entry 2/i)
  assert.doesNotMatch(page.text('#chain'), /intact|holds/i)
})

test('a check that did not happen is not a check', async () => {
  const page = await trail([entry(0)], { 'GET /audit/verify': noLine })
  await page.press('#check-chain')
  await settle()
  assert.match(page.text('#chain'), /not checked.*could not be reached/i)
})
