// Signing in. The credential is typed, sent once and forgotten. What the browser keeps is a cookie
// that no script can read, this one included.

import { byId, trouble } from './desk.js'
import { once } from './elements.js'
import * as gateway from './gateway.js'

/** `entered` is called once the gateway knows who this is. */
export function signIn(entered) {
  const form = byId('sign-in')
  const field = form.elements.credential
  const send = form.querySelector('[type=submit]')

  form.addEventListener('submit', once(send, async () => {
    const sending = gateway.signIn(field.value.trim())
    field.value = ''
    try {
      await sending
      trouble(form)
      form.hidden = true
      await entered()
    } catch (problem) {
      trouble(form, 'Not signed in', problem)
      field.focus()
    }
  }))
  byId('not-now').addEventListener('click', () => { form.hidden = true })

  return {
    /** `why` is the refusal that brought it up, if there was one. It is also shown again every
     * few seconds with nothing new to say, and then what it says stays. */
    show({ why, canWait } = {}) {
      if (why || form.hidden) trouble(form, why && 'Sign in again', why)
      byId('not-now').hidden = !canWait
      if (!form.hidden) return
      form.hidden = false
      field.value = ''
      field.focus()
    },
    hide() { form.hidden = true },
  }
}
