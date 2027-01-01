"""What a restart must not change.

Each store is closed and opened again from the same file, the way a new process
finds it. Before this, everything here except the ledger began empty.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from pocketchange.approvals import AlreadyResolved, ApprovalStatus, ApprovalStore
from pocketchange.audit import AuditKey, AuditLog, AuditTampered, AuditUnavailable, Decision
from pocketchange.idempotency import ReplayStore
from pocketchange.records import SqliteRecords, StoreUnavailable, put
from pocketchange.sqlite_store import Database


KEY = AuditKey(bytes(range(32)))


@pytest.fixture
def reopen(tmp_path):
    return lambda: SqliteRecords(Database(tmp_path / "gateway.db"))


def line(log, n, **extra):
    return log.append(mandate_id="m", actor="a", tool="pay", decision=Decision.ALLOWED,
                      reason=f"entry {n}", amount_paise=n, detail={"n": n, "list": [1, "₹"], **extra})


# --- audit ---------------------------------------------------------------------


def test_the_chain_continues_across_a_restart(reopen):
    first = AuditLog(reopen(), KEY)
    for n in range(3):
        line(first, n)
    second = AuditLog(reopen(), KEY)
    assert [e.seq for e in second.entries()] == [0, 1, 2] and second.head == first.head
    assert line(second, 3).prev_hash == first.head
    AuditLog(reopen(), KEY).verify()


@pytest.mark.parametrize("damage", ["edit", "remove", "swap"])
def test_a_gateway_does_not_start_on_a_history_that_was_changed(reopen, damage):
    log = AuditLog(reopen(), KEY)
    for n in range(4):
        line(log, n)
    records = reopen()
    rows = dict(records.all("audit"))
    if damage == "edit":
        put(records, "audit", "000000000001", {**rows["000000000001"], "amount_paise": 9})
    elif damage == "remove":
        records.update("audit", "000000000001", lambda _: None)
    else:
        put(records, "audit", "000000000001", rows["000000000002"])
        put(records, "audit", "000000000002", rows["000000000001"])
    with pytest.raises(AuditTampered):
        AuditLog(reopen(), KEY)


def test_two_gateways_cannot_both_write_one_audit(reopen):
    one, two = AuditLog(reopen(), KEY), AuditLog(reopen(), KEY)
    line(one, 0)
    with pytest.raises(AuditUnavailable):
        line(two, 0)
    assert len(two) == 0, "what was not stored must not be in memory either"
    assert len(AuditLog(reopen(), KEY)) == 1


def test_an_entry_that_cannot_be_stored_is_not_an_entry(reopen):
    records = reopen()
    log = AuditLog(records, KEY)
    line(log, 0)
    head = log.head
    records.update = lambda *a: (_ for _ in ()).throw(StoreUnavailable("disk full"))
    with pytest.raises(AuditUnavailable):
        line(log, 1)
    assert log.head == head and len(log) == 1


# --- approvals -----------------------------------------------------------------


def ask(store, **extra):
    return store.open(mandate_id="m", amount_paise=5_000, cart={"SKU": 1}, context="why",
                      reason="odd", reservation_id="r1", idempotency_key="k1",
                      counterparty="Meridian", chain=("b0", "b1"), **extra)


def test_a_payment_waiting_on_a_person_still_waits(reopen):
    asked = ask(ApprovalStore(records=reopen()))
    found = ApprovalStore(records=reopen()).pending()
    assert found == [asked]
    decided = ApprovalStore(records=reopen()).resolve(asked.id, approved=True, by="asha")
    assert decided.status is ApprovalStatus.APPROVED and decided.decided_by == "asha"
    with pytest.raises(AlreadyResolved):
        ApprovalStore(records=reopen()).resolve(asked.id, approved=False)


def test_a_question_ends_with_the_authority_behind_it():
    soon = datetime.now(timezone.utc) + timedelta(seconds=30)
    assert ask(ApprovalStore(), not_after=soon).expires_at == soon
    late = datetime.now(timezone.utc) + timedelta(days=1)
    assert ask(ApprovalStore(), not_after=late).expires_at < late


# --- receipts ------------------------------------------------------------------


def test_a_receipt_is_still_there(reopen):
    ReplayStore(records=reopen()).record("k", {"order_id": "o1"})
    assert ReplayStore(records=reopen()).get("k").result == {"order_id": "o1"}


def test_old_receipts_are_dropped(reopen):
    ReplayStore(records=reopen()).record("k", {"order_id": "o1"})
    expired = ReplayStore(ttl=timedelta(0), records=reopen())
    assert expired.get("k") is None and expired.purge() == 1
    assert reopen().all("receipts") == []
