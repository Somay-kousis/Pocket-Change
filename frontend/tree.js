// A run as layers of agents, put together from what it reports while it goes.
//
// Whoever holds a token of a run can report for it, so an event is taken apart carefully: a field
// that is missing, or is not what it should be, is left out, and the rest is drawn. One event with
// a word where a list belongs used to stop the page from drawing anything at all.

const text = (value) => (typeof value === 'string' ? value : '')
const texts = (value) => (Array.isArray(value) ? value : [])
  .filter((one) => typeof one === 'string')
const number = (value) => (Number.isFinite(value) ? value : null)
const isDepth = (value) => Number.isInteger(value) && value >= 0 && value <= 32

const HAPPENED = {
  spawned(node, d) {
    node.task = text(d.description) || node.task
    node.sourcing = text(d.sourcing) || node.sourcing
    node.supplier = text(d.supplier) || node.supplier
    node.helper ||= d.helper === true
    node.sourcesFor = text(d.sources_for) || node.sourcesFor
    node.budget ??= number(d.budget_paise)        // the root is signed, not granted
  },
  granted(node, d) {
    node.state = 'granted'
    node.budget = number(d.budget_paise) ?? node.budget
    node.tools = texts(d.tools)
    node.broker = d.broker === true
    node.blocks = texts(d.blocks)
    node.size = number(d.token_bytes)
    node.expires = text(d.expires)
  },
  decomposed(node) { node.state = 'split' },
  searching(node) { node.state = 'reading' },
  paying(node) { node.state = 'paying' },
  settled(node, d) { Object.assign(node, { state: 'paid', note: text(d.result) }) },
  escalated(node, d) { Object.assign(node, { state: 'waiting', note: text(d.reason) }) },
  denied(node, d) { Object.assign(node, { state: 'refused', note: text(d.reason) }) },
  bound_hit(node, d) {
    const said = text(d.critique)
    node.note = said ? `a second model refused this plan: ${said}` : text(d.reason)
    // Most of these are only where splitting ends. Marking them all would teach people to
    // look past the ones that are faults.
    if (d.fault === true) Object.assign(node, { state: 'refused', fault: true })
  },
}

/** Returns every agent by its id, and the same agents in layers from the top down. */
export function build(events) {
  const nodes = new Map()
  for (const event of events) {
    const id = text(event?.node_id)
    if (!id || !Object.hasOwn(HAPPENED, event.kind)) continue
    if (!nodes.has(id)) {
      const above = nodes.get(event.parent_id)
      nodes.set(id, {
        id, parent: text(event.parent_id), state: 'named', note: '', fault: false, task: '',
        budget: null, tools: [], sourcing: '', supplier: '', sourcesFor: '', helper: false,
        broker: false, blocks: [], size: null, expires: '',
        depth: isDepth(event.depth) ? event.depth : above ? above.depth + 1 : 0 })
    }
    const detail = event.detail
    HAPPENED[event.kind](nodes.get(id), detail && typeof detail === 'object' ? detail : {})
  }
  const layers = Map.groupBy(nodes.values(), (node) => node.depth)
  return { nodes, layers: [...layers.keys()].sort((a, b) => a - b)
    .map((depth) => ({ depth, nodes: layers.get(depth) })) }
}

const OVER = new Set(['split', 'paid', 'waiting', 'refused'])

/** What there is to say about the whole of it. What was spent is not in here: the ledger knows. */
export function tally({ nodes, layers }) {
  const all = [...nodes.values()]
  const work = all.filter((node) => !node.helper)
  const are = (state) => work.filter((node) => node.state === state).length
  const under = Map.groupBy(work.filter((node) => node.parent), (node) => node.parent)
  return {
    agents: all.length,
    lookers: all.length - work.length,
    paid: are('paid'),
    waiting: are('waiting'),
    refused: all.filter((node) => node.state === 'refused').length,
    depth: layers.at(-1)?.depth ?? 0,
    widest: Math.max(0, ...[...under.values()].map((children) => children.length)),
    faults: all.filter((node) => node.fault).map((node) => node.note),
    done: all.length > 0 && all.every((node) => OVER.has(node.state)),
  }
}
