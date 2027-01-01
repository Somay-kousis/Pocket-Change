// The audit, newest first, a page at a time.
//
// The gateway sends the newest part of it and says where the rest is. What is kept here never has
// a hole in it: when more was written since the last look than fits on a page, it starts again.

import { byId, trouble } from './desk.js'
import { el, fill, keyed, once, oneOf, small } from './elements.js'
import * as gateway from './gateway.js'
import { outline } from './outline.js'
import { stopMandate } from './stopping.js'
import { count, judged, money, when } from './words.js'

const PAGE = 100
const LOOKS = new Map([
  ['allowed', 'yes'], ['denied', 'no'], ['escalated', 'ask'], ['unsettled', 'open']])
// A mandate goes by the id of its first block. The entries that belong to none say who instead.
const MANDATE = /^[0-9a-f]{128}$/

export function trail(desk) {
  const view = byId('trail')
  const more = byId('older')
  const check = byId('check-chain')
  let entries = []                    // oldest first, as they come
  let older = null                    // where the page before these starts
  let all = 0                         // how many there are on the gateway
  let only = ''

  const unreadable = (problem) => trouble(view, 'The trail could not be read', problem)

  const load = desk.reader(() => gateway.audit({ limit: PAGE }), (page) => {
    const last = entries.at(-1)
    const meets = last && page.entries.findIndex((e) => e.seq === last.seq && e.at === last.at)
    if (meets >= 0) entries.push(...page.entries.slice(meets + 1))
    else [entries, older] = [page.entries, page.older]
    all = page.count
    draw()
  }, unreadable)

  more.addEventListener('click', once(more, async () => {
    const from = entries[0]
    try {
      const page = await gateway.audit({ limit: PAGE, before: older })
      // While this was on its way the trail may have been started again, from somewhere else.
      if (entries[0] !== from) return
      entries.unshift(...page.entries)
      older = page.older
      draw()
    } catch (problem) {
      unreadable(problem)
    }
  }))

  function draw() {
    trouble(view)
    const shown = only ? entries.filter((e) => e.decision === only) : entries
    keyed(view.querySelector('.entries'), shown.toReversed(), (e) => e.seq, (e) => row(e, desk))
    more.hidden = older === null
    fill(byId('how-much'), howMuch(shown.length))
  }

  /** None of a kind on this page does not mean that there are none. */
  function howMuch(shown) {
    if (!all) return 'Nothing has been written yet.'
    const loaded = entries.length.toLocaleString('en-IN')
    if (!only) return `Showing ${loaded} of ${count(all, 'entry', 'entries')}.`
    return `${shown ? `Showing ${shown}` : 'None'} of the ${loaded} loaded here `
      + `${shown === 1 ? 'is' : 'are'} ${only}.`
      + `${older === null ? '' : ' Older ones are not on this page yet.'}`
  }

  oneOf(view.querySelector('[role=group]'), (decision) => {
    only = decision
    draw()
  })
  check.addEventListener('click', once(check, async () => {
    fill(byId('chain'), 'Checking.')
    fill(byId('chain'), await gateway.verifyChain().then(checked,
      (problem) => `Not checked: ${problem.message}.`))
  }))
  return { load }
}

function row(e, desk) {
  const detail = e.detail ?? {}
  const path = Array.isArray(detail.path) ? detail.path : []
  const asked = detail.requested_paise
  return el('li', { class: LOOKS.get(e.decision) },
    el('p', { class: 'line' },
      el('span', { class: 'seq' }, `#${e.seq}`), ' ', when(e.at), ' ',
      el('b', { class: 'decision' }, e.decision), ' ', el('span', {}, e.tool), ' ',
      e.amount_paise ? el('span', { class: 'amount' }, money(e.amount_paise)) : null,
      asked && asked !== e.amount_paise ? ` of ${money(asked)} asked for` : null,
      detail.payee && [' to ', el('bdi', {}, detail.payee)]),
    el('p', { class: 'why' }, e.reason),
    judged(detail) && small(judged(detail)),
    path.length > 0 && small('Handed through ',
      path.map((name, i) => [i ? ' to ' : '', el('bdi', {}, name)])),
    everything(e, detail, desk))
}

/** All there is in an entry. Put together when somebody opens it, because most never are. */
function everything(e, detail, desk) {
  const inside = el('div')
  const whole = el('details', {}, el('summary', {}, `Entry ${e.seq} in full`), inside)
  whole.addEventListener('toggle', () => {
    if (!whole.open) return
    fill(inside,
      outline({ 'who asked': e.actor, 'their reason': e.context, mandate: e.mandate_id, detail }),
      desk.signedIn && MANDATE.test(e.mandate_id) && stopMandate(desk, e.mandate_id))
  })
  return whole
}

function checked({ ok, entries, broken_at: broken, proves, signed_head: head }) {
  return [
    ok ? el('p', { class: 'good' }, `The chain holds over ${count(entries, 'entry', 'entries')}.`)
      : el('p', { class: 'bad' }, `The chain is broken: ${broken}.`),
    small('In the words of the gateway: ', proves),
    head && small('The signed head. Keep a copy somewhere else, and the log can never be shown '
      + 'again without these entries.'),
    head && el('pre', {}, head),
  ]
}
