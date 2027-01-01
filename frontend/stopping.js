// Switches that stop something, or start it again.
//
// Each takes two presses. The first only opens it, so that a slip stops nothing, and what it
// will do is read before it is done.

import { byId, trouble } from './desk.js'
import { el, fill, once } from './elements.js'
import * as gateway from './gateway.js'
import { count, money, when } from './words.js'

/** `act` is given the reason and returns what to say once it is done. */
function asksFirst(desk, { name, about, press, why = true, act }) {
  const said = el('p', { role: 'status' })
  const yes = el('button', { type: 'submit', class: 'no' }, press)
  const no = el('button', { type: 'button', class: 'quiet' }, 'Cancel')
  const reason = el('input', {
    name: 'reason', maxlength: 300, required: true, pattern: '.*\\S.*', autocomplete: 'off' })
  const form = el('form', { method: 'post' },
    el('p', {}, about),
    why && el('label', {}, 'Reason, for the trail', reason),
    el('div', { class: 'acts' }, yes, no),
    said)
  const whole = el('details', { class: 'asks' }, el('summary', {}, name), form)

  form.addEventListener('submit', once(yes, async () => {
    fill(said, 'Sending.')
    fill(said, await act(reason.value.trim()).catch((problem) => [
      problem.says('that was done', 'Not done'),
      problem.unknown && ' What this page shows next is what the gateway says.']))
    desk.look()
  }))
  no.addEventListener('click', () => { whole.open = false })
  return whole
}

export const stopEverything = (desk) => asksFirst(desk, {
  name: 'Stop everything',
  about: 'Nothing is paid, handed on or approved on this gateway until somebody starts it again. '
    + 'What the rail was already asked for is not called back.',
  press: 'Stop everything now',
  act: async (reason) => { await gateway.freeze(reason); return 'Everything is stopped.' },
})

export const startAgain = (desk) => asksFirst(desk, {
  name: 'Start again',
  about: 'Payments go through again the moment you press this. Mandates that were stopped one by '
    + 'one stay stopped.',
  press: 'Yes, start again',
  why: false,
  act: async () => { await gateway.thaw(); return 'Everything runs again.' },
})

export const stopMandate = (desk, mandateId) => asksFirst(desk, {
  name: 'Stop this mandate',
  about: 'Every token made from it stops working, and it cannot be started again. What is waiting '
    + 'under it is refused, and that budget comes back.',
  press: 'Stop this mandate for good',
  act: async (reason) => {
    const { payments_refused: refused = 0 } = await gateway.stop(mandateId, reason)
    return `The mandate is stopped. ${count(refused, 'payment')} waiting under it `
      + `${refused === 1 ? 'was' : 'were'} refused.`
  },
})

const WHERE = new Map([
  ['held', 'the rail was not asked yet'],
  ['charging', 'the rail is being asked'],
  ['unknown', 'the rail did not answer'],
])

/** Payments that were started and have no ending. The view is offered only when there are some,
 * and it is a view so that it never pushes down what somebody is about to press. */
export function unfinished(desk) {
  const view = byId('unfinished')
  const link = document.querySelector('#views a[href="#unfinished"]')
  const list = view.querySelector('ul')
  const none = view.querySelector('.nothing')
  const button = view.querySelector('button')
  const said = view.querySelector('[role=status]')

  function offer(n) {
    link.hidden = !n && view.hidden
    fill(link.querySelector('b'), n || '')
  }

  const load = desk.reader(gateway.unsettled, ({ unsettled }) => {
    trouble(view)
    fill(list, unsettled.map((hold) => el('li', {},
      el('b', {}, money(hold.amount_paise)),
      ` ${WHERE.get(hold.phase) ?? hold.phase ?? ''}, since `, when(hold.since),
      ', mandate ', el('code', {}, String(hold.mandate_id).slice(0, 12)))))
    offer(unsettled.length)
    none.hidden = unsettled.length > 0
  }, (problem) => {
    trouble(view, 'They could not be read', problem)
    none.hidden = true
    offer('?')
  })

  button.addEventListener('click', once(button, async () => {
    fill(said, 'Asking the rail.')
    fill(said, await gateway.askTheRail().then(asked,
      (problem) => `That did not work: ${problem.message}.`))
    desk.look()
  }))

  // Anybody may watch a public demo, and this is never anybody's.
  return { load: async () => desk.signedIn && load() }
}

const asked = ({ settled = 0, released = 0, running = 0, unknown = 0 }) => (
  `${settled} ${settled === 1 ? 'was' : 'were'} paid, `
  + `${released} ${released === 1 ? 'was' : 'were'} not, ${running + unknown} still open.`)
