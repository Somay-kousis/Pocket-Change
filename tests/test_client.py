"""Spending from Python. An agent has to be able to tell four endings apart,
because what it should do next is different for each of them."""

from __future__ import annotations

import httpx
import pytest
from biscuit_auth import KeyPair
from fastapi.testclient import TestClient

from pocketchange import gateway, holder
from pocketchange.client import Purse
from pocketchange.monitor import Verdict
from tests.attacks.conftest import Gateway

CART = {"STA-A4-5": 3}


@pytest.fixture
def gw():
    return Gateway()


def purse(gw, raw, **extra):
    return Purse("http://gateway", raw, http=TestClient(
        gateway.app, base_url="http://gateway", raise_server_exceptions=False), **extra)


def test_paid(gw):
    mine = purse(gw, gw.mandate(budget=100_000)["token"])
    done = mine.pay(45_000, CART, to="Apex Traders", why="three reams")
    assert done.status == "paid" and done.order_id == gw.state.rail.orders[0].id
    assert done.left_paise == mine.left_paise() == 55_000
    assert gw.state.counterparties.lookup("apex-traders").orders == 1


def test_sending_it_again_is_the_same_payment_and_says_so(gw):
    mine = purse(gw, gw.mandate()["token"])
    first, again = (mine.pay(1_000, CART, to="apex", why="w") for _ in range(2))
    assert again.status == "paid" and again.order_id == first.order_id
    assert (first.again, again.again) == (False, True)


def test_refused_says_why_and_is_not_an_error_to_retry(gw):
    mine = purse(gw, gw.mandate(budget=1_000)["token"])
    done = mine.pay(5_000, CART, to="apex", why="w")
    assert done.status == "refused" and "budget" in done.said and done.order_id == ""


def test_waiting_for_a_person_is_neither(gw):
    gw.monitor(Verdict.ESCALATE, "forty reams")
    done = purse(gw, gw.mandate()["token"]).pay(1_000, CART, to="apex", why="w")
    assert done.status == "waiting" and done.approval_id.startswith("ap_") and "forty reams" in done.said


def test_a_rail_that_did_not_answer(gw):
    def lost(**_):
        from pocketchange.razorpay_client import PaymentUnknown
        raise PaymentUnknown("no answer")

    gw.state.rail.create_order = lost
    done = purse(gw, gw.mandate()["token"]).pay(1_000, CART, to="apex", why="w")
    assert done.status == "not_known"


@pytest.mark.parametrize("broken", [httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("cut off"),
                                    httpx.ConnectError("nobody there")])
def test_a_gateway_that_did_not_answer(broken):
    """It may have been done. Only a connection that was never made says it was not."""
    def handler(request):
        raise broken

    mine = Purse("http://gateway", "a token", http=httpx.Client(
        base_url="http://gateway", transport=httpx.MockTransport(handler)))
    done = mine.pay(1_000, CART, to="apex", why="w")
    never_arrived = isinstance(broken, httpx.ConnectError)
    assert done.status == ("not_now" if never_arrived else "not_known")
    assert "nobody there" not in done.said


@pytest.mark.parametrize("status,body", [
    (500, b"oops"), (200, b"not json"), (200, b"{}"), (502, b'{"detail": "text"}'), (503, b"{}")])
def test_an_answer_that_makes_no_sense_is_not_a_receipt(status, body):
    mine = Purse("http://gateway", "a token", http=httpx.Client(
        base_url="http://gateway",
        transport=httpx.MockTransport(lambda r: httpx.Response(status, content=body))))
    assert mine.pay(1_000, CART, to="apex", why="w").status in ("refused", "not_known")
    assert mine.pay(1_000, CART, to="apex", why="w").order_id == ""


def test_with_a_key_every_request_is_signed(gw):
    key = KeyPair()
    m = gw.operator.post("/mandates", json={
        "budget_paise": 50_000, "purpose": "paper", "holder": holder.public(key).hex()}).json()
    assert purse(gw, m["token"]).pay(1_000, CART, to="apex", why="w").status == "refused"
    mine = purse(gw, m["token"], key=key)
    assert mine.pay(1_000, CART, to="apex", why="w").status == "paid"
    assert mine.pay(1_000, CART, to="apex", why="w").again
    assert mine.left_paise() == 49_000


def test_handing_part_of_it_on(gw):
    mine = purse(gw, gw.mandate(budget=50_000)["token"])
    theirs = purse(gw, mine.hand_on("aip:web:pocketchange.dev/payer/apex", 5_000,
                                    why="the paper", suppliers=("apex",)))
    assert theirs.pay(1_000, CART, to="apex", why="w").left_paise == 4_000
    assert theirs.pay(1_000, {"b": 1}, to="other", why="w").status == "refused"
    assert mine.left_paise() == 49_000


def test_the_token_is_not_in_what_it_prints(gw):
    raw = gw.mandate()["token"]
    mine = purse(gw, raw, key=KeyPair())
    assert raw[:40] not in repr(mine) + str(vars(mine.pay(1, CART, to="a", why="w")))


@pytest.mark.parametrize("status", [429, 503])
def test_what_may_work_later_is_not_a_refusal(status):
    """"Ask for something else" is the wrong thing to do while everything is stopped."""
    mine = Purse("http://gateway", "a token", http=httpx.Client(
        base_url="http://gateway", transport=httpx.MockTransport(
            lambda request: httpx.Response(status, json={"detail": {"denied": "stopped"}}))))
    assert mine.pay(1_000, CART, to="apex", why="w").status == "not_now"


def test_asking_again_about_what_waits_still_says_that_it_waits(gw):
    gw.monitor(Verdict.ESCALATE, "odd")
    mine = Purse("http://testserver", gw.mandate()["token"], http=gw.agent)
    first, second = (mine.pay(5_000, CART, to="apex", why="w") for _ in range(2))
    assert first.status == second.status == "waiting"
    assert first.approval_id == second.approval_id != ""


def test_less_than_was_asked_is_said(gw):
    from pocketchange.monitor import Judgement

    class Less:
        judges = True

        def judge(self, situation):
            return Judgement(Verdict.DEFER, "two would do", 0.9, suggested_amount_paise=2_000)

    gw.state.monitor = Less()
    done = Purse("http://testserver", gw.mandate()["token"], http=gw.agent).pay(
        5_000, CART, to="apex", why="w")
    assert (done.status, done.paid_paise) == ("paid", 2_000)
