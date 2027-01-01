// The tree, from what a run reports. Any token of a run can report for it, so nothing about the
// shape of an event is certain.

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { said } from './page.js'
import { build, tally } from '../tree.js'

const event = (node_id, kind, detail = {}, more = {}) => ({
  node_id, kind, detail, parent_id: null, depth: 0, at: '2027-01-01T10:00:00Z', run_id: 'm1', ...more })
const only = (...events) => build(events).nodes.values().next().value

test('a real run is drawn as it went', () => {
  const tree = build(said('GET /stream'))
  assert.deepEqual(tree.layers.map((l) => [l.depth, l.nodes.map((n) => [n.id, n.state])]), [
    [0, [['root', 'split']]], [1, [['root.1', 'paid'], ['root.1~search', 'paid']]]])
  const [payer, looker] = tree.layers[1].nodes
  assert.equal(payer.budget, 400_000)
  assert.deepEqual(payer.tools, ['pay'])
  assert.equal(payer.note, said('POST /replay/{seq}').first.order_id)
  assert.ok(looker.helper && !payer.helper)
  assert.equal(payer.blocks.length, 2)
  const sums = tally(tree)
  assert.deepEqual([sums.agents, sums.lookers, sums.paid, sums.waiting, sums.refused, sums.depth, sums.done],
    [3, 1, 1, 0, 0, 1, true])
})

test('held, refused and unfinished are three things', () => {
  const tree = build([event('a', 'escalated', { reason: 'ask' }), event('b', 'denied', { reason: 'no' }),
    event('c', 'paying'), event('d', 'bound_hit', { fault: true, reason: 'cycle' }),
    event('e', 'bound_hit', { fault: false, reason: 'below the floor' })])
  assert.deepEqual([...tree.nodes.values()].map((n) => n.state), ['waiting', 'refused', 'paying', 'refused', 'named'])
  const sums = tally(tree)
  assert.deepEqual([sums.waiting, sums.refused, sums.done], [1, 2, false])
  assert.deepEqual(sums.faults, ['cycle'], 'the ordinary end of splitting is not a fault')
})

test('a plan that was refused says what the second model said', () => {
  const node = only(event('a', 'bound_hit', { fault: true, reason: 'critic', critique: 'chairs are not laptops' }))
  assert.match(node.note, /chairs are not laptops/)
})

// --- what cannot be relied on ------------------------------------------------------

const ODD = [null, undefined, 7, 'text', [], {}, [[]], true, NaN, { length: 3 }, '__proto__']

test('odd values in any field never stop it, and never get drawn as something they are not', () => {
  const fields = ['description', 'budget_paise', 'tools', 'blocks', 'supplier', 'sourcing', 'reason', 'result',
    'helper', 'sources_for', 'children', 'allocated', 'token_bytes', 'expires', 'broker', 'fault', 'critique']
  for (const kind of ['spawned', 'granted', 'decomposed', 'searching', 'paying', 'settled', 'escalated', 'denied', 'bound_hit']) {
    for (const odd of ODD) {
      const detail = Object.fromEntries(fields.map((f) => [f, odd]))
      const node = only(event('a', kind, detail))
      assert.ok(Array.isArray(node.tools) && Array.isArray(node.blocks), `${kind} ${JSON.stringify(odd)}`)
      for (const one of [...node.tools, ...node.blocks, node.task, node.note]) assert.equal(typeof one, 'string')
      assert.ok(node.budget === null || Number.isFinite(node.budget))
    }
  }
})

test('odd events are left out, and the rest is drawn', () => {
  const odd = [null, 7, 'x', [], {}, { node_id: 7, kind: 'spawned' }, { node_id: '', kind: 'spawned' },
    { node_id: 'a' }, event('a', 'constructor'), event('a', 'settled', null), event('a', 'spawned', 'text')]
  const tree = build([...odd, event('root', 'spawned', { description: 'my run' })])
  assert.equal(tree.nodes.get('root').task, 'my run')
  assert.ok(!tree.nodes.has(7) && !tree.nodes.has(''))
})

test('a depth that is not one is worked out from above', () => {
  const tree = build([event('root', 'spawned'), ...[-1, 99, 1.5, '2', null, NaN].map((depth, i) => (
    event(`root.${i}`, 'spawned', {}, { depth, parent_id: 'root' })))])
  assert.deepEqual(tree.layers.map((l) => l.depth), [0, 1])
})

test('agents that name each other, or themselves, as their parent are still drawn', () => {
  const tree = build([event('a', 'spawned', {}, { parent_id: 'b', depth: 'x' }), event('b', 'spawned', {}, { parent_id: 'a', depth: 'x' }),
    event('c', 'spawned', {}, { parent_id: 'c', depth: 'x' })])
  assert.equal(tree.layers.flatMap((l) => l.nodes).length, 3)
  assert.ok(tally(tree).widest <= 3)
})

test('an agent named like something every object has is only an agent', () => {
  const tree = build([event('__proto__', 'spawned', { description: 'x' }), event('constructor', 'settled')])
  assert.equal(tree.nodes.size, 2)
})

test('the last of a run is enough to draw the last of it', () => {
  // The gateway remembers 512 events, and a wide run has more.
  const tree = build([event('root.3.1', 'settled', { result: 'order_1' }, { parent_id: 'root.3', depth: 2 })])
  assert.deepEqual(tree.layers.map((l) => [l.depth, l.nodes.length]), [[2, 1]])
  assert.equal(tree.nodes.get('root.3.1').task, '')
})
