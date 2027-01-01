// The console: who is here, which view is open, and when it is read again.

import { about } from './about.js'
import { approvals } from './approvals.js'
import { byId, desk as shared, trouble } from './desk.js'
import * as gateway from './gateway.js'
import { agents, policies, suppliers } from './lists.js'
import { runs } from './runs.js'
import { signIn } from './signin.js'
import { unfinished } from './stopping.js'
import { trail } from './trail.js'

const EVERY = 10_000
const HIDDEN = 6                         // behind another tab it is every sixth time
const VIEWS = { waiting: approvals, run: runs, trail, suppliers, agents, policies, unfinished }

export async function start() {
  gateway.forgetOldSettings()
  const desk = shared()
  const asItCame = byId('console').cloneNode(true)
  let parts, view

  /** Every part on an empty page. What a part remembers lives in it, so this forgets it all. */
  function build() {
    parts?.run.stop()
    byId('console').replaceWith(asItCame.cloneNode(true))
    parts = Object.fromEntries(Object.entries(VIEWS).map(([name, make]) => [name, make(desk)]))
    view = undefined
  }

  // --- who is here ---------------------------------------------------------------

  /** Ask who this is, and read what they may see. It is done again every few seconds and begins
   * with the one question that is never refused, because every refusal is written in the trail.
   *
   * Only the newest answer counts. One that was asked for before a sign-in and came after it used
   * to say that the session had ended. */
  let asked = 0
  async function enter() {
    const turn = asked += 1
    let who
    try {
      who = await gateway.session()
      if (turn !== asked) return
    } catch (problem) {
      if (turn !== asked) return
      trouble(byId('no-gateway'), 'No gateway', problem)
      return
    }
    trouble(byId('no-gateway'))
    const ended = desk.open
    admit(who.signed_in === true, who.needed === false)
    if (!desk.open) desk.signIn(ended && { message: 'the session has ended' })
    await desk.look()
    if (desk.open && !view) show(named() ?? (waiting ? 'waiting' : 'run'))
  }

  /** Reading is for the operator, or for everybody on a public demo. Deciding never is. */
  function admit(signedIn, everybody) {
    if (signedIn === desk.signedIn && everybody === desk.everybody) return
    Object.assign(desk, { signedIn, everybody, open: signedIn || everybody })
    byId('console').hidden = !desk.open
    byId('sign-out').hidden = !signedIn
    byId('to-sign-in').hidden = signedIn || !everybody
    if (desk.open) parts.run.watch()
    else {
      parts.run.stop()
      desk.howMany(0)                 // nothing reads the queue now, and an old number would stay
    }
    parts.waiting.draw()
  }

  const door = signIn(async () => {
    await enter()
    if (view) byId(view).querySelector('h2').focus()
  })
  desk.signIn = (why) => door.show({ why, canWait: desk.everybody })
  gateway.onSignedOut((why) => {
    admit(false, desk.everybody)
    desk.signIn(why)
  })
  byId('to-sign-in').addEventListener('click', () => desk.signIn())
  byId('sign-out').addEventListener('click', async () => {
    try {
      await gateway.signOut()
    } catch (problem) {
      trouble(byId('no-gateway'), 'You are still signed in', problem)
      return
    }
    build()
    desk.howMany(0)
    desk.open = false
    await enter()
  })

  // --- what is on the screen -----------------------------------------------------

  const status = about(desk, ({ capabilities }) => parts.run.can(capabilities ?? {}))
  let waiting = 0
  desk.howMany = (n) => {
    waiting = n
    byId('how-many').textContent = n || ''
    document.title = `${n ? `(${n}) ` : ''}Pocket Change console`
  }

  desk.look = async () => {
    const always = [parts.waiting, parts.unfinished, parts.run]
    const open = always.includes(parts[view]) || !view ? always : [...always, parts[view]]
    await Promise.all([status, ...(desk.open ? open : [])].map((part) => part.load()))
  }

  /** The view in the address, if it is one. */
  function named() {
    const name = location.hash.slice(1)
    return Object.hasOwn(VIEWS, name) ? name : undefined
  }

  function show(name) {
    view = name
    for (const other of Object.keys(VIEWS)) byId(other).hidden = other !== name
    for (const link of byId('views').querySelectorAll('a')) {
      if (link.hash === `#${name}`) link.setAttribute('aria-current', 'page')
      else link.removeAttribute('aria-current')
    }
    if (desk.open) parts[name].load()
  }

  const turned = () => {
    show(named() ?? 'run')
    byId(view).querySelector('h2').focus()
  }
  const back = () => { if (document.visibilityState === 'visible') enter() }

  // --- again and again -----------------------------------------------------------

  // Also while nobody is looking, or the number in the title would stand still just when it is
  // the only thing that says somebody is waiting. A question is open for fifteen minutes.
  let timer, passed = 0
  const again = () => {
    timer = setTimeout(async () => {
      passed += 1
      if (document.visibilityState !== 'hidden' || passed >= HIDDEN) {
        passed = 0
        await enter()
      }
      again()
    }, EVERY)
  }

  build()
  window.addEventListener('hashchange', turned)
  document.addEventListener('visibilitychange', back)
  const second = setInterval(() => parts.waiting.tick(), 1_000)
  again()
  await enter()

  return {
    look: desk.look,
    stop() {
      clearTimeout(timer)
      clearInterval(second)
      parts.run.stop()
      window.removeEventListener('hashchange', turned)
      document.removeEventListener('visibilitychange', back)
    },
  }
}
