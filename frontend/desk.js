// What the parts of the console share: whether anybody is signed in, and the one way to read
// something from the gateway and show it.

import { fill } from './elements.js'

export const byId = (id) => document.getElementById(id)

export function desk() {
  const shared = {
    open: false,                     // may this page ask for what only the operator may see?
    signedIn: false,
    signIn: () => {},                // bring the sign-in back
    look: async () => {},            // read everything that is on the screen again

    /** Returns what reads `ask` and hands the answer to `draw`. It resolves to whether it did.
     *
     * Only the newest question counts. Two can be out at once and the older one can be answered
     * last, which used to put back a card that had just been decided. And while nobody is signed
     * in nothing is asked at all: every refusal is an entry in the trail.
     */
    reader(ask, draw, fail, { always = false } = {}) {
      let asked = 0
      return async () => {
        if (!shared.open && !always) return false
        const turn = asked += 1
        const mine = () => turn === asked && (shared.open || always)
        try {
          const answer = await ask()
          if (!mine()) return false
          draw(answer)
          return true
        } catch (problem) {
          if (mine()) fail(problem)
          return false
        }
      }
    },
  }
  return shared
}

/** Say in `view` that something went wrong, or that it no longer does. What cannot be read must
 * never look like there is nothing to read. */
export function trouble(view, what, problem) {
  const line = view.matches('.trouble') ? view : view.querySelector('.trouble')
  line.hidden = !what
  const words = what ? `${what}: ${problem.message}.` : ''
  if (line.textContent !== words) fill(line, words)
}
