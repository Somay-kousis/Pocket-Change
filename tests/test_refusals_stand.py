"""A person's no is an answer, and a person's attention is not free.

Saying no used to release the hold and forget the payment. The agent could send
it again at once, the monitor would be asked afresh, and if it happened to say
yes this time the payment went through. If it did not, the person was asked
again, and again, until somebody clicked the other button.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from pocketchange.routes import judging
from pocketchange import gateway
from pocketchange.approvals import AlreadyResolved, ApprovalStore
from pocketchange.monitor import Verdict
from tests._operator import approve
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


# --- a yes is for what was on the screen ---------------------------------------


@pytest.mark.parametrize("digest", ["0" * 64, "", None], ids=["another", "an_empty_one", "none"])
def test_a_yes_has_to_say_what_it_is_for(gw, digest):
    """Between looking and pressing, what is waiting may not be what it was."""
    m = gw.mandate()
    held = gw.escalate(m["token"], amount=5_000, cart=CART)
    snap = gw.snapshot()
    r = gw.operator.post(f"/approvals/{held}", json={"decision": "approve", "digest": digest})
    gw.blocked(r, 409, snap, audit="approve")
    assert "not what is waiting" in r.json()["detail"]["denied"]
    assert gw.state.approvals.get(held).is_open, "and it can still be answered"
    assert approve(gw.operator, held).status_code == 200


def test_a_digest_is_of_everything_a_person_goes_by(gw):
    """Who is paid, how much, for what, and the rest of the card."""
    m = gw.mandate()
    first = gw.state.approvals.get(gw.escalate(m["token"], amount=5_000, cart=CART))
    for name, other in (("amount_paise", 5_001), ("counterparty", "someone-else"),
                        ("cart", {"STA-A4-5": 41}), ("context", "other words")):
        assert replace(first, **{name: other}).digest != first.digest, name


def test_a_no_needs_no_digest(gw):
    held = gw.escalate(gw.mandate()["token"], amount=5_000, cart=CART)
    assert gw.operator.post(f"/approvals/{held}", json={"decision": "deny"}).status_code == 200


def test_a_yes_after_the_deadline_comes_too_late():
    """The sweep runs before an answer is taken, so this is about the moment between
    the two. A no may still come: it only says what is going to happen anyway."""
    store = ApprovalStore()
    late = [store.open(mandate_id="m", amount_paise=1, cart={}, context="x", reason="y",
                       ttl=timedelta(seconds=-1)).id for _ in range(2)]
    with pytest.raises(AlreadyResolved, match="ran out before it was answered"):
        store.resolve(late[0], approved=True)
    assert store.get(late[0]).is_open, "left for the sweep, which gives the money back"
    assert store.resolve(late[1], approved=False).status.value == "denied"


# --- the amount from which a person is asked -----------------------------------


def asking_above(gw, paise):
    return gw.operator.post("/mandates", json={
        "budget_paise": 100_000, "purpose": "paper", "approve_above_paise": paise}).json()["token"]


def test_from_that_amount_on_a_person_is_asked(gw):
    gw.monitor(Verdict.ALLOW)
    tok = asking_above(gw, 10_000)
    assert gw.pay(tok, 9_999, {"n": 1}).status_code == 200
    r = gw.pay(asking_above(gw, 10_000), 10_000, {"n": 1})
    assert r.status_code == 202
    assert gw.state.approvals.get(r.json()["detail"]["approval_id"]).kind == "threshold"


def test_two_halves_are_asked_about_like_the_whole(gw):
    """Counted since the last time a person looked, or a limit on one payment is a
    limit on nothing."""
    gw.monitor(Verdict.ALLOW)
    tok = asking_above(gw, 10_000)
    assert gw.pay(tok, 6_000, {"n": 1}).status_code == 200
    second = gw.pay(tok, 6_000, {"n": 2})
    assert second.status_code == 202
    assert gw.pay(tok, 3_999, {"n": 3}).status_code == 200, "what was held is not counted"
    assert approve(gw.operator, second.json()["detail"]["approval_id"]).status_code == 200
    assert gw.pay(tok, 6_000, {"n": 4}).status_code == 200, "a person has looked. It starts again"


def test_nobody_below_can_raise_it_or_start_their_own_count(gw):
    gw.monitor(Verdict.ALLOW)
    tok = asking_above(gw, 10_000)
    one, other = (gw.delegate(tok, budget=50_000, context=f"part {n}") for n in "ab")
    assert gw.pay(one, 6_000, {"n": 1}).status_code == 200
    assert gw.pay(other, 6_000, {"n": 2}).status_code == 202


@pytest.mark.parametrize("value,status", [("5000", 202), ("5001", 200), ("", 200), ("0", 200),
                                          ("five thousand", 202)])
def test_the_gateway_can_ask_for_every_mandate(gw, monkeypatch, value, status):
    """And a limit nobody can read asks about everything."""
    monkeypatch.setenv("POCKETCHANGE_APPROVE_ABOVE_PAISE", value)
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(gw.mandate()["token"], 5_000).status_code == status


# --- the queue -----------------------------------------------------------------


def test_one_mandate_cannot_fill_the_queue(gw):
    """One token queued sixty-one questions in a check. People get worse at
    answering long before that."""
    m = gw.mandate()
    gw.monitor(Verdict.ESCALATE, "odd")
    answers = [gw.pay(m["token"], 100 + n, {"STA-A4-5": n}).status_code for n in range(8)]
    limit = judging.MAX_PENDING_PER_MANDATE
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
    for n in range(1, judging.MAX_PENDING_PER_MANDATE):
        gw.pay(m["token"], 100, {"n": n})
    assert gw.pay(m["token"], 100, {"n": 99}).status_code == 429
    refuse(gw, first)
    assert gw.pay(m["token"], 100, {"n": 99}).status_code == 202
