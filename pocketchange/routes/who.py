"""Who is asking, and what they are refused with.

Two sorts of caller. An agent shows a token, and everything about it is read from the
token. A person shows a credential, or the cookie they got for one. Every route goes
through here, so a check added here is added to all of them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi import HTTPException, Request
from pydantic import BaseModel

from .. import access, holder, running, token
from ..audit import Decision
from ..policy import Operation
from ..records import RecordExists, create, delete
from ..registry import ExceedsCard
from ..revocations import EVERYTHING, Withdrawal
from .shapes import MAX_TOKEN_CHARS


def for_the_console(request: Request) -> None:
    """The operator's, or everyone's on a public demo. See demo_settings."""
    if not (running.PUBLIC_DEMO and running.DEMO_TOKEN):
        require_operator(request, tool="console", context=f"{request.method} {request.url.path}")


def shows_a_token(request: Request) -> bool:
    """One of ours. A proxy with a login in front adds an Authorization of its own."""
    other = request.headers.get("authorization", "")
    return bool(request.headers.get("x-aip-token", "").strip()
                or other.startswith("AIP ") and other[4:].strip())


def bearer_token(request: Request) -> str:
    """Pull the token from whichever binding the caller used.

    AIP defines three, and they all land here so the checks below never learn
    which transport a request arrived on:

      MCP    X-AIP-Token: <token>
      HTTP   Authorization: AIP <token>
      A2A    aip_token in task metadata (request body)

    Headers are read off the request rather than declared as FastAPI Header
    parameters, because this is called directly from the handler rather than
    through Depends - declared parameters would silently arrive as None.
    """
    found = None
    mcp = request.headers.get("x-aip-token")
    if mcp and mcp.strip():
        found = mcp.strip()

    authorization = request.headers.get("authorization")
    if found is None and authorization and authorization.startswith("AIP "):
        candidate = authorization[4:].strip()
        if candidate:
            found = candidate

    a2a = getattr(request.state, "a2a_token", None)
    if found is None and a2a:
        found = a2a

    if found is None:
        raise _turn_away("no AIP token", 401, tool=request.url.path.strip("/"),
                         hint="use X-AIP-Token, Authorization: AIP, or aip_token")
    # A depth-8 chain is about 3KB. Anything far past that is not a token this
    # gateway minted, and parsing it is work an unauthenticated caller chose.
    if len(found) > MAX_TOKEN_CHARS:
        raise _turn_away(f"token longer than {MAX_TOKEN_CHARS} characters", 401,
                         tool=request.url.path.strip("/"))
    return found


# --- the operator credential --------------------------------------------------
#
# The one secret the agent never holds. Approving a held payment, minting a root
# mandate and publishing an agent card are all things a person does, and until
# now none of them asked who was asking: an agent could escalate a payment and
# approve it itself, or simply mint itself a fresh mandate with any budget.
#
# Read per request, not at import, so rotating it needs no restart. Unset means
# refused, never open: a gateway that forgot to configure its operator must not
# quietly let anyone be one.

OPERATOR_HEADER = "x-operator-token"


def operators() -> dict[str, str]:
    """Everyone who may decide things here. Empty when nobody is configured."""
    return access.operators(os.environ.get("POCKETCHANGE_OPERATOR_TOKEN", "").strip(),
                            os.environ.get("POCKETCHANGE_OPERATORS", ""))


def not_the_operator(request: Request) -> tuple[str, int] | None:
    """Why this caller is not an operator, or None if it is one.

    Who it is ends up in request.state.operator, read off the credential.
    """
    known = operators()
    if not known:
        return ("no operator credential is configured on this gateway "
                f"(at least {access.MIN_CREDENTIAL_CHARS} characters)"), 503
    offered = (request.headers.get(OPERATOR_HEADER) or "").strip()
    if offered:
        request.state.operator = access.whose(offered, known)
        if request.state.operator:
            return None
        return "operator credential does not match", 401
    session = request.cookies.get(access.COOKIE)
    request.state.operator = running.state.sessions.holds(session, known) if session else None
    if request.state.operator:
        # A browser sends the cookie with any request to this origin, whoever
        # caused it. It cannot be made to add a header from another site.
        if request.method in access.SAFE_METHODS or request.headers.get("x-console") == "1":
            return None
        return "a signed-in console has to send X-Console with a change", 401
    return "operator credential required", 401


def who_decided(request: Request, says: str) -> str:
    """The name to write down for a decision.

    A person with a credential of their own is named by it, whatever the request
    says. One shared credential cannot say who used it, so there the request's own
    word is all there is.
    """
    name = getattr(request.state, "operator", None)
    return says if name in (None, access.SHARED_OPERATOR) else name


def require_operator(request: Request, *, tool: str, mandate_id: str = "operator",
                     context: str = "") -> None:
    refusal = not_the_operator(request)
    if refusal:
        reason, status = refusal
        raise _turn_away(reason, status, tool=tool, mandate_id=mandate_id, context=context,
                         hint="send X-Operator-Token, or sign in at the console")


def _turn_away(reason: str, status: int, *, tool: str, mandate_id: str = "unknown",
               context: str = "", amount_paise: int = 0,
               detail: dict[str, Any] | None = None, hint: str = "") -> HTTPException:
    """Refuse a caller nobody knows, without letting it write the record.

    See access.Strangers. What it sent is cut short, and past the first few a
    minute it is counted instead of kept.
    """
    written, missed = running.state.strangers.note()
    if missed:
        running.state.audit.append(
            mandate_id="unknown", actor="unknown", tool="gateway", decision=Decision.DENIED,
            reason=f"{missed} more requests without a valid credential were refused")
    if not written:
        return HTTPException(429, {
            "denied": "too many requests without a valid credential",
            "retry_after_seconds": 60}, headers={"Retry-After": "60"})
    entry = running.state.audit.append(
        mandate_id=mandate_id, actor="unknown", tool=tool, decision=Decision.DENIED,
        reason=reason[:300], context=context[:200], amount_paise=amount_paise,
        detail=detail or {})
    body = {"denied": reason, "audit_seq": entry.seq}
    return HTTPException(status, {**body, "hint": hint} if hint else body)


@dataclass(frozen=True)
class Caller:
    """Whoever sent this request, as far as its token can show."""

    bearer: Any
    chain: token.Chain
    # Digest of the request its key signed, once we have checked it is this one.
    asked: bytes | None = None

    @property
    def mandate_id(self) -> str:
        return self.chain.root.id

    @property
    def name(self) -> str:
        return self.chain.leaf.name

    @property
    def token_id(self) -> str:
        """Enough of the last block's id to find it again. It is not a secret."""
        return self.chain.leaf.id[:32]

    @property
    def key(self) -> str:
        """The key that was shown to hold this token, or "" if none was."""
        return self.chain.leaf.holder.hex()[:16] if self.chain.held_by_key else ""


# Refuses this caller: (reason, status, more detail) -> the exception to raise.
Deny = Callable[..., HTTPException]


def identify(raw: str, *, tool: str, context: str, amount_paise: int = 0,
              detail: dict[str, Any] | None = None,
              asked: dict[str, Any] | None = None) -> tuple[Caller, Deny]:
    """Is this token ours, made of what we write, not withdrawn, and held by an
    agent still in service? Asked in that order, before anything is asked of it.

    `asked` is the request, for a route where the token is being used. Left out,
    the token is only being looked at, and no proof of who holds it is needed.

    While everything is stopped, a token can still be used to stop one thing more.

    Every route that takes a token comes through here, so a check added here is
    added to all of them. Returns the caller, and the one way to refuse it: with
    who it was, which token, and why, written down each time.
    """
    try:
        bearer = token.deserialize(raw, running.state.keys.verify_with)
    except token.Forged as exc:
        raise _turn_away("forged token", 401, tool=tool, context=context,
                         amount_paise=amount_paise,
                         detail={**(detail or {}), "why": str(exc)[:300]}) from exc

    ids = bearer.revocation_ids
    who, path = "unknown", []

    def deny(reason: str, status: int, extra: dict[str, Any] | None = None) -> HTTPException:
        # The supplier this request names is not touched. Every refusal here is
        # about the agent - a spent budget, a scope it never had - and holding
        # those against the supplier let any agent ruin a competitor by naming it
        # in payments it knew would fail.
        entry = running.state.audit.append(
            mandate_id=ids[0], actor=who, tool=tool, decision=Decision.DENIED, reason=reason,
            context=context, amount_paise=amount_paise,
            detail={**(detail or {}), "path": path, "token": ids[-1][:32], **(extra or {})})
        return HTTPException(status, {"denied": reason, "audit_seq": entry.seq},
                             headers={"Retry-After": "30"} if status == 503 else None)

    try:
        chain = token.read(bearer)
    except token.Denied as exc:
        raise deny(f"unreadable token: {exc.why}", 403) from exc
    who, path = chain.leaf.name, chain.path

    stopped = running.state.revocations.find(chain.ids)
    # To stop something again is allowed, for when the first time broke half way. Not with a
    # token that is itself stopped: there `asked` is the request it is being used for.
    only_named = tool == "revoke" and asked is None
    again = only_named or (tool == "revoke" and running.state.revocations.find(
        chain.ids, everything=False) is None)
    if stopped and not again:
        raise deny(*because_stopped(stopped))
    for link in () if only_named else chain.links:      # a withdrawn card is no reason not to stop it
        # Every name in the chain, not only the newest. A block added offline
        # never came past /delegate, and a card withdrawn since then has to count
        # for what was granted before.
        try:
            running.state.registry.check_grant(link.name, link.tools or (), link.budget_paise)
        except ExceedsCard as exc:
            raise deny(str(exc), 403, {"granted_tools": list(link.tools or ())}) from exc

    # The monitor will read it, and an empty one makes both audit and monitor
    # worthless.
    if not context.strip():
        raise deny("empty context", 400)
    digest = _check_signature(chain, tool, asked, deny) if asked is not None else None
    return Caller(bearer, chain, digest), deny


def because_stopped(stopped: Withdrawal) -> tuple[str, int, dict[str, Any]]:
    """Why, as what, and the detail. Stopped for everybody is ours to lift, and
    worth asking again about later. Withdrawn is for good.

    The reason somebody gave goes in the detail. An agent may stop what it handed out, and
    its words used to stand in the next entry as if the gateway had said them."""
    extra = {"stopped_by": stopped.by, "stopped_block": stopped.id[:32],
             "stopped_because": stopped.reason}
    if stopped.id == EVERYTHING:
        return "everything is stopped on this gateway", 503, extra
    return "this authority was stopped", 403, extra


# How old a signed request may be, and how far ahead a clock may run.
SIGNED_WITHIN = timedelta(seconds=120)
CLOCK_AHEAD = timedelta(seconds=30)


def keys_required() -> bool:
    return os.environ.get("POCKETCHANGE_REQUIRE_HOLDER", "").strip() == "1"


def _check_signature(chain: token.Chain, tool: str, asked: dict[str, Any],
                     deny: Deny) -> bytes | None:
    """Was this request signed by the key the token is made out to, just now, and
    for the first time? See holder.py for the other half.

    A token made out to nobody is taken as it is: whoever has it can use it. Set
    POCKETCHANGE_REQUIRE_HOLDER=1 to take no such tokens.
    """
    request = chain.request
    if request is None:
        if chain.leaf.holder:
            raise deny("this token is made out to a key, and the request is not signed", 401)
        if keys_required():
            raise deny("this gateway only takes tokens made out to a key", 401)
        return None
    if keys_required() and not chain.held_by_key:
        raise deny("this gateway only takes tokens made out to a key", 401)
    try:
        digest = holder.digest(tool, asked)
    except ValueError as exc:
        raise deny(f"cannot be checked against a signature: {exc}", 422) from exc
    if digest != request.digest:
        raise deny("the token was signed for another request", 401)
    now = datetime.now(timezone.utc)
    if not -CLOCK_AHEAD <= now - request.signed_at <= SIGNED_WITHIN:
        raise deny(f"signed at {request.signed_at.isoformat()}, and it is {now.isoformat()}", 401)
    try:
        create(running.state.records, "signed", f"{chain.leaf.id[:64]}:{request.once}",
               {"until": (request.signed_at + SIGNED_WITHIN + CLOCK_AHEAD).isoformat()})
    except RecordExists as exc:
        raise deny("this signed request was already used. Sign it again to send it again",
                   409) from exc
    return digest


def forget_old_signatures() -> None:
    now = datetime.now(timezone.utc)
    for key, row in running.state.records.all("signed"):
        if datetime.fromisoformat(row["until"]) <= now:
            delete(running.state.records, "signed", key)


def sent(req: BaseModel) -> dict[str, Any]:
    """The request as the caller wrote it: only the fields it sent, without the
    token, which is what carries the signature over the rest."""
    return req.model_dump(exclude_unset=True, exclude={"aip_token"})


def authorise(caller: Caller, op: Operation, deny: Deny,
               because: Callable[[str], str] = "not allowed: {}".format) -> None:
    """Does the token cover this? `because` puts the refusal into words."""
    try:
        token.verify(caller.bearer, op, asked=caller.asked)
    except token.NoTime as exc:
        raise deny("this gateway was too busy to check the token", 503) from exc
    except token.Denied as exc:
        raise deny(because(exc.why), 403) from exc


def note_claimed_depth(caller: Caller, claimed: int | None, *, tool: str, context: str) -> None:
    """Keep the lie. Depth itself is counted from the signed chain.

    `claimed` is whatever the request body said, and it is not used for anything.
    An agent that under-reports its own depth is trying to buy itself another
    layer of delegation, which is a concrete instance of the agent-integrity
    failure SoK calls D1. Silently ignoring the field would throw that away.
    """
    if claimed is not None and claimed != caller.chain.depth:
        running.state.audit.append(
            mandate_id=caller.mandate_id, actor=caller.name, tool=tool,
            decision=Decision.DENIED, reason="claimed depth does not match the token chain",
            context=context,
            detail={"claimed_depth": claimed, "derived_depth": caller.chain.depth})
