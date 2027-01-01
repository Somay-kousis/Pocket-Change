// The card a person decides from, and what they are told became of the decision.

import assert from 'node:assert/strict'
import { mock, test } from 'node:test'
import {
  answered, begin, has, later, noLine, open, operator,
  problem, question, quiet, said, settle, visitor, words,
} from './page.js'
import { start } from '../console.js'

let running

/** The console, signed in, with these questions waiting. What was answered leaves the queue. */
async function desk(waiting, answers = {}) {
  const queue = [...waiting]
  const page = open('app.html', quiet({
    'GET /approvals': () => ({ pending: queue }),
    ...Object.fromEntries(waiting.map(({ approval_id: id }) => [
      `POST /approvals/${id}`,
      async (request) => (
        await (answers[id] ?? answers.answer)?.(request, queue) ?? problem(500, null)),
    ])),
  }), { hash: '#waiting' })
  page.queue = queue
  page.leave = (id) => queue.splice(queue.findIndex((q) => q.approval_id === id), 1)
  running = await begin(start)
  page.card = (n = 0) => page.all('.card')[n]
  page.button = (name, card = page.card()) => [...card.querySelectorAll('button')]
    .find((b) => b.textContent === name && !b.closest('[hidden]'))
  page.sent = () => page.asked(`POST /approvals/${waiting[0].approval_id}`)
  return page
}

const over = (page) => assert.doesNotMatch(words(document.body), /\[object|undefined|NaN/)

// --- what is on it ---------------------------------------------------------------

test('it leads with who gets paid and how much, and then what we know ourselves', async () => {
  const page = await desk([question()])
  const text = words(page.card())
  const order = ['Apex Stationers', '₹2,200.50', 'CONCERNS: 1 refused by a person',
    'stationery and toner for the design studio', 'STA-A4-5', '₹3,000 of ₹1,00,000', '13 min']
  const at = order.map((part) => text.indexOf(part))
  assert.deepEqual(at, [...at].sort((a, b) => a - b), text)
  assert.ok(at.every((i) => i >= 0), `${order[at.indexOf(-1)]} is missing from: ${text}`)
  const heading = words(page.card().querySelector('h3'))
  assert.match(heading, /Apex Stationers.*₹2,200\.50/)
  over(page)
})

test('the whole cart is there, to its last level', async () => {
  const page = await desk([question()])
  const text = words(page.card())
  has(text, 'lines', 'sku', 'STA-A4-5', 'qty', '40', 'deliver', 'the studio', 'by')
})

test('who asked and everyone it was handed through are on it', async () => {
  const page = await desk([question()])
  const text = words(page.card())
  assert.match(text, /pocketchange\.dev\/broker.*pocketchange\.dev\/payer\/apex/)
})

test('the monitor and the agent are quoted by name, and never head the card', async () => {
  const item = question({ reason: 'MONITOR SENTENCE', agent_claim: 'AGENT CLAIM' })
  const page = await desk([item])
  for (const heading of page.card().querySelectorAll('h1, h2, h3, h4, h5, h6')) {
    assert.doesNotMatch(words(heading), /SENTENCE|CLAIM/)
  }
  const text = words(page.card())
  assert.match(text, /monitor wrote[^.]*MONITOR SENTENCE/i)
  assert.match(text, /agent (says|claims)[^.]*AGENT CLAIM/i)
  assert.ok(text.indexOf('the monitor objected') >= 0, 'our own words for why it stopped')
})

// For these the sentence is the gateway's own. Under `unjudged` the monitor said nothing at all.
for (const kind of ['threshold', 'payee_total', 'repurchase', 'refused_before', 'unjudged']) {
  test(`${kind}: a sentence of ours is not put in the mouth of the monitor`, async () => {
    const page = await desk([{ ...question(), kind, because: 'OUR WORDS', reason: 'OUR SENTENCE' }])
    const text = words(page.card())
    assert.doesNotMatch(text, /monitor wrote/i)
    assert.match(text, /OUR WORDS/)
    assert.match(text, /gateway noted[^.]*OUR SENTENCE/i)
  })
}

test('a day\'s total to one supplier is asked about in the words of the gateway', async () => {
  const page = await desk([question({ kind: 'payee_total' })])
  const text = words(page.card())
  has(text, 'a lot has gone to this supplier in the last day', 'TNR-BLK', '₹1,500')
  assert.match(text, /gateway noted\s*with this one, more has gone to them in a day/i)
})

test('the record is said to be from when the payment stopped', async () => {
  const page = await desk([question({ payee_record: 'never paid before' })])
  assert.match(words(page.card()),
    /record of them\s*never paid before, as it was when this stopped/i)
})

test('what was asked for and what it was cut to are both there', async () => {
  const page = await desk([question({ requested_paise: 500_000, amount_paise: 250_000 })])
  const text = words(page.card())
  assert.match(text, /₹2,500(?!\.)/)
  assert.match(text, /₹5,000/)
  assert.doesNotMatch(words((await desk([question()])).card()), /asked for/)
})

test('a payment to nobody in particular says that', async () => {
  const page = await desk([question({ payee: '', payee_record: 'not stated' })])
  assert.match(words(page.card().querySelector('h3')), /nobody/i)
})

test('a policy shows its rules, and that it repeats', async () => {
  const page = await desk([question({ kind: 'policy' })])
  const text = words(page.card())
  has(text, '₹5,000', 'STA-A4-5', 'reorder_point', 'target_level', 'keep the paper stocked',
    'it would spend on its own, again and again')
  assert.doesNotMatch(text, /agent (says|claims)|not stated/i, 'no agent wrote it')
})

test('a mandate the ledger no longer knows is not one with nothing spent', async () => {
  const page = await desk([question({ mandate: null })])
  assert.doesNotMatch(words(page.card()), /₹0|not known of/)
  assert.match(words(page.card()), /ledger does not know/i)
})

test('a field that is missing does not take the card away', async () => {
  const bare = { approval_id: 'ap_bare', digest: 'd' }
  const page = await desk([bare, question()])
  assert.equal(page.all('.card').length, 2)
  over(page)
})

test('the time that is left runs out on the screen', async () => {
  mock.timers.enable({
    apis: ['setTimeout', 'setInterval', 'Date'], now: Date.parse('2027-01-01T10:00:00Z') })
  const page = await desk([question({ expires_at: '2027-01-01T10:01:30Z' })])
  assert.match(words(page.card()), /1 min 30 s/)
  mock.timers.tick(31_000)
  assert.match(words(page.card()), /59 s/)
  page.leave(question().approval_id)
  mock.timers.tick(60_000)
  await settle()
  assert.match(words(page.card()), /no longer waiting/i)
})

// --- what is sent ----------------------------------------------------------------

for (const [name, decision] of [['Approve', 'approve'], ['Refuse', 'deny']]) {
  test(`${name} sends back what was on the screen, and the note`, async () => {
    const item = question()
    const page = await desk([item], { answer: () => answered('approved') })
    page.card().querySelector('[name=note]').value = ' looks right '
    await page.press(page.button(name))
    assert.deepEqual(page.sent()[0].body, { decision, digest: item.digest, note: 'looks right' })
  })
}

test('while an answer is out its buttons are off, and the others are not', async () => {
  const out = later()
  const page = await desk([question(), question({ approval_id: 'ap_other', digest: 'e' })],
    { [question().approval_id]: () => out.answer })
  await page.press(page.button('Approve'))
  for (const name of ['Approve', 'Refuse']) assert.ok(page.button(name).disabled, name)
  assert.ok(page.card().querySelector('[name=note]').disabled)
  // Stopping the mandate is not an answer, and those seconds are when somebody reaches for it.
  assert.equal(page.card().querySelector('details [type=submit]').disabled, false)
  page.button('Approve').click()
  await settle()
  assert.equal(page.sent().length, 1, 'it was sent twice')
  assert.equal(page.button('Approve', page.card(1)).disabled, false)
  assert.match(words(page.card().querySelector('[role=status]')), /sending/i)
  out.give(answered('approved'))
  await settle()
  assert.match(words(page.card()), /approved/i)
})

// --- what became of it -----------------------------------------------------------

/** Press a button, with the gateway answering as it once did. Returns what the card says. */
async function press(name, answer, { item = question(), leaves = true, then } = {}) {
  const page = await desk([item], { answer: async (request, queue) => {
    if (leaves) queue.length = 0
    then?.(queue)
    return typeof answer === 'function' ? answer(request) : answer
  } })
  const before = page.asked('GET /approvals').length
  await page.press(page.button(name))
  await settle()
  over(page)
  return { page, before, text: words(page.card().querySelector('[role=status]')) }
}

test('200: it says so, with the order and what is left', async () => {
  const { page, text } = await press('Approve', answered('approved'))
  assert.match(text, /^Approved/)
  has(text, said('approved').order_id, '₹2,000', 'Apex Stationers', '₹')
  assert.ok(!page.button('Approve') && !page.button('Refuse'))
  await page.press(page.button('Clear'))
  assert.equal(page.all('.card').length, 0)
  assert.ok(page.shown('#waiting .nothing'))
})

test('200: a refusal says the budget is back', async () => {
  const { text } = await press('Refuse', answered('refused'))
  assert.match(text, /^Refused/)
  assert.match(text, /budget is back/)
  assert.doesNotMatch(text, /mandate is stopped/)
})

test('200: the refusal that stopped the whole mandate says that as well', async () => {
  const { text } = await press('Refuse', { ...said('refused'), mandate_stopped: true })
  assert.match(text, /mandate is stopped/)
})

test('200: a policy that was approved may buy, and is not said to do so by itself', async () => {
  const { text } = await press('Approve', answered('policy approved'),
    { item: question({ kind: 'policy' }) })
  assert.match(text, /^Approved/)
  assert.match(text, /may buy from now on/)
  assert.doesNotMatch(text, /order_|not known|by itself/)
})

test('409: somebody else answered. It looks again and says so', async () => {
  const { page, before, text } = await press('Approve', answered('answered already'))
  assert.match(text, /was already approved/)
  assert.match(text, /no longer waiting/i)
  assert.ok(page.asked('GET /approvals').length > before, 'the queue was not read again')
  assert.ok(!page.button('Approve'))
})

test('409: it changed. What is waiting now is on the card, and has to be read again', async () => {
  const changed = { amount_paise: 990_000, requested_paise: 990_000, digest: 'f'.repeat(64) }
  const { page, text } = await press('Approve', answered('it changed'),
    { leaves: false, then: (queue) => Object.assign(queue[0], changed) })
  assert.match(text, /not what is waiting/)
  assert.match(text, /read it again/i)
  assert.match(words(page.card()), /₹9,900/)
  await page.press(page.button('Approve'))
  assert.equal(page.sent()[1].body.digest, changed.digest)
})

test('503: everything is stopped, and the question is still there to answer', async () => {
  const { page, text } = await press('Approve', answered('everything is stopped'),
    { leaves: false })
  assert.match(text, /everything is stopped on this gateway/)
  assert.match(text, /still waiting/)
  assert.equal(page.button('Approve').disabled, false)
})

test('502: the rail said no, so nothing was paid', async () => {
  const { page, text } = await press('Approve', answered('the rail said no'))
  assert.match(text, /not paid/i)
  assert.match(text, /Razorpay rejected the order/)
  assert.ok(!page.button('Approve'))
})

const unknown = (text, page) => {
  assert.match(text, /nobody knows|not known/i)
  assert.match(text, /budget stays held/i)
  assert.match(text, /do not press again/i)
  assert.doesNotMatch(text, /^(Approved|Refused|Not done|Not paid)/)
  for (const name of ['Approve', 'Refuse']) {
    assert.ok(page.button(name)?.disabled ?? true, `${name} is on`)
  }
}

test('504: the rail did not answer, so nobody knows', async () => {
  const { page, text } = await press('Approve', answered('the rail did not answer'))
  unknown(text, page)
  assert.match(text, /answer was lost/)
})

for (const [what, answer] of [
  ['a server error with no reason', () => new Response('Internal Server Error', { status: 500 })],
  ['a front end that gave up', () => new Response('<html>upstream</html>', { status: 503 })],
  ['a line that broke', noLine],
  ['a yes that cannot be read', () => new Response('{"order_id": "ord')],
]) {
  test(`${what} is not a no: nobody knows`, async () => {
    const { page, text } = await press('Approve', answer, { leaves: false })
    unknown(text, page)
  })
}

test('no answer in 45 seconds: nobody knows, and it is not pressed again by accident', async () => {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: Date.now() })
  const page = await desk([question()], { answer: () => new Promise(() => {}) })
  await page.press(page.button('Approve'))
  mock.timers.tick(44_000)
  await settle()
  assert.match(words(page.card().querySelector('[role=status]')), /sending/i)
  mock.timers.tick(1_000)
  await settle()
  const text = words(page.card().querySelector('[role=status]'))
  assert.match(text, /no answer in 45 seconds/i)
  unknown(text, page)
  mock.timers.tick(60_000)
  await settle()
  unknown(words(page.card().querySelector('[role=status]')), page)

  // Looking again is a press of its own. Still in the queue means that nobody has answered it.
  await page.press(page.button('Look again'))
  assert.match(words(page.card()), /still waiting/)
  assert.equal(page.button('Approve').disabled, false)
})

test('looking again at one that has gone says where to find out', async () => {
  const { page } = await press('Approve', answered('the rail did not answer'))
  await page.press(page.button('Look again'))
  const text = words(page.card().querySelector('[role=status]'))
  assert.match(text, /no longer waiting/i)
  assert.match(text, /trail/i)
})

test('a refusal whose answer was lost does not speak of a payment', async () => {
  const { text } = await press('Refuse', noLine, { leaves: false })
  assert.match(text, /nobody knows/i)
  assert.match(text, /refusal/i)
  assert.doesNotMatch(text, /paid/)
})

test('a policy whose answer was lost does not speak of a payment or a budget', async () => {
  const { text } = await press('Approve', noLine,
    { item: question({ kind: 'policy' }), leaves: false })
  assert.match(text, /nobody knows/i)
  assert.match(text, /do not press again/i)
  assert.doesNotMatch(text, /paid|budget/)
})

test('401: the sign-in comes back, and the answer is not lost in silence', async () => {
  const { page, text } = await press('Approve', answered('GET /audit, signed out'),
    { leaves: false })
  assert.ok(page.shown('#sign-in'))
  assert.equal(text, '', 'the card is behind the sign-in')
  page.one('[name=credential]').value = 'the right one'
  page.answers['POST /session'] = operator
  page.one('#sign-in').requestSubmit()
  await settle()
  assert.match(words(page.card()), /nothing was decided/i)
  assert.equal(page.button('Approve').disabled, false)
})

for (const [status, detail] of [
  [422, [{ loc: ['body', 'note'], msg: 'too long' }]],
  [429, { denied: 'slow down' }],
  [404, 'no approval ap_1'],
  [500, { denied: 'the gateway failed while deciding this: KeyError' }],
]) {
  test(`${status}: the reason is on the card`, async () => {
    const { text } = await press('Approve', problem(status, detail), { leaves: false })
    assert.match(text, /too long|slow down|no approval|KeyError/)
  })
}

// --- the queue -------------------------------------------------------------------

test('a queue that could not be read is not an empty one', async () => {
  const page = open('app.html', quiet({ 'GET /approvals': problem(500, null) }),
    { hash: '#waiting' })
  running = await begin(start)
  assert.match(page.text('#waiting .trouble'), /could not be read.*500/)
  assert.ok(!page.shown('#waiting .nothing'))
  page.answers['GET /approvals'] = { pending: [] }
  await running.look()
  assert.ok(!page.shown('#waiting .trouble'))
  assert.ok(page.shown('#waiting .nothing'))
})

test('reading the queue again leaves a note that is being typed alone', async () => {
  const page = await desk([question()])
  const note = page.card().querySelector('[name=note]')
  note.focus()
  note.value = 'half a sent'
  page.queue.push(question({ approval_id: 'ap_new', digest: 'e' }))
  await running.look()
  assert.equal(page.card().querySelector('[name=note]'), note)
  assert.equal(note.value, 'half a sent')
  assert.equal(document.activeElement, note)
  assert.equal(page.all('.card').length, 2)
})

test('a card that goes does not move the next one under the finger', async () => {
  const second = question({ approval_id: 'ap_2', digest: 'e', payee: 'Second' })
  const page = await desk([question(), second])
  page.queue.shift()
  await running.look()
  assert.equal(page.all('.card').length, 2)
  assert.match(words(page.card(0)), /no longer waiting/i)
  assert.match(words(page.card(1)), /Second/)
  await page.press(page.button('Clear', page.card(0)))
  assert.match(words(page.card(0)), /Second/)
})

test('how many are waiting is known from every view', async () => {
  const page = await desk([question(), question({ approval_id: 'ap_2', digest: 'e' })])
  assert.match(page.text('#views'), /Waiting on you 2/)
  assert.match(document.title, /^\(2\)/)
})

test('an old answer about the queue does not bring back what was decided', async () => {
  const page = await desk([question()], { answer: (_, queue) => {
    queue.length = 0
    return answered('approved')
  } })
  const slow = later(), old = { pending: [question()] }
  page.answers['GET /approvals'] = () => slow.answer
  const looking = running.look()
  await settle()
  page.answers['GET /approvals'] = { pending: [] }
  await page.press(page.button('Approve'))
  await settle()
  await page.press(page.button('Clear'))
  slow.give(old)
  await looking
  assert.equal(page.all('.card').length, 0)
})

test('on a public demo anybody can read it, and only the operator can answer', async () => {
  const page = open('app.html', quiet({
    'GET /session': visitor, 'GET /approvals': { pending: [question()] },
  }), { hash: '#waiting' })
  running = await begin(start)
  assert.ok(page.shown('.card'))
  assert.ok(![...page.all('.card button')].some((b) => /Approve|Refuse/.test(b.textContent)))
  await page.press([...page.all('.card button')].find((b) => /sign in/i.test(b.textContent)))
  assert.ok(page.shown('#sign-in'))
  assert.equal(page.asked('GET /unsettled').length, 0, 'that one is never open to everybody')
})

test('what is left follows the ledger while the card is open', async () => {
  // Another payment under the same mandate is paid. This one is the same question with the same
  // digest, and the sum on it was the old one for as long as the page was open.
  const item = question({ amount_paise: 400_000, requested_paise: 400_000,
    mandate: { cap_paise: 2_000_000, committed_paise: 0 } })
  const page = await desk([item])
  has(words(page.card()), '₹0 of ₹20,000 is spent', 'leaves ₹16,000')
  const cart = page.card().querySelector('.outline')
  page.queue[0] = { ...item, mandate: { cap_paise: 2_000_000, committed_paise: 500_000 } }
  await running.look()
  has(words(page.card()), '₹5,000 of ₹20,000 is spent', 'leaves ₹11,000')
  assert.equal(page.card().querySelector('.outline'), cart, 'the rest was drawn again as well')
  assert.equal(words(page.card().querySelector('.became')), '', 'it is the same question')
})
