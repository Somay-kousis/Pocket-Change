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

import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from .approvals import ApprovalStore
from .audit import AuditLog, AuditUnavailable, Decision
from .counterparties import CounterpartyBook
from .idempotency import ReplayStore
from .ledger import CHARGING, HELD, UNKNOWN, Ledger, LedgerError, Reservation, UnknownReservation
from .razorpay_client import PaymentError, PaymentRail, PaymentUnknown, receipt_for
from .records import Records, StoreUnavailable, delete, put

NOTES = "payments"

# Longer than any live call to the rail can take. Before this, "charging" may
# simply mean that another request is waiting for its answer right now.
RUNNING_FOR = timedelta(seconds=60)
# How long the rail may take to show an order it accepted. Only after this is
# "no such order" read as "there will never be one".
GIVE_UP_AFTER = timedelta(minutes=5)
# A hold nobody asked about for this long belongs to a request that died.
ABANDONED_AFTER = timedelta(minutes=5)

NOTHING_OPEN = {"settled": 0, "released": 0, "running": 0, "unknown": 0}

_one_at_a_time = threading.Lock()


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
    detail: dict[str, Any] = field(default_factory=dict)
    started_at: str = ""


def charge(books: Books, payment: Payment) -> dict[str, Any]:
    """Ask the rail, once. Returns the receipt, or raises Refused or Unsettled."""
    payment = _dated(payment)
    put(books.records, NOTES, payment.reservation_id, asdict(payment))
    try:
        # Exactly one caller gets past this line for a given hold.
        books.ledger.begin_charge(payment.reservation_id)
    except LedgerError as exc:
        raise Refused(f"this payment is already being made: {exc}", None) from exc

    try:
        order = books.rail.create_order(
            amount_paise=payment.amount_paise,
            receipt=receipt_for(payment.idempotency_key),
            notes={"mandate": payment.mandate_id[:16], "context": payment.context[:200]},
        )
    except PaymentError as exc:
        raise Refused(*_give_back(books, payment, f"payment rail failed: {exc}")) from exc
    except Exception as exc:  # noqa: BLE001
        # Everything else, including errors nobody foresaw. The one thing known
        # is that the request may have left, so this cannot be a refusal.
        reason = str(exc) if isinstance(exc, PaymentUnknown) else (
            f"the call to the rail broke: {type(exc).__name__}")
        raise Unsettled(*_leave_open(books, payment, reason)) from exc
    return _finish(books, payment, order.id)


def look_into(books: Books, hold: Reservation | None) -> str:
    """An identical payment came in. What became of the first one?

    "waiting" when there is nothing to find out: it waits on a person, or it was
    finished long ago and its receipt has expired.
    """
    if hold is None or hold.phase == HELD:
        return "waiting"
    if hold.settled and books.records.get(NOTES, hold.id) is None:
        return "waiting"
    return resume(books, hold)


def resume(books: Books, hold: Reservation) -> str:
    """Move one open payment as far as the evidence allows.

    Returns "settled", "released", "running" (somebody may still be on it) or
    "unknown" (the rail has not said). One at a time: two callers finishing the
    same payment would write it down twice.
    """
    with _one_at_a_time:
        current = books.ledger.find(hold.idempotency_key)
        if current is None or current.id != hold.id:
            return "released"
        return _resume(books, current)


def _resume(books: Books, hold: Reservation) -> str:
    note = books.records.get(NOTES, hold.id)
    payment = Payment(**note) if note else Payment(
        mandate_id=hold.mandate_id, reservation_id=hold.id,
        idempotency_key=hold.idempotency_key, amount_paise=hold.amount_paise,
        context="no record of what this was for", started_at=hold.created_at.isoformat())

    receipt = books.replays.get(hold.idempotency_key)
    if receipt is not None:
        # Paid and written down. Only the ledger is behind.
        if not hold.settled:
            books.ledger.commit(hold.id, order_id=receipt.result["order_id"])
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
        _give_back(books, payment, "held for a payment that was never made")
        return "released"
    if hold.phase == CHARGING and age < RUNNING_FOR:
        return "running"

    try:
        order = books.rail.find_order(receipt_for(hold.idempotency_key))
        answered = True
    except Exception:  # noqa: BLE001 - no answer is not an answer
        order, answered = None, False
    if order is not None and order.amount_paise == hold.amount_paise:
        _finish(books, payment, order.id, recovered=True)
        return "settled"
    if answered and order is None and age >= GIVE_UP_AFTER:
        _give_back(books, payment, "the rail has no such order, so nothing was charged")
        return "released"
    if hold.phase != UNKNOWN:
        _leave_open(books, payment, "interrupted while the rail was being asked")
    return "unknown"


def recover(books: Books) -> dict[str, int]:
    """Go through everything unfinished. Run at start, on a timer, and by hand."""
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
    for hold in holds.values():
        counts[resume(books, hold)] += 1
    return counts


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


def _write_down(books: Books, payment: Payment, order_id: str, remaining: int | None,
                extra: dict[str, Any]) -> dict[str, Any]:
    result = {
        "order_id": order_id, "amount_paise": payment.amount_paise,
        "mandate_id": payment.mandate_id, "remaining_paise": remaining,
        "replayed": False, "audit_seq": None,
    }
    try:
        result["audit_seq"] = books.audit.append(
            mandate_id=payment.mandate_id, actor="gateway", tool="pay",
            decision=Decision.ALLOWED, reason="paid", context=payment.context,
            amount_paise=payment.amount_paise,
            detail={"order_id": order_id, "remaining": remaining, **payment.detail, **extra},
        ).seq
        books.replays.record(payment.idempotency_key, result)
        if "ledger" not in extra:
            delete(books.records, NOTES, payment.reservation_id)
    except (AuditUnavailable, StoreUnavailable):
        pass                                     # the note stays, and so does the work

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
            mandate_id=payment.mandate_id, actor="gateway", tool="pay", decision=decision,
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
    return Payment(**{**asdict(payment), "started_at": now().isoformat()})
