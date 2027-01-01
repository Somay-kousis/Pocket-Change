"""Payments suspended pending a human decision.

Before this, an ESCALATE verdict released the reservation and returned 409. That
is a refusal wearing a nicer word: there was no way for a person to say yes, so
"escalate to a human" described something the system could not do.

The shape is RabbitHole's `interrupt_before` plus a checkpointer, expressed over
HTTP: the run stops, its state is held, a person decides, and it resumes from
where it stopped.

The reservation is HELD while an approval is pending, which is the whole point.
Releasing it would let other spending consume the budget the pending payment is
waiting on, so a human saying yes ten minutes later could fail for reasons that
had nothing to do with their decision.

Held budget must also not leak. Every pending approval has a deadline, and an
expired one is denied and released rather than waiting forever.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from .idempotency import canonical
from .records import MemoryRecords, Records, create, delete

DEFAULT_TTL = timedelta(minutes=15)
# An answered question stays this long, so that answering it again says so. What
# was decided is in the audit, which is where it is kept.
KEEP_ANSWERED = timedelta(days=1)


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"


class ApprovalError(Exception):
    """Base for everything this module refuses."""


class UnknownApproval(ApprovalError):
    """No approval under that id."""


class AlreadyResolved(ApprovalError):
    """Someone already decided this one. Decisions are not revisited."""


# Why something is waiting, in our words. The monitor's sentence and the agent's
# are shown too, and neither of them gets to be the heading.
BECAUSE = {
    "payment": "the monitor objected",
    "unjudged": "no monitor could judge it",
    "repurchase": "this was already bought once",
    "threshold": "the mandate asks for a person above this amount",
    "payee_total": "a lot has gone to this supplier in the last day",
    "refused_before": "a person refused this cart before",
    "policy": "it would spend on its own, again and again",
}


@dataclass
class PendingApproval:
    """Something waiting on a person.

    Two sorts, sharing one queue, one endpoint and one CLI. A payment paused
    mid-flight, whose reservation is held until someone decides; `kind` says why
    it stopped. And a policy: a standing instruction awaiting authorisation
    before it may run unattended.

    They are here together because a person answering their approvals queue
    should not need to know which mechanism produced the question - and because
    a second approval path would be a second place to get suspend-and-resume
    subtly wrong.
    """

    id: str
    mandate_id: str
    amount_paise: int
    cart: dict[str, Any]
    context: str
    reason: str                     # why this needs a person
    created_at: datetime
    expires_at: datetime
    kind: str = "payment"           # one of BECAUSE
    # Carried through the pause so a payment resumed by a human records the same
    # dealing as one that never stopped. Without it an escalated purchase would
    # vanish from the counterparty record precisely when a person looked at it.
    #
    # Placed after the non-default fields, because a defaulted field before one
    # without a default is a TypeError at import - the same ordering trap this
    # dataclass fell into once already.
    counterparty: str = ""
    # What we knew of them when this stopped. Looked up later it would already
    # include this one: "1 held for review", about the payment being reviewed.
    payee_record: str = ""
    reservation_id: str = ""        # payment only
    idempotency_key: str = ""       # payment only
    subject_id: str = ""            # policy only: the standing order id
    agent: str = ""                 # payment only: whose token asked
    path: tuple[str, ...] = ()      # payment only: everyone it was handed through
    # And what each of them was given: (name, tools, budget). A card is held against that.
    grants: tuple[tuple[str, tuple[str, ...], int], ...] = ()
    requested_paise: int = 0        # payment only: before the monitor reduced it
    # Every block of the token that asked, so that withdrawing any of them also
    # withdraws the question.
    chain: tuple[str, ...] = ()
    # payment only: what the monitor did about it, written again when it is paid. `kind`
    # says why it is waiting, and that is not the same thing.
    judged: dict[str, Any] = field(default_factory=dict)
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_at: datetime | None = None
    decided_by: str = ""
    by_person: bool = False         # somebody looked at it, and did not only stop something
    note: str = ""

    def as_row(self) -> dict[str, Any]:
        row = asdict(self)
        for name in ("created_at", "expires_at", "decided_at"):
            row[name] = row[name].isoformat() if row[name] else None
        return {**row, "status": self.status.value, "chain": list(self.chain),
                "path": list(self.path),
                "grants": [[name, list(tools), budget] for name, tools, budget in self.grants]}

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "PendingApproval":
        row = dict(row)
        for name in ("created_at", "expires_at", "decided_at"):
            row[name] = datetime.fromisoformat(row[name]) if row[name] else None
        return cls(**{**row, "status": ApprovalStatus(row["status"]),
                      "chain": tuple(row["chain"]), "path": tuple(row["path"]),
                      "grants": tuple((name, tuple(tools), budget)
                                      for name, tools, budget in row.get("grants", ()))})

    @property
    def is_open(self) -> bool:
        return self.status is ApprovalStatus.PENDING

    @property
    def digest(self) -> str:
        """A fingerprint of everything the decision is about.

        Sent out with the question and back with the yes. A yes that carries
        another one, because the screen was stale or something changed it on the
        way, is a yes to something else. EU payment rules ask for the same thing:
        an approval is specific to the amount and the payee it was given for.
        """
        return hashlib.sha256(canonical({
            "v": 1, "approval": self.id, "kind": self.kind, "subject": self.subject_id,
            "mandate": self.mandate_id, "amount_paise": self.amount_paise, "currency": "INR",
            "payee": self.counterparty, "cart": self.cart, "context": self.context,
            "expires_at": self.expires_at.isoformat()}).encode()).hexdigest()

    def summary(self) -> dict[str, Any]:
        return {
            "approval_id": self.id,
            "kind": self.kind,
            "because": BECAUSE.get(self.kind, self.kind),
            "subject_id": self.subject_id,
            "mandate_id": self.mandate_id,
            "amount_paise": self.amount_paise,
            "requested_paise": self.requested_paise or self.amount_paise,
            "payee": self.counterparty,
            "payee_record": self.payee_record,
            "agent": self.agent,
            "path": list(self.path),
            "digest": self.digest,
            "cart": self.cart,
            "reason": self.reason,
            "agent_claim": self.context,
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "note": self.note,
        }


class ApprovalStore:
    """The queue, on the record store.

    A restart used to empty it while the budget behind each entry stayed held,
    so a payment waiting on a person could be neither approved nor let go.
    """

    KIND = "approvals"

    def __init__(self, ttl: timedelta = DEFAULT_TTL, records: Records | None = None) -> None:
        self._ttl = ttl
        self._records = records if records is not None else MemoryRecords()

    def open(
        self, *, mandate_id: str, amount_paise: int, cart: dict[str, Any],
        context: str, reason: str, kind: str = "payment",
        reservation_id: str = "", idempotency_key: str = "", subject_id: str = "",
        counterparty: str = "", ttl: timedelta | None = None,
        not_after: datetime | None = None, chain: tuple[str, ...] = (),
        agent: str = "", requested_paise: int = 0, path: tuple[str, ...] = (),
        payee_record: str = "", judged: dict[str, Any] | None = None,
        grants: tuple[tuple[str, tuple[str, ...], int], ...] = (),
    ) -> PendingApproval:
        """Put a question in front of a person.

        `not_after` is when the authority behind the payment ends. A yes after
        that would spend under a mandate that no longer exists, so the question
        ends with it.
        """
        now = datetime.now(timezone.utc)
        # A policy can wait longer than a held payment: nothing is locked up
        # while a person thinks about it.
        deadline = now + (ttl or (self._ttl * 4 if kind == "policy" else self._ttl))
        approval = PendingApproval(
            id=f"ap_{uuid.uuid4().hex[:10]}",
            mandate_id=mandate_id,
            kind=kind,
            reservation_id=reservation_id,
            idempotency_key=idempotency_key,
            subject_id=subject_id,
            amount_paise=amount_paise,
            cart=dict(cart),
            context=context,
            reason=reason,
            counterparty=counterparty,
            created_at=now,
            expires_at=min(deadline, not_after) if not_after else deadline,
            chain=tuple(chain),
            agent=agent,
            path=tuple(path),
            grants=tuple(grants),
            payee_record=payee_record,
            requested_paise=requested_paise,
            judged=dict(judged or {}),
        )
        create(self._records, self.KIND, approval.id, approval.as_row())
        return approval

    def get(self, approval_id: str) -> PendingApproval:
        row = self._records.get(self.KIND, approval_id)
        if row is None:
            raise UnknownApproval(f"no approval {approval_id}")
        return PendingApproval.from_row(row)

    def resolve(
        self, approval_id: str, *, approved: bool, by: str = "human", note: str = "",
        by_person: bool = False,
    ) -> PendingApproval:
        """Record a decision. Refuses to revisit one already made.

        `by_person` is for the one place where somebody looked at this very question. `by`
        cannot say it: with a shared credential it is free text.
        """
        status = ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED
        return self._close(approval_id, status, by, note, by_person)

    def take_back(self, approval_id: str, *, by: str, note: str = "") -> PendingApproval:
        """A yes that never took effect becomes a no, for good. The caller knows that it
        did not: this only makes sure that it happens once."""
        changed: list[PendingApproval] = []
        at = datetime.now(timezone.utc)

        def change(row: dict[str, Any] | None) -> dict[str, Any]:
            if row is None:
                raise UnknownApproval(f"no approval {approval_id}")
            approval = PendingApproval.from_row(row)
            if (approval.status, approval.decided_at, approval.decided_by) == (
                    ApprovalStatus.DENIED, at, by):
                changed[:] = [approval]          # the store ran this again after it was done
                return row
            if approval.status is not ApprovalStatus.APPROVED:
                raise AlreadyResolved(f"{approval_id} was already {approval.status.value}")
            approval.status, approval.decided_by, approval.note = ApprovalStatus.DENIED, by, note
            approval.decided_at = at
            changed[:] = [approval]
            return approval.as_row()

        self._records.update(self.KIND, approval_id, change)
        return changed[0]

    def _close(self, approval_id: str, status: ApprovalStatus, by: str,
               note: str, by_person: bool = False) -> PendingApproval:
        """Pending to closed, in one step. Of two people answering at the same
        moment, or a person and the deadline, exactly one gets through."""
        closed: list[PendingApproval] = []

        def change(row: dict[str, Any] | None) -> dict[str, Any]:
            if row is None:
                raise UnknownApproval(f"no approval {approval_id}")
            approval = PendingApproval.from_row(row)
            if not approval.is_open:
                raise AlreadyResolved(f"{approval_id} was already {approval.status.value}")
            if status is ApprovalStatus.APPROVED and \
                    approval.expires_at <= datetime.now(timezone.utc):
                # Left open on purpose: the sweep finds it and gives the money back.
                raise AlreadyResolved(f"{approval_id} ran out before it was answered")
            approval.status = status
            approval.decided_at = datetime.now(timezone.utc)
            approval.decided_by = by
            approval.note, approval.by_person = note, by_person
            closed[:] = [approval]
            return approval.as_row()

        self._records.update(self.KIND, approval_id, change)
        return closed[0]

    def pending(self) -> list[PendingApproval]:
        found = [PendingApproval.from_row(row) for _, row in self._records.all(self.KIND)]
        return sorted((a for a in found if a.is_open), key=lambda a: a.created_at)

    def refused(self) -> list[PendingApproval]:
        """What a person said no to, as long as answers are kept. Not what the gateway or a
        stop closed: nobody decided anything about those payments."""
        return [PendingApproval.from_row(row) for _, row in self._records.all(self.KIND)
                if row["status"] == ApprovalStatus.DENIED.value and row.get("by_person")]

    def expired(self) -> list[PendingApproval]:
        """Mark and return approvals nobody answered in time.

        The caller releases their reservations - this store does not know about
        the ledger, and should not.
        """
        now = datetime.now(timezone.utc)
        stale = []
        for approval in self.pending():
            if approval.expires_at <= now:
                try:
                    stale.append(self._close(approval.id, ApprovalStatus.EXPIRED, "timeout",
                                             "nobody answered before the deadline"))
                except AlreadyResolved:
                    pass                         # answered in the last instant
        return stale

    def purge(self) -> None:
        """Drop what was answered a while ago. Every look at the queue reads all
        of it."""
        old = datetime.now(timezone.utc) - KEEP_ANSWERED
        for key, row in self._records.all(self.KIND):
            if row["decided_at"] and datetime.fromisoformat(row["decided_at"]) <= old:
                delete(self._records, self.KIND, key)

    def __len__(self) -> int:
        return len(self._records.all(self.KIND))
