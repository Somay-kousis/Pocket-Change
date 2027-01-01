"""A person's answer, when something else goes wrong around it."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from pocketchange.routes import paying
from pocketchange import running
from pocketchange.routes import judging
from pocketchange import gateway, token
from pocketchange.ledger import LedgerUnavailable
from pocketchange.monitor import Verdict
from tests._operator import approve
from tests.attacks.conftest import Gateway

CART = {"STA-A4-5": 40}


@pytest.fixture
def gw():
    return Gateway()


def deny(gw, approval_id):
    return gw.operator.post(f"/approvals/{approval_id}", json={"decision": "deny"})


def broken_once(monkeypatch, ledger, name):
    """The next call to this fails the way a store that is away fails."""
    real, calls = getattr(ledger, name), []

    def once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise LedgerUnavailable("the store is away")
        return real(*args, **kwargs)

    monkeypatch.setattr(ledger, name, once)
    return calls


# --- a no is a no --------------------------------------------------------------


def test_a_no_is_kept_when_giving_the_budget_back_fails(gw, monkeypatch):
    """It was remembered last. A store that hiccuped in between left the payment
    refused on the screen and free to be sent again."""
    raw = gw.mandate()["token"]
    held = gw.escalate(raw, 5_000, CART)
    broken_once(monkeypatch, gw.state.ledger, "release")
    assert deny(gw, held).json()["status"] == "denied"
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(raw, 5_000, CART).status_code == 403


def test_a_hold_that_could_not_be_released_is_found_later(gw, monkeypatch):
    m = gw.mandate()
    held = gw.escalate(m["token"], 5_000, CART)
    broken_once(monkeypatch, gw.state.ledger, "release")
    deny(gw, held)
    assert gw.state.ledger.state(m["mandate_id"]).reserved_paise == 5_000
    from pocketchange import settlement

    monkeypatch.setattr(settlement, "now",
                        lambda: datetime.now(timezone.utc) + settlement.ABANDONED_AFTER)
    settlement.recover(gw.state)
    assert gw.state.ledger.state(m["mandate_id"]).reserved_paise == 0


def test_one_release_that_fails_does_not_strand_the_others(gw, monkeypatch):
    m = gw.mandate(budget=100_000)
    held = [gw.escalate(m["token"], 3_000, {"STA-A4-5": 40 + n}) for n in range(3)]
    for one in held:
        gw.let_expire(one)
    broken_once(monkeypatch, gw.state.ledger, "release")
    gw.operator.get("/approvals")
    assert gw.state.ledger.state(m["mandate_id"]).reserved_paise == 3_000


# --- how long a question stands ------------------------------------------------


def test_a_question_outlives_the_short_lived_token_that_asked(gw):
    """A leaf lives for a minute or two. That is not how long a person gets."""
    m = gw.mandate()
    leaf = gw.delegate(m["token"], budget=20_000, ttl=60)
    held = gw.escalate(leaf, 5_000, CART)
    waiting = gw.state.approvals.get(held)
    assert waiting.expires_at - waiting.created_at > timedelta(minutes=10)
    assert approve(gw.operator, held).json()["status"] == "approved"


def test_it_does_not_outlive_the_mandate(gw):
    m = gw.mandate(ttl=120)
    held = gw.escalate(m["token"], 5_000, CART)
    waiting = gw.state.approvals.get(held)
    assert waiting.expires_at - waiting.created_at <= timedelta(seconds=120)


def test_budget_behind_a_question_nobody_answered_is_free_again_when_it_is_needed(gw):
    """It stayed held until somebody opened the queue, and a console that is shut
    never does."""
    raw = gw.mandate(budget=10_000)["token"]
    gw.let_expire(gw.escalate(raw, 8_000, CART))
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(raw, 5_000, {"STA-A4-5": 1}).status_code == 200


def test_an_answered_question_is_not_kept_for_ever(gw):
    held = gw.escalate(gw.mandate()["token"], 5_000, CART)
    deny(gw, held)
    gw.state.approvals.purge()
    assert deny(gw, held).status_code == 409                       # still known, and answered
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    gw.state.records.update("approvals", held, lambda row: {**row, "decided_at": old})
    gw.state.approvals.purge()
    assert len(gw.state.approvals) == 0


# --- when the gateway itself is what is wrong ----------------------------------


def test_no_time_to_check_is_not_a_refusal(gw, monkeypatch):
    raw = gw.mandate()["token"]
    snap = gw.snapshot()
    monkeypatch.setattr(token, "MAX_CHECK_TIME", timedelta(0))
    r = gw.pay(raw, 1_000)
    gw.blocked(r, 503, snap, audit="pay")
    assert "too busy" in r.json()["detail"]["denied"] and r.headers["retry-after"]
    r = gw.agent.post("/delegate", json={"token": raw, "tools": ["pay"], "budget_paise": 1,
                                         "context": "c"})
    gw.blocked(r, 503, snap, audit="delegate")


def test_a_payment_that_breaks_off_is_written_down_and_lets_go(gw, monkeypatch):
    """"Every denial is written to the audit trail" was not true of this one."""
    m = gw.mandate()
    monkeypatch.setattr(paying, "person_wanted", lambda *a: 1 / 0)
    r = gw.pay(m["token"], 1_000)
    assert r.status_code == 500
    last = gw.state.audit.entries()[-1]
    assert last.tool == "pay" and "ZeroDivisionError" in last.reason
    assert gw.state.ledger.state(m["mandate_id"]).reserved_paise == 0


def test_slow_payments_cannot_keep_the_stop_button_waiting(gw):
    """Forty payments waiting on a slow model held every thread there was, and a
    request to stop them would have waited behind them."""
    raw = gw.mandate()["token"]
    gw.state.paying = threading.BoundedSemaphore(1)
    gw.state.paying.acquire()
    refused = []
    waiting = threading.Thread(target=lambda: refused.append(gw.pay(raw, 1_000)))
    waiting.start()
    assert gw.operator.post("/freeze", json={"reason": "stop"}).status_code == 200
    waiting.join(timeout=10)
    assert refused[0].status_code == 503 and refused[0].headers["retry-after"]
    assert gateway.THREADS - running.MAX_PAYING >= 30


# --- and when its books are ----------------------------------------------------


@pytest.fixture
def on_firestore(monkeypatch):
    from pocketchange.ledger import FirestoreLedger
    from pocketchange.records import FirestoreRecords
    from tests.support import fake_firestore

    gw = Gateway()
    client = fake_firestore.Client()
    gw.state.ledger = FirestoreLedger(client=client, firestore=fake_firestore)
    gw.client = client
    return gw


def test_a_payment_made_while_the_books_are_contended_keeps_its_order_id(on_firestore):
    gw = on_firestore
    raw = gw.mandate()["token"]
    real = gw.state.rail.create_order

    def and_then_contention(**asked):
        order = real(**asked)
        gw.client.contended = True
        return order

    gw.state.rail.create_order = and_then_contention
    paid = gw.pay(raw, 1_000)
    gw.client.contended = False
    assert paid.status_code == 200
    order_id = gw.state.rail.orders[0].id
    assert paid.json()["order_id"] == order_id
    assert gw.state.audit.entries()[-1].detail["order_id"] == order_id
    assert gw.pay(raw, 1_000).json()["order_id"] == order_id
    assert len(gw.state.rail.orders) == 1


def test_books_that_are_away_mean_no_payment_and_a_line_saying_so(on_firestore):
    gw = on_firestore
    raw = gw.mandate()["token"]
    gw.client.down = True
    snap_orders = len(gw.state.rail.orders)
    r = gw.pay(raw, 1_000)
    assert r.status_code == 503 and r.headers["retry-after"]
    assert len(gw.state.rail.orders) == snap_orders
    last = gw.state.audit.entries()[-1]
    assert last.decision.value == "denied" and "own records" in last.reason
