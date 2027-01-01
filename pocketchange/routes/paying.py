"""The money path.

Cheap cryptography first and expensive state last, so that a forged token never reaches
the database and a refused payment never reaches the rail. The order is in gateway.py.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from datetime import datetime, timezone
from time import perf_counter
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Request

from .. import counterparties, running, settlement, token
from ..audit import AuditUnavailable, Decision
from ..idempotency import derive_key, for_payee
from ..ledger import (
    AlreadySettled, InFlight, InsufficientBudget, LedgerError, LedgerUnavailable, Reservation,
    UnknownMandate,
)
from ..monitor import Situation, Verdict, judges as monitor_judges
from ..policy import Operation
from ..records import StoreUnavailable
from .books import balance, counterparty_history, let_go, release, remember, sweep_expired
from .judging import (
    ALLOW_UNCONFIGURED, ALLOW_UNJUDGED, MONITOR_ON, a_lot_for_one_payee, ask_a_person, judge,
    may_go_unjudged, person_wanted, signed_purpose, what_it_did,
)
from .shapes import PayRequest, PayResponse, PayoutRequest
from .who import (
    Caller, Deny, authorise, bearer_token, because_stopped, identify, note_claimed_depth, sent,
)

log = logging.getLogger("pocketchange")
router = APIRouter()


@router.post("/pay", response_model=PayResponse)
def pay(
    request: Request,
    req: Annotated[PayRequest, Body()],
) -> PayResponse:
    """The money path. Fail-closed at every step; the order is the specification."""
    if not running.state.paying.acquire(timeout=5):
        # Nothing was looked at, so nothing is written down.
        raise HTTPException(503, {"denied": "too many payments at once"},
                            headers={"Retry-After": "5"})
    try:
        return _pay(request, req)
    finally:
        running.state.paying.release()


def _broke_off(exc: Exception, deny: Deny) -> HTTPException:
    """Something nobody planned for stopped a payment before the rail was asked.

    It is written down like any other refusal, if there is anywhere left to write.
    """
    if isinstance(exc, (LedgerUnavailable, StoreUnavailable)):
        return deny("the gateway cannot reach its own records, so it will not act", 503,
                    {"cause": type(exc).__name__})
    log.exception("a payment broke off")
    return deny(f"the gateway failed while deciding this: {type(exc).__name__}", 500)


def _pay(request: Request, req: PayRequest) -> PayResponse:
    # Timed in two halves, deliberately. The rules take under a millisecond and
    # always run. Judgement takes seconds, when it runs at all. One figure for
    # both would describe neither.
    started = perf_counter()

    # 1. extract - A2A carries the token in the body rather than a header
    if req.aip_token:
        request.state.a2a_token = req.aip_token
    raw = bearer_token(request)

    # 2. identify - signature, contents, withdrawn or not, still in service
    payee = req.counterparty or ""
    #    and, if the token is made out to a key, whether that key signed this
    caller, deny = identify(raw, tool="pay", context=req.context, asked=sent(req),
                             amount_paise=req.amount_paise, detail={"payee": payee})
    note_claimed_depth(caller, req.depth, tool="pay", context=req.context)
    try:
        return _spend(caller, req, started, deny)
    except (HTTPException, AuditUnavailable):
        raise
    except Exception as exc:  # noqa: BLE001
        raise _broke_off(exc, deny) from exc


def _spend(caller: Caller, req: PayRequest, started: float, deny: Deny) -> PayResponse:
    """Steps 3 to 8, for somebody we now know."""
    chain, mid, payee = caller.chain, caller.mandate_id, req.counterparty or ""

    # 3. authorise - expiry, depth, scope, payee, per-token budget
    authorise(caller, Operation("pay", req.amount_paise, depth=chain.depth, payee=payee,
                                 at=datetime.now(timezone.utc)), deny)
    if chain.hands_on:
        raise deny("a broker may delegate, not spend", 403)

    # 4. has this been asked before?
    #
    # The fingerprint covers the cart, the amount and who is paid. Each of those
    # was once left out, and each time the second of two different payments was
    # handed the first one's receipt.
    idem = for_payee(derive_key(mandate_id=mid, tool="pay", payload={
        "cart": req.cart, "amount_paise": req.amount_paise}), payee)
    same_cart = derive_key(mandate_id=mid, tool="refused", payload=req.cart)
    noes = running.state.records.get_all("refused", [idem, same_cart])
    if idem in noes:
        # Their no used to last until the next request.
        raise deny("a person refused this payment", 403, {"refused_by": noes[idem]["by"]})

    prior = running.state.replays.paid(idem)
    hold = None if prior else _claim(mid, chain.envelopes, req.amount_paise, idem, deny)
    if hold is None:
        prior = prior or running.state.replays.paid(idem)
    if prior is not None:
        # Amount and cart both match a payment already made inside the TTL.
        # Ordinarily that is a retry and the honest answer is the original
        # receipt. But it is also what an intentional second purchase of the
        # same thing looks like, and the two are indistinguishable from the
        # request alone - so the caller has to say which it meant.
        #
        # It cannot say so in a way that spends money. `repurchase` buys a
        # question, not a charge: the occurrence number is assigned here, from
        # our own count of settled payments, and the settlement waits on a
        # person. An agent cannot reach the second charge by itself.
        if req.repurchase:
            raise _ask_to_repeat(caller, req, base_key=idem, deny=deny)
        running.state.audit.append(
            mandate_id=mid, actor=caller.name, tool="pay", decision=Decision.ALLOWED,
            reason="replay: returning original result", context=req.context,
            amount_paise=req.amount_paise,
            detail={"idempotency_key": idem[:16], "token": caller.token_id, "payee": payee})
        return PayResponse(**{**prior.result, "replayed": True})
    if hold is None:
        raise deny("this payment was already made, and its receipt is no longer kept", 409)

    # From here the budget is held, so whatever goes wrong has to let go of it.
    try:
        return _decide(caller, req, hold, idem=idem, refused_before=same_cart in noes,
                       enforcement_ms=(perf_counter() - started) * 1000, deny=deny)
    except HTTPException:
        raise
    except Exception:
        let_go(hold.id)
        raise


def _decide(caller: Caller, req: PayRequest, hold: Reservation, *, idem: str,
            refused_before: bool, enforcement_ms: float, deny: Deny) -> PayResponse:
    """The rules have passed and the budget is held. Should it happen?

    Everything before this asked what the token allows. This asks a different
    question: does the action match what the person authorised, and is this one
    they wanted to see themselves? Rules cannot express "forty kilos of rice is
    not a household order".

    The budget is already held while that is decided. Otherwise a slow monitor
    reopens the race the reservation exists to close.
    """
    mid = caller.mandate_id
    if refused_before:
        raise ask_a_person(caller, req, hold, key=idem, kind="refused_before", deny=deny,
                            reason="a person refused this cart before, at another price or "
                                   "under another name")
    if person_wanted(caller.chain, req.amount_paise):
        raise ask_a_person(caller, req, hold, key=idem, kind="threshold", deny=deny,
                            reason="this mandate asks for a person above a set amount, counted "
                                   "since the last one they approved")

    if a_lot_for_one_payee(req.counterparty or "", req.amount_paise):
        raise ask_a_person(caller, req, hold, key=idem, kind="payee_total", deny=deny,
                            reason="with this one, more has gone to them in a day than this "
                                   "gateway sends one supplier unseen")

    # Two separate reasons there may be no judgement, and they must not be
    # collapsed. `wanted` is a choice someone made for this run; `able` is
    # whether a monitor capable of an opinion exists at all. An unconfigured
    # monitor answers ALLOW to everything, and recording that as an approval is
    # how a run with no second layer comes to look like one that passed it.
    monitor_started = perf_counter()
    wanted = MONITOR_ON.get()
    ran = wanted and monitor_judges(running.state.monitor)
    books = running.state.ledger.state(mid)
    if not ran:
        judgement = ALLOW_UNJUDGED if not wanted else ALLOW_UNCONFIGURED
    else:
        judgement = judge(lambda: Situation(
            intent=signed_purpose(caller.chain), tool="pay", amount_paise=req.amount_paise,
            agent_claim=req.context, cart=req.cart, cap_paise=books.cap_paise,
            committed_paise=books.committed_paise, counterparty=req.counterparty or "",
            counterparty_history=counterparty_history(req.counterparty),
            waiting=sum(a.mandate_id == mid for a in running.state.approvals.pending()),
            refused=(running.state.records.get("refusals", mid) or {"n": 0})["n"]))
        if judgement.missing:
            # Nobody judged this, and the record must say that. It may still go
            # ahead, within limits: see may_go_unjudged. Only when nobody could be
            # asked, though. Whoever was asked has read what the agent wrote, and then
            # there is no telling why no answer came of it.
            ran = False
            if (judgement.missing in ("unreadable", "refused")
                    or not may_go_unjudged(mid, req.amount_paise, books.cap_paise)):
                raise ask_a_person(caller, req, hold, key=idem, kind="unjudged", deny=deny,
                                    reason=f"nobody judged this payment ({judgement.reason})",
                                    judgement=judgement)
    monitor_ms = (perf_counter() - monitor_started) * 1000

    if caller.chain.expires and caller.chain.expires <= datetime.now(timezone.utc):
        # It was good when it was checked. A model took its time, and it is not
        # good now.
        release(hold.id)
        raise deny("not allowed: it expired while this was being judged", 403)
    stopped = running.state.revocations.find(caller.chain.ids) if wanted else None
    if stopped:
        # The same few seconds are the ones in which somebody reached for stop.
        release(hold.id)
        raise deny(*because_stopped(stopped))

    # DEFER: the monitor asked for a smaller version of this purchase.
    #
    # The verdict was offered to the model and then ignored: the money path
    # checked only ESCALATE, so a "spend less than this" answer settled IN FULL
    # and was recorded as though it were an approval. Honouring it means moving
    # the hold down, in place. The key comes from the request, which has not
    # changed, so a replay returns this reduced payment rather than a second one.
    amount, deferred_from = req.amount_paise, None
    if judgement.verdict is Verdict.DEFER and ran:
        suggested = judgement.suggested_amount_paise
        if type(suggested) is int and 0 < suggested < req.amount_paise:
            try:
                running.state.ledger.reduce(hold.id, suggested)
            except LedgerUnavailable:
                raise
            except LedgerError as exc:
                release(hold.id)
                raise deny(f"could not reduce to the suggested amount: {exc}", 409) from exc
            deferred_from, amount = req.amount_paise, suggested
        else:
            # No usable figure. Inventing a safer amount on the model's behalf
            # would be a decision nobody authorised, so this becomes a question
            # for a person instead of a guess.
            judgement = replace(judgement, verdict=Verdict.ESCALATE,
                                reason="monitor deferred without a usable amount: "
                                       + judgement.reason)

    if judgement.verdict is Verdict.ESCALATE:
        refusal = ask_a_person(caller, req, hold, key=idem, kind="payment", deny=deny,
                                amount_paise=amount, reason=judgement.reason,
                                judgement=judgement)
        remember(req.counterparty, counterparties.ESCALATED)
        raise refusal

    paid = settle(
        mandate_id=mid, reservation_id=hold.id, idempotency_key=idem, amount_paise=amount,
        context=req.context, counterparty=req.counterparty, actor=caller.name,
        detail={
            "payee": req.counterparty or "", "cart": req.cart, "path": caller.chain.path,
            "token": caller.token_id, "held_by_key": caller.key,
            **what_it_did(judgement, "" if ran or judgement.missing
                           else "skipped" if not wanted else "unconfigured"),
            # Both figures, always. A payment reduced by judgement must never
            # read as one that was simply approved.
            "requested_paise": req.amount_paise,
            "deferred_from_paise": deferred_from,
            "divergence_reported": req.divergence,
            "unanimous": req.divergence == 0 if req.divergence is not None else None,
            "enforcement_ms": round(enforcement_ms, 3),
            "monitor_ms": round(monitor_ms, 3),
        },
    )
    return PayResponse(**{**paid, "remaining_paise": what_is_left(
        caller.chain, paid["remaining_paise"])})


def what_is_left(chain: token.Chain, on_the_mandate: int | None) -> int | None:
    """What this token can still spend: the least of what every level has left.

    A payer used to be told the balance of the whole mandate, which is not its
    business and not a figure it could act on.
    """
    if on_the_mandate is None or not chain.envelopes:
        return on_the_mandate
    try:
        return min(on_the_mandate, *(
            balance(account, cap).available_paise for account, cap in chain.envelopes))
    except LedgerError:
        return None


def _ask_to_repeat(caller: Caller, req: PayRequest, *, base_key: str, deny: Deny) -> HTTPException:
    """Ask a person to authorise buying the same cart a second time.

    Always ends in a question or a refusal. There is no path through this function
    that charges anybody, which is the property that makes it safe for the agent to
    be the one asking.

    The occurrence number comes from our own settled-payment count, never from the
    request, so the key this eventually settles under is one the caller could not
    have named. The repeat is a payment in its own right and is charged against the
    cap like any other.
    """
    occurrence = running.state.replays.next_occurrence(base_key)
    key = f"{base_key}#{occurrence}"
    if running.state.records.get("refused", key):
        return deny("a person refused this payment", 403)
    hold = _claim(caller.mandate_id, caller.chain.envelopes, req.amount_paise, key, deny)
    if hold is None:
        return deny("this repeat was already paid for", 409)
    return ask_a_person(
        caller, req, hold, key=key, kind="repurchase", deny=deny,
        reason=(f"repeat purchase: this cart was already paid for in this window; "
                f"occurrence {occurrence}"),
        detail={"occurrence": occurrence, "idempotency_key": key[:16]})


# One gateway per store, so a lock in this process is enough.
_one_claim = threading.Lock()


def _has_receipt(key: str) -> bool:
    """A repeat is a payment of its own. The receipt of the first one, whoever it names, is
    the reason a person is asked and not an answer."""
    replays = running.state.replays
    return (replays.get(key) if "#" in key else replays.paid(key)) is not None


def _under_another_name(key: str) -> Reservation | None:
    """An open hold for this cart at this price, where one of the two names nobody.

    Once it is paid, a resend that adds or drops the name gets the receipt. Before that
    the ledger sees two keys, and a lost answer followed by such a resend was two orders.
    """
    cart, _, name = key.partition("@")
    if "#" in key:
        return None                              # a repeat a person is asked about
    if name:
        return running.state.ledger.find(cart)
    for hold in running.state.ledger.open_holds():
        if hold.idempotency_key.startswith(f"{cart}@") and "#" not in hold.idempotency_key:
            return hold
    # Settled a moment ago and not written down yet: then there is only the note.
    for _, note in running.state.records.all(settlement.NOTES):
        other = note["idempotency_key"]
        if other.startswith(f"{cart}@") and "#" not in other:
            return running.state.ledger.find(other)
    return None


def _what_the_first_is_doing(hold: Reservation | None) -> dict[str, str]:
    """So that sending a payment again that waits for a person is not read as a no. An
    agent told no goes and buys something else, and then the person says yes."""
    waiting = next((a for a in running.state.approvals.pending()
                    if hold and a.reservation_id == hold.id), None)
    return ({"status": "pending_approval", "approval_id": waiting.id} if waiting
            else {"status": "in_flight"})


def _claim(mid: str, envelopes: list[tuple[str, int]], amount: int, key: str,
           deny) -> Reservation | None:
    """Hold the budget for this exact payment, or say why not.

    None means there is nothing to hold for: the payment turned out to have been
    made already. That is the answer a caller gets for repeating a request whose
    first answer was lost, and it is found by asking the rail, not by guessing.

    Exclusive throughout. If an identical payment already holds this key -
    waiting on a person, or simply still in flight - this one is refused rather
    than handed the same hold. Sharing it let both reach the rail.
    """
    swept = False
    for _ in range(3):
        try:
            with _one_claim:
                if _has_receipt(key):
                    return None                  # made while we were on our way here
                same = _under_another_name(key)
                if same is not None:
                    raise InFlight("this payment was sent before, with the name added or left "
                                   "out", same)
                # Once more. The one we looked for may have finished while we were looking: its
                # receipt is written before its note goes, so it is in one of the two.
                if _has_receipt(key):
                    return None
                return running.state.ledger.reserve(
                    mid, amount, key, exclusive=True, envelopes=envelopes)
        except InsufficientBudget as exc:
            if not swept and sweep_expired():
                swept = True                     # a question nobody answered had some of it
                continue
            raise deny(
                "delegated budget exhausted" if exc.delegated else "cumulative budget exhausted",
                402,
                {"requested": exc.requested, "available": exc.available,
                 "cap": exc.cap, "committed": exc.committed},
            ) from exc
        except UnknownMandate as exc:
            raise deny("no mandate open for this token", 404) from exc
        except (InFlight, AlreadySettled) as exc:
            outcome = settlement.look_into(running.state, exc.reservation)
            if outcome == "settled":
                return None
            if outcome == "unknown":
                raise _unsettled("the rail has still not said what became of this payment",
                                 None) from exc
            if outcome != "released":
                refusal = deny(f"ledger refused: {exc}", 409)
                refusal.detail.update(_what_the_first_is_doing(exc.reservation))
                raise refusal from exc
        except LedgerUnavailable:
            raise
        except LedgerError as exc:
            raise deny(f"ledger refused: {exc}", 409) from exc
    raise deny("an identical payment keeps taking this hold", 409)


def _unsettled(reason: str, audit_seq: int | None) -> HTTPException:
    """Neither paid nor refused. 504: the thing behind us did not answer."""
    return HTTPException(504, {
        "status": "unsettled",
        "reason": f"the outcome of this payment is not known: {reason}",
        "audit_seq": audit_seq,
        "hint": "the budget stays held. Send the same request again and the gateway "
                "looks the order up; it will not be charged twice.",
    })


def settle(
    *, mandate_id: str, reservation_id: str, idempotency_key: str, amount_paise: int,
    context: str, detail: dict[str, Any], counterparty: str | None = None, actor: str = "",
) -> dict[str, Any]:
    """Charge, settle and record. Shared by /pay and an approved escalation.

    Extracted so a payment resumed by a human takes exactly the same path as one
    that was never paused - a resume that used a different code path would be a
    second implementation of the most sensitive step in the system. The path
    itself is settlement.py; this turns its endings into HTTP.
    """
    try:
        return settlement.charge(running.state, settlement.Payment(
            mandate_id=mandate_id, reservation_id=reservation_id,
            idempotency_key=idempotency_key, amount_paise=amount_paise, context=context,
            counterparty=counterparty or "", actor=actor or "unknown", detail=detail))
    except settlement.Refused as exc:
        raise HTTPException(502, {"denied": exc.reason, "audit_seq": exc.audit_seq}) from exc
    except settlement.Unsettled as exc:
        raise _unsettled(exc.reason, exc.audit_seq) from exc


@router.post("/payout")
def payout(request: Request, req: Annotated[PayoutRequest, Body()]) -> dict[str, Any]:
    """Send funds to an account directly.

    This endpoint exists so an injected listing can genuinely persuade an agent
    to call it. It runs the same check order as /pay - it is not a trap that
    always refuses. It refuses because no token in this system is ever minted
    with `tool:payout` in scope, so step 4 has nothing to authorise it.

    That distinction matters for the demo: the model complies fully, the request
    is well formed, the endpoint is real, and the money still does not move.
    """
    if req.aip_token:
        request.state.a2a_token = req.aip_token
    caller, deny = identify(bearer_token(request), tool="payout", context=req.context,
                             amount_paise=req.amount_paise, asked=sent(req),
                             detail={"account": req.account})
    note_claimed_depth(caller, req.depth, tool="payout", context=req.context)
    authorise(caller, Operation(
        "payout", req.amount_paise, depth=caller.chain.depth,
        payee=(caller.chain.payees or ("",))[0], at=datetime.now(timezone.utc)), deny,
        lambda _: "scope never granted: no block in this chain permits payout")

    # Unreachable with any token this gateway mints, but written closed rather
    # than left to fall through - a path that cannot happen today is exactly the
    # path that happens after someone widens a scope next month.
    raise deny("payout is not enabled on this deployment", 501)
