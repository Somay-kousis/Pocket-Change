// The way in: one sentence, and then only the questions that are still open.
//
// Nothing is signed here. What comes out is a proposal, and it becomes a mandate when somebody
// presses start. A budget that was in the sentence comes back as a suggestion, never as an
// answer: text that could set its own limit would not have one.

import { byId } from './desk.js'
import { el, fill, once } from './elements.js'
import * as gateway from './gateway.js'
import { count, money } from './words.js'

const FROM = {
  catalogue: () => 'our own catalogue, without a web search',
  specific: (supplier) => `${supplier}, and nobody else`,
  best: () => 'anywhere. An agent without a budget searches the web, and what it finds is only recorded',
}

/** `started` is given the answer to POST /runs and what was proposed. */
export function intake(desk, started) {
  const form = byId('ask'), box = byId('intake')
  const task = form.elements.task
  let text = '', answers = {}

  const read = desk.reader(
    () => gateway.readRequest(text, answers, { monitor: byId('judge').checked }), draw,
    (problem) => fill(box, el('p', { class: 'trouble', role: 'alert' }, `That could not be read: ${problem.message}.`)))

  function ask() {
    box.hidden = false
    fill(box, el('p', { role: 'status' }, 'Reading it.'))
    read()
  }

  function answer(id, value) {
    answers = { ...answers, [id]: value }
    ask()
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault()
    text = task.value.trim()
    answers = {}
    if (text) ask()
  })
  form.addEventListener('click', (event) => {
    if (!event.target.closest('.samples button')) return
    task.value = event.target.textContent
    task.focus()
  })

  function draw({ understood = {}, questions = [], notes = [], proposal, ...rest }) {
    const items = (understood.items ?? []).map((item) => [item.quantity, item.name].filter(Boolean).join(' '))
    fill(box,
      el('p', {}, 'Understood as: ', el('q', {}, understood.goal || text), items.length > 0 && ` (${items.join(', ')})`),
      understood.extracted_by === 'model' && el('p', { class: 'small' }, 'A model read that, and it can be wrong.'),
      notes.map((note) => el('p', { class: 'small' }, note)),
      proposal ? ready(proposal, rest) : questions.map(question))
    box.querySelector('input, button')?.focus()
  }

  function question(q) {
    const again = Object.hasOwn(answers, q.id) && el('p', { class: 'bad' }, 'That answer could not be used. Write it another way.')
    const why = el('p', { class: 'small' }, q.why)
    if (q.kind === 'choice') {
      return el('fieldset', { class: 'question' }, el('legend', {}, q.ask), why, again, q.options.map((option) => (
        el('button', { type: 'button', class: 'choice', onclick: () => answer(q.id, option.value) },
          el('b', {}, option.label), ' ', el('span', { class: 'small' }, option.note)))))
    }
    // Sent as it was typed. Taking out what is not a digit made 1500.50 into 1,50,050.
    const field = el('input', { id: `answer-${q.id}`, required: true, autocomplete: 'off', maxlength: 200,
      value: answers[q.id] ?? q.suggestion })
    return el('form', { class: 'question', method: 'post', onsubmit: (event) => {
      event.preventDefault()
      if (field.value.trim()) answer(q.id, field.value.trim())
    } },
    el('label', { for: field.id }, q.ask), why, again,
    q.kind === 'money' && el('p', { class: 'small' }, 'In rupees: 50000, 1500.50 or 2 lakh.'),
    el('div', { class: 'acts' }, field, el('button', { type: 'submit' }, q.confirming ? 'Yes, that is the ceiling' : 'Answer')))
  }

  function ready(proposal, { expected_model_calls: calls, model_calls_exact: exact }) {
    const said = el('p', { role: 'status', tabindex: -1 })
    const go = el('button', { type: 'button', class: 'go' }, 'Sign it and start')
    go.addEventListener('click', once(go, async () => {
      fill(said, 'Signing it.')
      try {
        const run = await gateway.startRun(proposal)
        form.reset()
        box.hidden = true
        fill(box)
        started(run, proposal)
      } catch (problem) {
        if (problem.unknown) {
          said.focus()
          go.disabled = true
        }
        fill(said, problem.unknown
          ? `Nobody knows whether it was started (${problem.message}). Look for its mandate in the trail before you start it again.`
          : `Not started: ${problem.message}.`)
      }
    }))
    const fact = (name, value) => [el('dt', {}, name), el('dd', {}, value)]
    return el('div', { class: 'question' },
      el('dl', { class: 'facts' },
        fact('Task', proposal.task),
        fact('Ceiling', `${money(proposal.budget_paise)}, signed into the token. Nobody below can raise it.`),
        fact('Stops splitting below', money(proposal.floor_paise)),
        fact('Buys from', FROM[proposal.sourcing]?.(proposal.supplier) ?? proposal.sourcing ?? 'not stated'),
        fact('Monitor', proposal.monitor ? 'judges every payment' : 'off'),
        Number.isFinite(calls) && fact('Model calls', `${exact ? '' : 'at least '}${count(calls, 'call')}`)),
      el('div', { class: 'acts' }, go, el('button', { type: 'button', class: 'quiet', onclick: () => {
        box.hidden = true
        task.focus()
      } }, 'Start over')),
      said)
  }

  return {
    /** Whether there is a monitor to judge anything. Offering one that is not there would be a lie. */
    can({ monitor }) {
      const judge = byId('judge'), none = !monitor || monitor === 'unconfigured'
      if (none) judge.checked = false
      else if (judge.disabled) judge.checked = true
      judge.disabled = none
      byId('no-judge').hidden = !none
    },
  }
}
