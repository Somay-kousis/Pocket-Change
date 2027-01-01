import assert from 'node:assert/strict'
import { test } from 'node:test'
import { begin, open, problem, quiet, said, settle, words } from './page.js'
import { start } from '../console.js'

let running

async function view(name, answers) {
  const page = open('app.html', quiet(answers), { hash: `#${name}` })
  running = await begin(start)
  page.rows = () => page.all(`#${name} tbody tr`).map((tr) => words(tr))
  return page
}

const supplier = (id, changes) => ({ ...said('GET /counterparties').counterparties[0], id,
  orders: 1, total_paise: 100, escalated: 0, vetoed: 0, injections: 0, trouble: 0, ...changes })

test('suppliers: whoever there are concerns about comes first, however much was bought', async () => {
  const page = await view('suppliers', { 'GET /counterparties': { counterparties: [
    supplier('big', { orders: 400, total_paise: 90_000_000 }),
    supplier('bad', { vetoed: 2, injections: 1, escalated: 3, trouble: 6 }),
  ] } })
  const [first, second] = page.rows()
  assert.match(first, /^bad.*2 refused by a person.*1 page.*3 held/)
  assert.match(second, /^big.*400.*₹9,00,000/)
  assert.doesNotMatch(second, /refused|held/)
})

test('suppliers: one we never paid is not one we paid nothing', async () => {
  const page = await view('suppliers', { 'GET /counterparties': { counterparties: [
    supplier('never', { orders: 0, total_paise: 0, injections: 1, trouble: 1 })] } })
  assert.match(page.rows()[0], /never paid/i)
  assert.doesNotMatch(page.rows()[0], /₹0/)
})

test('agents: what each may hold, for one grant, and who is out of service', async () => {
  const [one, two] = said('GET /agents').agents
  const page = await view('agents', { 'GET /agents': { agents: [one, { ...two, approved: false }] } })
  const rows = page.rows()
  assert.match(rows[0], /procurement-shopper@1\.0\.0.*engineering.*search.*cart.*₹6,00,000.*in service/i)
  assert.match(rows[1], /withdrawn/i)
  assert.match(page.text('#agents thead'), /one grant/i)
})

test('policies: the ones nobody has approved come first and say that they do nothing', async () => {
  const [order] = said('GET /standing').orders
  const page = await view('policies', { 'GET /standing': { orders: [
    { ...order, id: 'a', instruction: 'runs already', approved: true },
    { ...order, id: 'b', instruction: 'waits', approved: false }] } })
  const [first, second] = page.rows()
  assert.match(first, /^waits.*does nothing/i)
  assert.match(second, /^runs already.*₹0 of ₹5,000.*month/)
  assert.match(second, /STA-A4-5/)
  assert.doesNotMatch(second, /does nothing/i)
})

for (const [name, route, empty, nothing] of [
  ['suppliers', 'GET /counterparties', { counterparties: [] }, /nobody has been paid/i],
  ['agents', 'GET /agents', { agents: [] }, /no agent has a card/i],
  ['policies', 'GET /standing', { orders: [] }, /there are none/i],
]) {
  test(`${name}: nothing there, and not readable, are two different things`, async () => {
    const page = await view(name, { [route]: empty })
    assert.match(page.text(`#${name}`), nothing)
    page.answers[route] = problem(503, { denied: 'the gateway cannot reach its own records' })
    await running.look()
    assert.match(page.text(`#${name} .trouble`), /could not be read.*cannot reach its own records/)
    const other = await view(name, { [route]: problem(503, { denied: 'the gateway cannot reach its own records' }) })
    assert.doesNotMatch(other.text(`#${name}`), nothing)
  })
}

test('a view is only asked for when it is open', async () => {
  const page = await view('suppliers', {})
  assert.equal(page.asked('GET /agents').length, 0)
  assert.equal(page.asked('GET /audit').length, 0)
  window.location.hash = '#agents'
  await settle(30)
  assert.ok(page.shown('#agents') && !page.shown('#suppliers'))
  assert.equal(page.asked('GET /agents').length, 1)
  assert.equal(document.activeElement, page.one('#agents h2'), 'the keyboard is still somewhere else')
  assert.equal(page.one('#views [aria-current]').hash, '#agents')
})
