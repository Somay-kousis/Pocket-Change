import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import { open } from './page.js'
import { count, judged, left, money, when } from '../words.js'

beforeEach(() => open('app.html'))

test('money is exact, in the way it is written here', () => {
  assert.equal(money(60_000_000), '₹6,00,000')
  assert.equal(money(123_450), '₹1,234.50')
  assert.equal(money(50), '₹0.50')
  assert.equal(money(0), '₹0')
  assert.equal(money(1_000_000_000_000), '₹10,00,00,00,000')
})

test('a figure that is missing is not zero', () => {
  for (const nothing of [null, undefined, '500', NaN, {}]) assert.equal(money(nothing), 'not known')
})

test('how long is left is counted down to nothing', () => {
  const at = Date.parse('2027-01-01T10:00:00Z')
  assert.equal(left('2027-01-01T10:14:05+00:00', at), '14 min 05 s')
  assert.equal(left('2027-01-01T10:00:09Z', at), '9 s')
  assert.equal(left('2027-01-01T12:03:00Z', at), '2 h 03 min')
  assert.equal(left('2027-01-01T10:00:00Z', at), '')
  assert.equal(left('2027-01-01T09:00:00Z', at), '')
  assert.equal(left('soon', at), 'not known')
})

test('a time says which moment it was, and nonsense is shown as it came', () => {
  const t = when('2027-01-01T10:14:05.123456+00:00')
  assert.equal(t.tagName, 'TIME')
  assert.equal(t.getAttribute('datetime'), '2027-01-01T10:14:05.123456+00:00')
  assert.match(t.textContent, /\d\d:\d\d:\d\d/)
  assert.equal(when('soon').textContent, 'soon')
  assert.equal(when(undefined).textContent, 'not known')
})

test('one of something is not several', () => {
  assert.equal(count(1, 'entry', 'entries'), '1 entry')
  assert.equal(count(0, 'entry', 'entries'), '0 entries')
  assert.equal(count(1_234, 'agent'), '1,234 agents')
})

// --- what the monitor did --------------------------------------------------------

const STATES = ['skipped', 'unconfigured', 'unavailable', 'unreadable', 'refused', 'fallback',
  'not-consulted']

test('a payment nobody judged says so, and why', () => {
  const said = STATES.map((monitor) => judged({ monitor, monitor_ran: false }))
  for (const words of said) assert.match(words, /^Nobody judged this/)
  assert.equal(new Set(said).size, STATES.length, 'each for its own reason')
  assert.match(judged({ monitor_ran: false }), /^Nobody judged this/)
  assert.match(judged({ monitor: 'allow', monitor_ran: false }), /^Nobody judged this/)
})

test('one that was judged says what the monitor thought', () => {
  assert.match(judged({ monitor: 'allow', monitor_ran: true }), /no objection/)
  assert.match(judged({ monitor: 'defer', monitor_ran: true }), /smaller amount/)
  assert.match(judged({ monitor: 'escalate' }), /objected/)
})

test('silence is not turned into an opinion', () => {
  assert.equal(judged({}), '')
  assert.equal(judged(null), '')
  assert.equal(judged('x'), '')
  assert.match(judged({ monitor: 'something new', monitor_ran: true }), /something new/)
  // A word that is also the name of something every object has.
  assert.match(judged({ monitor: 'constructor' }), /constructor/)
})
