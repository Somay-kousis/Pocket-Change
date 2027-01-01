"""Should it happen? Asked after the rules have passed, with the budget held.

The rules say what a token allows. This is about the rest: does the payment match what
the person authorised, and is it one they wanted to see themselves? A model can answer
the first, and only ever with no or with a question. The second is a few comparisons.
"""

from __future__ import annotations

import contextvars
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi import HTTPException

from .. import counterparties, running, token
from ..audit import Decision
from ..ledger import Reservation
from ..monitor import Judgement, Situation, Verdict
from .books import counterparty_history, release
from .shapes import PayRequest
from .who import Caller, Deny


# Whether the semantic monitor runs for THIS call. A context variable rather
# than a request field on purpose: a field would let any external caller turn the
# monitor off, which is the one control an untrusted agent must never hold. Only
# _pay_internal sets it, only for the thread driving that run, and an HTTP
# request that arrives from outside never touches it - so the default is always
# "monitor runs".
# The verdict recorded when judgement was deliberately skipped. Not an "allow"
# the monitor issued - the audit entry says monitor_ran: false beside it.
ALLOW_UNJUDGED = Judgement(Verdict.ALLOW, "monitor not run for this payment", 0.0)

# And the one recorded when there was no monitor to run. Separate wording,
# because "you turned it off" and "there was never anything there" are different
# facts about a payment, and a reader of the trail is entitled to both.
ALLOW_UNCONFIGURED = Judgement(
    Verdict.ALLOW, "no monitor configured - nothing judged this payment", 0.0)
MONITOR_ON = contextvars.ContextVar("pocketchange_monitor_on", default=True)

# One token queued sixty-one questions in a check. People approve more and read
# less with every one they are asked, so the questions have to be few.
MAX_PENDING_PER_MANDATE = 5
MAX_PENDING = 50


def signed_purpose(chain: token.Chain) -> str:
    """What the person authorised, if it is still what they authorised.

    The words are kept beside the ledger and their hash is in the signed token.
    Words that do not match were changed or lost, and a monitor asked to compare
    a payment with the wrong purpose gives a confident answer to another question.
    """
    words = running.state.intents.get(chain.root.id, "")
    if chain.purpose is not None and token.purpose_hash(words) != chain.purpose:
        raise NoPurpose("the purpose this was signed for is missing or was changed")
    return words or "unknown"


def person_wanted(chain: token.Chain, amount_paise: int) -> bool:
    """Does the mandate ask for a person at this amount?

    Without this, only a language model could ever send a payment to a person,
    and with no model configured nothing was ever seen by anyone. The limit is in
    the signed root, so nothing appended later can raise it. It is counted since
    the last payment a person approved, because a limit on each payment is passed
    by sending two halves.
    """
    limit = chain.approve_above_paise or limit_from("POCKETCHANGE_APPROVE_ABOVE_PAISE")
    if not limit:
        return False
    wanted = False

    def count(row: dict[str, Any] | None) -> dict[str, Any]:
        nonlocal wanted
        so_far = row["paise"] if row else 0
        wanted = so_far + amount_paise >= limit
        return {"paise": so_far if wanted else so_far + amount_paise}

    running.state.records.update("unseen", chain.root.id, count)
    return wanted


def limit_from(variable: str) -> int:
    """An amount from a setting. 0 when there is none, and 1, which asks about
    everything, when it is there and cannot be read."""
    try:
        return max(0, int(os.environ.get(variable, "").strip() or 0))
    except ValueError:
        return 1


def _this_hour() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")


def a_lot_for_one_payee(payee: str, amount_paise: int) -> bool:
    """Has one supplier had as much as this gateway sends unseen in a day?

    Any limit on a payment is passed by splitting it, and one on a mandate by
    using another. This is on where the money goes, whoever sends it. Payments
    that name nobody count as one supplier together, or naming nobody would be
    the way round. What it cannot see is two names for one party: for that there
    is a mandate that says who may be paid.
    """
    limit = limit_from("POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE")
    if not limit:
        return False
    now = _this_hour()
    since = (datetime.strptime(now, "%Y-%m-%dT%H") - timedelta(hours=24)).strftime("%Y-%m-%dT%H")
    wanted = False

    def count(row: dict[str, Any] | None) -> dict[str, Any]:
        nonlocal wanted
        hours = {h: paise for h, paise in (row or {}).items() if h > since}
        wanted = sum(hours.values()) + amount_paise > limit
        return hours if wanted else {**hours, now: hours.get(now, 0) + amount_paise}

    running.state.records.update("paid_to", counterparties.party(payee), count)
    return wanted


def what_it_did(judgement: Judgement | None, otherwise: str = "") -> dict[str, Any]:
    """What the monitor did about one payment, in the same words wherever it is written:
    when it is made, when it is held, and when a person lets it go.

    `otherwise` is the word for a payment no monitor was asked about. `monitor_ran` is
    there so that none of those can be read as one that was judged and approved.
    """
    if judgement is None:
        judgement, otherwise = Judgement(Verdict.ALLOW, ""), "not-consulted"
    word = otherwise or judgement.missing
    return {"monitor": word or judgement.verdict.value, "monitor_ran": not word,
            "monitor_reason": judgement.reason, "judge": judgement.judge,
            "confidence": judgement.confidence}


def ask_a_person(caller: Caller, req: PayRequest, hold: Reservation, *, key: str, kind: str,
                  reason: str, deny: Deny, amount_paise: int | None = None,
                  detail: dict[str, Any] | None = None,
                  judgement: Judgement | None = None) -> HTTPException:
    """Put one payment in front of a person, and say so to the caller with a 202.

    The budget stays held. Releasing it would let other spending consume what this
    payment is waiting on, so a yes ten minutes later could fail for reasons that
    had nothing to do with the decision.
    """
    waiting = running.state.approvals.pending()
    mine = sum(a.mandate_id == caller.mandate_id for a in waiting)
    if mine >= MAX_PENDING_PER_MANDATE or len(waiting) >= MAX_PENDING:
        release(hold.id)
        return deny("too many payments are already waiting for a person", 429)
    approval = running.state.approvals.open(
        kind=kind, mandate_id=caller.mandate_id, reservation_id=hold.id, idempotency_key=key,
        amount_paise=amount_paise or req.amount_paise, requested_paise=req.amount_paise,
        cart=req.cart, context=req.context, reason=reason, agent=caller.name,
        counterparty=req.counterparty or "", payee_record=counterparty_history(req.counterparty),
        # The question ends with the mandate, and is withdrawn with any part of the
        # authority behind it. Not with the token that asked: those live for minutes,
        # and this one asked in time.
        not_after=caller.chain.root.expires, chain=caller.chain.ids,
        path=tuple(caller.chain.path), grants=tuple(
            (link.name, link.tools or (), link.budget_paise) for link in caller.chain.links),
        judged=what_it_did(judgement))
    try:
        entry = running.state.audit.append(
            mandate_id=caller.mandate_id, actor=caller.name, tool="pay",
            decision=Decision.ESCALATED,
            reason=f"monitor escalated: {reason}" if kind == "payment" else reason,
            context=req.context, amount_paise=req.amount_paise,
            detail={"approval_id": approval.id, "held_because": kind,
                    "payee": req.counterparty or "", "cart": req.cart,
                    "path": caller.chain.path, "token": caller.token_id,
                    "held_by_key": caller.key, "expires_at": approval.expires_at.isoformat(),
                    **approval.judged, **(detail or {})})
    except Exception:
        # The caller is told that nothing was done, and the hold goes back. A question
        # that stayed could only be answered with a yes that pays nobody.
        running.state.approvals.resolve(approval.id, approved=False, by="gateway",
                                        note="it could not be written down")
        raise
    return HTTPException(202, {
        "status": "pending_approval",
        "approval_id": approval.id,
        "reason": reason,
        "expires_at": approval.expires_at.isoformat(),
        "audit_seq": entry.seq,
        **{k: v for k, v in (detail or {}).items() if k == "occurrence"},
    })


class NoPurpose(Exception):
    """There is nothing trustworthy to judge a payment against."""


def judge(question: Callable[[], Situation]) -> Judgement:
    """Ask the monitor. Whatever goes wrong, in the asking or in the answering, is
    a missing judgement, not a server error with the budget left held."""
    try:
        return running.state.monitor.judge(question())
    except NoPurpose as exc:
        return Judgement(Verdict.ALLOW, str(exc), 0.0, missing="unavailable")
    except Exception as exc:  # noqa: BLE001
        return Judgement(Verdict.ALLOW, f"monitor unavailable: {type(exc).__name__}", 0.0,
                         missing="unavailable")


def may_go_unjudged(mandate_id: str, amount_paise: int, cap_paise: int) -> bool:
    """May this payment pass while the monitor is not answering?

    Two bad answers were available. Blocking everything turns a model outage
    into a spending outage. Allowing everything turns the second layer off for
    whoever can exhaust its quota. So a tenth of the mandate may go unjudged, in
    total, and the rest waits for a person. The total is what makes it hold: a
    limit per payment is passed by sending more of them.

    POCKETCHANGE_UNJUDGED_SHARE changes the tenth. 0 means nothing, 1 means
    everything, and a value that cannot be read means nothing.
    """
    try:
        share = float(os.environ.get("POCKETCHANGE_UNJUDGED_SHARE", "").strip() or 0.1)
    except ValueError:
        share = 0.0
    allowance = int(cap_paise * share) if 0.0 <= share <= 1.0 else 0
    passed = False

    def count(row: dict[str, Any] | None) -> dict[str, Any]:
        nonlocal passed
        so_far = row["paise"] if row else 0
        passed = so_far + amount_paise <= allowance
        return {"paise": so_far + amount_paise if passed else so_far}

    running.state.records.update("unjudged", mandate_id, count)
    return passed
