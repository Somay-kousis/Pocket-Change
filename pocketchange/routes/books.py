"""Small things several routes do to the ledger, the queue and the supplier book."""

from __future__ import annotations

import logging
from typing import Any

from .. import counterparties, memory as memory_bank, running
from ..audit import Decision
from ..ledger import HELD, LedgerError, LedgerState, UnknownMandate, UnknownReservation

log = logging.getLogger("pocketchange")


def release(reservation_id: str) -> None:
    """Give a hold back. Already gone is as good as given back.

    It never fails whoever is calling, because what they have to say, usually no,
    matters more. A hold that could not be released belongs to nobody, and
    settlement.recover() releases those after a few minutes.
    """
    try:
        running.state.ledger.release(reservation_id)
    except UnknownReservation:
        pass
    except Exception:  # noqa: BLE001
        log.warning("hold %s is still to be released", reservation_id[:12], exc_info=True)


def let_go(reservation_id: str) -> None:
    """Release a hold after something unforeseen, if the rail was never asked.

    A hold whose outcome is unknown stays: settlement.py owns it from there.
    """
    try:
        held = next((h for h in running.state.ledger.open_holds() if h.id == reservation_id), None)
        if held is not None and held.phase == HELD:
            release(reservation_id)
    except LedgerError:
        pass                                    # the sweep finds it in a few minutes


def sweep_expired() -> int:
    """Release the budget held by approvals nobody answered. Returns how many.

    Held budget that never expires is a way to lock up a mandate by escalating
    and walking away.
    """
    stale = running.state.approvals.expired()
    for approval in stale:
        if approval.kind == "policy":
            running.state.audit.append(
                mandate_id=approval.mandate_id, actor="timeout", tool="standing",
                decision=Decision.DENIED,
                reason="policy expired before anyone approved it",
                context=approval.context,
                detail={"approval_id": approval.id, "standing_order": approval.subject_id},
            )
            continue
        release(approval.reservation_id)
        running.state.replays.forget(approval.idempotency_key)
        running.state.audit.append(
            mandate_id=approval.mandate_id, actor="timeout", tool="pay",
            decision=Decision.DENIED,
            reason="approval expired before anyone answered",
            context=approval.context, amount_paise=approval.amount_paise,
            detail={"approval_id": approval.id},
        )
    return len(stale)


def policies(department: str | None = None, *,
              include_pending: bool) -> list[memory_bank.StandingOrder]:
    """Policies that run, and with `include_pending` those a person can still say yes to.

    One is waiting while its question is open. A refused or expired one has no open
    question, and used to be listed as waiting for ever.
    """
    orders = running.state.memory.standing_orders(department, include_pending=include_pending)
    if include_pending:
        sweep_expired()
        waiting = {a.subject_id for a in running.state.approvals.pending()}
        orders = [o for o in orders if o.approved or o.id in waiting]
    return [o.this_period() for o in orders]


def balance(account: str, cap: int | None = None) -> LedgerState:
    """One account. A delegated budget nobody has drawn on is not in the ledger
    yet, and has all of its cap left."""
    try:
        return running.state.ledger.state(account)
    except UnknownMandate:
        if cap is None:
            raise
        return LedgerState(account, cap, 0, 0)


def remember(counterparty: str | None, kind: str) -> None:
    """Remember that something went wrong, without ever failing the request.

    Reputation is advisory. A book that is unreachable must not turn a refusal
    into a 500, nor a payment into one.
    """
    if not counterparty:
        return
    try:
        running.state.counterparties.flag(counterparty, kind)
    except Exception:  # noqa: BLE001
        pass


def counterparty_history(counterparty: str | None) -> str:
    """Our own record of this party, in a sentence a model can weigh.

    Looked up BEFORE the payment is recorded, so "never paid before" is true of
    the moment the monitor is asked rather than of the moment after.
    """
    if not counterparty:
        return counterparties.UNKNOWN
    try:
        row = running.state.counterparties.lookup(counterparty)
    except Exception:  # noqa: BLE001 - a reputation lookup must never fail a payment
        return "record unavailable"
    return row.describe() if row else counterparties.NEW


def ledger_or_none(mandate_id: str) -> dict[str, Any] | None:
    """The mandate's budget state, or None if it is no longer known.

    A mandate can outlive the ledger's memory of it. Returning None says so
    rather than reporting zeros, which would read as a mandate that spent
    nothing.
    """
    try:
        st = running.state.ledger.state(mandate_id)
    except (UnknownMandate, LedgerError):
        return None
    return {
        "cap_paise": st.cap_paise,
        "committed_paise": st.committed_paise,
    }
