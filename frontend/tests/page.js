// A page in jsdom and a gateway that answers from a table, for the tests next to this file.
//
// `answers` maps 'GET /audit' to what the gateway would send: a value, a Response, or a
// function of the request that returns either. What is not in the table is a 404, as it is there.
// Nothing here opens a connection.

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { afterEach, mock } from 'node:test'
import { JSDOM } from 'jsdom'

const WHAT_MODULES_USE = ['window', 'document', 'location', 'localStorage', 'sessionStorage',
  'Node', 'Event', 'KeyboardEvent', 'CustomEvent', 'HTMLElement']

export function open(name, answers = {}, { kept = {}, hash = '' } = {}) {
  const html = readFileSync(new URL(`../${name}`, import.meta.url), 'utf8')
  const dom = new JSDOM(html, { url: `http://localhost:8080/${name}${hash}` })
  for (const [key, value] of Object.entries(kept)) dom.window.localStorage.setItem(key, value)
  for (const key of WHAT_MODULES_USE) define(key, dom.window[key])

  const sent = []
  define('fetch', async (path, init = {}) => {
    const request = {
      method: init.method ?? 'GET', path, headers: new Headers(init.headers),
      body: init.body === undefined ? undefined : JSON.parse(init.body),
      query: new URLSearchParams(path.split('?')[1] ?? ''), signal: init.signal,
    }
    sent.push(request)
    let answer = answers[`${request.method} ${path.split('?')[0]}`]
    if (typeof answer === 'function') answer = await answer(request)
    if (answer === undefined) answer = problem(404, 'Not Found')
    return answer instanceof Response ? answer.clone() : Response.json(answer)
  })

  const streams = []
  define('EventSource', class {
    constructor(path) {
      Object.assign(this, { path, readyState: 1, listeners: {} })
      streams.push(this)
    }
    addEventListener(kind, act) { (this.listeners[kind] ??= []).push(act) }
    close() { this.readyState = 2 }
    say(kind, data) {
      for (const act of this.listeners[kind] ?? []) act({ data: JSON.stringify(data) })
    }
    fail(readyState) {
      this.readyState = readyState
      for (const act of this.listeners.error ?? []) act({})
    }
  })

  const all = (where) => [...dom.window.document.querySelectorAll(where)]
  return {
    dom, sent, streams, answers, all,
    one: (where) => dom.window.document.querySelector(where),
    text: (where) => all(where).map((e) => words(e)).join('\n'),
    asked: (route) => sent.filter((r) => `${r.method} ${r.path.split('?')[0]}` === route),
    press: async (what) => {
      (typeof what === 'string' ? all(what)[0] : what).click()
      await settle()
    },
    shown: (where) => all(where).some((e) => !e.closest('[hidden]')),
  }
}

function define(name, value) {
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true })
}

/** What somebody reads there: no runs of spaces, and nothing that is hidden. */
export function words(element) {
  if (element.closest('[hidden]')) return ''
  const copy = element.cloneNode(true)
  for (const hidden of copy.querySelectorAll('[hidden]')) hidden.remove()
  return copy.textContent.replace(/\s+/g, ' ').trim()
}

/** Each of these is in there, and when one is not, which. */
export function has(text, ...parts) {
  for (const part of parts) assert.ok(text.includes(part), `"${part}" is missing from: ${text}`)
}

/** An answer that is not a yes, shaped the way FastAPI shapes it. */
export const problem = (status, detail) => Response.json({ detail }, { status })
export const noBooks = problem(503, { denied: 'the gateway cannot reach its own records' })
/** What `fetch` does when nobody is at the other end. */
export const noLine = () => { throw new TypeError('Failed to fetch') }

export const stranger = { signed_in: false, needed: true }
export const visitor = { signed_in: false, needed: false }      // of a public demo
export const operator = { signed_in: true, needed: true }

/** Let everything that is waiting on an answer go on. */
export const settle = async (turns = 12) => {
  for (let i = 0; i < turns; i += 1) await new Promise((next) => setImmediate(next))
}

// A console reads the gateway every few seconds for as long as it is open, and a test that leaves
// one open never ends.
const consoles = []

/** Start the page that is open, and stop it when the test is over. */
export async function begin(start) {
  const running = await start()
  consoles.push(running)
  await settle()
  return running
}

afterEach(() => {
  for (const running of consoles.splice(0)) running.stop()
  mock.timers.reset()
})

/** An answer that comes when the test says so. */
export function later() {
  let give, fail
  const answer = new Promise((yes, no) => { give = yes; fail = no })
  return { answer, give, fail }
}

// --- what the real gateway said --------------------------------------------------
//
// answers.json is a recording. tests/test_console.py makes it, and fails when the gateway stops
// answering this way.

const RECORDED = JSON.parse(readFileSync(new URL('./answers.json', import.meta.url), 'utf8'))

/** One recorded answer, as an object of the test's own. */
export const said = (name) => structuredClone(RECORDED[name].body)
export const answered = (name) => Response.json(said(name), { status: RECORDED[name].status })

const soon = (minutes) => new Date(Date.now() + minutes * 60_000).toISOString()

/** A question waiting on a person, as the gateway describes it, asked just now. */
export const question = (changes = {}) => ({
  ...said('GET /approvals').pending.find((p) => p.kind === (changes.kind ?? 'payment'))
    ?? said('GET /approvals').pending[0], expires_at: soon(13.9), ...changes })

/** A gateway on which somebody is signed in and nothing is going on. */
export const quiet = (changes = {}) => ({
  'GET /session': operator,
  'GET /status': said('GET /status'),
  'GET /approvals': { pending: [] },
  'GET /unsettled': { unsettled: [] },
  'GET /audit': { intact: true, head: '', count: 0, older: null, entries: [] },
  'GET /counterparties': { counterparties: [], count: 0 },
  'GET /agents': { departments: [], agents: [] },
  'GET /standing': { orders: [] },
  ...changes,
})
