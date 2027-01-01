"""What can happen between two steps that each look right by themselves.

Found by a last review: a hold given back while it was being charged, a resend that
looked like another payment until the first one had a receipt, and payments that went on
with nowhere to write them down.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from fastapi import HTTPException, Request

from pocketchange import running, settlement
from pocketchange.audit import AuditLog, AuditUnavailable, Decision
from pocketchange.client import _outcome
from pocketchange.ledger import LedgerUnavailable
from pocketchange.monitor import Verdict
from pocketchange.razorpay_client import PaymentUnknown
from pocketchange.records import MemoryRecords, StoreUnavailable
from pocketchange.routes import people
from pocketchange.routes.shapes import ApprovalDecision
from tests._operator import OPERATOR_TOKEN, approve
from tests.attacks.conftest import Gateway

CART = {"STA-A4-5": 2}


@pytest.fixture
def gw():
    return Gateway()


# --- the sweep and the yes -----------------------------------------------------


def test_a_hold_is_not_given_back_while_it_is_being_charged(gw, monkeypatch):
    """The sweep looked at a hold nobody had asked about for five minutes. Before it let
    go, a person said yes and the rail was asked. It let go all the same: the order stood,
    the budget was free again, and a limit of 100 was good for 170."""
    m = gw.mandate(budget=10_000)
    held = gw.escalate(m["token"], amount=8_000, cart=CART)
    ledger = gw.state.ledger
    hold, = ledger.open_holds()
    ledger._holds[hold.id] = replace(hold, created_at=hold.created_at - timedelta(minutes=10))
    monkeypatch.setattr(gw.state.approvals, "pending", lambda: [])       # answered just now
    looking, asked, swept = gw.state.replays.get, threading.Event(), threading.Event()
    order, answers = gw.state.rail.create_order, []

    def slow_rail(**kw):
        asked.set()
        swept.wait(60)
        return order(**kw)

    def and_then_a_person_says_yes(key):
        if not asked.is_set():
            yes.start()
            asked.wait(60)
        return looking(key)

    seen = gw.state.approvals.get(held).digest
    yes = threading.Thread(target=lambda: answers.append(
        approve(gw.operator, held, digest=seen).status_code))
    monkeypatch.setattr(gw.state.rail, "create_order", slow_rail)
    monkeypatch.setattr(gw.state.replays, "get", and_then_a_person_says_yes)
    settlement.recover(gw.state)
    swept.set()
    yes.join(60)
    monkeypatch.undo()
    assert answers == [200]
    orders = sum(o.amount_paise for o in gw.state.rail.orders)
    books = ledger.state(m["mandate_id"])
    assert books.committed_paise + books.reserved_paise >= orders, "an order nobody counts"
    gw.monitor(Verdict.ALLOW)
    gw.pay(m["token"], 9_000, {"n": 1})
    assert sum(o.amount_paise for o in gw.state.rail.orders) <= 10_000


def test_one_payment_the_sweep_trips_over_does_not_stop_the_rest(gw, monkeypatch):
    m = gw.mandate()
    for n in range(3):
        gw.state.ledger.reserve(m["mandate_id"], 100 + n, f"k{n}")
    for hold in gw.state.ledger.open_holds():
        gw.state.ledger._holds[hold.id] = replace(
            hold, created_at=hold.created_at - timedelta(minutes=10))
    real = settlement.resume

    def trips(books, hold, **kw):
        if hold.idempotency_key == "k0":
            raise RuntimeError("something about this one")
        return real(books, hold, **kw)

    monkeypatch.setattr(settlement, "resume", trips)
    assert settlement.recover(gw.state)["released"] == 2


# --- the same payment, with the name left out ----------------------------------


@pytest.mark.parametrize("first,second", [({"counterparty": "apex"}, {}), ({}, {"counterparty": "apex"})],
                         ids=["dropped", "added"])
def test_a_resend_that_drops_or_adds_the_name_waits_for_the_first(gw, first, second):
    """Once there is a receipt it gets that. Until then the ledger saw two keys, and a
    lost answer followed by such a resend was two orders."""
    m = gw.mandate()
    asked = []

    def lost(**order):
        asked.append(order["receipt"])
        raise PaymentUnknown("no answer")

    real, gw.state.rail.create_order = gw.state.rail.create_order, lost
    assert gw.pay(m["token"], 5_000, CART, **first).status_code == 504
    gw.state.rail.create_order = real
    again = gw.pay(m["token"], 5_000, CART, **second)
    assert again.status_code in (200, 504), again.text
    assert len({o.receipt for o in gw.state.rail.orders} | set(asked)) == 1


def test_nor_while_it_waits_for_a_person(gw):
    m = gw.mandate()
    gw.escalate(m["token"], amount=5_000, cart=CART, counterparty="apex")
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(m["token"], 5_000, CART).status_code == 409
    assert gw.state.rail.orders == []


def test_two_suppliers_are_still_two_payments(gw):
    m = gw.mandate()
    gw.escalate(m["token"], amount=5_000, cart=CART, counterparty="apex")
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(m["token"], 5_000, CART, counterparty="northgate").status_code == 200


# --- nowhere to write it down --------------------------------------------------


def test_a_second_gateway_on_the_same_books_pays_nothing(gw):
    """The pages said that it is stopped. It was stopped from refusing: a payment is only
    written down after it is made, and the failure of that was nobody's business."""
    records = MemoryRecords()
    gw.state.audit = AuditLog(records)
    m = gw.mandate()
    gw.state.audit = second = AuditLog(records, gw.state.audit.key)
    assert gw.pay(m["token"], 1_000, {"n": 1}).status_code == 200
    first = AuditLog(records, second.key)
    first.append(mandate_id="m", actor="the other gateway", tool="pay",
                 decision=running.state.audit.entries()[-1].decision, reason="paid")
    snap = gw.snapshot()
    assert gw.pay(m["token"], 1_000, {"n": 2}).status_code == 503
    assert len(gw.state.rail.orders) == snap.orders
    held = gw.state.ledger.state(m["mandate_id"]).reserved_paise
    assert held == 0


def test_a_yes_is_not_used_up_when_it_cannot_be_written_down(gw, monkeypatch):
    held = gw.escalate(gw.mandate()["token"])

    def down():
        raise AuditUnavailable("the disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(gw.state.audit, "check", down)
        assert approve(gw.operator, held).status_code == 503
    assert gw.state.approvals.get(held).is_open and gw.state.rail.orders == []
    assert approve(gw.operator, held).status_code == 200


def test_after_a_write_that_failed_the_next_payment_waits_until_writing_works(monkeypatch):
    records = MemoryRecords()
    log = AuditLog(records)
    down = [True]
    real = records.update

    def update(kind, key, change):
        if down and kind == AuditLog.KIND:
            raise StoreUnavailable("full")
        return real(kind, key, change)

    monkeypatch.setattr(records, "update", update)
    with pytest.raises(AuditUnavailable):
        log.append(mandate_id="m", actor="a", tool="pay", decision=Decision.ALLOWED, reason="x")
    with pytest.raises(AuditUnavailable):
        log.check()
    down.clear()
    log.check()
    assert log.entries()[-1].reason == "writing works again"


# --- an agent taken out of service while it waited -----------------------------


def test_a_withdrawn_card_counts_for_what_was_waiting(gw):
    name = "aip:web:pocketchange.dev/buyer/studio"
    card = {"name": "studio", "version": "1", "department": "ops", "owner": "asha",
            "identity": name, "capabilities": ["pay"], "max_budget_paise": 50_000}
    made = gw.operator.post("/agents", json=card)
    assert made.status_code == 200, made.text
    payer = gw.delegate(gw.mandate()["token"], budget=20_000, to=name)
    held = gw.escalate(payer, amount=5_000)
    assert gw.operator.post("/agents/studio/withdraw").status_code == 200
    snap = gw.snapshot()
    r = approve(gw.operator, held)
    assert r.status_code == 409 and gw.snapshot().orders == snap.orders
    assert gw.state.ledger.state(gw.state.approvals.get(held).mandate_id).reserved_paise == 0


# --- a stop, and a yes, in the same moment -------------------------------------


@pytest.mark.parametrize("stop", ["/revoke", "/freeze"])
def test_a_stop_that_was_answered_has_stopped_it(gw, monkeypatch, stop):
    """It came in after the authority was looked at and before the rail was asked. It said
    that nothing was waiting, and then the payment went out."""
    m = gw.mandate()
    held = gw.escalate(m["token"])
    real = gw.state.approvals.resolve

    def and_then_somebody_stops_it(*args, **kw):
        done = real(*args, **kw)
        body = {"reason": "now"} if stop == "/freeze" else {
            "reason": "now", "mandate_id": m["mandate_id"]}
        assert gw.operator.post(stop, json=body).status_code == 200
        return done

    monkeypatch.setattr(gw.state.approvals, "resolve", and_then_somebody_stops_it)
    assert approve(gw.operator, held).status_code == 409
    assert gw.state.rail.orders == []
    assert gw.state.ledger.state(m["mandate_id"]).reserved_paise == 0


def test_a_question_that_could_not_be_written_down_is_not_left_waiting(gw, monkeypatch):
    real = gw.state.audit.append

    def full(**entry):
        if entry["tool"] == "pay":
            raise AuditUnavailable("the disk is full")
        return real(**entry)

    monkeypatch.setattr(gw.state.audit, "append", full)
    gw.monitor(Verdict.ESCALATE, "odd")
    assert gw.pay(gw.mandate()["token"], 5_000, CART).status_code == 503
    assert gw.state.approvals.pending() == []


def test_a_supplier_is_paid_once_in_its_record_too(gw, monkeypatch):
    """The audit could not be written just after a payment. It was finished later, and the
    supplier then had two orders for it."""
    m = gw.mandate()
    real = gw.state.audit.append

    def full(**entry):
        raise AuditUnavailable("full")

    with monkeypatch.context() as patch:
        patch.setattr(gw.state.audit, "append", full)
        assert gw.pay(m["token"], 5_000, CART, counterparty="apex").status_code == 200
    assert gw.state.audit.append == real
    settlement.recover(gw.state)
    assert gw.state.counterparties.lookup("apex").orders == 1


@pytest.mark.parametrize("who", ["the_sweep", "a_resend", "a_resend_without_the_name"])
def test_a_payment_is_written_down_once(gw, monkeypatch, who):
    """Between the ledger and the receipt it looks like one that was never finished. Whoever
    looked in that moment finished it as well: two lines in the audit, and two orders in
    the supplier's record."""
    m, ledger = gw.mandate(), gw.state.ledger
    real, others = ledger.commit, []

    def look():
        if who == "the_sweep":
            settlement.recover(gw.state)
        else:
            extra = {"counterparty": "apex"} if who == "a_resend" else {}
            others.append(gw.pay(m["token"], 5_000, CART, **extra).status_code)

    def and_somebody_looks(*args, **kw):
        done = real(*args, **kw)
        if not others:
            thread = threading.Thread(target=look)
            others.append(thread)
            thread.start()
            thread.join(0.3)                     # it may have to wait for us
        return done

    monkeypatch.setattr(ledger, "commit", and_somebody_looks)
    assert gw.pay(m["token"], 5_000, CART, counterparty="apex").status_code == 200
    others[0].join(60)
    assert len(gw.state.rail.orders) == 1
    assert sum(e.reason == "paid" for e in gw.state.audit.entries()) == 1
    assert gw.state.counterparties.lookup("apex").orders == 1


# --- what the review before the merge found -------------------------------------


def test_a_resend_without_the_name_while_the_first_one_finishes(gw, monkeypatch):
    """first finishes between our look at the receipts and our look at the notes"""
    m = gw.mandate()
    L, R = gw.state.ledger, gw.state.replays
    settled, looked, done = threading.Event(), threading.Event(), threading.Event()
    rec, opened = R.record, L.open_holds
    out = []
    def slow_record(*a, **k):
        settled.set()
        looked.wait(60)
        return rec(*a, **k)

    def pay_first():
        out.append(gw.pay(m["token"], 5_000, CART, counterparty="apex").status_code)
        done.set()

    first = threading.Thread(target=pay_first)

    def holds():
        r = opened()
        if threading.current_thread() is not first:
            looked.set()
            done.wait(60)
        return r
    monkeypatch.setattr(R, "record", slow_record)
    first.start()
    settled.wait(60)
    monkeypatch.setattr(L, "open_holds", holds)
    r = gw.pay(m["token"], 5000, CART)
    first.join(60)
    assert len(gw.state.rail.orders) == 1


def test_the_sweep_does_not_take_what_a_person_just_approved(gw, monkeypatch):
    m = gw.mandate()
    held = gw.escalate(m["token"], amount=5000, cart=CART)
    L = gw.state.ledger
    h, = L.open_holds()
    L._holds[h.id] = replace(h, created_at=h.created_at - timedelta(minutes=10))
    real = gw.state.approvals.resolve
    def then_sweep(*a, **k):
        d = real(*a, **k)
        settlement.recover(gw.state)
        return d
    monkeypatch.setattr(gw.state.approvals, "resolve", then_sweep)
    r = approve(gw.operator, held)
    assert r.status_code == 200


def test_an_answer_that_comes_after_a_minute_is_written_down_once(gw, monkeypatch):
    m = gw.mandate()
    real, swept = gw.state.rail.create_order, []
    def slow(**k):
        o = real(**k)
        later = settlement.now() + timedelta(seconds=70)
        with monkeypatch.context() as p:
            p.setattr(settlement, "now", lambda: later)
            swept.append(settlement.recover(gw.state)["settled"])
        return o
    monkeypatch.setattr(gw.state.rail, "create_order", slow)
    assert gw.pay(m["token"], 5000, CART, counterparty="apex").status_code == 200
    assert swept == [1], "or nothing was tested"
    assert sum(e.reason == "paid" for e in gw.state.audit.entries()) == 1


def test_a_receipt_that_failed_is_written_later_and_the_entry_is_not(gw, monkeypatch):
    m = gw.mandate()
    def down(*a, **k):
        raise StoreUnavailable("x")
    with monkeypatch.context() as p:
        p.setattr(gw.state.replays, "record", down)
        assert gw.pay(m["token"], 5000, CART, counterparty="apex").status_code == 200
    settlement.recover(gw.state)
    assert sum(e.reason == "paid" for e in gw.state.audit.entries()) == 1


def test_nothing_says_that_writing_works_again_when_it_never_failed(monkeypatch):
    rec = MemoryRecords()
    log = AuditLog(rec)
    real = rec.update
    inside = threading.Event()
    def slow(kind, key, change):
        inside.set()
        time.sleep(.2)
        return real(kind, key, change)
    monkeypatch.setattr(rec, "update", slow)
    t = threading.Thread(target=lambda: log.append(
        mandate_id="m", actor="a", tool="pay", decision=Decision.ALLOWED, reason="x"))
    t.start()
    inside.wait(60)
    log.check()
    t.join()
    assert [e.reason for e in log.entries()] == ["x"]


def test_a_second_click_on_it_is_told_that_it_was_answered(gw):
    name = "aip:web:pocketchange.dev/buyer/studio"
    card = {"name": "studio", "version": "1", "department": "ops", "owner": "asha",
            "identity": name, "capabilities": ["pay"], "max_budget_paise": 50_000}
    gw.operator.post("/agents", json=card)
    payer = gw.delegate(gw.mandate()["token"], budget=20_000, to=name)
    held = gw.escalate(payer, amount=5_000)
    d = gw.state.approvals.get(held).digest
    gw.operator.post("/agents/studio/withdraw")
    assert approve(gw.operator, held, digest=d).status_code == 409
    assert approve(gw.operator, held, digest=d).status_code == 409


def test_a_payment_under_way_is_not_called_nothing(gw, monkeypatch):
    m = gw.mandate()
    real = gw.state.rail.create_order
    got = []
    def order(**k):
        got.append(gw.pay(m["token"], 5000, CART))   # the resend after a client timeout
        return real(**k)
    monkeypatch.setattr(gw.state.rail, "create_order", order)
    assert gw.pay(m["token"], 5000, CART).status_code == 200
    assert _outcome(httpx.Response(got[0].status_code, json=got[0].json())).status == "not_known"


def test_a_lowered_card_counts_for_what_was_waiting(gw):
    name = "aip:web:pocketchange.dev/buyer/studio"
    card = {"name": "studio", "version": "1", "department": "ops", "owner": "asha",
            "identity": name, "capabilities": ["pay"], "max_budget_paise": 50_000}
    gw.operator.post("/agents", json=card)
    payer = gw.delegate(gw.mandate()["token"], budget=20_000, to=name)
    held = gw.escalate(payer, amount=5_000)
    r = gw.operator.post("/agents", json={**card, "version": "2", "max_budget_paise": 10_000})
    gw.monitor(Verdict.ALLOW)
    direct = gw.pay(payer, 4_000, {"n": 9})
    assert direct.status_code == 403
    assert approve(gw.operator, held).status_code == 409 and gw.state.rail.orders == []


def test_an_order_that_was_made_is_never_called_nothing(gw, monkeypatch):
    """The store went away just after the rail said yes. The caller was told that the
    gateway would not act, and an agent told that buys something else."""
    replays, real = gw.state.replays, gw.state.rail.create_order

    def down(*args):
        raise StoreUnavailable("a blip")

    def order(**asked):
        made = real(**asked)
        monkeypatch.setattr(replays, "get", down)
        return made

    monkeypatch.setattr(gw.state.rail, "create_order", order)
    assert gw.pay(gw.mandate()["token"], 5_000, CART).status_code == 200
    assert len(gw.state.rail.orders) == 1


def test_a_repeat_that_names_the_supplier_this_time_is_still_a_question(gw):
    m = gw.mandate()
    assert gw.pay(m["token"], 5_000, CART).status_code == 200
    again = gw.pay(m["token"], 5_000, CART, counterparty="apex", repurchase=True)
    assert again.status_code == 202


def test_a_second_yes_does_not_erase_who_gave_the_first(gw, monkeypatch):
    """Two people press it at once, and the rail's answer to the first is lost."""
    held = gw.escalate(gw.mandate()["token"], amount=5_000, cart=CART, counterparty="apex")
    digest = gw.state.approvals.get(held).digest
    real, order, codes = settlement.about_to, gw.state.rail.create_order, []

    def lost(**asked):
        order(**asked)
        raise PaymentUnknown("lost")

    def after_the_other_one(books, payment):
        monkeypatch.setattr(settlement, "about_to", real)
        codes.append(approve(gw.operator, held, digest=digest).status_code)
        return real(books, payment)

    monkeypatch.setattr(gw.state.rail, "create_order", lost)
    monkeypatch.setattr(settlement, "about_to", after_the_other_one)
    codes.append(approve(gw.operator, held, digest=digest).status_code)
    assert codes == [504, 409]
    settlement.recover(gw.state, look_now=True)
    paid, = [e for e in gw.state.audit.entries() if e.reason == "paid"]
    assert paid.detail["approved_by"] and paid.detail["digest"] == digest


def test_a_note_that_stays_behind_does_not_cost_the_supplier_its_order(gw, monkeypatch):
    def down(*args):
        raise StoreUnavailable("x")

    with monkeypatch.context() as patch:
        patch.setattr(settlement, "delete", down)
        assert gw.pay(gw.mandate()["token"], 5_000, CART, counterparty="apex").status_code == 200
    settlement.recover(gw.state)
    assert gw.state.counterparties.lookup("apex").orders == 1


def test_a_question_from_an_older_version_is_held_against_the_card_too(gw):
    name = "aip:web:pocketchange.dev/buyer/studio"
    gw.operator.post("/agents", json={
        "name": "studio", "version": "1", "department": "ops", "owner": "asha",
        "identity": name, "capabilities": ["pay"], "max_budget_paise": 50_000})
    payer = gw.delegate(gw.mandate()["token"], budget=20_000, to=name)
    held = gw.escalate(payer, amount=5_000)
    gw.state.records.update("approvals", held, lambda row: {
        k: v for k, v in row.items() if k != "grants"})
    gw.operator.post("/agents/studio/withdraw")
    assert approve(gw.operator, held).status_code == 409


@pytest.mark.parametrize("end", ["another_no", "ran_out", "stopped", "store_away"])
def test_a_yes_that_comes_to_nothing_leaves_nothing_behind(gw, monkeypatch, end):
    m = gw.mandate()
    held = gw.escalate(m["token"], amount=5_000, cart=CART, counterparty="apex")
    real = gw.state.approvals.resolve

    def resolve(approval_id, **answer):
        if end == "store_away":
            raise StoreUnavailable("x")
        if end == "another_no":
            real(approval_id, approved=False, by="somebody else")
            for hold in gw.state.ledger.open_holds():
                gw.state.ledger.release(hold.id)
        if end == "ran_out":
            gw.let_expire(held)
        done = real(approval_id, **answer)
        gw.operator.post("/revoke", json={"reason": "n", "mandate_id": m["mandate_id"]})
        return done

    with monkeypatch.context() as patch:
        patch.setattr(gw.state.approvals, "resolve", resolve)
        assert approve(gw.operator, held).status_code in (409, 503)
    if end == "store_away":
        settlement.recover(gw.state)
        assert approve(gw.operator, held).status_code == 200
    else:
        gw.operator.get("/approvals")
        settlement.recover(gw.state)
        assert gw.state.ledger.open_holds() == [] and gw.state.rail.orders == []
    assert gw.state.records.all(settlement.NOTES) == []


@pytest.mark.parametrize("fails", [1, 2], ids=["the_first_write", "the_second_write"])
def test_half_a_receipt_is_not_a_receipt(gw, monkeypatch, fails):
    """A payment that names a supplier leaves two: its own, and the one a resend without
    the name looks for. With only its own written, the sweep took the work for done, and
    such a resend was paid as a new payment."""
    m, real, writes = gw.mandate(), gw.state.records.update, []

    def update(kind, key, change):
        if kind == gw.state.replays.KIND:
            writes.append(key)
            if len(writes) == fails:
                raise StoreUnavailable("x")
        return real(kind, key, change)

    with monkeypatch.context() as patch:
        patch.setattr(gw.state.records, "update", update)
        assert gw.pay(m["token"], 5_000, CART, counterparty="apex").status_code == 200
    settlement.recover(gw.state)
    assert gw.pay(m["token"], 5_000, CART).json()["replayed"] is True
    assert len(gw.state.rail.orders) == 1
    assert gw.state.counterparties.lookup("apex").orders == 1


# --- one write fails, or the process dies there --------------------------------


class Crash(BaseException):
    """Nothing in the gateway catches this, as nothing catches a power cut."""


def _break(patch, gw, at, how):
    """Every write goes through these. The one with this number does not happen."""
    count = [0]

    def watched(real, how=how):
        def write(*args, **kw):
            count[0] += 1
            if count[0] == at or (how is Crash and count[0] > at):
                raise how("x")
            return real(*args, **kw)
        return write

    patch.setattr(gw.state.records, "update", watched(gw.state.records.update))
    for name in ("release", "begin_charge", "commit"):
        patch.setattr(gw.state.ledger, name, watched(
            getattr(gw.state.ledger, name), Crash if how is Crash else LedgerUnavailable))
    return count


@pytest.mark.parametrize("how", [StoreUnavailable, Crash], ids=["fails", "dies"])
@pytest.mark.parametrize("at", range(1, 9))
@pytest.mark.parametrize("named", [True, False], ids=["same", "without_the_name"])
def test_a_no_lasts_wherever_it_breaks(gw, monkeypatch, at, how, named):
    """The question was closed first, and only then was the no written down for the next
    request. If that write failed, the person was told it had been answered, and the agent
    sent it again and was paid."""
    m = gw.mandate()
    held = gw.escalate(m["token"], amount=5_000, cart=CART, counterparty="apex")
    with monkeypatch.context() as patch:
        _break(patch, gw, at, how)
        try:
            # Not through the test client, which falls over in its own ways when this is raised.
            people.decide_approval(Request({
                "type": "http", "method": "POST", "path": "/", "query_string": b"", "state": {},
                "headers": [(b"x-operator-token", OPERATOR_TOKEN.encode())]}),
                held, ApprovalDecision(decision="deny"))
        except (Crash, HTTPException, StoreUnavailable, LedgerUnavailable, AuditUnavailable):
            pass
    gw.monitor(Verdict.ALLOW)
    if gw.state.approvals.get(held).is_open:
        return                                   # not answered at all, and still waiting
    again = {"counterparty": "apex"} if named else {}
    gw.pay(m["token"], 5_000, CART, **again)
    for hold in gw.state.ledger.open_holds():
        gw.state.ledger._holds[hold.id] = replace(
            hold, created_at=hold.created_at - timedelta(minutes=10))
    settlement.recover(gw.state)
    answer = gw.pay(m["token"], 5_000, CART, **again)
    # Refused, or in front of a person once more. Never paid.
    assert answer.status_code in (202, 403) or \
        answer.json()["detail"]["status"] == "pending_approval", answer.text
    assert gw.state.rail.orders == []
    assert gw.state.records.get("refusals", m["mandate_id"])["n"] == 1


@pytest.mark.parametrize("at", range(1, 16))
def test_a_yes_that_was_paid_is_answered_with_the_order(gw, monkeypatch, at):
    """Two counts are set back after the payment. When that failed, the person was told
    that the gateway would not act."""
    m = gw.mandate()
    held = gw.escalate(m["token"], amount=5_000, cart=CART, counterparty="apex")
    digest = gw.state.approvals.get(held).digest
    with monkeypatch.context() as patch:
        _break(patch, gw, at, StoreUnavailable)
        answer = approve(gw.operator, held, digest=digest)
    if gw.state.rail.orders:
        assert answer.status_code == 200, answer.text
    settlement.recover(gw.state)
    assert len(gw.state.rail.orders) <= 1
    spent = gw.state.ledger.state(m["mandate_id"]).committed_paise
    assert spent == sum(o.amount_paise for o in gw.state.rail.orders)


def _deny_while_failing(gw, monkeypatch, held, kind):
    """One write of this kind fails, once."""
    real, failed = gw.state.records.update, []

    def update(what, key, change):
        if what == kind and not failed:
            failed.append(key)
            raise StoreUnavailable("x")
        return real(what, key, change)

    with monkeypatch.context() as patch:
        patch.setattr(gw.state.records, "update", update)
        r = gw.operator.post(f"/approvals/{held}", json={"decision": "deny"})
    assert failed and r.status_code == 503


@pytest.mark.parametrize("kind", ["refused", "refusals", "revoked"])
def test_the_third_no_stops_the_mandate_also_when_it_breaks(gw, monkeypatch, kind):
    m = gw.mandate()
    for n in range(2):
        held = gw.escalate(m["token"], cart={"n": n})
        assert gw.operator.post(f"/approvals/{held}", json={"decision": "deny"}).status_code == 200
    third, other = (gw.escalate(m["token"], cart={"n": n}) for n in (3, 4))
    _deny_while_failing(gw, monkeypatch, third, kind)
    settlement.recover(gw.state)
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(m["token"], 100, {"n": 9}).status_code == 403
    assert not gw.state.approvals.get(other).is_open, "a stop closes what else was waiting"
    assert gw.state.ledger.state(m["mandate_id"]).reserved_paise == 0


def test_a_no_counts_for_every_agent_although_one_was_stopped_after_it(gw, monkeypatch):
    """They said no, got an error, and stopped the agent. The sweep took the stop for what
    had refused it, forgot the no, and another agent was paid for the same thing."""
    m = gw.mandate()
    one, other = (gw.delegate(m["token"], budget=20_000, context=f"part {n}") for n in "ab")
    held = gw.escalate(one, amount=5_000, cart=CART, counterparty="apex")
    _deny_while_failing(gw, monkeypatch, held, "refused")
    assert gw.operator.post("/revoke", json={"token": one, "reason": "stop it"}).status_code == 200
    settlement.recover(gw.state)
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(other, 5_000, CART, counterparty="apex").status_code == 403


def test_what_the_gateway_closed_is_not_a_persons_no(gw, monkeypatch):
    """It could not write the question down, and closed it. A sweep in that moment wrote
    that a person had refused, and a valid payment was turned away from then on."""
    m = gw.mandate()
    append, resolve = gw.state.audit.append, gw.state.approvals.resolve

    def full(**entry):
        if entry["tool"] == "pay" and entry["decision"] is Decision.ESCALATED:
            raise AuditUnavailable("full")
        return append(**entry)

    def and_then_a_sweep(*args, **kw):
        done = resolve(*args, **kw)
        settlement.recover(gw.state)
        return done

    with monkeypatch.context() as patch:
        patch.setattr(gw.state.audit, "append", full)
        patch.setattr(gw.state.approvals, "resolve", and_then_a_sweep)
        gw.monitor(Verdict.ESCALATE, "odd")
        assert gw.pay(m["token"], 5_000, CART).status_code == 503
    for hold in gw.state.ledger.open_holds():
        gw.state.ledger.release(hold.id)
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(m["token"], 5_000, CART).status_code == 200
