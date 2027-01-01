// What became of a decision, in words, and what may be done next.
//
//   closed   it is over
//   open     nothing was decided, so it can be answered again
//   unknown  it may have been done. Pressing again is the one thing not to do

import { money } from './words.js'

/** The gateway said yes to being told. */
export function done(item, decision, body) {
  const approved = decision === 'approve'
  if (item.kind === 'policy') {
    return { then: 'closed', say: approved
      ? 'Approved. This policy may buy from now on.' : 'Refused. This policy stays off.' }
  }
  if (!approved) {
    return { then: 'closed', say: 'Refused. The budget is back, and this payment is not asked about again '
      + `under its mandate.${body.mandate_stopped ? ' It was one refusal too many: the whole mandate is stopped.' : ''}` }
  }
  const rest = Number.isFinite(body.remaining_paise) ? ` ${money(body.remaining_paise)} is left on the mandate.` : ''
  return { then: 'closed', say: `Approved. Order ${body.order_id || 'without a number'}: `
    + `${money(body.amount_paise)} to ${body.payee || 'nobody in particular'}.${rest}` }
}

/** It said anything else, or nothing. */
export function failed(item, decision, problem) {
  const { status, message } = problem
  if (status === 401) return { then: 'open', say: 'Nothing was decided, because you were signed out. Answer it again.' }
  if (problem.unknown) {
    const policy = item.kind === 'policy'
    const what = policy ? 'your answer was taken' : decision === 'approve' ? 'this was paid' : 'your refusal was taken'
    return { then: 'unknown', say: `Nobody knows yet whether ${what} (${message}).`
      + `${policy ? '' : ' The budget stays held until it is known.'} Do not press again.` }
  }
  if (status === 502) return { then: 'closed', say: `Not paid, and the budget is back: ${message}.` }
  return { then: 'open', say: `Not done: ${message}.` }
}
