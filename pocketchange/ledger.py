"""Cumulative spend ledger and two-phase reservations.

This is the file the project exists for.

AIP's budget check asks "is this amount under the cap?" - a question about one
payment in isolation. It cannot ask "has the cap already been spent?", because a
token is a static document and knows nothing about history. The paper says so
outright: the verifier "does not track cumulative spend... Aggregate spend
enforcement is the runtime's responsibility, not the token's."

So an agent holding a valid 500-rupee mandate can spend 500 rupees, repeatedly,
forever, and every single payment verifies correctly. This module is what makes
that impossible.

Two-phase reservation, not a simple counter, because the gap between "check the
budget" and "charge the card" is where money is lost. Two concurrent payments
can both read a 900-rupee balance, both conclude 899 is affordable, and both
charge. Reserving inside a lock closes that window: the second request sees the
first one's reservation even though nothing has been charged yet.

Two rules shape the interface.

  One hold covers every level. A payment draws on the mandate and on every
  delegated budget between the mandate and the payer. Those used to be separate
  holds taken one after another, so a failure in the middle left the levels
  disagreeing. Now they are one operation: all of them move, or none do.

  A hold says whether the rail was ever asked. HELD means no, and the money can
  go back. CHARGING and UNKNOWN mean yes, and it cannot, until somebody finds
  out what the rail did. Treating a timeout as a refusal is how a shop charges
  a customer twice.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Protocol, Sequence

HELD = "held"            # budget set aside; the rail has not been asked
CHARGING = "charging"    # the rail is being asked right now
UNKNOWN = "unknown"      # the rail was asked and gave no usable answer
SETTLED = "settled"      # the money moved

# (account id, cap). The mandate is an account; so is every delegated budget.
Envelope = tuple[str, int]


class LedgerError(Exception):
    """Base for everything this module refuses."""


class InsufficientBudget(LedgerError):
    """An account cannot cover this on top of what it has already spent.

    Carries the numbers so the audit trail and the dashboard can show the user
    exactly why, rather than a bare refusal. `delegated` says which kind of
    account ran out: a sub-budget somebody handed down, or the mandate itself.
    """

    def __init__(self, *, requested: int, available: int, cap: int, committed: int,
                 reserved: int, account: str = "", delegated: bool = False) -> None:
        self.requested = requested
        self.available = available
        self.cap = cap
        self.committed = committed
        self.reserved = reserved
        self.account = account
        self.delegated = delegated
        super().__init__(
            f"requested {requested}p but only {available}p available "
            f"(cap {cap}p, committed {committed}p, reserved {reserved}p)"
        )


class UnknownMandate(LedgerError):
    """No mandate opened under this id. Fail closed rather than assume a cap."""


class UnknownReservation(LedgerError):
    """No reservation under this id, or it was already settled."""


class AlreadySettled(LedgerError):
    """This idempotency key was already charged. Refused, never handed back.

    Handing back the settled reservation is what made a late duplicate cost
    money: the caller took it as a fresh hold, charged the rail, and only then
    failed to commit something already committed. Two orders, one ledger line.
    """

    def __init__(self, message: str, reservation: "Reservation | None" = None) -> None:
        super().__init__(message)
        self.reservation = reservation


class InFlight(LedgerError):
    """An identical payment holds this key and has not settled yet.

    Raised only when the caller asks for an exclusive hold. Sharing one open
    reservation between two requests lets both reach the rail. The hold comes
    with it, so the caller can see whether its outcome is merely pending or
    unknown.
    """

    def __init__(self, message: str, reservation: "Reservation | None" = None) -> None:
        super().__init__(message)
        self.reservation = reservation


class WrongPhase(LedgerError):
    """The hold is not where this step needs it to be.

    This is what stops two callers, such as two people approving the same held
    payment, from both asking the rail for it.
    """


class LedgerUnavailable(LedgerError):
    """The store did not answer, or was too contended to. Nothing was decided."""


@dataclass(frozen=True)
class Reservation:
    """A hold placed on a mandate's budget, and on every budget below it that
    the payer spends under."""

    id: str
    mandate_id: str
    amount_paise: int
    idempotency_key: str
    created_at: datetime
    phase: str = HELD
    envelopes: tuple[str, ...] = ()
    order_id: str = ""

    @property
    def settled(self) -> bool:
        return self.phase == SETTLED

    @property
    def accounts(self) -> tuple[str, ...]:
        return (self.mandate_id, *self.envelopes)


@dataclass(frozen=True)
class LedgerState:
    """What an account has left. Everything in integer paise."""

    mandate_id: str
    cap_paise: int
    committed_paise: int
    reserved_paise: int

    @property
    def available_paise(self) -> int:
        return self.cap_paise - self.committed_paise - self.reserved_paise


class Ledger(Protocol):
    """The interface the gateway depends on.

    Three implementations: memory here, SQLite in sqlite_store.py, Firestore at
    the bottom of this file. tests/test_ledger_contract.py runs the same rules
    against all three, because the gateway never learns which one it has.
    """

    def open(self, mandate_id: str, cap_paise: int) -> LedgerState: ...
    def reserve(self, mandate_id: str, amount_paise: int, idempotency_key: str, *,
                exclusive: bool = False,
                envelopes: Sequence[Envelope] = ()) -> Reservation: ...
    def reduce(self, reservation_id: str, amount_paise: int) -> Reservation: ...
    def begin_charge(self, reservation_id: str) -> Reservation: ...
    def mark_unknown(self, reservation_id: str) -> Reservation: ...
    def commit(self, reservation_id: str, *, order_id: str = "") -> LedgerState: ...
    def release(self, reservation_id: str) -> LedgerState: ...
    def state(self, mandate_id: str) -> LedgerState: ...
    def find(self, idempotency_key: str) -> Reservation | None: ...
    def open_holds(self) -> list[Reservation]: ...


# --- rules shared by every backend ---------------------------------------------
#
# The arithmetic and the refusals live here once. A backend decides only how to
# read and write atomically.


def whole_paise(amount: int) -> int:
    """An int, and nothing that only behaves like one.

    Every limit here is a comparison, and not-a-number is not greater than any
    cap: a hold of nan would pass all of them and then make every later sum nan.
    """
    if type(amount) is not int:
        raise ValueError(f"money is whole paise, got {amount!r}")
    return amount


def check_request(amount_paise: int, idempotency_key: str,
                  envelopes: Sequence[Envelope] = ()) -> None:
    if whole_paise(amount_paise) <= 0:
        raise ValueError(f"reservation must be positive, got {amount_paise}")
    for _, cap in envelopes:
        check_ceiling(cap)
    if not idempotency_key.strip():
        raise ValueError("idempotency key is required")


def refuse_repeat(prior: Reservation, *, exclusive: bool) -> Reservation:
    """What a second request with the same key gets."""
    if prior.settled:
        raise AlreadySettled(
            f"key {prior.idempotency_key[:12]} was already charged", prior)
    if exclusive:
        raise InFlight(f"an identical payment holds key {prior.idempotency_key[:12]}", prior)
    return prior


def check_ceiling(cap_paise: int) -> None:
    if whole_paise(cap_paise) < 0:
        raise ValueError(f"negative cap: {cap_paise}")


def check_cap(account: str, existing_cap: int, asked_cap: int) -> None:
    """Reopening with a different cap is refused. Otherwise a compromised agent
    could raise its own limit by asking twice."""
    if existing_cap != asked_cap:
        raise LedgerError(
            f"{account[:24]} already open at {existing_cap}p, "
            f"refusing to reopen at {asked_cap}p")


def check_cover(mandate_id: str, account: str, amount: int, *,
                cap: int, committed: int, reserved: int) -> None:
    available = cap - committed - reserved
    if amount > available:
        raise InsufficientBudget(
            requested=amount, available=available, cap=cap, committed=committed,
            reserved=reserved, account=account, delegated=account != mandate_id)


def new_reservation(mandate_id: str, amount: int, key: str,
                    envelopes: Sequence[Envelope]) -> Reservation:
    return Reservation(
        id=uuid.uuid4().hex, mandate_id=mandate_id, amount_paise=amount,
        idempotency_key=key, created_at=datetime.now(timezone.utc),
        envelopes=tuple(name for name, _ in envelopes))


def check_open(reservation: Reservation) -> None:
    if reservation.settled:
        raise UnknownReservation(f"reservation {reservation.id[:12]} already settled")


def check_phase(reservation: Reservation, wanted: str) -> None:
    check_open(reservation)
    if reservation.phase != wanted:
        raise WrongPhase(
            f"reservation {reservation.id[:12]} is {reservation.phase}, not {wanted}")


def check_reduction(reservation: Reservation, amount_paise: int) -> int:
    """How much comes free. Down only, and only before the rail has been asked."""
    check_phase(reservation, HELD)
    if not 0 < whole_paise(amount_paise) < reservation.amount_paise:
        raise ValueError(
            f"a hold of {reservation.amount_paise}p cannot be reduced to {amount_paise}p")
    return reservation.amount_paise - amount_paise


@dataclass
class _Account:
    cap_paise: int
    committed_paise: int = 0
    reserved_paise: int = 0


class MemoryLedger:
    """In-process ledger. Correct, not durable.

    Every mutation happens under one lock. That is heavy-handed and completely
    right for money: a ledger that is fast and occasionally wrong is worse than
    one that is slow and never is.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mandates: dict[str, _Account] = {}
        self._holds: dict[str, Reservation] = {}
        self._by_key: dict[str, str] = {}          # idempotency key -> reservation id

    def open(self, mandate_id: str, cap_paise: int) -> LedgerState:
        """Register a ceiling. Safe to call repeatedly with the same cap."""
        check_ceiling(cap_paise)
        with self._lock:
            existing = self._mandates.get(mandate_id)
            if existing is None:
                self._mandates[mandate_id] = _Account(cap_paise)
            else:
                check_cap(mandate_id, existing.cap_paise, cap_paise)
            return self._state(mandate_id)

    def reserve(self, mandate_id: str, amount_paise: int, idempotency_key: str, *,
                exclusive: bool = False, envelopes: Sequence[Envelope] = ()) -> Reservation:
        """Hold budget at every level, or refuse and hold nothing.

        Idempotent on the key. A repeat of the same request returns the original
        reservation rather than a second one - which is what stops an in-TTL
        replay from being charged twice. The check lives here, in the same lock
        that guards the budget, because splitting them reintroduces the race
        this method exists to close.

        Two limits on that. A key that already SETTLED is refused with
        AlreadySettled: returning it let a late duplicate charge the rail again.
        And with `exclusive`, an open hold is refused with InFlight rather than
        shared, because the gateway charges whatever reservation it is given and
        two requests holding the same one both reach the rail.
        """
        check_request(amount_paise, idempotency_key, envelopes)
        with self._lock:
            prior = self._by_key.get(idempotency_key)
            if prior is not None:
                return refuse_repeat(self._holds[prior], exclusive=exclusive)
            if mandate_id not in self._mandates:
                raise UnknownMandate(f"no mandate opened for {mandate_id[:12]}")

            accounts = {mandate_id: self._mandates[mandate_id]}
            for name, cap in envelopes:
                account = self._mandates.get(name) or _Account(cap)
                check_cap(name, account.cap_paise, cap)
                accounts[name] = account
            for name, account in accounts.items():
                check_cover(mandate_id, name, amount_paise, cap=account.cap_paise,
                            committed=account.committed_paise,
                            reserved=account.reserved_paise)

            held = new_reservation(mandate_id, amount_paise, idempotency_key, envelopes)
            self._mandates.update(accounts)
            for account in accounts.values():
                account.reserved_paise += amount_paise
            self._holds[held.id] = held
            self._by_key[idempotency_key] = held.id
            return held

    def reduce(self, reservation_id: str, amount_paise: int) -> Reservation:
        """Make a hold smaller without ever letting go of it.

        Releasing and holding again left a moment in which an identical request
        could take the key.
        """
        with self._lock:
            held = self._locate(reservation_id)
            freed = check_reduction(held, amount_paise)
            for name in held.accounts:
                self._mandates[name].reserved_paise -= freed
            self._holds[held.id] = smaller = replace(held, amount_paise=amount_paise)
            return smaller

    def begin_charge(self, reservation_id: str) -> Reservation:
        """Last step before the rail is asked. Exactly one caller gets through."""
        return self._move(reservation_id, HELD, CHARGING)

    def mark_unknown(self, reservation_id: str) -> Reservation:
        """The rail was asked and did not answer. The budget stays held."""
        return self._move(reservation_id, CHARGING, UNKNOWN)

    def commit(self, reservation_id: str, *, order_id: str = "") -> LedgerState:
        """The payment succeeded. Turn the hold into spend, at every level."""
        with self._lock:
            held = self._locate(reservation_id)
            for name in held.accounts:
                account = self._mandates[name]
                account.reserved_paise -= held.amount_paise
                account.committed_paise += held.amount_paise
            self._holds[held.id] = replace(held, phase=SETTLED, order_id=order_id)
            return self._state(held.mandate_id)

    def release(self, reservation_id: str) -> LedgerState:
        """The payment did not happen. Give the budget back, at every level.

        The idempotency key is released too. A payment that never happened
        should be retryable - only a *successful* charge must stay pinned.
        """
        with self._lock:
            held = self._locate(reservation_id)
            for name in held.accounts:
                self._mandates[name].reserved_paise -= held.amount_paise
            del self._holds[held.id]
            del self._by_key[held.idempotency_key]
            return self._state(held.mandate_id)

    def state(self, mandate_id: str) -> LedgerState:
        with self._lock:
            return self._state(mandate_id)

    def find(self, idempotency_key: str) -> Reservation | None:
        """The hold this key has, open or settled."""
        with self._lock:
            found = self._by_key.get(idempotency_key)
            return self._holds[found] if found else None

    def open_holds(self) -> list[Reservation]:
        """Everything not finished, oldest first. What recovery works through."""
        with self._lock:
            return sorted((r for r in self._holds.values() if not r.settled),
                          key=lambda r: r.created_at)

    # --- internals, all called with the lock already held ------------------

    def _locate(self, reservation_id: str) -> Reservation:
        held = self._holds.get(reservation_id)
        if held is None:
            raise UnknownReservation(f"no open reservation {reservation_id[:12]}")
        check_open(held)
        return held

    def _move(self, reservation_id: str, wanted: str, phase: str) -> Reservation:
        with self._lock:
            held = self._locate(reservation_id)
            check_phase(held, wanted)
            self._holds[held.id] = moved = replace(held, phase=phase)
            return moved

    def _state(self, mandate_id: str) -> LedgerState:
        account = self._mandates.get(mandate_id)
        if account is None:
            raise UnknownMandate(f"no mandate opened for {mandate_id[:12]}")
        return LedgerState(mandate_id, account.cap_paise, account.committed_paise,
                           account.reserved_paise)


# --- Firestore ------------------------------------------------------------
#
# Same protocol, durable storage. The gateway never learns which backend it has.
#
# One design note that matters. The obvious schema is "reservations are
# documents, sum them to get the held total" - but Firestore transactions cannot
# freely query inside themselves, and summing a growing collection on every
# payment gets slower forever. So `reserved_paise` is a counter on the account
# document, adjusted in the same transaction that writes the reservation.
#
# That makes the mandate document a hot document, which is Firestore's least
# favourite pattern (roughly one sustained write per second each). At demo scale
# it never bites, and it is the honest trade: a relational database with
# SELECT ... FOR UPDATE would express this invariant more naturally.


class FirestoreLedger:
    """Durable ledger. Every mutation runs inside a Firestore transaction.

    Layout:
        mandates/{id}          cap, committed, reserved. Mandates and sub-budgets alike
        mandates_holds/{id}    one hold: accounts, amount, key, phase, order
        mandates_keys/{key}    -> hold id
    """

    def __init__(self, project: str | None = None, prefix: str = "mandates", *,
                 client: Any = None, firestore: Any = None) -> None:
        if firestore is None:
            from google.cloud import firestore as real

            firestore = real
        self._firestore = firestore
        self._db = client if client is not None else firestore.Client(project=project)
        self._prefix = prefix

    def _account(self, name: str) -> Any:
        return self._db.collection(self._prefix).document(name)

    def _hold(self, reservation_id: str) -> Any:
        return self._db.collection(f"{self._prefix}_holds").document(reservation_id)

    def _key(self, idempotency_key: str) -> Any:
        return self._db.collection(f"{self._prefix}_keys").document(idempotency_key)

    def _run(self, fn: Any) -> Any:
        """One transaction. Anything but our own refusal means we do not know that
        it happened.

        Ours are told apart by where they were raised, not by their type. The
        client gives up on a contended document with a plain ValueError.
        """
        ours: list[Exception] = []

        def txn(transaction: Any) -> Any:
            try:
                return fn(transaction)
            except (LedgerError, ValueError) as exc:
                ours.append(exc)
                raise

        try:
            return self._firestore.transactional(txn)(self._db.transaction())
        except Exception as exc:  # noqa: BLE001 - the client raises many types
            if ours and exc is ours[-1]:
                raise
            raise LedgerUnavailable(f"ledger store: {type(exc).__name__}") from exc

    def open(self, mandate_id: str, cap_paise: int) -> LedgerState:
        check_ceiling(cap_paise)
        ref = self._account(mandate_id)

        def txn(transaction: Any) -> LedgerState:
            # Looked at and written in one transaction. Apart, a second opener
            # that had looked first would write zeros over a live balance.
            row = ref.get(transaction=transaction).to_dict()
            if row is None:
                row = {"cap_paise": cap_paise, "committed_paise": 0, "reserved_paise": 0}
                transaction.set(ref, row)
            check_cap(mandate_id, row["cap_paise"], cap_paise)
            return _as_state(mandate_id, row)

        return self._run(txn)

    def reserve(self, mandate_id: str, amount_paise: int, idempotency_key: str, *,
                exclusive: bool = False, envelopes: Sequence[Envelope] = ()) -> Reservation:
        check_request(amount_paise, idempotency_key, envelopes)
        key_ref = self._key(idempotency_key)
        held = new_reservation(mandate_id, amount_paise, idempotency_key, envelopes)

        def txn(transaction: Any) -> Reservation:
            # Reads first - Firestore requires every read in a transaction to
            # precede every write.
            prior = key_ref.get(transaction=transaction).to_dict()
            if prior is not None:
                row = self._hold(prior["reservation_id"]).get(transaction=transaction).to_dict()
                return refuse_repeat(_as_reservation(prior["reservation_id"], row),
                                     exclusive=exclusive)

            root = self._account(mandate_id).get(transaction=transaction).to_dict()
            if root is None:
                raise UnknownMandate(f"no mandate opened for {mandate_id[:12]}")
            rows, fresh = {mandate_id: root}, set()
            for name, cap in envelopes:
                row = self._account(name).get(transaction=transaction).to_dict()
                if row is None:
                    row = {"cap_paise": cap, "committed_paise": 0, "reserved_paise": 0}
                    fresh.add(name)
                check_cap(name, row["cap_paise"], cap)
                rows[name] = row
            for name, row in rows.items():
                check_cover(mandate_id, name, amount_paise, cap=row["cap_paise"],
                            committed=row["committed_paise"], reserved=row["reserved_paise"])

            for name, row in rows.items():
                if name in fresh:
                    transaction.set(self._account(name), {**row, "reserved_paise": amount_paise})
                else:
                    transaction.update(self._account(name), {
                        "reserved_paise": self._firestore.Increment(amount_paise)})
            transaction.set(self._hold(held.id), _as_row(held))
            transaction.set(key_ref, {"reservation_id": held.id})
            return held

        try:
            return self._run(txn)
        except LedgerUnavailable:
            # It may have been stored and only the answer lost. Nobody else can
            # have made a hold with this id.
            if self._read(lambda: self._hold(held.id).get().to_dict()) is None:
                raise
            return held

    def reduce(self, reservation_id: str, amount_paise: int) -> Reservation:
        ref = self._hold(reservation_id)

        def txn(transaction: Any) -> Reservation:
            held = self._locate(reservation_id, transaction)
            freed = check_reduction(held, amount_paise)
            transaction.update(ref, {"amount_paise": amount_paise})
            for name in held.accounts:
                transaction.update(self._account(name), {
                    "reserved_paise": self._firestore.Increment(-freed)})
            return replace(held, amount_paise=amount_paise)

        return self._run(txn)

    def begin_charge(self, reservation_id: str) -> Reservation:
        return self._move(reservation_id, HELD, CHARGING)

    def mark_unknown(self, reservation_id: str) -> Reservation:
        return self._move(reservation_id, CHARGING, UNKNOWN)

    def _move(self, reservation_id: str, wanted: str, phase: str) -> Reservation:
        ref = self._hold(reservation_id)

        def txn(transaction: Any) -> Reservation:
            held = self._locate(reservation_id, transaction)
            check_phase(held, wanted)
            transaction.update(ref, {"phase": phase})
            return replace(held, phase=phase)

        return self._run(txn)

    def commit(self, reservation_id: str, *, order_id: str = "") -> LedgerState:
        ref = self._hold(reservation_id)

        def txn(transaction: Any) -> Reservation:
            held = self._locate(reservation_id, transaction)
            transaction.update(ref, {"phase": SETTLED, "order_id": order_id})
            for name in held.accounts:
                transaction.update(self._account(name), {
                    "committed_paise": self._firestore.Increment(held.amount_paise),
                    "reserved_paise": self._firestore.Increment(-held.amount_paise)})
            return held

        return self.state(self._run(txn).mandate_id)

    def release(self, reservation_id: str) -> LedgerState:
        ref = self._hold(reservation_id)

        def txn(transaction: Any) -> Reservation:
            held = self._locate(reservation_id, transaction)
            transaction.delete(ref)
            transaction.delete(self._key(held.idempotency_key))
            for name in held.accounts:
                transaction.update(self._account(name), {
                    "reserved_paise": self._firestore.Increment(-held.amount_paise)})
            return held

        return self.state(self._run(txn).mandate_id)

    def state(self, mandate_id: str) -> LedgerState:
        row = self._read(lambda: self._account(mandate_id).get().to_dict())
        if row is None:
            raise UnknownMandate(f"no mandate opened for {mandate_id[:12]}")
        return _as_state(mandate_id, row)

    def find(self, idempotency_key: str) -> Reservation | None:
        entry = self._read(lambda: self._key(idempotency_key).get().to_dict())
        if entry is None:
            return None
        row = self._read(lambda: self._hold(entry["reservation_id"]).get().to_dict())
        return _as_reservation(entry["reservation_id"], row) if row else None

    def open_holds(self) -> list[Reservation]:
        holds = self._read(lambda: [
            _as_reservation(d.id, d.to_dict())
            for d in self._db.collection(f"{self._prefix}_holds").stream()])
        return sorted((r for r in holds if not r.settled), key=lambda r: r.created_at)

    def _locate(self, reservation_id: str, transaction: Any) -> Reservation:
        row = self._hold(reservation_id).get(transaction=transaction).to_dict()
        if row is None:
            raise UnknownReservation(f"no open reservation {reservation_id[:12]}")
        held = _as_reservation(reservation_id, row)
        check_open(held)
        return held

    def _read(self, fn: Any) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            raise LedgerUnavailable(f"ledger store: {type(exc).__name__}") from exc


def _as_state(mandate_id: str, row: dict[str, Any]) -> LedgerState:
    return LedgerState(mandate_id, row["cap_paise"], row["committed_paise"],
                       row["reserved_paise"])


def _as_row(held: Reservation) -> dict[str, Any]:
    return {"mandate_id": held.mandate_id, "envelopes": list(held.envelopes),
            "amount_paise": held.amount_paise, "idempotency_key": held.idempotency_key,
            "created_at": held.created_at, "phase": held.phase, "order_id": held.order_id}


def _as_reservation(reservation_id: str, row: dict[str, Any]) -> Reservation:
    return Reservation(
        id=reservation_id, mandate_id=row["mandate_id"], amount_paise=row["amount_paise"],
        idempotency_key=row["idempotency_key"], created_at=row["created_at"],
        phase=row["phase"], envelopes=tuple(row["envelopes"]), order_id=row["order_id"])
