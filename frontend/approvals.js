// The queue: one card for each question that waits on a person.
//
// A card is never taken away or moved by itself. Somebody is reading it, or their finger is over
// a button. One that was answered elsewhere says so and stays where it is until it is cleared.

import { done, failed } from './answers.js'
import { budget, facts } from './card.js'
import { trouble } from './desk.js'
import { el, fill } from './elements.js'
import * as gateway from './gateway.js'
import { stopMandate } from './stopping.js'
import { left } from './words.js'

const GONE = 'It is no longer waiting. Somebody answered it, its authority was stopped, or its '
  + 'time ran out. The trail says which.'

/** `desk` is what the parts of the console share: see console.js. */
export function approvals(desk) {
  const view = document.getElementById('waiting')
  const list = view.querySelector('.cards')
  const cards = new Map()                    // approval id -> its card

  const load = desk.reader(gateway.approvals, ({ pending }) => {
    trouble(view)
    for (const item of pending) {
      if (cards.has(item.approval_id)) cards.get(item.approval_id).now(item)
      else add(item)
    }
    const waiting = new Set(pending.map((item) => item.approval_id))
    for (const [id, card] of cards) if (!waiting.has(id)) card.gone()
    desk.howMany(pending.length)
    view.querySelector('.nothing').hidden = cards.size > 0
  }, (problem) => {
    trouble(view, 'The queue could not be read', problem)
    desk.howMany('?')
  })

  function add(item) {
    const card = new Card(item, { desk, load, clear: () => {
      cards.delete(item.approval_id)
      card.element.remove()
      view.querySelector('.nothing').hidden = cards.size > 0
      view.querySelector('h2').focus()
    } })
    cards.set(item.approval_id, card)
    list.append(card.element)
  }

  return {
    load,
    tick: () => { for (const card of cards.values()) card.tick() },
    /** Somebody signed in or out, and the buttons are not the same for both. */
    draw: () => { for (const card of cards.values()) card.draw() },
  }
}

class Card {
  constructor(item, { desk, load, clear }) {
    Object.assign(this, { item, desk, load, clear, state: 'open', waiting: true })
    this.facts = el('div')
    this.note = el('input', {
      name: 'note', maxlength: 500, autocomplete: 'off', id: `note-${item.approval_id}` })
    this.said = el('p', { class: 'became', role: 'status', tabindex: -1 })
    this.acts = el('div', { class: 'acts' })
    this.stop = el('div', {}, item.kind !== 'policy' && stopMandate(desk, item.mandate_id))
    this.noted = el('p', {},
      el('label', { for: this.note.id }, 'Note for the trail (optional)'), this.note)
    this.element = el('article', { class: 'card' },
      this.facts, this.noted, this.said, this.acts, this.stop)
    this.read(item)
    this.draw()
  }

  read(item) {
    this.item = item
    fill(this.facts, facts(item))
    this.tick()
  }

  /** What the gateway has waiting under this id, as of now. */
  now(item) {
    this.waiting = true
    if (item.digest === this.item.digest) {
      // The same question. The digest does not cover what the mandate has spent, and that moves
      // when another payment under it is paid. Only that line is drawn, so that nothing else
      // moves under somebody who is reading.
      this.item = item
      const line = this.facts.querySelector('.budget')
      if (line) fill(line, budget(item))
      return
    }
    this.read(item)
    this.changed = true
    if (this.state === 'open') this.say('It changed while it was on your screen. Read it again.')
  }

  gone() {
    this.waiting = false
    if (this.state === 'open') this.become('closed', GONE)
  }

  tick() {
    const time = this.facts.querySelector('.left')
    const rest = left(time.dataset.until, gateway.now())
    if (time.textContent !== rest) time.textContent = rest || 'none'
    if (!rest && this.state === 'open' && this.waiting && !this.late) {
      this.late = true                         // once is enough: the gateway is what ends it
      this.load()
    }
  }

  async answer(decision) {
    const { item, note } = this
    this.become('sending', 'Sending your answer.')
    this.said.focus()
    this.changed = false
    const { then, say } = await gateway
      .decide(item.approval_id, { decision, digest: item.digest, note: note.value.trim() })
      .then((body) => done(item, decision, body), (problem) => failed(item, decision, problem))
    this.become(then, say)
    const read = await this.load()
    if (then === 'open' && read) this.say(`${say} ${this.stands()}`)
    this.desk.look()
  }

  stands() {
    if (!this.waiting) return 'It is no longer waiting.'
    if (this.changed) return 'It changed in the meantime. Read it again before you answer.'
    return 'It is still waiting.'
  }

  /** After an answer that got lost. What the queue says now is the only thing to go by. */
  async lookAgain() {
    if (!await this.load()) return
    if (this.waiting) this.become('open', 'It is still waiting, so no answer was taken.')
    else this.become('closed', `${GONE} A payment that went through is there with its order.`)
    this.desk.look()
  }

  become(state, say) {
    this.state = state
    this.say(say)
    this.draw()
  }

  say(words) { fill(this.said, words) }

  draw() {
    const { state, desk } = this
    const button = (name, kind, act) => el('button', {
      type: 'button', class: kind, onclick: act, disabled: state === 'sending' }, name)
    this.note.disabled = state !== 'open'
    this.noted.hidden = !desk.signedIn || state === 'closed' || state === 'unknown'
    this.stop.hidden = !desk.signedIn
    fill(this.acts,
      state === 'closed' ? button('Clear', 'quiet', this.clear)
        : state === 'unknown' ? button('Look again', 'quiet', () => this.lookAgain())
          : !desk.signedIn ? button('Sign in to answer', 'go', () => desk.signIn())
            : [button('Approve', 'go', () => this.answer('approve')),
              button('Refuse', 'no', () => this.answer('deny'))])
  }
}
