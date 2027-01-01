// The gateway, as these pages see it. Every request goes out from here, and every refusal comes
// back as a sentence.

// Public, and no secret: it ships inside the page of a public demo and only slows strangers
// down. A gateway that asks for one and serves a page built without it can have it set by hand,
// as pc.token in this browser's storage.
const demoToken = () => stored('pc.token') || import.meta.env?.VITE_DEMO_TOKEN || ''

function stored(name) {
  try { return localStorage.getItem(name) } catch { return null }
}

/** The operator's credential used to be kept in this browser, and the address of the gateway
 * could be changed here. Neither is true any more, and what was left behind goes. */
export function forgetOldSettings() {
  for (const name of ['pc.operator', 'pc.gateway']) {
    try { localStorage.removeItem(name) } catch { /* nothing is kept here at all */ }
  }
}

/** Something was asked and the answer is not a yes. `status` is 0 when there was no answer, and
 * `said` is what the gateway gave as its reason, or '' if it gave none. */
export class Problem extends Error {
  constructor(message, { status = 0, said = '' } = {}) {
    super(message)
    Object.assign(this, { status, said })
  }

  /** May it have been done all the same? No answer is not a no. Neither is an error without a
   * reason: that was not our gateway refusing but something in between giving up, or the gateway
   * falling over, and either can happen after the rail was asked. */
  get unknown() {
    return !this.status || this.status === 504 || (this.status >= 500 && !this.said)
  }

  /** In words, as in `problem.says('it was started', 'Not started')`. */
  says(itWasDone, not) {
    return this.unknown ? `Nobody knows whether ${itWasDone} (${this.message}).`
      : `${not}: ${this.message}.`
  }
}

/** The reason in a refusal. The gateway has four ways to send one. */
function reasonIn(body) {
  const detail = body?.detail
  for (const words of [detail?.denied, detail?.reason, detail]) {
    if (typeof words === 'string' && words) return words
  }
  if (!Array.isArray(detail)) return ''
  return detail.filter((fault) => typeof fault?.msg === 'string')
    .map((fault) => `${fault.loc?.at?.(-1) ?? 'request'}: ${fault.msg}`).join('; ')
}

let signedOut = () => {}
/** What to do when the gateway no longer knows who this is. */
export const onSignedOut = (act) => { signedOut = act }

// A deadline is counted on the gateway's clock, and a laptop can be minutes off it.
let behind = 0
export const now = () => Date.now() + behind

const SECOND = 1_000
const READING = 15 * SECOND
const DECIDING = 45 * SECOND         // the rail may take its time, and then our own books

async function json(path, { method = 'GET', body, headers = {}, wait = READING } = {}) {
  const changes = method !== 'GET'
  const asking = new AbortController()
  let timer
  const tooLong = new Promise((_, give) => {
    timer = setTimeout(() => {
      give(new Problem(`no answer in ${wait / SECOND} seconds`))
      asking.abort()
    }, wait)
  })
  const answer = fetch(path, {
    method, signal: asking.signal, body: body && JSON.stringify(body),
    headers: {
      ...(body && { 'Content-Type': 'application/json' }),
      // A browser sends the cookie whoever caused the request. Another site cannot add this.
      ...(changes && { 'X-Console': '1' }),
      ...(changes && demoToken() && { 'X-Demo-Token': demoToken() }),
      ...headers,
    },
  }).then(read, () => { throw new Problem('the gateway could not be reached') })
  try {
    return await Promise.race([answer, tooLong])
  } catch (problem) {
    if (problem.status === 401 && path !== '/session') signedOut(problem)
    throw problem
  } finally {
    clearTimeout(timer)
  }
}

async function read(response) {
  const clock = Date.parse(response.headers.get('date') ?? '')
  if (clock) behind = clock - Date.now()
  let body
  try {
    body = JSON.parse(await response.text(), asItWasSent)
  } catch {
    if (response.ok) throw new Problem('the answer could not be read')
  }
  if (response.ok) return body
  const said = reasonIn(body)
  throw new Problem(said || `the gateway answered ${response.status} and did not say why`,
    { status: response.status, said })
}

/** An account number of eighteen digits, kept as its digits. As a JavaScript number the last of
 * them would change, and a person would approve something else than they read. */
const asItWasSent = (_, value, about) => (
  Number.isInteger(value) && !Number.isSafeInteger(value) ? about?.source ?? value : value)

const change = (path, body, more) => json(path, { method: 'POST', body, ...more })
const part = encodeURIComponent

// --- who is here -----------------------------------------------------------------

export const health = () => json('/status')
export const facts = () => json('/facts')
export const session = () => json('/session')
/** Sends the credential once. What comes back is a cookie that no script can read. */
export async function signIn(credential) {
  // A header cannot hold it, and the browser would call that a broken connection.
  if (/[^ -~]/.test(credential)) {
    throw new Problem('a credential is made of plain letters, digits and signs')
  }
  return change('/session', undefined, { headers: { 'X-Operator-Token': credential } })
}
export const signOut = () => json('/session', { method: 'DELETE' })

// --- a person's decisions --------------------------------------------------------

export const approvals = () => json('/approvals')
export const decide = (id, answer) => change(`/approvals/${part(id)}`, answer, { wait: DECIDING })
export const freeze = (reason) => change('/freeze', { reason })
export const thaw = () => json('/freeze', { method: 'DELETE' })
export const stop = (mandateId, reason) => change('/revoke', { mandate_id: mandateId, reason })
export const unsettled = () => json('/unsettled')
export const askTheRail = () => change('/unsettled', undefined, { wait: DECIDING })

// --- the books -------------------------------------------------------------------

export function audit(which = {}) {
  const asked = Object.entries(which).filter(([, value]) => value != null)
  return json(`/audit?${new URLSearchParams(asked)}`)
}
export const verifyChain = () => json('/audit/verify')
export const mandate = (id) => json(`/mandates/${part(id)}`)
export const counterparties = () => json('/counterparties')
export const agents = () => json('/agents')
// The ones nobody has approved are the ones worth looking at.
export const standing = () => json('/standing?include_pending=true')

// --- runs ------------------------------------------------------------------------

// Reading a request waits on a model.
export const readRequest = (text, answers = {}, options = {}) =>
  change('/intake', { text, answers, ...options }, { wait: DECIDING })
// The proposal goes back exactly as it came. Put together again here, a field could stop
// matching what was confirmed on the screen.
export const startRun = (proposal) => change('/runs', proposal)
export const replay = (auditSeq) =>
  change(`/replay/${part(auditSeq)}`, undefined, { wait: DECIDING })

const KINDS = ['spawned', 'granted', 'decomposed', 'searching', 'paying', 'allowed', 'denied',
  'escalated', 'settled', 'bound_hit']

/** What runs report while they go, from the start of what the gateway still remembers.
 *
 * `onState` hears 'live', 'reconnecting' while the browser tries again by itself, or 'lost'
 * when it has given up. Returns what ends it.
 */
export function stream(onEvent, onState) {
  const source = new EventSource('/stream?replay=true')
  for (const kind of KINDS) {
    source.addEventListener(kind, (message) => {
      try { onEvent(JSON.parse(message.data)) } catch { /* one bad line is not the end of it */ }
    })
  }
  source.addEventListener('open', () => onState('live'))
  source.addEventListener('error', () => onState(source.readyState === 2 ? 'lost' : 'reconnecting'))
  return () => source.close()
}
