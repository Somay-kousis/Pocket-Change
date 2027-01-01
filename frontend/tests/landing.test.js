// The front page: what its numbers come from, and whether its trail is live or a recording.

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { afterEach, mock, test } from 'node:test'
import {
  answered, has, noLine, open, problem,
  said, settle, stranger, visitor, words,
} from './page.js'
import { start } from '../landing.js'

const recording = JSON.parse(readFileSync(new URL('../recording.json', import.meta.url), 'utf8'))
const closed = { 'GET /session': stranger, 'GET /facts': { ...said('GET /facts'), live: {} },
  'GET /status': said('GET /status') }
const demo = { ...closed, 'GET /session': visitor, 'GET /facts': said('GET /facts'),
  'GET /audit': { ...said('GET /audit'), entries: said('GET /audit').entries.slice(-14) } }
const nobody = { 'GET /session': noLine, 'GET /facts': noLine, 'GET /status': noLine }

let stop = () => {}
afterEach(() => { stop(); stop = () => {}; mock.timers.reset() })

async function front(answers) {
  const page = open('index.html', answers)
  stop = start()
  await settle()
  page.lines = () => page.all('#trace > li').map((li) => words(li))
  return page
}

// --- the numbers -----------------------------------------------------------------

test('the numbers are what the gateway says they are', async () => {
  const sok = { defended: 3, partly: 6, open: 1, not_applicable: 2, total: 12 }
  const page = await front({ ...closed, 'GET /facts': { bounds: 9, sok, live: {} } })
  assert.equal(page.text('#stat-bounds'), '9')
  const vectors = page.text('#vectors')
  has(vectors, '12', '3 defended', '6 partly', '1 open', '2 not applicable')
})

test('what the gateway really sends has all four kinds of attack in it', async () => {
  const { defended, partly, open: left, not_applicable: none, total } = said('GET /facts').sok
  assert.equal(defended + partly + left + none, total)
  const page = await front(closed)
  has(page.text('#vectors'), total, `${defended} defended`, `${partly} partly`, `${left} open`)
})

test('a gateway that only knows two of them does not get the others made up', async () => {
  const facts = { ...said('GET /facts'), sok: { defended: 9, total: 12 } }
  const page = await front({ ...closed, 'GET /facts': facts })
  assert.equal(page.text('#stat-sok'), '9/12')
  assert.doesNotMatch(page.text('#vectors'), /partly|open|undefined|NaN/)
})

test('without a gateway the page has the figures it was built with, and says so', async () => {
  const before = open('index.html').text('.cover-stats')
  const page = await front(nobody)
  assert.equal(page.text('.cover-stats'), before)
  assert.match(page.text('#now'), /no gateway/i)
})

test('what this gateway is, is not what it could be', async () => {
  const status = said('GET /status')
  const page = await front({ ...closed, 'GET /status': { ...status, frozen: true,
    capabilities: { ...status.capabilities, monitor: 'unconfigured' } } })
  const now = page.text('#now')
  for (const part of [/simulated/, /no monitor/i, /memory/, /stopped/]) assert.match(now, part)
  assert.doesNotMatch(now, /gemini|vertex|ai studio/i)
})

test('one order is not several', async () => {
  const live = { payments: 1, refused: 2, held: 3 }
  const page = await front({ ...closed, 'GET /facts': { ...said('GET /facts'), live } })
  assert.match(page.text('#now'), /[ ,]1 order, 2 refused, 3 held for a person/)
})

test('figures that leave something out leave nothing odd behind', async () => {
  const odd = [
    {}, { bounds: 'many', sok: null, live: null }, { sok: { defended: 'x', total: {} } }]
  for (const facts of odd) {
    const page = await front({ ...closed, 'GET /facts': facts, 'GET /status': {} })
    assert.equal(page.text('#stat-bounds'), '7')
    assert.doesNotMatch(page.text('body'), /undefined|\[object|NaN/)
    stop()
  }
})

// --- the trail -------------------------------------------------------------------

test('with nobody signed in the recording is shown, called that, with its date', async () => {
  const page = await front(closed)
  // Asking would be refused, and every refusal is one more line in the trail.
  assert.equal(page.asked('GET /audit').length, 0)
  assert.match(page.text('#trace-is'), /^recorded$/i)
  // In UTC, or two readers of one page see two dates.
  const day = new Date(recording.entries[0].at).toUTCString().slice(5, 16).replace(/^0/, '').split(' ')
  has(page.text('#trace-from'), day[0], day[2], day[1])
  assert.equal(page.lines().length, recording.entries.length)
  for (const [i, entry] of recording.entries.entries()) {
    assert.ok(page.lines()[i].includes(entry.reason), entry.reason)
    assert.ok(page.lines()[i].includes(entry.decision))
  }
})

test('without a gateway it is the same recording', async () => {
  const page = await front(nobody)
  assert.match(page.text('#trace-is'), /^recorded$/i)
  assert.equal(page.lines().length, recording.entries.length)
})

test('on a public demo it is the trail of this gateway, and it keeps up', async () => {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval'] })
  const page = await front(demo)
  assert.match(page.text('#trace-is'), /^live$/i)
  assert.equal(page.lines().length, 14)
  const limit = Number(page.asked('GET /audit')[0].query.get('limit'))
  assert.ok(limit <= 20, 'the whole trail is not needed here')
  const [entry] = said('GET /audit').entries
  page.answers['GET /audit'] = { entries: [{ ...entry, reason: 'something new' }] }
  mock.timers.tick(10_000)
  await settle()
  assert.deepEqual(page.lines().length, 1)
  assert.match(page.lines()[0], /something new/)
})

test('when it may not be read any more the page stops asking and says recorded', async () => {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval'] })
  const page = await front(demo)
  page.answers['GET /audit'] = () => answered('GET /audit, signed out')
  mock.timers.tick(10_000)
  await settle()
  assert.match(page.text('#trace-is'), /^recorded$/i)
  const asked = page.asked('GET /audit').length
  mock.timers.tick(60_000)
  await settle()
  assert.equal(page.asked('GET /audit').length, asked)
})

test('a trail with nothing in it yet is not called live', async () => {
  const page = await front({ ...demo, 'GET /audit': { entries: [], count: 0, older: null } })
  assert.match(page.text('#trace-is'), /^recorded$/i)
})

test('a trail that cannot be read is not called live either', async () => {
  const page = await front({ ...demo, 'GET /audit': problem(503, { denied: 'no books' }) })
  assert.match(page.text('#trace-is'), /^recorded$/i)
})

const MARKUP = '"><img src=x onerror="stolen()"><script>stolen()</script>'

test('whatever is in the trail, the figures or the status is text here', async () => {
  const entry = { seq: 1, at: MARKUP, tool: MARKUP, decision: MARKUP, reason: MARKUP,
    amount_paise: 5, actor: MARKUP, context: MARKUP, mandate_id: MARKUP,
    detail: { payee: MARKUP, path: [MARKUP] } }
  const capabilities = { rail: MARKUP, monitor: MARKUP }
  const page = await front({ ...demo, 'GET /audit': { entries: [entry] },
    'GET /status': { frozen: false, books: { store: MARKUP }, capabilities } })
  assert.ok(page.one('#trace').textContent.includes(MARKUP))
  const ours = new Set(['SPAN', 'LI', 'TIME', 'B', 'BDI'])
  assert.ok(page.all('#trace *, #now *').every((e) => ours.has(e.tagName)))
  assert.equal(page.all('script').length, 1)
})

// --- what it says ----------------------------------------------------------------

test('claims that are not true any more are gone', () => {
  const text = open('index.html').text('body')
  assert.doesNotMatch(text, /fails open|leaves open|sandbox|no revocation|pays? real/i)
  const limits = [/test mode only/i, /an order is not a payment/i, /is a claim/i, /one gateway/i]
  for (const limit of limits) assert.match(text, limit)
})

// What the agent wrote can be what made it refuse, so that is not treated as an outage.
test('the page tells a monitor that is away from one that would not read a payment', () => {
  const text = open('index.html').text('#guarantees').replace(/\s+/g, ' ')
  assert.match(text, /cannot be reached, a tenth of a mandate may go through unjudged/)
  assert.match(text, /will not read a payment/)
  assert.match(text, /answer makes no sense, that payment always waits/)
})

test('the way to the console does not need a script', () => {
  const page = open('index.html')
  assert.ok(page.all('a[href="/app.html"]').length)
  for (const link of page.all('a')) assert.ok(link.getAttribute('href')?.length > 1, words(link))
})
