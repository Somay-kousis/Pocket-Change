"""The Strands agent. The SDK is not installed here, so a stand-in takes its place: what
is tested is what the model is given, not how Strands calls it."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from agent import strands_buyer
from pocketchange import running
from pocketchange import gateway, token
from pocketchange.monitor import Verdict
from tests.attacks.conftest import Gateway

CART = {"STA-A4-5": 1}


@pytest.fixture
def gw(monkeypatch):
    made = Gateway()
    monkeypatch.setattr(strands_buyer, "_http", lambda url, headers=None: TestClient(
        gateway.app, base_url="http://gateway", headers=headers, raise_server_exceptions=False))
    monkeypatch.setitem(sys.modules, "strands", SimpleNamespace(
        tool=lambda f: f, Agent=lambda **kw: SimpleNamespace(**kw)))
    return made


@pytest.fixture
def purse(gw):
    return strands_buyer.open_purse("restock the stationery cupboard", 1_000)


def tools_of(purse):
    return {t.__name__: t for t in strands_buyer.build(purse).tools}


def test_the_agent_holds_a_named_token_that_can_only_pay(gw, purse):
    chain = token.read(token.deserialize(purse.token, running.state.root_public_key))
    assert chain.depth == 1, "the mandate itself was handed over"
    assert chain.leaf.name == strands_buyer.NAME
    assert chain.leaf.tools == ("pay",)
    r = gw.agent.post("/delegate", json={"token": purse.token, "tools": ["pay"],
                                         "budget_paise": 100, "context": "a helper"})
    assert r.status_code == 403


def test_it_is_told_what_is_left_and_who_was_paid(gw, purse):
    tools = tools_of(purse)
    assert "1,000" in tools["check_budget"]()
    said = tools["pay"](400, CART, "Apex Traders", "a box of paper")
    assert said.startswith("paid") and gw.state.rail.orders[0].id in said
    assert gw.state.counterparties.lookup("apex-traders").orders == 1
    assert "600" in tools["check_budget"]()


def test_the_same_payment_twice_is_said_to_be_the_first_one(gw, purse):
    pay = tools_of(purse)["pay"]
    pay(400, CART, "apex", "w")
    assert "already paid" in pay(400, CART, "apex", "w")
    assert len(gw.state.rail.orders) == 1


def test_a_held_and_a_refused_payment_are_not_the_same_to_it(gw, purse):
    pay = tools_of(purse)["pay"]
    assert "refused" in pay(5_000, CART, "apex", "w")
    gw.monitor(Verdict.ESCALATE, "odd")
    held = pay(400, CART, "apex", "w")
    assert "person" in held and "refused" not in held


@pytest.mark.parametrize("status,said", [(429, "slow down"), (503, "busy")])
def test_it_is_not_told_that_trying_again_is_pointless_when_it_is_not(purse, status, said):
    purse.http = httpx.Client(base_url="http://gateway", transport=httpx.MockTransport(
        lambda _: httpx.Response(status, json={"detail": {"denied": said}})))
    answer = tools_of(purse)["pay"](400, CART, "apex", "w")
    assert answer.startswith("refused") and said in answer
    assert "same answer" not in answer


def test_a_refusal_about_the_budget_says_where_to_look(gw, purse):
    """How much is left was in the answer once. Without it the model can only guess."""
    pay = tools_of(purse)["pay"]
    assert "check_budget" in pay(5_000, CART, "apex", "w")
    purse.token = "not a token"
    assert "check_budget" not in pay(400, CART, "apex", "w")


def test_a_lost_answer_is_not_called_a_refusal(gw, purse):
    def lost(**_):
        from pocketchange.razorpay_client import PaymentUnknown
        raise PaymentUnknown("no answer")

    gw.state.rail.create_order = lost
    assert "may have been paid" in tools_of(purse)["pay"](400, CART, "apex", "w")


def test_no_token_shows_in_anything_it_is_given(purse):
    agent = strands_buyer.build(purse)
    assert purse.token not in repr(agent) + repr(purse) + agent.system_prompt
