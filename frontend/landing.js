// What moves on the front page: its numbers, and the trail beside them.

import { el, fill } from './elements.js'
import * as gateway from './gateway.js'
import recording from './recording.json' with { type: 'json' }
import { count, money } from './words.js'

const byId = (id) => document.getElementById(id)
const EVERY = 10_000
const LINES = 14

/** Returns what stops it. */
export function start() {
  gateway.forgetOldSettings()
  let timer

  async function figures() {
    const nothing = () => null
    const [facts, status] = await Promise.all([
      gateway.facts().catch(nothing), gateway.health().catch(nothing)])
    numbers(facts ?? {})
    fill(byId('now'), status ? now(status, facts?.live ?? {})
      : 'No gateway answers from here. These are the figures from when this page was built.')
  }

  /** The trail is for whoever runs the gateway, and on a public demo for everybody. Anybody else
   * would be refused, and every refusal is one more line in it. */
  async function live() {
    try {
      const { signed_in: signedIn, needed } = await gateway.session()
      const { entries } = signedIn || !needed ? await gateway.audit({ limit: LINES })
        : { entries: [] }
      if (!entries.length) {
        recorded()
        return
      }
      draw(entries, 'Live', 'From this gateway, as it is written.')
      timer = setTimeout(live, EVERY)
    } catch {
      recorded()
    }
  }

  figures()
  live()
  return () => clearTimeout(timer)
}

function recorded() {
  const day = new Date(recording.entries[0].at)
    .toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' })
  draw(recording.entries, 'Recorded', 'One mandate from its signature to its end, recorded on '
    + `${day}. Orders were simulated.`)
}

const LOOKS = new Map([
  ['allowed', 'yes'], ['denied', 'no'], ['escalated', 'ask'], ['unsettled', 'ask']])

function draw(entries, is, from) {
  fill(byId('trace-is'), is)
  fill(byId('trace-from'), from)
  fill(byId('trace'), entries.map((e) => el('li', {},
    el('time', {}, String(e.at).slice(11, 19)), ' ',
    el('span', { class: 'tool' }, e.tool), ' ',
    el('b', { class: LOOKS.get(e.decision) }, e.decision), ' ',
    el('span', { class: 'sum' }, e.amount_paise ? money(e.amount_paise) : ''), ' ',
    el('span', { class: 'why' }, e.reason,
      e.detail?.payee && [' (', el('bdi', {}, e.detail.payee), ')']))))
}

function numbers({ bounds, sok }) {
  if (Number.isInteger(bounds)) fill(byId('stat-bounds'), bounds)
  const { defended, partly, open, not_applicable: none, total } = sok ?? {}
  if ([defended, partly, open, none, total].every(Number.isInteger)) {
    fill(byId('stat-sok'), total)
    fill(byId('sok-says'), `known attacks: ${defended} defended, ${partly} partly, ${open} open, `
      + `${none} not applicable`)
  } else if (Number.isInteger(defended) && Number.isInteger(total)) {
    fill(byId('stat-sok'), `${defended}/${total}`)
    fill(byId('sok-says'), 'known attacks defended')
  }
}

function now({ frozen, books, capabilities }, { payments, refused, held }) {
  const monitor = capabilities?.monitor
  return ['This gateway: ', [
    frozen && 'everything is stopped',
    capabilities?.rail === 'razorpay-test' ? 'Razorpay test orders' : 'simulated orders',
    !monitor || monitor === 'unconfigured' ? 'no monitor' : 'a monitor',
    books?.store && `books in ${books.store}`,
    Number.isInteger(payments)
      && `${count(payments, 'order')}, ${refused} refused, ${held} held for a person`,
  ].filter(Boolean).join(', '), '.']
}
