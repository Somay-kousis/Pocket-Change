import assert from 'node:assert/strict'
import { mock, test } from 'node:test'
import {
  answered, begin, has, later, noLine, open,
  operator, problem, question, quiet, settle, stranger, visitor,
} from './page.js'
import { start } from '../console.js'

let running

const SECRET = 'the-operator-credential-0123'
const closed = { 'GET /session': stranger }

async function console_(answers, more) {
  const page = open('app.html', quiet(answers), more)
  running = await begin(start)
  page.signIn = async (credential = SECRET) => {
    page.one('[name=credential]').value = credential
    page.one('#sign-in').requestSubmit()
    await settle()
  }
  return page
}

test('until somebody signs in nothing is asked that would be refused', async () => {
  // Every refusal is written in the trail. An open page used to add one every few seconds.
  const page = await console_(closed)
  assert.ok(page.shown('#sign-in'))
  assert.ok(!page.shown('#console'))
  const open_ = new Set(['/session', '/status'])
  assert.deepEqual(page.sent.map((r) => r.path).filter((path) => !open_.has(path)), [])
  assert.equal(page.streams.length, 0)
  await running.look()
  assert.deepEqual(page.sent.map((r) => r.path).filter((path) => !open_.has(path)), [])
})

test('the credential is sent once, and is not on the page or in the browser after', async () => {
  const page = await console_({ ...closed, 'POST /session': operator })
  const field = page.one('[name=credential]')
  assert.equal(field.type, 'password')
  page.answers['GET /session'] = operator
  await page.signIn()

  const with_ = page.sent.filter((r) => JSON.stringify([...r.headers]).includes(SECRET))
  assert.equal(with_.length, 1)
  assert.equal(`${with_[0].method} ${with_[0].path}`, 'POST /session')
  assert.equal(with_[0].headers.get('x-operator-token'), SECRET)
  assert.equal(with_[0].body, undefined)
  assert.ok(page.sent.every((r) => !r.path.includes(SECRET)))
  assert.equal(field.value, '')
  const kept = [...Object.entries({ ...localStorage }), ...Object.entries({ ...sessionStorage })]
  assert.ok(!JSON.stringify(kept).includes(SECRET))
  assert.ok(!document.documentElement.outerHTML.includes(SECRET))
  assert.ok(page.shown('#console'))
  assert.ok(!page.shown('#sign-in'))
})

test('a wrong one says what the gateway said, and is gone from the field', async () => {
  const page = await console_({ ...closed, 'POST /session': answered('POST /session, wrong') })
  await page.signIn('guess')
  assert.match(page.text('#sign-in .trouble'), /operator credential does not match/i)
  assert.equal(page.one('[name=credential]').value, '')
  assert.ok(!page.shown('#console'))
  assert.equal(document.activeElement, page.one('[name=credential]'), 'ready to be typed again')
})

test('a gateway with nobody to sign in as says that', async () => {
  const page = await console_({ ...closed, 'POST /session': problem(503, {
    denied: 'no operator credential is configured on this gateway (at least 16 characters)' }) })
  await page.signIn()
  assert.match(page.text('#sign-in .trouble'), /no operator credential is configured/)
})

test('a credential that cannot be sent in a header is not called a broken connection', async () => {
  const page = await console_(closed)
  await page.signIn('p\u00e4ssw\u00f6rd-\u20b9-0123456789')
  assert.match(page.text('#sign-in .trouble'), /letters, digits and signs/i)
  assert.equal(page.asked('POST /session').length, 0)
})

test('it is not sent twice by a second press', async () => {
  const out = later()
  const page = await console_({ ...closed, 'POST /session': () => out.answer })
  await page.signIn()
  await page.signIn('again-0123456789')
  assert.equal(page.asked('POST /session').length, 1)
  out.give(answered('POST /session, wrong'))
  await settle()
  assert.equal(page.one('#sign-in button[type=submit]').disabled, false)
})

for (const [route, view] of [
  ['GET /approvals', '#waiting'], ['GET /unsettled', '#waiting'], ['GET /audit', '#trail'],
  ['GET /counterparties', '#suppliers'], ['GET /agents', '#agents'], ['GET /standing', '#policies'],
]) {
  test(`a 401 from ${route} brings the sign-in back, and then it stops asking`, async () => {
    const page = await console_({}, { hash: view })
    assert.ok(page.shown('#console'))
    page.answers[route] = () => answered('GET /audit, signed out')
    await running.look()
    await settle()
    assert.ok(page.shown('#sign-in'), 'no sign-in')
    assert.ok(!page.shown('#console'), 'what was on the screen is still there')
    assert.match(page.text('#sign-in .trouble'), /operator credential required/)
    const before = page.asked(route).length
    await running.look()
    await running.look()
    assert.equal(page.asked(route).length, before)
    assert.ok(page.streams.every((s) => s.readyState === 2), 'the live view is still open')
  })
}

test('a session that ran out is noticed without one refusal in the trail', async () => {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: Date.now() })
  const page = await console_({}, { hash: '#trail' })
  page.answers['GET /session'] = stranger
  const before = page.sent.length
  mock.timers.tick(10_000)
  await settle()
  assert.ok(page.shown('#sign-in') && !page.shown('#console'))
  assert.match(page.text('#sign-in .trouble'), /session has ended/i)
  const asked = new Set(page.sent.slice(before).map((r) => r.path))
  assert.deepEqual([...asked].filter((path) => path !== '/session' && path !== '/status'), [])
})

test('looking again every few seconds leaves the buttons alone', async () => {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: Date.now() })
  const page = await console_({ 'GET /approvals': { pending: [question()] } }, { hash: '#waiting' })
  const approve = page.all('.card button').find((b) => b.textContent === 'Approve')
  approve.focus()
  mock.timers.tick(10_000)
  await settle()
  assert.ok(page.asked('GET /approvals').length > 1)
  assert.equal(document.activeElement, approve, 'it was made again under the finger')
})

test('after signing in the keyboard is at the view that opened', async () => {
  const page = await console_({ ...closed, 'POST /session': operator }, { hash: '#trail' })
  page.answers['GET /session'] = operator
  await page.signIn()
  assert.equal(document.activeElement, page.one('#trail h2'))
})

test('a deadline that passes behind the sign-in asks for nothing', async () => {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: Date.now() })
  const page = await console_({ 'GET /approvals': { pending: [question()] } }, { hash: '#waiting' })
  page.answers['GET /session'] = stranger
  mock.timers.tick(10_000)
  await settle()
  assert.ok(page.shown('#sign-in'))
  const asked = page.asked('GET /approvals').length
  mock.timers.tick(20 * 60_000)
  await settle()
  assert.equal(page.asked('GET /approvals').length, asked)
})

test('signing out ends the session and clears the screen', async () => {
  const page = await console_({ 'GET /approvals': { pending: [question()] },
    'DELETE /session': stranger }, { hash: '#waiting' })
  assert.ok(page.shown('.card'))
  page.answers['GET /session'] = stranger
  await page.press('#sign-out')
  assert.equal(page.asked('DELETE /session').length, 1)
  assert.ok(page.shown('#sign-in'))
  assert.equal(page.all('.card').length, 0, 'the next person at this screen can read it')
  assert.ok(!document.body.textContent.includes('Apex Stationers'))
})

test('a sign-out that did not go through is not shown as one', async () => {
  const page = await console_({ 'DELETE /session': noLine })
  await page.press('#sign-out')
  assert.match(page.text('body'), /still signed in/i)
})

test('a public demo is read without signing in, and can be signed in to', async () => {
  const page = await console_({ 'GET /session': visitor }, { hash: '#trail' })
  assert.ok(page.shown('#console'))
  assert.ok(!page.shown('#sign-in'))
  assert.ok(page.asked('GET /audit').length)
  assert.ok(!page.shown('#stop-everything'), 'only the operator has that')
  await page.press('#to-sign-in')
  assert.ok(page.shown('#sign-in'))
  await page.press('#not-now')
  assert.ok(!page.shown('#sign-in'))
  assert.ok(page.shown('#console'))
})

test('no gateway is said to be that, and it is found again when it is back', async () => {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: Date.now() })
  const page = await console_({ 'GET /session': noLine })
  assert.match(page.text('#no-gateway'), /could not be reached/)
  assert.ok(!page.shown('#sign-in') && !page.shown('#console'))
  page.answers['GET /session'] = operator
  mock.timers.tick(10_000)
  await settle()
  assert.ok(page.shown('#console'))
  assert.ok(!page.shown('#no-gateway'))
})

// --- the look every few seconds, and the sign-in ---------------------------------

const ticking = () =>
  mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: Date.now() })
const tick = async () => { mock.timers.tick(10_000); await settle() }

test('why a sign-in was refused stays there until the next try', async () => {
  ticking()
  const page = await console_({ ...closed, 'POST /session': answered('POST /session, wrong') })
  await page.signIn('guess')
  await tick()
  await tick()
  assert.match(page.text('#sign-in .trouble'), /operator credential does not match/i)
  page.answers['POST /session'] = page.answers['GET /session'] = operator
  await page.signIn()
  assert.equal(page.one('#sign-in .trouble').textContent, '', 'it is over now')
})

test('that the session has ended stays there too', async () => {
  ticking()
  const page = await console_({})
  page.answers['GET /session'] = stranger
  await tick()
  await tick()
  assert.match(page.text('#sign-in .trouble'), /session has ended/i)
})

test('an old answer about who this is does not undo a sign-in', async () => {
  ticking()
  const page = await console_({ ...closed, 'POST /session': operator })
  const slow = later()
  page.answers['GET /session'] = () => slow.answer
  await tick()
  page.answers['GET /session'] = operator
  await page.signIn()
  assert.ok(page.shown('#console'))
  slow.give(stranger)
  await settle()
  assert.ok(page.shown('#console'))
  assert.ok(!page.shown('#sign-in'))
})

test('an old question that failed does not say the gateway is gone', async () => {
  ticking()
  const page = await console_({ ...closed, 'POST /session': operator })
  const slow = later()
  page.answers['GET /session'] = () => slow.answer
  await tick()
  page.answers['GET /session'] = operator
  await page.signIn()
  slow.fail(new TypeError('Failed to fetch'))
  await settle()
  assert.ok(!page.shown('#no-gateway'))
})

test('after signing out the tab does not say how many are waiting', async () => {
  const page = await console_({ 'GET /approvals': { pending: [question()] },
    'DELETE /session': stranger })
  assert.match(document.title, /^\(1\)/)
  // Not even when nothing more is heard from the gateway.
  page.answers['GET /session'] = noLine
  await page.press('#sign-out')
  assert.equal(document.title, 'Pocket Change console')
})

test('nor does it when the session ends by itself', async () => {
  ticking()
  const page = await console_({ 'GET /approvals': { pending: [question()] } })
  page.answers['GET /session'] = stranger
  await tick()
  assert.equal(document.title, 'Pocket Change console')
  assert.equal(page.one('#how-many').textContent, '')
})

test('a payment that arrives behind another tab is in the title within a minute', async () => {
  ticking()
  const page = await console_({})
  Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true })
  const before = page.asked('GET /approvals').length
  page.answers['GET /approvals'] = { pending: [question()] }
  for (let i = 0; i < 6; i += 1) await tick()
  assert.match(document.title, /^\(1\)/)
  assert.equal(page.asked('GET /approvals').length, before + 1, 'nobody is looking, so not often')
})
