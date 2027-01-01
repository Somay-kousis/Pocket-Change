// What became of a decision, in words, and what may be done next.
//
//   closed   it is over
//   open     nothing was decided, so it can be answered again
//   unknown  it may have been done. Pressing again is the one thing not to do

import { money } from './words.js'

/** The gateway took the answer. */
export function done(item, decision, body) {
  const approved = decision === 'approve'
  if (item.kind === 'policy') {
    return closed(approved ? 'Approved. This policy may buy from now on.'
      : 'Refused. This policy stays off.')
  }
  if (!approved) {
    return closed('Refused. The budget is back, and this payment is not asked about again under '
      + 'its mandate.'
      + `${body.mandate_stopped ? ' It was one refusal too many: the mandate is stopped.' : ''}`)
  }
  const { order_id: order, payee, amount_paise: amount, remaining_paise: rest } = body
  return closed(`Approved. Order ${order || 'without a number'}: ${money(amount)} to `
    + `${payee || 'nobody in particular'}.`
    + `${Number.isFinite(rest) ? ` ${money(rest)} is left on the mandate.` : ''}`)
}

/** It said anything else, or nothing. */
export function failed(item, decision, problem) {
  if (problem.status === 401) {
    return open('Nothing was decided, because you were signed out. Answer it again.')
  }
  if (problem.unknown) {
    const policy = item.kind === 'policy'
    const what = policy ? 'your answer was taken'
      : decision === 'approve' ? 'this was paid' : 'your refusal was taken'
    return { then: 'unknown', say: `${problem.says(what)}`
      + `${policy ? '' : ' The budget stays held until that is known.'} Do not press again.` }
  }
  // The rail itself said no, so the question is used up and nothing was charged.
  if (problem.status === 502) return closed(problem.says('', 'Not paid, and the budget is back'))
  return open(problem.says('', 'Not done'))
}

const closed = (say) => ({ then: 'closed', say })
const open = (say) => ({ then: 'open', say })
