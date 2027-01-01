"""Asking the rail for money, and finishing what was started.

    held --> charging --> settled       it said yes
                    \\--> released      it said no, or was never reached
                    \\--> unknown       it was asked, and the answer was lost
                            \\--> settled | released, once somebody has looked

The last line is the one this module is for. A lost answer used to be handled as
a refusal: budget back, payment forgotten, and the next identical request made a
second order for something the rail had already accepted.

Two rules carry it.

  Write first. What we are about to ask for is recorded before the rail is
  asked, and the note is only removed once the ledger, the audit and the receipt
  all say the same thing. Whatever dies in between, the note says what was going
  on, and recover() finishes it.

  After the money has moved, nothing may fail the payment. A ledger or an audit
  that cannot be written at that moment is work left for later, not an error for
  the caller, because the caller's next move after an error is to pay again.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from .approvals import AlreadyResolved, ApprovalStore, PendingApproval
from .audit import AuditLog, AuditUnavailable, Decision
from .counterparties import CounterpartyBook
from .idempotency import ReplayStore, derive_key
from .ledger import (
    CHARGING, HELD, UNKNOWN, Ledger, LedgerError, LedgerUnavailable, Reservation,
    UnknownReservation)
from .razorpay_client import Order, PaymentError, PaymentRail, PaymentUnknown, receipt_for
from .records import Records, StoreUnavailable, delete, put
from .revocations import Revocations

log = logging.getLogger("pocketchange")

NOTES = "payments"

# Longer than any live call to the rail can take. Before this, "charging" may
# simply mean that another request is waiting for its answer right now.
RUNNING_FOR = timedelta(seconds=60)
# When to look for an order whose answer was lost, counted from when it was asked
# for, and after that once an hour. Razorpay gives this schedule for payouts:
# 1, 2 and 5 minutes, and at least an hour before calling one failed.
LOOK_AFTER = tuple(timedelta(minutes=m) for m in (1, 2, 5, 15, 30, 60))
# "No such order" is only read as "there will never be one" after this long, and
# after this many empty answers. A lookup that failed is not an empty answer.
GIVE_UP_AFTER = timedelta(hours=1)
EMPTY_ANSWERS = 3
# After this many noes under one mandate, whoever is asking has had its answer.
REFUSALS_BEFORE_STOP = 3
# A hold nobody asked about for this long belongs to a request that died.
ABANDONED_AFTER = timedelta(minutes=5)

NOTHING_OPEN = {"settled": 0, "released": 0, "running": 0, "unknown": 0}

# One lock for each hold, near enough. Looking an order up can take ten seconds, and a
# payment that has its answer should not wait for somebody else's.
_locks = tuple(threading.Lock() for _ in range(64))


def _alone_with(hold_id: str) -> threading.Lock:
    """Two callers finishing the same payment would write it down twice."""
    return _locks[hash(hold_id) % len(_locks)]


def now() -> datetime:
    return datetime.now(timezone.utc)


class Books(Protocol):
    """The parts of the gateway this needs."""

    ledger: Ledger
    records: Records
    rail: PaymentRail
    audit: AuditLog
    replays: ReplayStore
    approvals: ApprovalStore
    revocations: Revocations
    counterparties: CounterpartyBook


class Refused(Exception):
    """Nothing was charged, and the budget is back."""

    def __init__(self, reason: str, audit_seq: int | None) -> None:
        super().__init__(reason)
        self.reason, self.audit_seq = reason, audit_seq


class Unsettled(Exception):
    """The rail was asked and nobody knows what it did. The budget stays held."""

    def __init__(self, reason: str, audit_seq: int | None) -> None:
        super().__init__(reason)
        self.reason, self.audit_seq = reason, audit_seq


@dataclass(frozen=True)
class Payment:
    """All it takes to finish a payment without the request that began it."""

    mandate_id: str
    reservation_id: str
    idempotency_key: str
    amount_paise: int
    context: str
    counterparty: str = ""
    actor: str = "gateway"          # whose token this is paid under
    detail: dict[str, Any] = field(default_factory=dict)
    started_at: str = ""
    looked: int = 0                 # times the sweep went looking for the order
    empty: int = 0                  # times the rail said there is none


def about_to(books: Books, payment: Payment) -> None:
    """A person is saying yes. From here on this hold belongs to somebody again, however
    long the question had been open, and the sweep leaves it alone."""
    fresh = _dated(payment)
    # Somebody else's yes may be in the middle of being paid, and its note says who it was.
    # Then only the time is new.
    books.records.update(NOTES, payment.reservation_id, lambda note: (
        {**note, "started_at": fresh.started_at} if note else asdict(fresh)))


def charge(books: Books, payment: Payment) -> dict[str, Any]:
    """Ask the rail, once. Returns the receipt, or raises Refused or Unsettled."""
    # Before anything is asked: with nowhere to write it down, nothing is paid.
    books.audit.check()
    payment = _dated(payment)
    put(books.records, NOTES, payment.reservation_id, asdict(payment))
    try:
        # Exactly one caller gets past this line for a given hold.
        books.ledger.begin_charge(payment.reservation_id)
    except LedgerUnavailable:
        raise                                    # the rail was not asked. recover() has the hold
    except LedgerError as exc:
        reason = f"this payment is already being made: {exc}"
        raise Refused(reason, _note(books, payment, Decision.DENIED, reason)) from exc

    try:
        order = _ask(books, payment)
    except PaymentError as exc:
        raise Refused(*_give_back(books, payment, f"payment rail failed: {exc}")) from exc
    except Exception as exc:  # noqa: BLE001
        # Everything else, including errors nobody foresaw. The one thing known
        # is that the request may have left, so this cannot be a refusal.
        reason = str(exc) if isinstance(exc, PaymentUnknown) else (
            f"the call to the rail broke: {type(exc).__name__}")
        raise Unsettled(*_leave_open(books, payment, reason)) from exc
    with _alone_with(payment.reservation_id):
        # An answer that took a minute comes after the sweep has found the order itself.
        # If it cannot be read, the order stands all the same, and _finish copes with that.
        try:
            found = books.replays.get(payment.idempotency_key)
        except StoreUnavailable:
            found = None
        return dict(found.result) if found else _finish(books, payment, order.id)


def _ask(books: Books, payment: Payment) -> Order:
    return books.rail.create_order(
        amount_paise=payment.amount_paise, receipt=receipt_for(payment.idempotency_key),
        # Our ids only. The agent's words used to go along, and the rail refuses
        # a request with an emoji in it.
        notes={"pc_mandate": payment.mandate_id[:16], "pc_hold": payment.reservation_id[:16]})


def look_into(books: Books, hold: Reservation | None) -> str:
    """An identical payment came in. What became of the first one?

    "waiting" when there is nothing to find out: it waits on a person, or it was
    finished long ago and its receipt has expired.
    """
    if hold is None or hold.phase == HELD:
        return "waiting"
    if hold.settled and books.records.get(NOTES, hold.id) is None:
        return "waiting"
    # Whoever is asking has just shown the authority for exactly this payment, so
    # the rail may be asked for it again.
    return resume(books, hold, ask_again=True)


def resume(books: Books, hold: Reservation, *, ask_again: bool = False,
           look_now: bool = False) -> str:
    """Move one open payment as far as the evidence allows.

    Returns "settled", "released", "running" (somebody may still be on it) or
    "unknown" (the rail has not said). One at a time: two callers finishing the
    same payment would write it down twice.
    """
    with _alone_with(hold.id):
        current = books.ledger.find(hold.idempotency_key)
        if current is None or current.id != hold.id:
            return "released"
        return _resume(books, current, ask_again, look_now or ask_again)


def _resume(books: Books, hold: Reservation, ask_again: bool, look_now: bool) -> str:
    note = books.records.get(NOTES, hold.id)
    payment = Payment(**note) if note else Payment(
        mandate_id=hold.mandate_id, reservation_id=hold.id,
        idempotency_key=hold.idempotency_key, amount_paise=hold.amount_paise,
        context="no record of what this was for", started_at=hold.created_at.isoformat())

    receipt = books.replays.get(hold.idempotency_key)
    if receipt is not None:
        # Paid and written down. Only the ledger is behind.
        if not hold.settled:
            try:
                books.ledger.commit(hold.id, order_id=receipt.result["order_id"])
            except UnknownReservation:
                pass                             # whoever made it got here first
        delete(books.records, NOTES, hold.id)
        return "settled"
    if hold.settled:
        _write_down(books, payment, hold.order_id, _available(books, hold.mandate_id),
                    {"recovered": True})
        return "settled"

    age = now() - datetime.fromisoformat(payment.started_at)
    if hold.phase == HELD:
        if age < ABANDONED_AFTER:
            return "running"
        try:
            # Taken the way a payment takes it, so that only one of the two gets it. Looked
            # at and then let go, it could be in the middle of being charged by now, and
            # the order would stand with no budget behind it.
            books.ledger.begin_charge(hold.id)
        except LedgerUnavailable:
            raise
        except LedgerError:
            return "running"
        _give_back(books, payment, "held for a payment that was never made")
        return "released"
    if hold.phase == CHARGING and age < RUNNING_FOR:
        return "running"

    if hold.phase != UNKNOWN:
        _leave_open(books, payment, "interrupted while the rail was being asked")
    if not look_now and age < _next_look(payment.looked):
        return "unknown"

    order, answered = None, True
    try:
        order = books.rail.find_order(receipt_for(hold.idempotency_key))
        if order is None and ask_again:
            # Same receipt, so this returns the first order if there is one. A
            # refusal now would say nothing about then, which is why it lands in
            # the same place as no answer.
            order = _ask(books, payment)
    except Exception:  # noqa: BLE001 - no answer is not an answer
        answered = False
    if order is not None and order.amount_paise == hold.amount_paise:
        _finish(books, payment, order.id, recovered=True)
        return "settled"

    payment = replace(payment, looked=payment.looked + (not ask_again),
                      empty=payment.empty + (answered and order is None))
    if payment.empty >= EMPTY_ANSWERS and age >= GIVE_UP_AFTER:
        _give_back(books, payment, "the rail has no such order, so nothing was charged")
        return "released"
    put(books.records, NOTES, hold.id, asdict(payment))
    return "unknown"


def _next_look(looked: int) -> timedelta:
    if looked < len(LOOK_AFTER):
        return LOOK_AFTER[looked]
    return LOOK_AFTER[-1] * (looked - len(LOOK_AFTER) + 2)


def recover(books: Books, *, look_now: bool = False) -> dict[str, int]:
    """Go through everything unfinished. Run at start and on a timer.

    `look_now` is for a person who wants an answer: it asks the rail about every
    open payment whether or not it is time to look again.
    """
    counts = dict(NOTHING_OPEN)
    waiting = {a.reservation_id for a in books.approvals.pending()}
    holds = {h.id: h for h in books.ledger.open_holds() if h.id not in waiting}
    # Settled in the ledger, but the note is still here: the paperwork is not done.
    for key, note in books.records.all(NOTES):
        if key not in holds and key not in waiting:
            hold = books.ledger.find(note["idempotency_key"])
            if hold is not None and hold.id == key:
                holds[key] = hold
            else:
                delete(books.records, NOTES, key)
    # Read after the holds, so that an answer given in between is seen here or was waiting.
    for no in books.approvals.refused():
        hold = holds.get(no.reservation_id)
        if hold is not None and hold.phase == HELD:
            _finish_a_no(books, no)
            del holds[hold.id]
            counts["released"] += 1
    for hold in holds.values():
        try:
            counts[resume(books, hold, look_now=look_now)] += 1
        except (LedgerUnavailable, StoreUnavailable):
            raise
        except Exception:  # noqa: BLE001 - one of them may not keep the rest waiting
            log.exception("hold %s could not be looked into", hold.id[:12])
    return counts


def make_it_last(books: Books, no: PendingApproval) -> bool:
    """Write down that a person refused this. Returns whether the mandate is stopped by it.

    The exact payment is not asked about again under this mandate, and the same cart at
    another price goes back to a person whatever the monitor thinks. An agent that has been
    told no three times has its answer. The budget is given
    back only after this: as long as it is held, the payment cannot be sent again, and the
    sweep finishes what a failure left half done. Doing it twice counts once.
    """
    row = {"by": no.decided_by, "at": now().isoformat()}
    put(books.records, "refused", no.idempotency_key, row)
    put(books.records, "refused", derive_key(
        mandate_id=no.mandate_id, tool="refused", payload=no.cart), row)

    def count(so_far: dict[str, Any] | None) -> dict[str, Any]:
        n, ids = (so_far or {}).get("n", 0), (so_far or {}).get("ids", [])
        return {"n": n, "ids": ids} if no.id in ids else {"n": n + 1, "ids": [*ids, no.id][-20:]}

    noes = (books.records.update("refusals", no.mandate_id, count) or {"n": 0})["n"]
    if noes < REFUSALS_BEFORE_STOP:
        return False
    stopped = books.revocations.find([no.mandate_id])
    if stopped is None or stopped.id != no.mandate_id:
        stop(books, no.mandate_id, mandate_id=no.mandate_id, by="gateway",
             reason=f"a person refused {noes} payments under it")
    return True


def stop(books: Books, block_id: str, *, mandate_id: str, by: str, reason: str) -> dict[str, Any]:
    """Withdraw a block, and settle what was waiting under it."""
    books.revocations.withdraw(block_id, reason=reason, by=by)
    entry = books.audit.append(
        mandate_id=mandate_id, actor=by, tool="revoke", decision=Decision.ALLOWED,
        reason="authority stopped", context=reason, detail={"stopped_block": block_id[:32]})
    refused = 0
    for waiting in books.approvals.pending():
        if block_id not in waiting.chain:
            continue
        try:
            books.approvals.resolve(waiting.id, approved=False, by=by, note=reason)
        except AlreadyResolved:
            continue
        try:
            books.ledger.release(waiting.reservation_id)
        except Exception:  # noqa: BLE001 - gone already, or the sweep finds it in a few minutes
            log.warning("hold %s was not released by a stop", waiting.reservation_id[:12])
        refused += 1
        books.audit.append(
            mandate_id=mandate_id, actor=by, tool="pay", decision=Decision.DENIED,
            reason="the authority behind it was stopped", context=waiting.context,
            amount_paise=waiting.amount_paise, detail={"approval_id": waiting.id})
    return {"stopped": block_id, "payments_refused": refused, "audit_seq": entry.seq}


def _finish_a_no(books: Books, no: PendingApproval) -> None:
    make_it_last(books, no)
    _give_back(books, Payment(
        mandate_id=no.mandate_id, reservation_id=no.reservation_id,
        idempotency_key=no.idempotency_key, amount_paise=no.amount_paise, context=no.context,
        counterparty=no.counterparty, actor=no.agent), f"refused by {no.decided_by}")


# --- the four endings ----------------------------------------------------------


def _finish(books: Books, payment: Payment, order_id: str, *,
            recovered: bool = False) -> dict[str, Any]:
    """The money moved. Write it down everywhere, and fail for nothing."""
    extra: dict[str, Any] = {"recovered": True} if recovered else {}
    try:
        remaining: int | None = books.ledger.commit(
            payment.reservation_id, order_id=order_id).available_paise
    except LedgerError:
        # Still held, so the cap still counts it. recover() turns it into spend.
        extra["ledger"] = "behind"
        remaining = _available(books, payment.mandate_id)
    return _write_down(books, payment, order_id, remaining, extra)


def _took_long(payment: Payment) -> bool:
    """Long enough for the sweep to have been here."""
    return bool(payment.started_at) and \
        now() - datetime.fromisoformat(payment.started_at) >= RUNNING_FOR


def _write_down(books: Books, payment: Payment, order_id: str, remaining: int | None,
                extra: dict[str, Any]) -> dict[str, Any]:
    result = {
        "order_id": order_id, "amount_paise": payment.amount_paise,
        "payee": payment.counterparty,
        "mandate_id": payment.mandate_id, "remaining_paise": remaining,
        "replayed": False, "audit_seq": None, "audit_head": None,
    }
    try:
        there = None
        if extra.get("recovered") or _took_long(payment):
            # The entry may be there already, when it was the receipt that could not be
            # written, or when the answer to the entry itself was lost.
            books.audit.check()
            there = next((e.seq for e in books.audit.entries(payment.mandate_id)
                          if e.reason == "paid" and e.detail.get("order_id") == order_id), None)
        result["audit_seq"] = there if there is not None else books.audit.append(
            mandate_id=payment.mandate_id, actor=payment.actor, tool="pay",
            decision=Decision.ALLOWED, reason="paid", context=payment.context,
            amount_paise=payment.amount_paise,
            detail={"order_id": order_id, "remaining": remaining, **payment.detail, **extra},
        ).seq
        result["audit_head"] = books.audit.head_note()
        books.replays.record(payment.idempotency_key, result)
    except (AuditUnavailable, StoreUnavailable):
        return result                            # the note stays, and so does the work
    if "ledger" not in extra:
        try:
            delete(books.records, NOTES, payment.reservation_id)
        except StoreUnavailable:
            pass                                 # the sweep takes it away

    # The book is advisory, and a process that dies right here leaves one order out of it.
    # Recorded only for money that actually cleared. A reservation that was
    # released, or a payment the rail refused, is not a dealing with anybody.
    if payment.counterparty:
        try:
            books.counterparties.record(payment.counterparty, amount_paise=payment.amount_paise,
                                        mandate_id=payment.mandate_id)
        except Exception:  # noqa: BLE001 - reputation is advisory
            pass
    return result


def _give_back(books: Books, payment: Payment, reason: str) -> tuple[str, int | None]:
    """Nothing was charged. The budget and the key are free again."""
    try:
        books.ledger.release(payment.reservation_id)
    except UnknownReservation:
        pass
    books.replays.forget(payment.idempotency_key)
    delete(books.records, NOTES, payment.reservation_id)
    return reason, _note(books, payment, Decision.DENIED, reason)


def _leave_open(books: Books, payment: Payment, reason: str) -> tuple[str, int | None]:
    """Nobody knows. The budget stays where it is and the question stays open."""
    try:
        books.ledger.mark_unknown(payment.reservation_id)
    except LedgerError:
        pass                                     # still charging, which also holds it
    return reason, _note(books, payment, Decision.UNSETTLED, reason)


def _note(books: Books, payment: Payment, decision: Decision, reason: str) -> int | None:
    try:
        return books.audit.append(
            mandate_id=payment.mandate_id, actor=payment.actor, tool="pay", decision=decision,
            reason=reason, context=payment.context, amount_paise=payment.amount_paise,
            detail={"receipt": receipt_for(payment.idempotency_key)}).seq
    except AuditUnavailable:
        return None


def _available(books: Books, mandate_id: str) -> int | None:
    try:
        return books.ledger.state(mandate_id).available_paise
    except LedgerError:
        return None


def _dated(payment: Payment) -> Payment:
    return replace(payment, started_at=now().isoformat())
