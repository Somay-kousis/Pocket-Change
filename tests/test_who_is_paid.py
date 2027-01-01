"""Who gets the money is part of what a payment is.

The fingerprint covered the cart and the amount. So two payers buying the same
ream of paper at the same price from two suppliers were one payment: the second
was answered 200 with the first one's order, its supplier was never paid, and the
payer was told it had been.
"""

from __future__ import annotations

import pytest

from pocketchange.monitor import Verdict
from tests._operator import approve
from tests.attacks.conftest import Gateway

CART = {"STA-A4-5": 1}


@pytest.fixture
def gw():
    return Gateway()


@pytest.fixture
def mandate(gw):
    return gw.mandate()["token"]


def test_two_suppliers_of_the_same_thing_are_both_paid(gw, mandate):
    first = gw.pay(mandate, 1_000, CART, counterparty="apex").json()
    second = gw.pay(mandate, 1_000, CART, counterparty="northgate").json()
    assert (first["replayed"], second["replayed"]) == (False, False)
    assert first["order_id"] != second["order_id"]
    assert gw.state.counterparties.lookup("northgate").orders == 1


def test_each_of_them_is_still_paid_once(gw, mandate):
    for name in ("apex", "northgate"):
        gw.pay(mandate, 1_000, CART, counterparty=name)
    again = [gw.pay(mandate, 1_000, CART, counterparty=n).json() for n in ("apex", "northgate")]
    assert [r["replayed"] for r in again] == [True, True]
    assert len(gw.state.rail.orders) == 2


@pytest.mark.parametrize("spelling", ["Apex", " apex ", "\uff21\uff30\uff25\uff38", "ap\u200bex"])
def test_another_spelling_is_not_another_supplier(gw, mandate, spelling):
    first = gw.pay(mandate, 1_000, CART, counterparty="apex").json()
    again = gw.pay(mandate, 1_000, CART, counterparty=spelling).json()
    assert again["replayed"] and again["order_id"] == first["order_id"]


@pytest.mark.parametrize("first,then", [
    pytest.param({}, {"counterparty": "apex"}, id="a_name_is_added"),
    pytest.param({"counterparty": "apex"}, {}, id="the_name_is_dropped"),
])
def test_a_resend_that_adds_or_drops_the_name_is_the_same_payment(gw, mandate, first, then):
    one = gw.pay(mandate, 1_000, CART, **first).json()
    two = gw.pay(mandate, 1_000, CART, **then).json()
    assert two["replayed"] and two["order_id"] == one["order_id"]
    assert len(gw.state.rail.orders) == 1


def test_the_receipt_says_who_was_paid(gw, mandate):
    assert gw.pay(mandate, 1_000, CART, counterparty="Apex Traders").json()["payee"] == "Apex Traders"
    assert gw.pay(mandate, 2_000, CART).json()["payee"] == ""


def test_a_repeat_for_one_supplier_is_counted_for_that_supplier(gw, mandate):
    gw.pay(mandate, 1_000, CART, counterparty="apex")
    gw.pay(mandate, 1_000, CART, counterparty="northgate")
    held = gw.pay(mandate, 1_000, CART, counterparty="northgate", repurchase=True)
    assert held.status_code == 202 and held.json()["detail"]["occurrence"] == 1
    paid = approve(gw.operator, held.json()["detail"]["approval_id"]).json()
    assert paid["status"] == "approved" and paid["payee"] == "northgate"
    assert gw.state.counterparties.lookup("northgate").orders == 2


def test_a_cart_refused_for_one_supplier_goes_to_a_person_for_the_next(gw, mandate):
    held = gw.escalate(mandate, 5_000, CART, counterparty="apex")
    gw.operator.post(f"/approvals/{held}", json={"decision": "deny"})
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(mandate, 5_000, CART, counterparty="apex").status_code == 403
    assert gw.pay(mandate, 5_000, CART, counterparty="northgate").status_code == 202


# --- and what the payer is told about what is left ------------------------------


def test_what_is_left_is_what_this_payer_can_still_spend(gw, mandate):
    """It was the balance of the whole mandate, which a payer with Rs 40 left read
    as Rs 940."""
    payer = gw.delegate(mandate, budget=5_000)
    assert gw.pay(payer, 1_000, CART).json()["remaining_paise"] == 4_000


def test_what_is_left_is_never_more_than_any_level_above_has(gw, mandate):
    broker = gw.delegate(mandate, tools=("delegate", "pay"), budget=6_000,
                         to="aip:web:pocketchange.dev/broker")
    one, two = (gw.delegate(broker, budget=5_000, context=c) for c in ("first", "second"))
    gw.pay(one, 4_000, CART)
    assert gw.pay(two, 1_000, {"STA-A4-5": 2}).json()["remaining_paise"] == 1_000


@pytest.mark.parametrize("smaller", [199.5, True, "2000", -5, 0, 5_000, None])
def test_an_amount_that_is_not_one_is_a_question_for_a_person(gw, mandate, smaller):
    """The monitor asked for less, in something that is not whole paise."""
    from pocketchange.monitor import Judgement

    class Fraction:
        judges = True

        def judge(self, situation):
            return Judgement(Verdict.DEFER, "half of that", 0.9, suggested_amount_paise=smaller)

    gw.state.monitor = Fraction()
    assert gw.pay(mandate, 5_000, CART).status_code == 202
    assert gw.state.rail.orders == []
