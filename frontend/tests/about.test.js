// What the gateway says about itself, and the switches that stop it.

import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  answered, begin, has, later, noBooks, noLine, open,
  operator, question, quiet, said, settle, stranger, words,
} from './page.js'
import { start } from '../console.js'

let running

async function console_(answers, more = { hash: '#waiting' }) {
  const page = open('app.html', quiet(answers), more)
  running = await begin(start)
  return page
}

const status = (changes) => ({ 'GET /status': { ...said('GET /status'), ...changes } })

test('books that are forgotten, and a key that is thrown away, are said out loud', async () => {
  const page = await console_({})
  const text = page.text('#about')
  assert.match(text, /memory/)
  assert.match(text, /forget/)
  assert.match(text, /thrown away on exit/)
  assert.match(text, /simulated/)
  assert.ok(text.includes(said('GET /status').capabilities.degraded))
})

test('books that are kept are said to be', async () => {
  const page = await console_(status({
    books: { store: 'sqlite', survives_restart: true, key: 'kept' },
    capabilities: { ...said('GET /status').capabilities, rail: 'razorpay-test', degraded: null } }))
  const text = page.text('#about')
  assert.match(text, /sqlite/)
  assert.match(text, /kept/)
  assert.doesNotMatch(text, /forget|thrown|simulated|without/)
  assert.match(text, /test mode/i)
})

test('it says whether anybody is told that a payment waits', async () => {
  // A question lapses after fifteen minutes, and by default no message goes out.
  const silent = await console_({})
  assert.match(silent.text('#about'), /no message is sent when a payment waits/i)
  const capabilities = { ...said('GET /status').capabilities, notify: true }
  const told = await console_(status({ capabilities }))
  assert.match(told.text('#about'), /a message is sent when a payment waits/i)
  assert.doesNotMatch(told.text('#about'), /no message/i)
  delete capabilities.notify
  const older = await console_(status({ capabilities }))
  assert.doesNotMatch(older.text('#about'), /message/i, 'it did not say')
})

test('it is there before anybody has signed in', async () => {
  const page = await console_({ ...status({ frozen: true }), 'GET /session': stranger })
  assert.ok(page.shown('#about'))
  assert.ok(page.shown('#stopped'))
  assert.equal(page.all('#stopped button, #stopped summary').length, 0, 'that is for the operator')
})

test('a status that leaves things out is not a blank page', async () => {
  const page = await console_({ 'GET /status': { ok: true } })
  assert.ok(page.shown('#about'))
  assert.match(page.text('#about'), /not (say|known)/i)
  assert.doesNotMatch(page.text('body'), /undefined|\[object/)
})

test('a status that cannot be read is not good news', async () => {
  const page = await console_({})
  page.answers['GET /status'] = noLine
  await running.look()
  assert.match(page.text('#no-gateway'), /could not be reached/)
})

// --- everything ------------------------------------------------------------------

const submit = async (page, form, reason) => {
  const field = form.querySelector('[name=reason]')
  if (field) field.value = reason
  form.requestSubmit()
  await settle()
}

test('stopping everything takes a reason and a second press', async () => {
  const page = await console_({ 'POST /freeze': said('POST /freeze') })
  const box = page.one('#stop-everything')
  box.querySelector('summary').click()
  await settle()
  assert.equal(page.asked('POST /freeze').length, 0, 'the first press already did it')
  const form = box.querySelector('form')
  await submit(page, form, '')
  assert.equal(page.asked('POST /freeze').length, 0, 'it went without a reason')
  page.answers['GET /status'] = said('GET /status, stopped')
  form.querySelector('[type=submit]').focus()
  await submit(page, form, ' odd orders since noon ')
  assert.deepEqual(page.asked('POST /freeze')[0].body, { reason: 'odd orders since noon' })
  assert.ok(page.shown('#stopped'), 'the banner waited for the next round')
  assert.match(page.text('#stopped'), /everything is stopped/i)
  assert.ok(!page.shown('#stop-everything'))
  assert.equal(document.activeElement, page.one('#stopped summary'), 'the keyboard is nowhere')
})

test('a stop that failed says so, where it was pressed', async () => {
  for (const [answer, words_] of [[noBooks, /cannot reach its own records/],
    [noLine, /nobody knows/i]]) {
    const page = await console_({ 'POST /freeze': answer })
    await submit(page, page.one('#stop-everything form'), 'odd orders')
    assert.match(page.text('#stop-everything [role=status]'), words_)
    assert.ok(page.asked('GET /status').length > 1, 'it did not look whether it is stopped')
  }
})

test('while it is out it cannot be sent again', async () => {
  const out = later()
  const page = await console_({ 'POST /freeze': () => out.answer })
  const form = page.one('#stop-everything form')
  await submit(page, form, 'odd orders')
  await submit(page, form, 'odd orders')
  assert.equal(page.asked('POST /freeze').length, 1)
  assert.equal(form.querySelector('[type=submit]').disabled, false)
  out.give({ frozen: true })
  await settle()
})

test('whatever view is open, a stopped gateway is the first thing there', async () => {
  const page = await console_(status({ frozen: true }), { hash: '#trail' })
  assert.ok(page.shown('#stopped'))
  assert.equal(page.one('#stopped').getAttribute('role'), 'alert')
  // It sticks to the top of what it is in. Inside the header it scrolled away with the header.
  assert.equal(page.one('#stopped').parentElement, document.body)
  assert.match(page.text('#stopped'), /everything is stopped/i)
})

test('starting again takes a second press too', async () => {
  const thawed = said('DELETE /freeze')
  const page = await console_({ ...status({ frozen: true }), 'DELETE /freeze': thawed })
  page.one('#stopped summary').click()
  await settle()
  assert.equal(page.asked('DELETE /freeze').length, 0)
  page.answers['GET /status'] = said('GET /status')
  await submit(page, page.one('#stopped form'))
  assert.equal(page.asked('DELETE /freeze').length, 1)
  assert.ok(!page.shown('#stopped'))
  assert.ok(page.shown('#stop-everything'))
})

test('reading the status again does not close the switch somebody has open', async () => {
  const page = await console_(status({ frozen: true }))
  page.one('#stopped details').open = true
  await running.look()
  assert.equal(page.one('#stopped details').open, true)
})

// --- one mandate -----------------------------------------------------------------

test('one mandate is stopped from the card it is asking on', async () => {
  const item = question()
  const queue = [item]
  const page = await console_({
    'GET /approvals': () => ({ pending: queue }),
    'POST /revoke': (request) => {
      queue.length = 0
      return { ...said('POST /revoke'), stopped: request.body.mandate_id }
    },
  })
  const form = page.one('.card details form')
  await submit(page, form, '')
  assert.equal(page.asked('POST /revoke').length, 0)
  await submit(page, form, 'odd orders')
  assert.deepEqual(page.asked('POST /revoke')[0].body,
    { mandate_id: item.mandate_id, reason: 'odd orders' })
  assert.match(words(page.one('.card')), /mandate is stopped/i)
  assert.match(words(page.one('.card')), /1 payment/)
})

// --- what is not finished --------------------------------------------------------

const link = '#views a[href="#unfinished"]'

test('payments nobody knows the end of have a view, when there are any', async () => {
  const page = await console_({})
  assert.ok(!page.shown(link))
  page.answers['GET /unsettled'] = said('GET /unsettled')
  await running.look()
  assert.match(page.text(link), /not finished 1/i)
  window.location.hash = '#unfinished'
  await settle(30)
  assert.match(page.text('#unfinished li'), /₹2,300/)
  assert.match(page.text('#unfinished li'), /did not answer/)
})

test('it does not push down what somebody is about to press', async () => {
  const page = await console_({ 'GET /approvals': { pending: [question()] } })
  page.answers['GET /unsettled'] = said('GET /unsettled')
  await running.look()
  assert.ok(page.shown(link) && !page.shown('#unfinished'))
  const comes = page.one('#views').compareDocumentPosition(page.one('#unfinished'))
  assert.ok(comes & Node.DOCUMENT_POSITION_FOLLOWING)
})

test('the rail is asked again on request, and the answer stays when none is left', async () => {
  const page = await console_({ 'GET /unsettled': said('GET /unsettled'), 'POST /unsettled': () => {
    page.answers['GET /unsettled'] = { unsettled: [] }
    return { settled: 1, released: 0, running: 0, unknown: 0 }
  } }, { hash: '#unfinished' })
  await page.press('#unfinished button')
  await settle()
  assert.equal(page.asked('POST /unsettled').length, 1)
  assert.match(page.text('#unfinished [role=status]'), /1 was paid/)
  assert.match(page.text('#unfinished'), /none is open/i)
})

test('a list of them that cannot be read is not an empty one', async () => {
  const page = await console_({ 'GET /unsettled': noBooks },
    { hash: '#unfinished' })
  assert.match(page.text('#unfinished .trouble'), /could not be read.*cannot reach its own records/)
  assert.doesNotMatch(page.text('#unfinished'), /none is open/i)
  assert.ok(page.shown(link), 'nobody would know to look')
})

test('a 200 that is late does not undo a newer one', async () => {
  const slow = later()
  const page = await console_({})
  page.answers['GET /status'] = () => slow.answer
  const first = running.look()
  await settle()
  page.answers['GET /status'] = said('GET /status, stopped')
  await running.look()
  slow.give(said('GET /status'))
  await first
  assert.ok(page.shown('#stopped'), 'an old answer took the banner away')
  assert.ok(answered('GET /status').ok)
})
