// What a person decides from.
//
// What the gateway knows itself comes first: who is paid, how much, our record of them, what was
// authorised. What a model and the agent wrote about it comes last and under their own names.
// The card used to be the agent's own account of itself, with an amount on top.

import { el, fact } from './elements.js'
import { outline } from './outline.js'
import { money, when } from './words.js'

/** Everything on the card above the buttons. */
export function facts(item) {
  return item.kind === 'policy' ? policy(item) : payment(item)
}

function payment(item) {
  // For every other kind the sentence is the gateway's own, and the monitor said nothing.
  const monitor = item.kind === 'payment'
  return [
    el('h3', {},
      el('bdi', { class: 'who' }, item.payee || 'Nobody is named'), ' ',
      el('span', { class: 'amount' }, money(item.amount_paise))),
    item.requested_paise !== item.amount_paise && Number.isFinite(item.requested_paise)
      && el('p', { class: 'cut' }, `The agent asked for ${money(item.requested_paise)}. `
        + `What is waiting here is ${money(item.amount_paise)}.`),
    el('dl', { class: 'facts' },
      fact('Our record of them', record(item)),
      fact('Authorised for', item.purpose || 'No purpose is on record.'),
      fact('Being bought', outline(item.cart)),
      fact('Budget', el('span', { class: 'budget' }, budget(item))),
      fact('Time left', timeLeft(item)),
      fact('Why it stopped', item.because || 'not stated'),
      fact('Asked by', handedThrough(item))),
    el('dl', { class: 'quotes' },
      fact(monitor ? 'The monitor wrote' : 'The gateway noted', item.reason || 'nothing'),
      fact('The agent claims', item.agent_claim || 'nothing')),
  ]
}

function policy(item) {
  return [
    el('h3', {}, el('span', { class: 'who' }, 'A standing policy'), ' ',
      el('span', { class: 'amount' }, `${money(item.amount_paise)} each period`)),
    el('dl', { class: 'facts' },
      fact('Made from', item.agent_claim || 'nothing'),
      fact('Its rules', Object.keys(item.cart ?? {}).length ? outline(item.cart)
        : 'They did not come with the question. They are under Policies.'),
      fact('Time left', timeLeft(item)),
      fact('Why it stopped', item.because || 'not stated')),
    el('dl', { class: 'quotes' }, fact('The gateway noted', item.reason || 'nothing')),
  ]
}

function record({ payee_record: said = '' }) {
  return [el('span', { class: said.startsWith('CONCERNS') && 'bad' }, said || 'not stated'),
    el('span', { class: 'small' }, ', as it was when this stopped')]
}

/** What is spent and what is left. It is the one line that moves while the card is open. */
export function budget({ mandate, amount_paise: amount }) {
  if (!mandate) return 'The ledger does not know this mandate.'
  const { cap_paise: cap, committed_paise: spent } = mandate
  return `${money(spent)} of ${money(cap)} is spent. Paying this leaves `
    + `${money(cap - spent - amount)}, less anything else that is waiting.`
}

const timeLeft = (item) => [
  el('span', { class: 'left', role: 'timer', 'data-until': item.expires_at }),
  item.expires_at && [', until ', when(item.expires_at)]]

function handedThrough(item) {
  const path = Array.isArray(item.path) ? item.path : []
  if (path.length < 2) return item.agent || path[0] || 'not stated'
  return ['handed from ', path.map((name, i) => [i ? ' to ' : '', el('bdi', {}, name)])]
}
