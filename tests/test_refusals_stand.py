"""A person's no is an answer, and a person's attention is not free.

Saying no used to release the hold and forget the payment. The agent could send
it again at once, the monitor would be asked afresh, and if it happened to say
yes this time the payment went through. If it did not, the person was asked
again, and again, until somebody clicked the other button.
"""

from __future__ import annotations

import pytest

from pocketchange import gateway
from pocketchange.monitor import Verdict
from tests.attacks.conftest import Gateway

CART = {"STA-A4-5": 40}


@pytest.fixture
def gw():
    return Gateway()


def refuse(gw, approval):
    r = gw.operator.post(f"/approvals/{approval}", json={"decision": "deny", "note": "too much"})
    assert r.status_code == 200


def test_the_same_payment_does_not_come_back(gw):
    m = gw.mandate()
    refuse(gw, gw.escalate(m["token"], amount=5_000, cart=CART))
    gw.monitor(Verdict.ALLOW)                              # a second opinion, and a luckier one
    snap = gw.snapshot()
    r = gw.pay(m["token"], 5_000, CART)
    gw.blocked(r, 403, snap, audit="pay")
    assert "a person refused this" in r.json()["detail"]["denied"]


def test_not_from_a_sibling_either(gw):
    m = gw.mandate()
    refuse(gw, gw.escalate(m["token"], amount=5_000, cart=CART))
    gw.monitor(Verdict.ALLOW)
    sub = gw.delegate(m["token"], budget=50_000)
    snap = gw.snapshot()
    gw.blocked(gw.pay(sub, 5_000, CART), 403, snap, audit="pay")


@pytest.mark.parametrize("amount,extra", [(4_999, {}), (5_000, {"counterparty": "someone-else"})],
                         ids=["a_rupee_less", "another_name_on_it"])
def test_the_same_cart_dressed_differently_goes_back_to_the_person(gw, amount, extra):
    m = gw.mandate()
    refuse(gw, gw.escalate(m["token"], amount=5_000, cart=CART))
    gw.monitor(Verdict.ALLOW)
    r = gw.pay(m["token"], amount, CART, **extra)
    assert r.status_code in (202, 403)
    assert gw.state.rail.orders == []


def test_another_cart_is_another_question(gw):
    m = gw.mandate()
    refuse(gw, gw.escalate(m["token"], amount=5_000, cart=CART))
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(m["token"], 1_000, {"TNR-LSR-1": 1}).status_code == 200


def test_another_mandate_is_not_bound_by_it(gw):
    """The person who signs a new mandate may well have changed their mind."""
    first, second = gw.mandate(), gw.mandate()
    refuse(gw, gw.escalate(first["token"], amount=5_000, cart=CART))
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(second["token"], 5_000, CART).status_code == 200


def test_a_refusal_survives_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("POCKETCHANGE_STORE", f"sqlite:{tmp_path / 'gateway.db'}")
    monkeypatch.delenv("POCKETCHANGE_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setenv("POCKETCHANGE_KEY_DIR", str(tmp_path / "keys"))
    gw = Gateway()
    m = gw.mandate()
    refuse(gw, gw.escalate(m["token"], amount=5_000, cart=CART))
    again = Gateway()
    again.monitor(Verdict.ALLOW)
    assert again.pay(m["token"], 5_000, CART).status_code == 403


# --- three noes ----------------------------------------------------------------


def test_three_refusals_stop_the_mandate(gw):
    m = gw.mandate()
    sub = gw.delegate(m["token"], budget=50_000)
    for n in range(3):
        refuse(gw, gw.escalate(m["token"], amount=5_000, cart={"STA-A4-5": 40 + n}))
    gw.monitor(Verdict.ALLOW)
    for token in (m["token"], sub):
        snap = gw.snapshot()
        r = gw.pay(token, 100, {"TNR-LSR-1": 1})
        gw.blocked(r, 403, snap, audit="pay")
        assert "stopped" in r.json()["detail"]["denied"]
    r = gw.agent.post("/delegate", json={"token": m["token"], "tools": ["pay"],
                                         "budget_paise": 100, "context": "one more"})
    assert r.status_code == 403


def test_two_do_not(gw):
    m = gw.mandate()
    for n in range(2):
        refuse(gw, gw.escalate(m["token"], amount=5_000, cart={"STA-A4-5": 40 + n}))
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(m["token"], 100, {"TNR-LSR-1": 1}).status_code == 200


# --- the queue -----------------------------------------------------------------


def test_one_mandate_cannot_fill_the_queue(gw):
    """One token queued sixty-one questions in a check. People get worse at
    answering long before that."""
    m = gw.mandate()
    gw.monitor(Verdict.ESCALATE, "odd")
    answers = [gw.pay(m["token"], 100 + n, {"STA-A4-5": n}).status_code for n in range(8)]
    limit = gateway.MAX_PENDING_PER_MANDATE
    assert answers == [202] * limit + [429] * (8 - limit)
    assert len(gw.operator.get("/approvals").json()["pending"]) == limit
    held = gw.state.ledger.state(m["mandate_id"]).reserved_paise
    assert held == sum(100 + n for n in range(limit)), "what was not asked is not held"
    # and somebody else's question still gets through
    assert gw.pay(gw.mandate()["token"], 100, {"STA-A4-5": 1}).status_code == 202


def test_an_answer_makes_room_for_the_next_question(gw):
    m = gw.mandate()
    gw.monitor(Verdict.ESCALATE, "odd")
    first = gw.pay(m["token"], 100, {"n": 0}).json()["detail"]["approval_id"]
    for n in range(1, gateway.MAX_PENDING_PER_MANDATE):
        gw.pay(m["token"], 100, {"n": n})
    assert gw.pay(m["token"], 100, {"n": 99}).status_code == 429
    refuse(gw, first)
    assert gw.pay(m["token"], 100, {"n": 99}).status_code == 202
