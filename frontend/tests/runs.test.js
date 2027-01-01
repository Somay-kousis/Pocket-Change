// The run on the screen, what the ledger says about it, and the way to start one.

import assert from 'node:assert/strict'
import { mock, test } from 'node:test'
import { answered, begin, later, open, problem, quiet, said, settle, words } from './page.js'
import { start } from '../console.js'

let running

const RUN = said('POST /runs').mandate_id
const books = said('GET /mandates/{id}')
const route = (id) => `GET /mandates/${id}`

async function console_(answers = {}, { mine } = {}) {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval'] })
  const page = open('app.html', quiet({
    [route(RUN)]: books,
    'POST /intake': ({ body }) => (body.answers.ceiling_rupees ? said('POST /intake, answered') : said('POST /intake')),
    'POST /runs': said('POST /runs'), ...answers }), { hash: '#run' })
  if (mine) sessionStorage.setItem('pc.run', JSON.stringify(mine))
  running = await begin(start)
  page.report = async (events) => {
    for (const e of events) page.streams.at(-1).say(e.kind, e)
    mock.timers.tick(100)
    await settle()
  }
  page.button = (name) => page.all('#run button').find((b) => words(b) === name)
  page.ask = async (text) => {
    page.one('#task').value = text
    page.one('#ask').requestSubmit()
    await settle()
  }
  return page
}

const mine = { id: RUN, task: 'my run' }
const event = (node_id, kind, detail = {}, more = {}) => ({
  node_id, kind, detail, parent_id: null, depth: 0, at: new Date().toISOString(), run_id: RUN, ...more })

// --- whose events ----------------------------------------------------------------

test('only what the run on the screen reports is drawn', async () => {
  const page = await console_({}, { mine })
  await page.report([
    event('root', 'spawned', { description: 'my run' }),
    event('root.1', 'spawned', { description: 'my leaf' }, { parent_id: 'root', depth: 1 }),
    event('root.1', 'settled', { result: 'order_mine' }, { parent_id: 'root', depth: 1 }),
    event('root.9', 'spawned', { description: 'not my leaf' }, { run_id: 'somebody-else', depth: 1 }),
    event('root.8', 'spawned', { description: 'belongs to no run' }, { run_id: null, depth: 1 }),
    event('root.7', 'settled', { result: 'order_9' }, { run_id: undefined, depth: 1 }),
  ])
  const tree = page.text('#layers')
  assert.match(tree, /my leaf/)
  assert.doesNotMatch(tree, /not my leaf|belongs to no run|root\.7/)
  assert.match(page.text('#tail'), /2 agents.*1 paid/)
  const offered = page.one('#which-run').textContent
  assert.match(offered, /not my leaf|somebody-else/)
  assert.doesNotMatch(offered, /belongs to no run/)
})

test('with no run on the screen nothing is drawn, and the others can be chosen', async () => {
  const page = await console_({ [route('other')]: { ...books, mandate_id: 'other', cap_paise: 7_700 } })
  await page.report([event('root', 'spawned', { description: 'theirs', budget_paise: 7_700 }, { run_id: 'other' })])
  assert.ok(!page.shown('#running'))
  const pick = page.one('#which-run')
  assert.ok(page.shown('#pick'))
  assert.match(pick.textContent, /theirs.*₹77/)
  pick.value = 'other'
  pick.dispatchEvent(new Event('change', { bubbles: true }))
  await settle()
  assert.equal(page.streams.length, 2, 'its beginning is only sent to a new listener')
  assert.equal(page.streams[0].readyState, 2)
  await page.report([event('root', 'spawned', { description: 'theirs' }, { run_id: 'other' })])
  assert.match(page.text('#layers'), /theirs/)
  assert.match(page.text('#sums'), /₹77/)
})

test('odd events do not stop the drawing of the others', async () => {
  const page = await console_({}, { mine })
  for (const odd of [{ tools: 'pay' }, { description: { a: 1 }, budget_paise: 'x' }, null, 'text', { blocks: 7 }]) {
    page.streams.at(-1).say('granted', event('root.5', 'granted', odd))
    page.streams.at(-1).say('spawned', event('root.6', 'spawned', odd))
  }
  for (const odd of [null, 7, [], {}, { run_id: RUN }]) page.streams.at(-1).say('spawned', odd)
  for (const act of page.streams.at(-1).listeners.spawned) act({ data: '{"node_id": "ro' })
  await page.report([event('root', 'spawned', { description: 'my run' })])
  assert.match(page.text('#layers'), /my run/)
  assert.doesNotMatch(page.text('body'), /undefined|\[object|NaN/)
})

test('a run is the same after the browser has lost the line and found it', async () => {
  const page = await console_({}, { mine })
  const events = [event('root', 'spawned', { description: 'my run' }), event('root.1', 'granted', {}, { depth: 1 }),
    event('root.1', 'settled', {}, { depth: 1 })]
  await page.report(events)
  page.streams.at(-1).fail(0)
  assert.match(page.text('#live'), /reconnecting/i)
  page.streams.at(-1).say('open')
  await page.report(events)                               // all of it is sent again
  assert.match(page.text('#live'), /live/i)
  assert.match(page.text('#tail'), /2 agents.*1 paid/)
})

test('a live view that is refused is said to be off, and tried again later', async () => {
  const page = await console_({}, { mine })
  page.streams.at(-1).fail(2)
  assert.match(page.text('#live'), /off/i)
  assert.equal(page.streams.length, 1, 'not again at once')
  await running.look()
  assert.equal(page.streams.length, 2)
})

test('the run on the screen can be stopped, after a reload too', async () => {
  const page = await console_({ 'POST /revoke': said('POST /revoke') }, { mine })
  const form = page.one('#stop-run form')
  assert.ok(form, 'there is no switch')
  form.querySelector('[name=reason]').value = 'odd orders'
  form.requestSubmit()
  await settle()
  assert.deepEqual(page.asked('POST /revoke')[0].body, { mandate_id: RUN, reason: 'odd orders' })
})

test('a visitor of a demo sees a run and has nothing to stop it with', async () => {
  const page = await console_({ 'GET /session': { signed_in: false, needed: false } }, { mine })
  assert.ok(page.shown('#running'))
  assert.ok(!page.one('#stop-run form'))
})

test('the end of a run is announced, and not every step of it', async () => {
  const page = await console_({}, { mine })
  await page.report([event('root', 'spawned'), event('root.1', 'paying', {}, { depth: 1 })])
  assert.ok(!page.one('#tail').closest('[role=status]'))
  assert.equal(page.text('#running [role=status]').trim(), '')
  await page.report([event('root', 'decomposed'), event('root.1', 'settled', {}, { depth: 1 })])
  assert.match(page.text('#running [role=status]'), /finished/i)
})

// --- what was spent --------------------------------------------------------------

test('what was spent is what the ledger says, whatever the run reports', async () => {
  const page = await console_({ [route(RUN)]: { mandate_id: RUN, cap_paise: 1_000_000, committed_paise: 250_000,
    reserved_paise: 100_000, available_paise: 650_000 } }, { mine })
  await page.report([event('root.1', 'granted', { budget_paise: 99_000_000 }), event('root.1', 'settled', { result: 'order' })])
  const sums = page.text('#sums')
  for (const figure of ['₹10,000', '₹2,500', '₹1,000', '₹6,500']) assert.ok(sums.includes(figure), figure)
  assert.doesNotMatch(sums + page.text('#tail'), /9,90,000/)
})

test('when a payment ends the ledger is asked again, once for a burst', async () => {
  const page = await console_({}, { mine })
  const before = page.asked(route(RUN)).length
  await page.report(Array.from({ length: 30 }, (_, i) => event(`root.${i}`, 'settled', {}, { depth: 1 })))
  mock.timers.tick(1_000)
  await settle()
  const asked = page.asked(route(RUN)).length - before
  assert.ok(asked >= 1 && asked <= 2, `${asked} times`)
})

test('a ledger that cannot be read does not leave old figures looking new', async () => {
  const page = await console_({}, { mine })
  page.answers[route(RUN)] = problem(503, { denied: 'the gateway cannot reach its own records' })
  await running.look()
  assert.match(page.text('#sums'), /could not be read.*cannot reach its own records/)
})

test('a run this gateway no longer knows is taken off the screen', async () => {
  const page = await console_({ [route(RUN)]: problem(404, 'no mandate') }, { mine })
  assert.ok(!page.shown('#running'))
  assert.equal(sessionStorage.getItem('pc.run'), null)
})

// --- one agent -------------------------------------------------------------------

const real = () => said('GET /stream')

test('an agent can be opened to see what its token allows, and it stays open', async () => {
  const page = await console_({}, { mine })
  const events = real()
  await page.report(events.slice(0, -1))
  const row = () => page.all('#layers li').find((li) => words(li).includes('asking to pay'))
  row().querySelector('details').open = true
  await settle()
  assert.match(words(row()), /check if budget/)
  await page.report(events.slice(-1))
  const paid = page.all('#layers li').find((li) => li.querySelector('details').open)
  assert.ok(paid, 'it closed when its state changed')
  await settle()
  assert.match(words(paid), /paid/)
})

test('a payment is sent again, and both figures are of the payer itself', async () => {
  const done = said('POST /replay/{seq}')
  const paid = { seq: done.first.audit_seq, tool: 'pay', decision: 'allowed', mandate_id: RUN,
    detail: { order_id: done.first.order_id, cart: { node: 'root.1' } } }
  const page = await console_({
    'GET /audit': ({ query }) => ({ count: 2, older: null, entries: query.get('mandate_id') === RUN
      ? [{ ...paid, seq: 3, detail: { order_id: 'order_x', cart: { node: 'root.2' } } }, paid] : [] }),
    [`POST /replay/${done.first.audit_seq}`]: { ...done, committed_before_paise: 740_700, committed_after_paise: 740_700 },
  }, { mine })
  await page.report(real())
  const row = page.all('#layers li').find((li) => li.querySelector('.amount')?.textContent === '₹4,000' && /root\.1(?!~)/.test(li.dataset.id))
  row.querySelector('details').open = true
  await settle()
  assert.ok(words(row).includes(done.first.order_id))
  await page.press([...row.querySelectorAll('button')].find((b) => /send it again/i.test(b.textContent)))
  const text = words(row.querySelector('[role=status]'))
  assert.match(text, /same order/i)
  assert.match(text, /this payer's own account.*₹7,407/i)
})

test('a replay that charged twice is not called anything else', async () => {
  const done = said('POST /replay/{seq}')
  const page = await console_({
    'GET /audit': { count: 1, older: null, entries: [{ seq: 21, tool: 'pay', decision: 'allowed', detail: { order_id: 'o', cart: { node: 'root.1' } } }] },
    'POST /replay/21': { ...done, same_order: false, charged_twice: true, committed_before_paise: 100, committed_after_paise: 200 },
  }, { mine })
  await page.report(real())
  const row = page.all('#layers li').find((li) => li.dataset.id === 'root.1')
  row.querySelector('details').open = true
  await settle()
  await page.press([...row.querySelectorAll('button')].find((b) => /send it again/i.test(b.textContent)))
  assert.match(words(row.querySelector('[role=status]')), /charged twice.*₹1.*₹2/i)
})

test('one that cannot be sent again says why', async () => {
  const page = await console_({
    'GET /audit': { count: 1, older: null, entries: [{ seq: 21, tool: 'pay', decision: 'allowed', detail: { order_id: 'o', cart: { node: 'root.1' } } }] },
    'POST /replay/21': () => answered('POST /replay/{seq}, not here'),
  }, { mine })
  await page.report(real())
  const row = page.all('#layers li').find((li) => li.dataset.id === 'root.1')
  row.querySelector('details').open = true
  await settle()
  await page.press([...row.querySelectorAll('button')].find((b) => /send it again/i.test(b.textContent)))
  assert.match(words(row.querySelector('[role=status]')), /not sent.*no replayable payment/i)
})

// --- starting one ----------------------------------------------------------------

for (const typed of ['1500.50', '2 lakh', '₹2,00,000', '1.5 crore']) {
  test(`the ceiling is sent as it was typed: ${typed}`, async () => {
    const page = await console_()
    await page.ask('two chairs')
    page.one('#intake input').value = ` ${typed} `
    page.one('#intake form').requestSubmit()
    await settle()
    assert.equal(page.asked('POST /intake').at(-1).body.answers.ceiling_rupees, typed)
  })
}

test('an amount it could not read is asked for again, with what was typed still there', async () => {
  const page = await console_({ 'POST /intake': said('POST /intake') })
  await page.ask('two chairs')
  page.one('#intake input').value = 'a lot'
  page.one('#intake form').requestSubmit()
  await settle()
  assert.equal(page.one('#intake input').value, 'a lot')
  assert.match(page.text('#intake'), /could not be used/i)
})

test('what the gateway understood, asks and proposes is shown before anything is signed', async () => {
  const page = await console_()
  await page.ask('buy two chairs')
  assert.deepEqual(page.asked('POST /intake')[0].body, { text: 'buy two chairs', answers: {}, monitor: true })
  const first = page.text('#intake')
  for (const part of ['buy two chairs', said('POST /intake').questions[0].ask, said('POST /intake').notes[0]]) {
    assert.ok(first.includes(part), part)
  }
  assert.ok(page.all('#intake label').some((l) => l.textContent.includes(said('POST /intake').questions[0].ask)))
  page.one('#intake input').value = '4000'
  page.one('#intake form').requestSubmit()
  await settle()
  const ready = page.text('#intake')
  assert.match(ready, /₹4,000/)
  assert.match(ready, /₹1,000/, 'how small the smallest purchase may be')
  assert.equal(page.asked('POST /runs').length, 0)
  await page.press(page.button('Sign it and start'))
  assert.deepEqual(page.asked('POST /runs')[0].body, said('POST /intake, answered').proposal)
  await settle()
  assert.ok(page.shown('#running'))
  assert.equal(JSON.parse(sessionStorage.getItem('pc.run')).id, RUN)
  assert.ok(!page.shown('#intake'))
})

test('a choice is a button, and sends its value', async () => {
  const page = await console_()
  await page.ask('two chairs')
  const choice = said('POST /intake').questions.find((q) => q.kind === 'choice').options[2]
  await page.press(page.all('#intake button').find((b) => words(b).includes(choice.label)))
  assert.equal(page.asked('POST /intake').at(-1).body.answers.sourcing, choice.value)
})

test('a run that was refused says why', async () => {
  const page = await console_({ 'POST /runs': problem(429, { denied: '8 runs per 10 minutes', retry_after_seconds: 30 }) })
  await page.ask('two chairs')
  page.one('#intake input').value = '4000'
  page.one('#intake form').requestSubmit()
  await settle()
  await page.press(page.button('Sign it and start'))
  assert.match(page.text('#intake'), /not started.*8 runs per 10 minutes/i)
  assert.ok(!page.shown('#running'))
})

test('a start with no answer may have been a start', async () => {
  const page = await console_({ 'POST /runs': () => { throw new TypeError('x') } })
  await page.ask('two chairs')
  page.one('#intake input').value = '4000'
  page.one('#intake form').requestSubmit()
  await settle()
  await page.press(page.button('Sign it and start'))
  assert.match(page.text('#intake'), /nobody knows.*trail/i)
  assert.ok(!page.button('Sign it and start') || page.button('Sign it and start').disabled)
})

test('two presses sign one mandate', async () => {
  const out = later()
  const page = await console_({ 'POST /runs': () => out.answer })
  await page.ask('two chairs')
  page.one('#intake input').value = '4000'
  page.one('#intake form').requestSubmit()
  await settle()
  const go = page.button('Sign it and start')
  go.click()
  go.click()
  await settle()
  assert.equal(page.asked('POST /runs').length, 1)
  out.give(said('POST /runs'))
  await settle()
})

test('a request that could not be read says why, and is still there to send again', async () => {
  const page = await console_({ 'POST /intake': problem(422, [{ loc: ['body', 'text'], msg: 'too long' }]) })
  await page.ask('two chairs')
  assert.match(page.text('#intake'), /could not be read.*text: too long/i)
  assert.equal(page.one('#task').value, 'two chairs')
})

test('a gateway without a monitor does not offer one', async () => {
  const status = said('GET /status')
  status.capabilities.monitor = 'unconfigured'
  const page = await console_({ 'GET /status': status })
  assert.ok(page.one('#judge').disabled && !page.one('#judge').checked)
  assert.ok(page.shown('#no-judge'))
  await page.ask('two chairs')
  assert.equal(page.asked('POST /intake')[0].body.monitor, false)
})
