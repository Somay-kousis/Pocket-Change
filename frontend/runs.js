// The run on the screen: what its mandate has left, and its agents as the run reports them.
//
// Two sources, and they are kept apart. The ledger says what was spent. The run says what it is
// doing, and whoever holds one of its tokens can make it say anything. Every run on a gateway
// reports on the same line, so what belongs to another one is not drawn.

import { agent } from './agent.js'
import { byId } from './desk.js'
import { el, fact, fill, keyed, oneOf } from './elements.js'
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
  const box = byId('running')
  const pick = byId('which-run')
  const others = new Map()           // run id -> what to call it
  const events = new Map()
  let run = null
  let only = ''
  let end = null                     // ends the live view, while there is one
  let drawing = null
  let asking = null

  // --- the line ------------------------------------------------------------------

  function watch() {
    stoppable()
    if (end) return
    const mine = gateway.stream(heard, (state) => {
      fill(byId('live'), LIVE[state])
      if (state === 'lost' && end === mine) end = null      // the next look tries again
    })
    end = mine
  }

  function stop() {
    end?.()
    clearTimeout(drawing)
    clearTimeout(asking)
    end = drawing = asking = null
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
    if (!ENDINGS.has(event.kind)) return
    asking ??= setTimeout(() => { asking = null; desk.look() }, 1_000)
  }

  function note(id, { detail, parent_id: above }) {
    const said = above ? undefined : detail?.description
    const task = typeof said === 'string' ? said : `run ${id.slice(0, 12)}`
    const budget = detail?.budget_paise
    others.set(id, Number.isFinite(budget) ? `${task} (${money(budget)})` : task)
    choices()
  }

  function choices() {
    byId('pick').hidden = ![...others.keys()].some((id) => id !== run?.id)
    const names = new Map(run ? [[run.id, run.task], ...others] : [['', 'none'], ...others])
    fill(pick, [...names].map(([id, name]) => el('option', { value: id }, name)))
    pick.value = run?.id ?? ''
  }

  // --- which one -----------------------------------------------------------------

  function show(next) {
    run = next
    keep(run)
    events.clear()
    choices()
    box.hidden = !run
    if (!run) return
    fill(byId('run-task'), run.task || 'A run')
    fill(byId('run-made-by'), run.by)
    fill(byId('sums'))
    fill(byId('stop-run'))
    stoppable()
    draw()
    if (!end) return
    // What it reported so far is only sent to a new listener.
    stop()
    watch()
    books()
  }

  /** The switch is the operator's, and on a reload the run is here before they are. */
  function stoppable() {
    const switches = byId('stop-run')
    if (!run || switches.hasChildNodes() === desk.signedIn) return
    fill(switches, desk.signedIn && stopMandate(desk, run.id))
  }

  pick.addEventListener('change', () => {
    if (pick.value) show({ id: pick.value, task: others.get(pick.value) })
  })
  oneOf(box.querySelector('[role=group]'), (kind) => {
    only = kind
    draw()
  })

  // --- what was spent ------------------------------------------------------------

  const books = desk.reader(() => gateway.mandate(run.id), (sums) => {
    fill(byId('sums'),
      el('progress', { 'aria-label': 'Spent of the ceiling',
        max: sums.cap_paise, value: sums.committed_paise }),
      el('dl', { class: 'facts' },
        fact('Ceiling', money(sums.cap_paise)), fact('Spent', money(sums.committed_paise)),
        fact('Held', money(sums.reserved_paise)), fact('Left', money(sums.available_paise))))
  }, (problem) => {
    // Another gateway, or this one after it forgot everything.
    if (problem.status === 404) show(null)
    else {
      fill(byId('sums'), el('p', { class: 'trouble' },
        `The ledger could not be read: ${problem.message}.`))
    }
  })

  // --- its agents ----------------------------------------------------------------

  function draw() {
    const tree = build(events.values())
    const sums = tally(tree)
    const ended = sums.done ? 'The run says it is finished.' : ''
    if (byId('ended').textContent !== ended) fill(byId('ended'), ended)     // it is read out loud
    fill(byId('tail'), events.size ? counts(sums) : 'It has not reported anything yet.')

    const layers = tree.layers
      .map(({ depth, nodes }) => ({ depth, nodes: nodes.filter(SHOWN[only]) }))
      .filter(({ nodes }) => nodes.length)
    keyed(byId('layers'), layers.map(({ depth }) => depth), (depth) => depth, (depth) => (
      el('section', {}, el('h4', {}, depth ? `Layer ${depth}` : 'The mandate'), el('ol'))))
    for (const [i, { nodes }] of layers.entries()) {
      const list = byId('layers').children[i].querySelector('ol')
      keyed(list, nodes, (node) => node.id, (node) => agent(node, run.id))
    }
  }

  const way = intake(desk, (answer, proposal) => show({
    id: answer.mandate_id,
    task: proposal.task,
    by: `Split by: ${answer.decomposer}. Critic: ${layer(answer.critic)}. `
      + `Monitor: ${layer(answer.monitor)}.` }))

  const before = kept()
  if (before) show(before)

  return {
    watch,
    stop,
    can: way.can,
    async load() {
      if (desk.open) watch()
      return run && books()
    },
  }
}

function kept() {
  try {
    const run = JSON.parse(sessionStorage.getItem(KEPT))
    return typeof run?.id === 'string' ? run : null
  } catch {
    return null                      // this browser keeps nothing for us
  }
}

function keep(run) {
  try {
    if (run) sessionStorage.setItem(KEPT, JSON.stringify(run))
    else sessionStorage.removeItem(KEPT)
  } catch { /* then a reload starts without it */ }
}

/** A layer somebody switched off and one this gateway does not have are two different facts. */
const layer = (state) => ({ off: 'off', unconfigured: 'none on this gateway' })[state] ?? state

function counts({ agents, lookers, paid, waiting, refused, depth, widest, faults }) {
  return [
    `${count(agents, 'agent')} (${lookers} without a budget, to look things up), ${depth} deep, `
      + `split ${widest} ways at most. ${paid} paid, ${waiting} waiting for a person, `
      + `${refused} refused.`,
    faults.length > 0 && el('span', { class: 'bad' },
      ` Stopped by a bound: ${[...new Set(faults)].join('; ')}.`),
  ]
}
