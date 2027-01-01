// One agent of a run: what it was given, what its token says, and its payment.

import { el, fill, once } from './elements.js'
import * as gateway from './gateway.js'
import { count, money, when } from './words.js'

const STATES = {
  named: 'named', granted: 'has its token', split: 'split', reading: 'reading pages',
  paying: 'asking to pay', paid: 'paid', waiting: 'waits for a person', refused: 'refused',
}
const LOOKS = { paid: 'yes', refused: 'no', waiting: 'ask' }

export function agent(node, runId) {
  const inside = el('div')
  return el('li', { class: LOOKS[node.state], 'data-id': node.id },
    el('details', { ontoggle: () => { if (!inside.hasChildNodes()) fill(inside, about(node, runId)) } },
      el('summary', {},
        el('span', { class: 'task' }, node.task || node.id),
        el('span', { class: 'small' }, holds(node)),
        el('span', { class: 'amount' }, money(node.budget)),
        el('b', { class: 'decision' }, node.helper && node.state === 'paid' ? 'has read' : STATES[node.state])),
      inside))
}

/** What it can do, in words. A branch holds what it hands on and may not use it. */
function holds({ broker, tools, supplier, helper, sourcesFor, sourcing }) {
  return [
    broker ? 'hands on, and cannot pay' : tools.join(', '),
    supplier && `for ${supplier} only`,
    sourcesFor && `looks things up for ${sourcesFor}`,
    !helper && sourcing === 'best' && 'bought anywhere',
  ].filter(Boolean).join(' · ')
}

function about(node, runId) {
  const { id, note, blocks, size, expires } = node
  return [
    el('p', { class: 'small' }, `${id}${note ? `: ${note}` : ''}`),
    blocks.length > 0 && [
      el('p', { class: 'small' }, `What its token says, in ${count(blocks.length, 'block')}. Every check in every block has to `
        + 'pass, so each can only narrow the one above it. The token itself stays in the gateway: whoever has one can use it.',
      size && ` It is ${count(size, 'character')} long.`, expires && [' It ends ', when(expires), '.']),
      blocks.map((block) => el('pre', {}, block)),
    ],
    node.state === 'paid' && !node.helper && payment(node, runId),
  ]
}

/** Its order, from the trail, and the offer to ask for it once more. */
function payment(node, runId) {
  const box = el('div', {}, 'Looking for its order.')
  gateway.audit({ mandate_id: runId, limit: 1_000 }).then(({ entries }) => {
    const paid = entries.find((e) => e.tool === 'pay' && e.decision === 'allowed' && e.detail?.order_id
      && e.detail.cart?.node === node.id)
    fill(box, paid ? again(paid) : 'Its order is not in the trail.')
  }, (problem) => fill(box, `Its order could not be looked up: ${problem.message}.`))
  return box
}

function again({ seq, detail }) {
  const said = el('p', { role: 'status' })
  const button = el('button', { type: 'button' }, 'Send it again')
  button.addEventListener('click', once(button, async () => {
    fill(said, 'Sending it again.')
    fill(said, await gateway.replay(seq).then(replayed, (problem) => (problem.unknown
      ? `Nobody knows whether it was sent (${problem.message}).` : `Not sent: ${problem.message}.`)))
  }))
  return [el('p', { class: 'small' }, `Order ${detail.order_id}, entry #${seq}.`), button, said]
}

/** The figures are the payer's own account. The mandate's would move when anybody else paid. */
function replayed({ same_order: same, charged_twice: twice, second, committed_before_paise: before, committed_after_paise: after }) {
  if (twice) return `It was charged twice. This payer's own account went from ${money(before)} to ${money(after)}.`
  return `${same ? 'The same order came back' : 'Another order came back'}, ${second?.order_id}. This payer's own `
    + `account stands at ${money(after)}, as it did before.`
}
