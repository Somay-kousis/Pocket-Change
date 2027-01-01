"""Giving authority, handing it on, and taking it back."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

from .. import identity, running, token
from ..approvals import AlreadyResolved
from ..audit import Decision
from ..ledger import UnknownMandate
from ..policy import MANDATE_TOOLS, Grant, Operation
from ..registry import AgentCard, ExceedsCard, RegistryError, UnknownAgent
from .books import policies, release
from .shapes import (
    MAX_TOKEN_CHARS, DelegateRequest, FreezeRequest, MandateRequest, MandateResponse,
    PublishRequest, RevokeRequest, StandingRequest, StopPolicyRequest,
)
from .who import (
    authorise, bearer_token, identify, keys_required, note_claimed_depth, require_operator, sent,
    shows_a_token, who_decided,
)

router = APIRouter()


def open_mandate(*, budget_paise: int, max_depth: int, expires: datetime, purpose: str,
                  payees: list[str] | None = None, approve_above_paise: int | None = None,
                  made_out_to: str | None = None) -> tuple[Any, str]:
    """Sign a mandate, open its account and write it down. The one place it happens."""
    root = token.mint(
        running.state.principal, budget_paise=budget_paise, max_depth=max_depth, expires=expires,
        key_id=running.state.keys.key_id, tools=MANDATE_TOOLS,
        payees=tuple(payees) if payees else None, purpose=purpose,
        approve_above_paise=approve_above_paise,
        holder=bytes.fromhex(made_out_to) if made_out_to else None)
    mid = token.mandate_id(root)
    running.state.ledger.open(mid, budget_paise)
    # Kept so the monitor can compare an action against the original authorisation.
    running.state.intents[mid] = purpose
    running.state.audit.append(
        mandate_id=mid, actor=running.state.principal.aip_id, tool="mandate",
        decision=Decision.ALLOWED, reason="mandate opened", context=purpose,
        amount_paise=budget_paise,
        detail={"max_depth": max_depth, "expires": expires.isoformat(),
                "payees": list(payees) if payees else None,
                "approve_above_paise": approve_above_paise,
                "holder": (made_out_to or "")[:16]})
    return root, mid


@router.post("/mandates", response_model=MandateResponse)
def create_mandate(request: Request, req: MandateRequest) -> MandateResponse:
    """A human authorises spending. Returns the root token.

    This is the only place a ceiling can be set, because nothing appended to
    this token later can loosen a check written here.

    So it is the operator's, not the agent's. Open, it let a compromised agent
    stop narrowing its own token and simply ask for a new root with any budget.
    """
    require_operator(request, tool="mandate", context=req.purpose)
    if keys_required() and not req.holder:
        raise HTTPException(422, {
            "denied": "this gateway only signs mandates made out to a key",
            "hint": "send holder: the agent's 32 byte Ed25519 public key, in hex"})
    expires = datetime.now(timezone.utc) + timedelta(seconds=req.ttl_seconds)
    root, mid = open_mandate(
        budget_paise=req.budget_paise, max_depth=req.max_depth, expires=expires,
        purpose=req.purpose, payees=req.payees, approve_above_paise=req.approve_above_paise,
        made_out_to=req.holder)
    return MandateResponse(
        mandate_id=mid, token=token.serialize(root), budget_paise=req.budget_paise,
        expires=expires, purpose=req.purpose)


@router.post("/delegate")
def delegate(request: Request, req: DelegateRequest) -> dict[str, Any]:
    """Narrow a token and hand it onward.

    Offered as a convenience; appending a block needs no key at all, so an agent
    can do this entirely offline. That is the property that makes the whole
    design work across trust boundaries - no issuer round-trip to get less
    authority.
    """
    asked = {"to": req.to, "requested_tools": req.tools, "requested_payees": req.payees}
    caller, deny = identify(req.token, tool="delegate", context=req.context,
                             amount_paise=req.budget_paise, detail=asked)
    note_claimed_depth(caller, req.depth, tool="delegate", context=req.context)
    chain = caller.chain
    if chain.request or chain.leaf.holder:
        # The next block has to be signed by that key, and we do not have it.
        raise deny("this token is made out to a key, so only its holder can hand it on "
                   "(see pocketchange.holder.delegate)", 409)
    if keys_required() and not req.holder:
        raise deny("this gateway only takes tokens made out to a key", 422)

    # Delegation is itself a capability. Without this check any token holder can
    # mint children, so a shopper could mint itself a payer and the whole sibling
    # separation collapses - the agent reading seller-controlled text would be one
    # call away from being able to spend.
    #
    # The depth checked is the CHILD's, not the parent's. Appending a block is the
    # act being authorised, so the question is "may a token exist at depth N+1?",
    # answered now rather than at /pay, after a subtree has been built on it.
    depth = chain.depth + 1
    allowed = chain.payees
    anyone = (allowed or ("",))[0]           # somebody this chain can pay, to ask about
    authorise(caller, Operation("delegate", 0, depth=depth, payee=anyone), deny,
               "this token may not delegate: {}".format)
    try:
        running.state.ledger.state(caller.mandate_id)
    except UnknownMandate as exc:
        # Signed by us and never opened here: made with a leaked or retired key, or
        # from before a restart that forgot everything. It cannot pay, and it used
        # to get children and a record that said they could.
        raise deny("no mandate open for this token", 404) from exc
    if req.to and identity.same(req.to, chain.root.name):
        raise deny("that is the name of whoever signed this mandate", 403)

    # A child may not be minted wider than its parent. It could never USE the
    # extra - every parent check still applies at /pay - but it was minted and
    # audited as "delegated payout, Rs 1 crore", and an audit trail that records
    # authority nobody had is a false record.
    try:
        grant = Grant(tuple(dict.fromkeys(req.tools)), req.budget_paise,
                      payees=tuple(req.payees) if req.payees else None,
                      holder=bytes.fromhex(req.holder) if req.holder else None)
    except ValueError as exc:
        raise deny(f"cannot be written in a token: {exc}", 422) from exc
    for name in grant.tools:
        for payee in grant.payees or (anyone,):
            authorise(caller, Operation(name, req.budget_paise, depth=depth, payee=payee), deny,
                       "cannot delegate more than the parent holds: {}".format)

    # Second, independent bound. Attenuation stops a token being widened; the
    # registry stops one being minted wider than the agent was ever approved to
    # hold. They fail differently, so a bug in one does not disable the other.
    if req.to:
        try:
            running.state.registry.check_grant(req.to, grant.tools, req.budget_paise)
        except ExceedsCard as exc:
            raise deny(str(exc), 403) from exc

    # A child ends with its mandate, and is not said to live longer.
    expires = chain.expires
    if req.ttl_seconds:
        own = datetime.now(timezone.utc) + timedelta(seconds=req.ttl_seconds)
        expires = min(own, expires) if expires else own

    name = req.to or f"agent://unnamed/{uuid.uuid4().hex[:12]}"
    try:
        child = token.attenuate(caller.bearer, to=name, context=req.context,
                                grant=replace(grant, expires=expires))
    except ValueError as exc:
        raise deny(f"cannot be written in a token: {exc}", 422) from exc
    except Exception as exc:  # noqa: BLE001 - the library raises its own types
        # A sealed token verifies and cannot be extended.
        raise deny(f"this token cannot be extended: {type(exc).__name__}", 409) from exc
    raw = token.serialize(child)
    if len(raw) > MAX_TOKEN_CHARS:
        # It would be refused as too long the first time anybody used it.
        raise deny(f"the new token would be {len(raw)} characters, and the limit is "
                   f"{MAX_TOKEN_CHARS}. Use shorter contexts.", 413)

    made = child.revocation_ids[-1][:32]
    running.state.audit.append(
        mandate_id=caller.mandate_id, actor=caller.name, tool="delegate",
        decision=Decision.ALLOWED, reason=f"delegated {','.join(grant.tools)}",
        context=req.context, amount_paise=req.budget_paise,
        detail={"to": name, "path": chain.path, "token": caller.token_id, "made": made,
                "payees": list(grant.payees) if grant.payees else None,
                "holder": (req.holder or "")[:16],
                "expires": expires.isoformat() if expires else None})
    return {
        "token": raw,
        "mandate_id": caller.mandate_id,
        "block_id": child.revocation_ids[-1],
        "expires": expires.isoformat() if expires else None,
    }


@router.post("/revoke")
def revoke(request: Request, req: RevokeRequest) -> dict[str, Any]:
    """Withdraw a token, and everything ever made from it, now.

    The operator may withdraw anything. An agent may withdraw what it holds and
    what it handed out: it shows its own token, and the other one has to have been
    made from it. Nobody can withdraw upwards or sideways.

    Payments already sent to the rail are not reversed. Payments waiting on a
    person under this authority are refused, and their budget goes back.
    """
    if req.token:
        target, deny = identify(req.token, tool="revoke", context=req.reason)
        block_id = target.chain.leaf.id
        if shows_a_token(request):
            caller, deny = identify(bearer_token(request), tool="revoke", context=req.reason,
                                     asked=sent(req))
            mine = caller.chain.ids
            if target.chain.ids[:len(mine)] != mine:
                raise deny("this token was not made from yours", 403)
            by = caller.name
        else:
            require_operator(request, tool="revoke", mandate_id=target.mandate_id,
                             context=req.reason)
            by = who_decided(request, "operator")
        mandate_id = target.mandate_id
    else:
        require_operator(request, tool="revoke", context=req.reason)
        mandate_id = block_id = req.mandate_id or ""
        try:
            running.state.ledger.state(mandate_id)
        except UnknownMandate as exc:
            raise HTTPException(404, str(exc)) from exc
        by = who_decided(request, "operator")
    return stop(block_id, mandate_id=mandate_id, by=by, reason=req.reason)


@router.post("/freeze")
def freeze(request: Request, req: FreezeRequest) -> dict[str, Any]:
    """Stop everything, now, whoever it was.

    Nothing is paid, handed on or approved until DELETE /freeze. What was waiting
    on a person goes on waiting. What the rail was already asked for is not called
    back: see /unsettled.
    """
    require_operator(request, tool="freeze", context=req.reason)
    by = who_decided(request, "operator")
    running.state.revocations.freeze(reason=req.reason, by=by)
    entry = running.state.audit.append(
        mandate_id="operator", actor=by, tool="freeze", decision=Decision.ALLOWED,
        reason="everything stopped", context=req.reason)
    return {"frozen": True, "audit_seq": entry.seq}


@router.delete("/freeze")
def thaw(request: Request) -> dict[str, Any]:
    require_operator(request, tool="freeze")
    if not running.state.revocations.thaw():
        return {"frozen": False, "audit_seq": None}
    entry = running.state.audit.append(
        mandate_id="operator", actor=who_decided(request, "operator"), tool="freeze",
        decision=Decision.ALLOWED, reason="everything started again")
    return {"frozen": False, "audit_seq": entry.seq}


def stop(block_id: str, *, mandate_id: str, by: str, reason: str) -> dict[str, Any]:
    """Withdraw a block, and settle what was waiting under it."""
    running.state.revocations.withdraw(block_id, reason=reason, by=by)
    entry = running.state.audit.append(
        mandate_id=mandate_id, actor=by, tool="revoke", decision=Decision.ALLOWED,
        reason="authority stopped", context=reason, detail={"stopped_block": block_id[:32]})
    refused = 0
    for waiting in running.state.approvals.pending():
        if block_id not in waiting.chain:
            continue
        try:
            running.state.approvals.resolve(waiting.id, approved=False, by=by, note=reason)
        except AlreadyResolved:
            continue
        release(waiting.reservation_id)
        refused += 1
        running.state.audit.append(
            mandate_id=mandate_id, actor=by, tool="pay", decision=Decision.DENIED,
            reason="the authority behind it was stopped", context=waiting.context,
            amount_paise=waiting.amount_paise, detail={"approval_id": waiting.id})
    return {"stopped": block_id, "payments_refused": refused, "audit_seq": entry.seq}


@router.get("/agents")
def discover_agents(capability: str | None = None, department: str | None = None) -> dict[str, Any]:
    """Cross-department discovery: who can do this, and who owns them."""
    found = running.state.registry.discover(capability=capability, department=department)
    return {
        "departments": running.state.registry.departments(),
        "agents": [card.summary() for card in found],
    }


@router.get("/agents/{name}")
def get_agent(name: str, version: str | None = None) -> dict[str, Any]:
    try:
        return running.state.registry.get(name, version).summary()
    except UnknownAgent as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/agents")
def publish_agent(request: Request, req: PublishRequest) -> dict[str, Any]:
    """Publish a version. Re-publishing an existing one is refused.

    An agent whose prompt or capabilities changed is a different agent;
    overwriting in place would leave the audit trail unable to say which one
    spent the money.

    Cards are published approved, so publishing is the operator's act. Open,
    anyone could put an approved card in the catalogue.
    """
    require_operator(request, tool="registry", context=f"publish {req.name}@{req.version}")
    try:
        card = running.state.registry.publish(AgentCard(
            name=req.name, version=req.version, department=req.department,
            owner=req.owner, identity=req.identity,
            capabilities=tuple(req.capabilities),
            max_budget_paise=req.max_budget_paise,
            model=req.model, description=req.description,
        ))
    except ValueError as exc:
        raise HTTPException(422, {"denied": str(exc)}) from exc
    except RegistryError as exc:
        raise HTTPException(409, str(exc)) from exc
    return card.summary()


@router.post("/agents/{name}/withdraw")
def withdraw_agent(request: Request, name: str) -> dict[str, Any]:
    """Take an agent out of service, every version of it.

    Nothing new can be granted to it from here on.
    """
    require_operator(request, tool="registry", context=f"withdraw {name}")
    try:
        cards = running.state.registry.withdraw(name)
    except UnknownAgent as exc:
        raise HTTPException(404, str(exc)) from exc
    entry = running.state.audit.append(
        mandate_id="operator", actor=running.state.principal.aip_id, tool="registry",
        decision=Decision.ALLOWED, reason=f"withdrew {name}",
        detail={"versions": [c.version for c in cards]})
    return {"withdrawn": [c.ref for c in cards], "audit_seq": entry.seq}


@router.post("/standing")
def register_standing_policy(request: Request, req: StandingRequest) -> dict[str, Any]:
    """Draft a standing policy. It does nothing until a person approves it.

    A standing instruction turns one sentence into recurring authority, and does
    so in the one mode where nobody is watching. So it enters the same approvals
    queue a paused payment does, and waits.
    """
    require_operator(request, tool="standing", context=req.instruction)
    try:
        from agent.nodes import establish
        from agent.nodes.standing_node import without_covered

        order = establish(
            instruction=req.instruction, department=req.department,
            period=req.period, budget_paise=req.budget_paise,
        )
    except Exception as exc:  # noqa: BLE001 - a model call fails in many ways
        if isinstance(exc, ValueError) and not isinstance(exc, ValidationError):
            raise HTTPException(422, str(exc)) from exc
        raise HTTPException(503, {
            "denied": "no model could draft this policy, so there is none",
            "cause": type(exc).__name__}) from exc

    try:
        order = without_covered(order, policies(include_pending=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    running.state.memory.remember(order)
    approval = running.state.approvals.open(
        kind="policy", subject_id=order.id, mandate_id=order.id,
        amount_paise=order.period_budget_paise,
        # What will run, not only the sentence it came from. The digest covers the cart,
        # so the yes is for these rules and for this period.
        cart={"period": order.period, "rules": [rule.as_dict() for rule in order.rules]},
        context=req.instruction,
        reason=f"a standing policy would spend up to {order.period_budget_paise}p "
               f"per {order.period}, unattended",
    )
    entry = running.state.audit.append(
        mandate_id=order.id, actor=req.department, tool="standing",
        decision=Decision.ESCALATED, reason="policy drafted, awaiting approval",
        context=req.instruction, amount_paise=order.period_budget_paise,
        detail={"approval_id": approval.id, "rules": len(order.rules),
                "rejected": [n for n in order.notes if n.startswith("rejected")]},
    )
    return {
        "standing_order": order.as_dict(),
        "approval_id": approval.id,
        "status": "pending_approval",
        "audit_seq": entry.seq,
    }


@router.post("/standing/{order_id}/stop")
def stop_standing_policy(request: Request, order_id: str, req: StopPolicyRequest) -> dict[str, Any]:
    """End a policy a person approved. It buys nothing from the next tick on.

    Its items are free again, so this is also how one is replaced: a second policy for
    the same shelf is refused while the first is running.
    """
    require_operator(request, tool="standing", mandate_id=order_id, context=req.reason)
    if order_id not in {o.id for o in policies(None, include_pending=False)}:
        raise HTTPException(404, {"denied": "no such policy is running"})
    running.state.memory.deactivate(order_id)
    entry = running.state.audit.append(
        mandate_id=order_id, actor=who_decided(request, "operator"), tool="standing",
        decision=Decision.ALLOWED, reason="policy stopped", context=req.reason)
    return {"standing_order": order_id, "active": False, "audit_seq": entry.seq}


@router.get("/standing")
def list_standing(department: str | None = None,
                  include_pending: bool = False) -> dict[str, Any]:
    """Policies. Approved and active by default; add include_pending to see the
    ones still waiting on a person.

    The default stays narrow because the tick loop reads this, and a tick that
    acted on an unapproved policy would defeat the point of drafting one. The
    console asks for both, because a policy sitting unapproved is the thing most
    worth looking at.
    """
    orders = policies(department, include_pending=include_pending)
    return {"orders": [o.as_dict() for o in orders]}
