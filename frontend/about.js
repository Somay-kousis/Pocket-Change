// What the gateway says about itself. It is always on the screen: whether the books survive a
// restart, and whether anybody judges a payment, decide what the rest of the page is worth.

import { byId, trouble } from './desk.js'
import { el, fill } from './elements.js'
import * as gateway from './gateway.js'
import { startAgain, stopEverything } from './stopping.js'

const RAILS = new Map([
  ['fake', 'Test mode: orders are simulated and no money moves.'],
  ['razorpay-test', 'Test mode: orders are made at Razorpay and no money moves.'],
])

/** Each thing it says, and whether it is one to worry about. */
function said({ books = {}, capabilities = {} }) {
  const { store, survives_restart: kept, key } = books
  return [
    [RAILS.get(capabilities.rail) ?? `It does not say that it is in test mode. Rail: ${capabilities.rail ?? 'not known'}.`,
      !RAILS.has(capabilities.rail)],
    store ? [`Books: ${store}. ${kept ? 'They survive a restart.' : 'A restart forgets what was spent.'}`, !kept]
      : ['It does not say where its books are.', true],
    key === 'kept' ? ['Root key: kept.', false]
      : [`Root key: ${key ?? 'not known'}. Every mandate ends with it.`, true],
    capabilities.degraded && [`Running without some of its parts: ${capabilities.degraded}`, true],
  ].filter(Boolean)
}

/** `onStatus` is told what it said, for the parts that depend on it. */
export function about(desk, onStatus) {
  const banner = byId('stopped')
  const stop = byId('stop-everything')
  let drawn = ''

  /** Drawn only when something changed, or a switch would close while somebody is reading it. */
  function switches(frozen) {
    const now = `${frozen} ${desk.signedIn}`
    if (now === drawn) return
    drawn = now
    const held = [banner, stop].some((box) => box.contains(document.activeElement))
    banner.hidden = !frozen
    fill(banner, frozen && [
      el('p', {}, el('b', {}, 'Everything is stopped.'), ' Nothing is paid, handed on or approved on this gateway.'),
      desk.signedIn && startAgain(desk)])
    stop.hidden = frozen || !desk.signedIn
    fill(stop, !stop.hidden && stopEverything(desk))
    if (held) (frozen ? banner : stop).querySelector('summary')?.focus()
  }

  const load = desk.reader(gateway.health, (status) => {
    trouble(byId('no-gateway'))
    const facts = said(status)
    fill(byId('about'), el('ul', {}, facts.map(([words, bad]) => el('li', { class: bad && 'bad' }, words))))
    switches(Boolean(status.frozen))
    onStatus(status)
  }, (problem) => trouble(byId('no-gateway'), 'The gateway does not say how it is', problem), { always: true })

  return { load }
}
