// The front page: what its numbers come from, and whether its trail is live or a recording.

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { afterEach, mock, test } from 'node:test'
import { answered, open, problem, said, settle, words } from './page.js'
import { start } from '../landing.js'

const recording = JSON.parse(readFileSync(new URL('../recording.json', import.meta.url), 'utf8'))
const closed = { 'GET /session': { signed_in: false, needed: true }, 'GET /facts': { ...said('GET /facts'), live: {} },
  'GET /status': said('GET /status') }
const demo = { ...closed, 'GET /session': { signed_in: false, needed: false }, 'GET /facts': said('GET /facts'),
  'GET /audit': { ...said('GET /audit'), entries: said('GET /audit').entries.slice(-14) } }
const nobody = Object.fromEntries(['/session', '/facts', '/status'].map((path) => [`GET ${path}`, () => { throw new TypeError('x') }]))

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
  const page = await front({ ...closed, 'GET /facts': { bounds: 9, sok: { defended: 3, partly: 6, open: 1, not_applicable: 2, total: 12 }, live: {} } })
  assert.equal(page.text('#stat-bounds'), '9')
  const vectors = page.text('#vectors')
  for (const part of ['12', '3 defended', '6 partly', '1 open', '2 not applicable']) assert.ok(vectors.includes(part), part)
})

test('a gateway that only knows two of them does not get the others made up', async () => {
  const page = await front(closed)
  assert.equal(page.text('#stat-sok'), '10/12')
  assert.doesNotMatch(page.text('#vectors'), /partly|open|undefined|NaN/)
})

test('without a gateway the page says what it said when it was built, and that it is that', async () => {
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

test('figures that leave something out leave nothing odd behind', async () => {
  for (const facts of [{}, { bounds: 'many', sok: null, live: null }, { sok: { defended: 'x', total: {} } }]) {
    const page = await front({ ...closed, 'GET /facts': facts, 'GET /status': {} })
    assert.equal(page.text('#stat-bounds'), '7')
    assert.doesNotMatch(page.text('body'), /undefined|\[object|NaN/)
    stop()
  }
})

// --- the trail -------------------------------------------------------------------

test('with nobody signed in the recording is shown, called that, with its date', async () => {
  const page = await front(closed)
  assert.equal(page.asked('GET /audit').length, 0, 'asking would be refused, and every refusal is written in the trail')
  assert.match(page.text('#trace-is'), /^recorded$/i)
  assert.match(page.text('#trace-from'), /1 January 2027/)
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
  assert.ok(Number(page.asked('GET /audit')[0].query.get('limit')) <= 20, 'the whole trail is not needed here')
  page.answers['GET /audit'] = { ...said('GET /audit'), entries: [{ ...said('GET /audit').entries[0], reason: 'something new' }] }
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
  const entry = { seq: 1, at: MARKUP, tool: MARKUP, decision: MARKUP, reason: MARKUP, amount_paise: 5, actor: MARKUP,
    context: MARKUP, mandate_id: MARKUP, detail: { payee: MARKUP, path: [MARKUP] } }
  const page = await front({ ...demo, 'GET /audit': { entries: [entry] },
    'GET /status': { frozen: false, books: { store: MARKUP }, capabilities: { rail: MARKUP, monitor: MARKUP } } })
  assert.ok(page.one('#trace').textContent.includes(MARKUP))
  assert.equal(page.all('#trace *, #now *').filter((e) => !['SPAN', 'LI', 'TIME', 'B', 'BDI'].includes(e.tagName)).length, 0)
  assert.equal(page.all('script').length, 1)
})

// --- what it says ----------------------------------------------------------------

test('claims that are not true any more are gone', () => {
  const text = open('index.html').text('body')
  assert.doesNotMatch(text, /fails open|leaves open|sandbox|no revocation|pays? real/i)
  for (const limit of [/test mode only/i, /an order is not a payment/i, /is a claim/i, /one gateway/i]) assert.match(text, limit)
})

test('the way to the console does not need a script', () => {
  const page = open('index.html')
  assert.ok(page.all('a[href="/app.html"]').length)
  for (const link of page.all('a')) assert.ok(link.getAttribute('href')?.length > 1, words(link))
})
