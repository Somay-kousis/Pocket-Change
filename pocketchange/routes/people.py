"""What a person does: sign in, answer, and look at what is still open."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .. import access, counterparties, running, settlement
from ..approvals import AlreadyResolved, PendingApproval, UnknownApproval
from ..audit import Decision
from ..idempotency import derive_key
from ..records import put
from ..registry import ExceedsCard
from ..revocations import EVERYTHING
from .authority import stop
from .books import ledger_or_none, policies, release, remember, sweep_expired
from .paying import settle
from .shapes import ApprovalDecision
from .who import (
    OPERATOR_HEADER, because_stopped, not_the_operator, operators, require_operator, who_decided)

router = APIRouter()


_policy_lock = threading.Lock()

# After this many noes under one mandate, whoever is asking has had its answer.
REFUSALS_BEFORE_STOP = 3


@router.get("/session")
def session(request: Request) -> dict[str, bool]:
    """Is this browser signed in, and does it have to be?"""
    if request.headers.get(OPERATOR_HEADER):
        require_operator(request, tool="session", context="look")    # a wrong one is written down
    return {"signed_in": not_the_operator(request) is None, "needed": not running.PUBLIC_DEMO}


@router.post("/session")
def sign_in(request: Request) -> Response:
    """Exchange the operator credential for a cookie no script can read."""
    # The credential itself. A cookie must not be able to buy the next cookie.
    request.cookies.clear()
    require_operator(request, tool="session", context="sign in")
    here = request.url.hostname in ("localhost", "127.0.0.1", "::1", "testserver")
    response = JSONResponse({"signed_in": True, "needed": not running.PUBLIC_DEMO})
    response.set_cookie(
        access.COOKIE,
        running.state.sessions.open(request.state.operator, operators()[request.state.operator]),
        max_age=int(access.Sessions.LIFETIME.total_seconds()), path="/",
        httponly=True, samesite="strict",
        # Plain http is for this machine only. Anywhere else the browser will not
        # send the cookie without TLS, which is the right way for that to fail.
        secure=not here)
    return response


@router.delete("/session")
def sign_out(request: Request) -> Response:
    held = request.cookies.get(access.COOKIE)
    if held:
        running.state.sessions.end(held)
    response = JSONResponse({"signed_in": False, "needed": not running.PUBLIC_DEMO})
    response.delete_cookie(access.COOKIE, path="/")
    return response


@router.get("/unsettled")
def list_unsettled(request: Request) -> dict[str, Any]:
    """Payments that were started and never finished, oldest first.

    Waiting on a person is not on this list; /approvals has those.
    """
    require_operator(request, tool="unsettled")
    waiting = {a.reservation_id for a in running.state.approvals.pending()}
    return {"unsettled": [
        {"reservation_id": h.id, "mandate_id": h.mandate_id, "amount_paise": h.amount_paise,
         "phase": h.phase, "since": h.created_at.isoformat()}
        for h in running.state.ledger.open_holds() if h.id not in waiting
    ]}


@router.post("/unsettled")
def recheck_unsettled(request: Request) -> dict[str, int]:
    """Ask the rail about every one of them now, instead of at the next sweep."""
    require_operator(request, tool="unsettled")
    return settlement.recover(running.state, look_now=True)


@router.get("/approvals")
def list_approvals() -> dict[str, Any]:
    """What is waiting on a person, with what a person needs to decide it.

    The amount, who is paid, what we know of them, what was authorised and what is
    left come from us. The monitor's reason and the agent's claim are there too,
    under their own names. The payee was missing altogether, and the console did
    not show the cart, so the one thing to go on was the agent's own account.
    """
    sweep_expired()
    return {"pending": [
        {**a.summary(),
         "purpose": running.state.intents.get(a.mandate_id, "") if a.kind != "policy" else "",
         "mandate": ledger_or_none(a.mandate_id) if a.kind != "policy" else None}
        for a in running.state.approvals.pending()]}


@router.post("/approvals/{approval_id}")
def decide_approval(request: Request, approval_id: str,
                    req: ApprovalDecision) -> dict[str, Any]:
    """A human answers. Approving resumes the payment from where it stopped.

    "A human" used to be anyone who could reach this URL, which included the
    agent whose payment was held: escalate, then approve yourself. The operator
    credential is checked before the approval is even looked up, so an
    unauthenticated caller cannot tell a real approval id from a made-up one.
    """
    try:
        held_for = running.state.approvals.get(approval_id).mandate_id
    except UnknownApproval:
        held_for = "unknown"
    require_operator(request, tool="approve", mandate_id=held_for,
                     context=f"{req.decision} {approval_id}")
    sweep_expired()
    try:
        approval = running.state.approvals.get(approval_id)
    except UnknownApproval as exc:
        raise HTTPException(404, str(exc)) from exc

    approved = req.decision == "approve"
    by = who_decided(request, req.by)
    if approved and req.digest != approval.digest:
        entry = running.state.audit.append(
            mandate_id=approval.mandate_id, actor=by, tool="approve", decision=Decision.DENIED,
            reason="the yes was not for what is waiting", context=approval.context,
            amount_paise=approval.amount_paise,
            detail={"approval_id": approval.id, "sent": (req.digest or "")[:64],
                    "waiting": approval.digest})
        raise HTTPException(409, {
            "denied": "that is not what is waiting. Look at it again",
            "hint": "send back the digest that GET /approvals shows for it",
            "audit_seq": entry.seq})
    running.state.audit.check()                  # or an answer is used up and never written
    if approved and approval.kind != "policy":
        _still_in_service(approval, by)
    stopped = running.state.revocations.find(approval.chain) if approved else None
    if stopped and stopped.id == EVERYTHING:
        # Not an answer to the question, so the question stays.
        raise HTTPException(503, {"denied": because_stopped(stopped)[0]})
    if approved and approval.kind != "policy" and approval.is_open:
        settlement.about_to(running.state, settlement.Payment(
            mandate_id=approval.mandate_id, reservation_id=approval.reservation_id,
            idempotency_key=approval.idempotency_key, amount_paise=approval.amount_paise,
            context=approval.context, counterparty=approval.counterparty, actor=approval.agent))
    if approval.kind == "policy":
        return _decide_policy(approval, approved=approved, by=by, note=req.note)
    try:
        approval = running.state.approvals.resolve(
            approval_id, approved=approved, by=by, note=req.note
        )
    except AlreadyResolved as exc:
        raise HTTPException(409, str(exc)) from exc

    if not approved:
        # Remembered before anything else is done about it. If giving the budget
        # back fails, that is put right later. A forgotten no is not.
        ended = _remember_refusal(approval, by)
        release(approval.reservation_id)
        running.state.replays.forget(approval.idempotency_key)
        entry = running.state.audit.append(
            mandate_id=approval.mandate_id, actor=by, tool="pay",
            decision=Decision.DENIED, reason=f"refused by {by}: {req.note}"[:160],
            context=approval.context, amount_paise=approval.amount_paise,
            detail={"approval_id": approval.id},
        )
        # The strongest signal in the book: not a rule, not a model - a person
        # looked at this counterparty and said no. Except to a repeat: "one box is
        # enough" says nothing about who sold it.
        if approval.kind != "repurchase":
            remember(approval.counterparty, counterparties.VETOED)
        return {"approval_id": approval.id, "status": "denied", "audit_seq": entry.seq,
                "mandate_stopped": ended}

    # Asked again now that the question is closed: a stop that came in between did not find
    # it waiting, and said that it refused nothing.
    stopped = running.state.revocations.find(approval.chain)
    if stopped:
        release(approval.reservation_id)
        why, status, extra = because_stopped(stopped)
        entry = running.state.audit.append(
            mandate_id=approval.mandate_id, actor=by, tool="pay", decision=Decision.DENIED,
            reason=why, context=approval.context, amount_paise=approval.amount_paise,
            detail={"approval_id": approval.id, **extra})
        raise HTTPException(409, {"denied": why, "audit_seq": entry.seq})

    # Why this payment stopped, recorded as what it actually was. A repeat
    # purchase was held because it was a repeat, not because the monitor
    # objected to it - writing "monitor: escalate" over both would put a
    # judgement in the log that no monitor ever made. What the monitor did is
    # copied from when it was held: nothing else here knows.
    held_by = "escalate" if approval.kind == "payment" else approval.kind
    if approval.kind == "payment":
        # It was marked as held when it stopped, and that mark stays. This is the rest.
        remember(approval.counterparty, counterparties.RELEASED)
    result = settle(
        mandate_id=approval.mandate_id, reservation_id=approval.reservation_id,
        idempotency_key=approval.idempotency_key, amount_paise=approval.amount_paise,
        context=approval.context, counterparty=approval.counterparty, actor=approval.agent,
        detail={"approval_id": approval.id, "approved_by": by, "digest": approval.digest,
                "payee": approval.counterparty, "cart": approval.cart,
                "path": list(approval.path),
                "token": approval.chain[-1][:32] if approval.chain else "",
                "requested_paise": approval.requested_paise or approval.amount_paise,
                "held_by": held_by, **approval.judged},
    )
    # A person has now seen where this mandate and this supplier stand. Counting
    # starts again.
    put(running.state.records, "unseen", approval.mandate_id, {"paise": 0})
    put(running.state.records, "paid_to", counterparties.party(approval.counterparty), {})
    return {"approval_id": approval.id, "status": "approved", **result}


def _decide_policy(approval: PendingApproval, *, approved: bool, by: str,
                   note: str) -> dict[str, Any]:
    """A policy approval activates a standing order. Nothing is held while it waits, so a
    denial simply leaves it inert - there is no budget to release.

    What other policies cover is checked when one is drafted, and again here. Two drafted
    in the same moment, by a double click, did not see each other. The lock makes the
    check and the yes one step, in this process: two instances can still both say yes.
    """
    with _policy_lock:
        if approved:
            mine = {rule["sku"] for rule in approval.cart.get("rules", ())}
            for other in policies(include_pending=False):
                both = sorted(mine & {rule.sku for rule in other.rules})
                if both and other.id != approval.subject_id:
                    raise HTTPException(409, {
                        "denied": f"{other.id} already covers {', '.join(both)}",
                        "hint": "refuse this one, and draft it again for what is left"})
        try:
            approval = running.state.approvals.resolve(approval.id, approved=approved, by=by, note=note)
        except AlreadyResolved as exc:
            raise HTTPException(409, str(exc)) from exc
        entry = running.state.audit.append(
            mandate_id=approval.mandate_id, actor=by, tool="standing",
            decision=Decision.ALLOWED if approved else Decision.DENIED,
            reason=f"policy {'approved' if approved else 'refused'} by {by}",
            context=approval.context, amount_paise=approval.amount_paise,
            detail={"approval_id": approval.id, "standing_order": approval.subject_id},
        )
        if approved:
            running.state.memory.approve(approval.subject_id, by=by)
        else:
            running.state.memory.deactivate(approval.subject_id)
    return {
        "approval_id": approval.id, "kind": "policy",
        "status": "approved" if approved else "denied",
        "standing_order": approval.subject_id, "audit_seq": entry.seq,
    }


def _still_in_service(approval: PendingApproval, by: str) -> None:
    """An agent whose card was withdrawn while it waited is not paid for."""
    # Without grants it was asked by an older version: then the payment itself is what counts.
    for name, tools, budget in approval.grants or [
            (name, ("pay",), approval.amount_paise) for name in approval.path]:
        try:
            running.state.registry.check_grant(name, tools, budget)
        except ExceedsCard as exc:
            try:
                running.state.approvals.resolve(
                    approval.id, approved=False, by="gateway", note=str(exc))
            except AlreadyResolved as done:
                raise HTTPException(409, str(done)) from done
            release(approval.reservation_id)
            entry = running.state.audit.append(
                mandate_id=approval.mandate_id, actor=by, tool="pay", decision=Decision.DENIED,
                reason=f"{exc}", context=approval.context, amount_paise=approval.amount_paise,
                detail={"approval_id": approval.id})
            raise HTTPException(409, {"denied": str(exc), "audit_seq": entry.seq}) from exc


def _remember_refusal(approval: PendingApproval, by: str) -> bool:
    """Make a no last. Returns whether it was the one that stopped the mandate.

    The exact payment is not asked about again under this mandate. The same cart
    at another price goes back to a person whatever the monitor thinks. And an
    agent that has been told no three times has its answer.
    """
    no = {"by": by, "at": datetime.now(timezone.utc).isoformat()}
    put(running.state.records, "refused", approval.idempotency_key, no)
    put(running.state.records, "refused", derive_key(
        mandate_id=approval.mandate_id, tool="refused", payload=approval.cart), no)
    count = running.state.records.update(
        "refusals", approval.mandate_id, lambda row: {"n": (row["n"] if row else 0) + 1})
    if count is None or count["n"] < REFUSALS_BEFORE_STOP:
        return False
    stop(approval.mandate_id, mandate_id=approval.mandate_id, by="gateway",
          reason=f"a person refused {count['n']} payments under it")
    return True
