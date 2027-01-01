import assert from 'node:assert/strict'
import { afterEach, mock, test } from 'node:test'
import { open, problem, settle } from './page.js'
import * as gateway from '../gateway.js'

afterEach(() => mock.timers.reset())

const caught = async (promise) => {
  try { await promise } catch (error) { return error }
  return assert.fail('it was not refused')
}

// --- what went wrong, in words -------------------------------------------------

const SHAPES = [
  ['detail.denied', { denied: 'everything is stopped on this gateway' }, 'everything is stopped on this gateway'],
  ['detail.reason', { status: 'unsettled', reason: 'the outcome is not known' }, 'the outcome is not known'],
  ['a plain string', 'ap_1 was already approved', 'ap_1 was already approved'],
  ['a list of faults', [{ loc: ['body', 'note'], msg: 'String should have at most 500 characters' }],
    'note: String should have at most 500 characters'],
]
for (const [shape, detail, words] of SHAPES) {
  test(`a refusal is read from ${shape}`, async () => {
    open('app.html', { 'GET /audit': problem(409, detail) })
    const refused = await caught(gateway.audit())
    assert.equal(refused.message, words)
    assert.equal(refused.status, 409)
  })
}

for (const detail of [{}, null, 7, [], [{}], { denied: { a: 1 } }, { reason: ['x'] }, { denied: '' }]) {
  test(`a refusal without a reason says that: ${JSON.stringify(detail)}`, async () => {
    open('app.html', { 'GET /audit': problem(500, detail) })
    const refused = await caught(gateway.audit())
    assert.equal(refused.message, 'the gateway answered 500 and did not say why')
    assert.equal(refused.said, '')
  })
}

test('an answer that is not JSON is a refusal too, not a crash', async () => {
  open('app.html', { 'GET /audit': () => new Response('<h1>Bad Gateway</h1>', { status: 502 }) })
  assert.equal((await caught(gateway.audit())).message, 'the gateway answered 502 and did not say why')
  open('app.html', { 'GET /audit': () => new Response('<h1>hello</h1>') })
  const unread = await caught(gateway.audit())
  assert.equal(unread.message, 'the answer could not be read')
  assert.equal(unread.status, 0, 'whatever was done, nobody here knows it')
})

test('no answer is not a refusal', async () => {
  open('app.html', { 'GET /audit': () => { throw new TypeError('Failed to fetch') } })
  const lost = await caught(gateway.audit())
  assert.equal(lost.status, 0)
  assert.equal(lost.message, 'the gateway could not be reached')
})

test('a decision is given 45 seconds, and then the wait is over', async () => {
  const { asked } = open('app.html', { 'POST /approvals/ap_1': () => new Promise(() => {}) })
  mock.timers.enable({ apis: ['setTimeout'] })
  let end = null
  gateway.decide('ap_1', { decision: 'approve', digest: 'd', note: '' }).catch((e) => { end = e })
  await settle()
  mock.timers.tick(44_999)
  await settle()
  assert.equal(end, null, 'it gave up too early')
  mock.timers.tick(1)
  await settle()
  assert.equal(end.status, 0)
  assert.equal(end.message, 'no answer in 45 seconds')
  assert.equal(asked('POST /approvals/ap_1')[0].signal.aborted, true)
})

// --- what is sent ---------------------------------------------------------------

test('every change says it comes from the console, and reading does not have to', async () => {
  const { sent } = open('app.html', Object.fromEntries([
    'DELETE /session', 'POST /freeze', 'DELETE /freeze', 'POST /revoke', 'POST /unsettled',
    'POST /approvals/ap_1', 'POST /intake', 'POST /runs', 'POST /replay/7', 'GET /status',
  ].map((route) => [route, {}])))
  await gateway.signOut()
  await gateway.freeze('odd orders')
  await gateway.thaw()
  await gateway.stop('m1', 'odd orders')
  await gateway.askTheRail()
  await gateway.decide('ap_1', { decision: 'deny', digest: 'd', note: 'n' })
  await gateway.readRequest('two chairs')
  await gateway.startRun({ task: 'two chairs' })
  await gateway.replay(7)
  const changes = sent.filter((r) => r.method !== 'GET')
  assert.equal(changes.length, 9)
  for (const r of changes) assert.equal(r.headers.get('x-console'), '1', `${r.method} ${r.path}`)
  assert.deepEqual(sent.find((r) => r.path === '/freeze' && r.method === 'POST').body, { reason: 'odd orders' })
  assert.deepEqual(sent.find((r) => r.path === '/revoke').body, { mandate_id: 'm1', reason: 'odd orders' })
  await gateway.health()
  assert.equal(sent.at(-1).headers.get('x-console'), null)
})

test('a name from the gateway cannot change which address is asked', async () => {
  const { sent } = open('app.html')
  await caught(gateway.decide('../freeze?x=', { decision: 'approve' }))
  await caught(gateway.mandate('a/../../audit'))
  assert.equal(sent[0].path, '/approvals/..%2Ffreeze%3Fx%3D')
  assert.equal(sent[1].path, '/mandates/a%2F..%2F..%2Faudit')
})

test('the old settings are taken out of this browser', () => {
  const kept = { 'pc.operator': 'a credential', 'pc.gateway': 'http://elsewhere', 'pc.token': 'public' }
  open('app.html', {}, { kept })
  gateway.forgetOldSettings()
  assert.deepEqual(Object.keys({ ...localStorage }), ['pc.token'])
})

test('a browser that keeps nothing for us is not an error', () => {
  open('app.html')
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, get() { throw new Error('denied') } })
  gateway.forgetOldSettings()
})

// --- what comes back -------------------------------------------------------------

test('a 401 from anything says so once, with the reason', async () => {
  open('app.html', { 'GET /audit': problem(401, { denied: 'operator credential required' }) })
  const told = []
  gateway.onSignedOut((why) => told.push(why.message))
  await caught(gateway.audit())
  assert.deepEqual(told, ['operator credential required'])
})

test('a wrong credential is told to whoever typed it, and to nobody else', async () => {
  open('app.html', { 'POST /session': problem(401, { denied: 'operator credential does not match' }) })
  const told = []
  gateway.onSignedOut((why) => told.push(why))
  assert.equal((await caught(gateway.signIn('guess'))).message, 'operator credential does not match')
  assert.deepEqual(told, [])
})

test('a whole number too long for JavaScript is shown as it was sent', async () => {
  // An account number of 18 digits would otherwise be drawn with other digits at the end.
  open('app.html', {
    'GET /approvals': () => new Response('{"pending":[{"cart":{"account":100000000000000007},"amount_paise":500}]}'),
  })
  const [item] = (await gateway.approvals()).pending
  assert.equal(String(item.cart.account), '100000000000000007')
  assert.equal(item.amount_paise, 500)
})

test('time is counted on the clock of the gateway', async () => {
  const ahead = new Date(Date.now() + 20 * 60_000).toUTCString()
  open('app.html', { 'GET /status': () => Response.json({}, { headers: { date: ahead } }) })
  await gateway.health()
  assert.ok(Math.abs(gateway.now() - Date.parse(ahead)) < 2_000)
})
