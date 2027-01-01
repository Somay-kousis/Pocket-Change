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
  const { rail = 'not known' } = capabilities
  return [
    RAILS.has(rail) ? [RAILS.get(rail), false]
      : [`It does not say that it is in test mode. Rail: ${rail}.`, true],
    !store ? ['It does not say where its books are.', true]
      : kept ? [`Books: ${store}. They survive a restart.`, false]
        : [`Books: ${store}. A restart forgets what was spent.`, true],
    key === 'kept' ? ['Root key: kept.', false]
      : [`Root key: ${key ?? 'not known'}. Every mandate ends with it.`, true],
    capabilities.notify === false
      && ['No message is sent when a payment waits for a person. It shows here only.', false],
    capabilities.notify === true
      && ['A message is sent when a payment waits for a person.', false],
    capabilities.degraded
      && [`Running without some of its parts: ${capabilities.degraded}`, true],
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
      el('p', {}, el('b', {}, 'Everything is stopped.'),
        ' Nothing is paid, handed on or approved on this gateway.'),
      desk.signedIn && startAgain(desk)])
    stop.hidden = frozen || !desk.signedIn
    fill(stop, !stop.hidden && stopEverything(desk))
    if (held) (frozen ? banner : stop).querySelector('summary')?.focus()
  }

  const silent = (problem) =>
    trouble(byId('no-gateway'), 'The gateway does not say how it is', problem)
  const load = desk.reader(gateway.health, (status) => {
    trouble(byId('no-gateway'))
    fill(byId('about'), el('ul', {}, said(status).map(([words, bad]) => (
      el('li', { class: bad && 'bad' }, words)))))
    switches(Boolean(status.frozen))
    onStatus(status)
  }, silent, { always: true })

  return { load }
}
