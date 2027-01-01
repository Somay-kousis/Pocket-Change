"""What the gateway says about itself and about what it did."""

from __future__ import annotations

import base64
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from .. import funnel as funnels, providers, running
from ..audit import AuditTampered, Decision
from ..ledger import UnknownMandate
from ..monitor import Verdict
from ..running import capabilities
from .books import balance, ledger_or_none
from .paying import what_is_left
from .runs import REPLAYABLE
from .who import (
    bearer_token, for_the_console, identify, not_the_operator, require_operator, shows_a_token,
)

router = APIRouter()


@router.get("/status")
@router.get("/healthz")
def healthz() -> dict[str, Any]:
    return {
        "ok": True,
        "frozen": running.state.revocations.find() is not None,
        "rail": capabilities()["rail"],
        "books": {
            "store": running.state.records.name, "survives_restart": running.state.durable,
            "key": "kept" if running.state.keys.kept else "thrown away on exit"},
        "audit_entries": len(running.state.audit),
        "audit_head": running.state.audit.head[:16],
        # To check a log or a receipt with. Better taken from somewhere other than
        # the gateway you are checking.
        "audit_key": running.state.audit.key.public,
        "root_key": bytes(running.state.root_public_key.to_bytes()).hex(),
        # Added because the console had no way to know a ticked "semantic
        # monitor" box was sitting over a monitor that could not judge.
        "capabilities": capabilities(),
    }


@router.get("/mandates/{mandate_id}")
def mandate_state(request: Request, mandate_id: str) -> dict[str, Any]:
    """What is left. The whole mandate to the console, and to whoever holds a token
    of it, that token's own part."""
    account, cap, left = mandate_id, None, None
    if shows_a_token(request):
        caller, deny = identify(bearer_token(request), tool="balance", context="what is left",
                                 asked={"mandate_id": mandate_id})
        if caller.mandate_id != mandate_id:
            raise deny("this token is of another mandate", 403)
        if caller.chain.envelopes:
            account, cap = caller.chain.envelopes[-1]
            left = what_is_left(caller.chain, balance(mandate_id).available_paise)
    else:
        for_the_console(request)
    try:
        s = balance(account, cap)
    except UnknownMandate as exc:
        raise HTTPException(404, str(exc)) from exc
    return {
        "mandate_id": mandate_id,
        "cap_paise": s.cap_paise,
        "committed_paise": s.committed_paise,
        "reserved_paise": s.reserved_paise,
        # Less than the three above make it when somebody else has spent from the
        # same budget further up.
        "available_paise": s.available_paise if left is None else left,
    }


@router.get("/counterparties")
def counterparty_book() -> dict[str, Any]:
    """Everyone this gateway has actually paid.

    The point of contrast with `seller_reputation`, which reports what a seller
    says about itself. Nothing here came from outside this process.
    """
    try:
        rows = running.state.counterparties.all()
    except Exception:  # noqa: BLE001
        rows = []
    return {"counterparties": [r.as_dict() for r in rows], "count": len(rows)}


@router.get("/facts")
def facts(request: Request) -> dict[str, Any]:
    """What this system IS, derived rather than declared.

    The landing page used to hardcode its own headline numbers, and they went
    three releases stale: it advertised 258 tests against 372, 9 of 12 SoK
    vectors against 10, and a 0.164 ms enforcement figure that only holds for
    the in-memory ledger - a number the console beside it contradicted with
    3,600 ms. Every one of those drifted because a human had to remember to
    change them.

    So they are computed here, from the same objects the runtime uses. A bound
    added to funnel.Bounds shows up on the front page without anyone editing
    the front page.
    """
    from eval import vectors as sok

    # Five are fields on Bounds; cycles and conservation are enforced in _check
    # without a configurable limit, and are bounds all the same.
    bounds = len(funnels.Bounds.__dataclass_fields__) + 2

    live: dict[str, Any] = {}
    # How much business goes through here is not everybody's business.
    if (running.PUBLIC_DEMO and running.DEMO_TOKEN) or not_the_operator(request) is None:
        entries = running.state.audit.entries()
        live = {
            "mandates": sum(e.tool == "mandate" for e in entries),
            # A run also gets one entry of its own, about payments counted here already.
            # One for each order. A repeat that got its old receipt is allowed too.
            "payments": sum(e.tool == "pay" and "order_id" in e.detail for e in entries),
            "refused": sum(e.decision is Decision.DENIED and e.tool != "run" for e in entries),
            "held": sum(e.decision is Decision.ESCALATED and e.tool != "run" for e in entries),
            "audit_entries": len(entries), "chain_intact": running.state.audit.intact()}
        try:
            book = running.state.counterparties.all()
            live["counterparties"] = len(book)
            live["with_concerns"] = sum(1 for c in book if c.trouble)
        except Exception:  # noqa: BLE001
            pass                             # the front page says what it can

    return {
        "bounds": bounds,
        "sok": {**{status.replace(" ", "_"): n for status, n in sok.counts().items()},
                "total": len(sok.VECTORS)},
        "verdicts": [v.value for v in Verdict],
        "rail": capabilities()["rail"],
        "models": {
            "primary": "vertex" if providers.vertex_available() else "aistudio",
            "fallbacks": [p.name for p in providers.configured()],
        },
        "live": live,
    }


@router.get("/audit/checkpoint")
def audit_checkpoint() -> Response:
    """The signed head: how many entries, and one hash over all of them."""
    return Response(running.state.audit.head_note(), media_type="text/plain; charset=utf-8")


@router.get("/audit/consistency")
def audit_consistency(old: Annotated[int, Query(ge=0)]) -> dict[str, Any]:
    """What shows that the log behind an older head is the start of this one."""
    size = len(running.state.audit)
    if old > size:
        raise HTTPException(400, {"denied": f"the log has {size} entries"})
    return {"old": old, "new": size,
            "proof": [base64.b64encode(h).decode() for h in running.state.audit.consistency(old)]}


@router.get("/audit/lines")
def audit_lines(request: Request, start: Annotated[int, Query(ge=0)] = 0,
                count: Annotated[int, Query(ge=1, le=10_000)] = 10_000) -> Response:
    """Entries exactly as they are hashed, one to a line, for audit_verify.py."""
    require_operator(request, tool="audit")
    lines = running.state.audit.lines(start, count)
    return Response(b"".join(line + b"\n" for line in lines), media_type="application/x-ndjson")


@router.get("/audit/verify")
def verify_audit() -> dict[str, Any]:
    """The gateway checking itself, which is worth what that is worth.

    Each entry stores the hash of the one before it, so altering or removing one
    in place breaks every hash after it and is caught here. That the whole log was
    not rewritten is something only a head kept elsewhere can show: see
    /audit/checkpoint, the head in every receipt, and audit_verify.py, which
    checks all of it without asking this process anything.
    """
    try:
        running.state.audit.verify()
    except AuditTampered as exc:
        return {
            "ok": False,
            "entries": len(running.state.audit),
            "head": running.state.audit.head,
            "broken_at": str(exc),
            "proves": "nothing - the chain is broken",
        }
    return {
        "ok": True,
        "entries": len(running.state.audit),
        "head": running.state.audit.head,
        "signed_head": running.state.audit.head_note(),
        "proves": (
            "no entry was altered or removed in place, and this is the gateway checking "
            "itself. That the whole log was never rewritten takes an external anchor: a "
            "head you kept, and pocketchange audit-verify."
        ),
    }


@router.get("/incident/{audit_seq}")
def incident(audit_seq: int) -> dict[str, Any]:
    """Everything known about one payment, assembled for someone investigating it.

    The pieces already existed and were scattered: the entry is in /audit, the
    chain around it needs /audit/verify, what the monitor thought is buried in
    one entry's detail, and the delegation that led to it is spread across every
    earlier entry sharing a mandate. Answering "what happened here, and can I
    trust the answer" meant four calls and joining them by hand.

    Read-only, and deliberately so. An incident view that can change anything is
    a second way to move money, and this system already has one too many places
    where authority could accidentally live.

    It reports what it CANNOT establish as plainly as what it can. An audit tool
    that quietly presents a broken chain as a clean history is worse than no
    tool, because it converts an unanswered question into a false answer - the
    same failure as an unconfigured monitor recording `allow`.
    """
    entries = running.state.audit.entries()
    match = next((e for e in entries if e.seq == audit_seq), None)
    if match is None:
        raise HTTPException(404, f"no audit entry at seq {audit_seq}")

    # Is the record itself trustworthy? Asked first, because every answer below
    # is read out of this log and none of them mean anything if it was altered.
    try:
        running.state.audit.verify()
        chain_ok, broken_at = True, None
    except AuditTampered as exc:
        chain_ok, broken_at = False, str(exc)

    same_mandate = [e for e in entries if e.mandate_id == match.mandate_id]

    def summarise(e) -> dict[str, Any]:
        return {
            "seq": e.seq,
            "at": e.at.isoformat(),
            "actor": e.actor,
            "tool": e.tool,
            "decision": e.decision.value,
            "reason": e.reason,
            "amount_paise": e.amount_paise,
        }

    detail = match.detail or {}
    # Three states, not two. "The monitor was never consulted" and "the monitor
    # allowed this" are different facts and must not be printed the same way.
    verdict = detail.get("monitor")
    judgement = {
        "verdict": verdict or "not recorded",
        "reason": detail.get("monitor_reason", ""),
        "means": {
            "allow": "a monitor read this and approved it",
            "escalate": "a monitor objected, so a person was asked",
            "defer": "a monitor asked for a smaller amount",
            "skipped": "monitoring was switched off for this run",
            "unconfigured": "no monitor existed; this was NOT reviewed",
            "unavailable": "a monitor was asked and gave no answer; it has NOT reviewed this",
            "unreadable": "a monitor was asked and its answer could not be read; treat it as "
                          "NOT reviewed",
            "refused": "the monitor's provider would not read this payment; it was NOT reviewed",
            "fallback": "only a stand-in model saw this, and nobody has measured it as a "
                        "judge; treat it as NOT reviewed",
            "not-consulted": "held for another reason; no monitor judged it",
        }.get(verdict, "no verdict was recorded against this payment"),
    }

    return {
        "entry": summarise(match) | {"context": match.context, "detail": detail},
        "mandate": {
            "id": match.mandate_id,
            "intent": running.state.intents.get(match.mandate_id, "not recorded"),
            "ledger": ledger_or_none(match.mandate_id),
        },
        # The chain of authority that reached this payment, in order.
        "leading_to_it": [summarise(e) for e in same_mandate if e.seq < match.seq],
        "after_it": [summarise(e) for e in same_mandate if e.seq > match.seq],
        "judgement": judgement,
        "record": {
            "chain_intact": chain_ok,
            "broken_at": broken_at,
            "head": running.state.audit.head[:16],
            "prev_hash": match.prev_hash[:16],
            "proves": (
                "no entry was altered or removed in place"
                if chain_ok else "nothing - the chain is broken"
            ),
        },
        "replayable": audit_seq in REPLAYABLE,
    }


AUDIT_PAGE, MAX_AUDIT_PAGE = 500, 1_000


@router.get("/audit")
def audit_trail(mandate_id: str | None = None,
                limit: Annotated[int, Query(ge=1, le=MAX_AUDIT_PAGE)] = AUDIT_PAGE,
                before: Annotated[int | None, Query(ge=0)] = None) -> dict[str, Any]:
    """The trail Razorpay's brief asks to see. Denials included, deliberately.

    The newest part of it, oldest first. `older` is what to send as `before` for
    the part above. It used to answer with all of it, to every open page, every
    few seconds.
    """
    found = running.state.audit.entries(mandate_id)
    part = [e for e in found if before is None or e.seq < before]
    entries = part[-limit:]
    return {
        "intact": running.state.audit.intact(),
        "head": running.state.audit.head,
        "count": len(found),
        "older": entries[0].seq if len(part) > limit else None,
        "entries": [
            {
                "seq": e.seq,
                "at": e.at.isoformat(),
                # Needed to look up the ledger for a run. Its absence is why the
                # console showed no ceiling: it finds the mandate from the entry
                # written when the human authorised the spend, and that entry did
                # not say which mandate it opened.
                "mandate_id": e.mandate_id,
                "actor": e.actor,
                "tool": e.tool,
                "decision": e.decision.value,
                "reason": e.reason,
                "context": e.context,
                "amount_paise": e.amount_paise,
                "detail": e.detail,
            }
            for e in entries
        ],
    }
