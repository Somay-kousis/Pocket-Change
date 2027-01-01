// Who was paid, which agents have a card, and which policies there are.

import { byId, trouble } from './desk.js'
import { el, fill } from './elements.js'
import * as gateway from './gateway.js'
import { count, money, when } from './words.js'

/** A view that is one table. `rows` is the answer as rows of cells, or nothing to show. */
const listed = (name, ask, { heads, nothing, rows }) => (desk) => {
  const view = byId(name)
  const load = desk.reader(ask, (answer) => {
    trouble(view)
    const all = rows(answer)
    // On a narrow screen each row is a block of its own, and every cell says what it is.
    fill(view.querySelector('.table'), all.length ? el('table', {},
      el('thead', {}, el('tr', {}, heads.map((head) => el('th', { scope: 'col' }, head)))),
      el('tbody', {}, all.map(([first, ...rest]) => el('tr', {},
        el('th', { scope: 'row' }, first), rest.map((cell, i) => el('td', { 'data-head': heads[i + 1] }, cell))))))
      : el('p', { class: 'nothing' }, nothing))
  }, (problem) => trouble(view, `The ${name} could not be read`, problem))
  return { load }
}

export const suppliers = listed('suppliers', gateway.counterparties, {
  heads: ['Supplier', 'Orders', 'In total', 'First paid', 'Concerns'],
  nothing: 'Nobody has been paid yet.',
  // A long list of orders must not hide the one that somebody refused.
  rows: ({ counterparties }) => counterparties
    .toSorted((a, b) => (b.trouble || 0) - (a.trouble || 0) || (b.orders || 0) - (a.orders || 0))
    .map((who) => [who.id, who.orders || 'never paid', who.orders ? money(who.total_paise) : '',
      who.orders ? when(who.first_paid) : '', concerns(who)]),
})

function concerns({ vetoed, injections, escalated }) {
  const said = [
    vetoed && `${vetoed} refused by a person`,
    injections && `${count(injections, 'page')} of theirs spoke to our agent instead of describing goods`,
    escalated && `${escalated} held for a person`,
  ].filter(Boolean)
  return said.length ? el('span', { class: 'bad' }, said.join('. ')) : 'none'
}

export const agents = listed('agents', gateway.agents, {
  heads: ['Agent', 'Department', 'Owner', 'May be granted', 'Most in one grant', 'State'],
  nothing: 'No agent has a card.',
  rows: ({ agents: cards }) => cards.map((card) => [
    card.ref, card.department, card.owner, (card.capabilities ?? []).join(', '), money(card.max_budget_paise),
    card.approved ? 'in service' : el('span', { class: 'bad' }, 'withdrawn')]),
})

export const policies = listed('policies', gateway.standing, {
  heads: ['Instruction', 'Department', 'Spent this period', 'Orders when', 'State'],
  nothing: 'There are none.',
  rows: ({ orders }) => orders
    .toSorted((a, b) => Boolean(a.approved) - Boolean(b.approved))
    .map((order) => [order.instruction, order.department,
      `${money(order.spent_this_period_paise)} of ${money(order.period_budget_paise)} a ${order.period}`,
      el('ul', {}, (order.rules ?? []).map((rule) => el('li', {},
        `${rule.sku} is at ${rule.reorder_point} or less, up to ${rule.target_level}`))),
      order.approved ? 'may buy' : el('span', { class: 'bad' }, 'does nothing until a person approves it')]),
})
