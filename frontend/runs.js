// The run on the screen: what its mandate has left, and its agents as the run reports them.
//
// Two sources, and they are kept apart. The ledger says what was spent. The run says what it is
// doing, and whoever holds one of its tokens can make it say anything. Every run on a gateway
// reports on the same line, so what belongs to another one is not drawn.

import { agent } from './agent.js'
import { byId } from './desk.js'
import { el, fill, keyed } from './elements.js'
import * as gateway from './gateway.js'
import { intake } from './intake.js'
import { stopMandate } from './stopping.js'
import { build, tally } from './tree.js'
import { count, money } from './words.js'

const KEPT = 'pc.run'                // in this tab only, so that a reload comes back to it
const MOST_EVENTS = 5_000
const ENDINGS = new Set(['settled', 'denied', 'escalated'])
const LIVE = { live: 'Live', reconnecting: 'Reconnecting', lost: 'Live view off' }

const SHOWN = {
  '': () => true,
  paid: (node) => node.state === 'paid' && !node.helper,
  web: (node) => node.helper || node.sourcing === 'best',
  trouble: (node) => node.state === 'waiting' || node.state === 'refused',
}

export function runs(desk) {
  const box = byId('running'), pick = byId('which-run')
  const others = new Map()           // run id -> what to call it
  const events = new Map()
  let run = null, only = '', end = null, drawing = null, asking = null

  // --- the line ------------------------------------------------------------------

  function watch() {
    const drawn = byId('stop-run').hasChildNodes()
    if (run && drawn !== desk.signedIn) fill(byId('stop-run'), desk.signedIn && stopMandate(desk, run.id))
    if (end) return
    const stop = gateway.stream(heard, (state) => {
      fill(byId('live'), LIVE[state])
      if (state === 'lost' && end === stop) end = null      // the next look tries again
    })
    end = stop
  }

  function stop() {
    end?.()
    end = null
    clearTimeout(drawing)
    clearTimeout(asking)
    drawing = asking = null
    fill(byId('live'))
  }

  function heard(event) {
    const id = event?.run_id
    if (typeof id !== 'string' || !id) return
    if (!others.has(id) || (event.kind === 'spawned' && !event.parent_id)) note(id, event)
    if (id !== run?.id) return
    events.set(`${event.node_id} ${event.kind} ${event.at}`, event)
    if (events.size > MOST_EVENTS) events.delete(events.keys().next().value)
    drawing ??= setTimeout(() => { drawing = null; draw() }, 50)
    if (ENDINGS.has(event.kind)) asking ??= setTimeout(() => { asking = null; desk.look() }, 1_000)
  }

  function note(id, { detail, parent_id: above }) {
    const task = !above && typeof detail?.description === 'string' ? detail.description : `run ${id.slice(0, 12)}`
    others.set(id, Number.isFinite(detail?.budget_paise) ? `${task} (${money(detail.budget_paise)})` : task)
    choices()
  }

  function choices() {
    byId('pick').hidden = ![...others.keys()].some((id) => id !== run?.id)
    fill(pick, !run && el('option', { value: '' }, 'none'), [...others].map(([id, name]) => el('option', { value: id }, name)))
    pick.value = run?.id ?? ''
  }

  // --- which one -----------------------------------------------------------------

  function show(next) {
    run = next
    keep(run)
    events.clear()
    box.hidden = !run
    if (!run) return choices()
    fill(byId('run-task'), run.task || 'A run')
    fill(byId('run-made-by'), run.by)
    fill(byId('sums'))
    fill(byId('stop-run'), desk.signedIn && stopMandate(desk, run.id))
    choices()
    draw()
    // What it reported so far is only sent to a new listener.
    if (end) { stop(); watch() }
    return books()
  }

  pick.addEventListener('change', () => {
    if (pick.value) show({ id: pick.value, task: others.get(pick.value) })
  })
  box.addEventListener('click', (event) => {
    const chip = event.target.closest('[data-agents]')
    if (!chip) return
    only = chip.dataset.agents
    for (const other of box.querySelectorAll('[data-agents]')) other.setAttribute('aria-pressed', other === chip)
    draw()
  })

  // --- what was spent ------------------------------------------------------------

  const books = desk.reader(() => gateway.mandate(run.id), (sums) => {
    const fact = (name, paise) => [el('dt', {}, name), el('dd', {}, money(paise))]
    fill(byId('sums'),
      el('progress', { max: sums.cap_paise, value: sums.committed_paise, 'aria-label': 'Spent of the ceiling' }),
      el('dl', { class: 'facts' }, fact('Ceiling', sums.cap_paise), fact('Spent', sums.committed_paise),
        fact('Held', sums.reserved_paise), fact('Left', sums.available_paise)))
  }, (problem) => {
    if (problem.status === 404) show(null)
    else fill(byId('sums'), el('p', { class: 'trouble' }, `The ledger could not be read: ${problem.message}.`))
  })

  // --- its agents ----------------------------------------------------------------

  function draw() {
    const tree = build(events.values())
    const layers = tree.layers.map(({ depth, nodes }) => ({ depth, nodes: nodes.filter(SHOWN[only]) }))
      .filter(({ nodes }) => nodes.length)
    keyed(byId('layers'), layers.map(({ depth }) => depth), (depth) => depth, (depth) => el('section', {},
      el('h4', {}, depth ? `Layer ${depth}` : 'The mandate'), el('ol')))
    for (const [i, { nodes }] of layers.entries()) {
      keyed(byId('layers').children[i].querySelector('ol'), nodes, (node) => node.id, (node) => agent(node, run.id))
    }
    const sums = tally(tree)
    const ended = sums.done ? 'The run says it is finished.' : ''
    if (byId('ended').textContent !== ended) fill(byId('ended'), ended)     // it is read out loud
    fill(byId('tail'), events.size ? counts(sums) : 'It has not reported anything yet.')
  }

  const way = intake(desk, (answer, proposal) => show({
    id: answer.mandate_id, task: proposal.task,
    by: `Split by: ${answer.decomposer}. Critic: ${layer(answer.critic)}. Monitor: ${layer(answer.monitor)}.` }))

  try { run = JSON.parse(sessionStorage.getItem(KEPT)) } catch { /* nothing is kept here */ }
  if (typeof run?.id !== 'string') run = null
  if (run) show(run)

  return {
    watch, stop, can: way.can,
    async load() {
      if (desk.open) watch()
      return run && books()
    },
  }
}

function keep(run) {
  try {
    if (run) sessionStorage.setItem(KEPT, JSON.stringify(run))
    else sessionStorage.removeItem(KEPT)
  } catch { /* nothing is kept here */ }
}

/** A layer somebody switched off and one this gateway does not have are two different facts. */
const layer = (state) => ({ off: 'off', unconfigured: 'none on this gateway' })[state] ?? state

function counts({ agents, lookers, paid, waiting, refused, depth, widest, faults }) {
  return [
    `${count(agents, 'agent')} (${lookers} without a budget, to look things up), ${depth} deep, split ${widest} ways at `
      + `most. ${paid} paid, ${waiting} waiting for a person, ${refused} refused.`,
    faults.length > 0 && el('span', { class: 'bad' }, ` Stopped by a bound: ${[...new Set(faults)].join('; ')}.`),
  ]
}
