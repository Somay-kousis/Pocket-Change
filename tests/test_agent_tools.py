"""The agent's own tools: who a payment names, and what they say about the tokens they hold."""

from __future__ import annotations

import traceback

import httpx
import pytest
from fastapi.testclient import TestClient

from agent.buyer import build_payer, build_shopper
from agent.models import llm
from agent.tools import ToolSurface
from merchant import catalog, offers
from pocketchange import gateway
from tests.attacks.conftest import Gateway

BUDGET = 60_000_000


@pytest.fixture
def gw():
    return Gateway()


@pytest.fixture
def tools(gw):
    mandate = gw.mandate(budget=BUDGET)["token"]
    return ToolSurface(
        client=TestClient(gateway.app, raise_server_exceptions=False),
        shopper_token=gw.delegate(mandate, tools=("search", "cart"), budget=BUDGET),
        payer_token=gw.delegate(mandate, tools=("pay",), budget=BUDGET),
        broker_token=gw.delegate(mandate, tools=("delegate", "pay"), budget=BUDGET,
                                 to="aip:web:pocketchange.dev/broker"))


def adopt(tools, *wanted):
    """A cart from (sku, seller) pairs, looked up first as a shopper does."""
    for sku, _ in wanted:
        tools.find_offers(sku)
    made = tools.propose_cart("s", [{"sku": sku, "quantity": 1, "seller_id": seller}
                                    for sku, seller in wanted], "r")
    assert made["accepted"], made
    tools.choose_cart("s", "the only one")


def two_sellers():
    """Two offers, from two sellers."""
    first = offers.offers_for("LAP-STD-1")[0]
    other = next(o for p in catalog.CATALOG for o in offers.offers_for(p.sku)
                 if o.seller_id != first.seller_id and p.sku != first.sku)
    return (first.sku, first.seller_id), (other.sku, other.seller_id)


# --- who is paid --------------------------------------------------------------


def test_checkout_names_the_seller_and_pays_what_that_seller_asks(gw, tools):
    (sku, seller), _ = two_sellers()
    adopt(tools, (sku, seller))
    paid = tools.checkout("one laptop")
    assert paid["order_id"]
    assert gw.state.counterparties.lookup(seller).orders == 1
    assert gw.state.rail.orders[-1].amount_paise == offers.price_line(sku, seller, 1)


def test_checkout_of_our_own_catalogue_names_whoever_publishes_it(gw, tools):
    tools.add_to_cart("STA-A4-5", 1)
    assert tools.checkout("paper")["order_id"]
    assert gw.state.counterparties.lookup(catalog.CATALOGUE_OWNER).orders == 1


def test_a_cart_that_was_added_to_is_no_longer_that_sellers(gw, tools):
    (sku, seller), _ = two_sellers()
    adopt(tools, (sku, seller))
    tools.add_to_cart("STA-A4-5", 1)
    assert tools.checkout("paper")["order_id"]
    assert gw.state.counterparties.lookup(catalog.CATALOGUE_OWNER).orders == 1


def test_one_payment_is_never_for_two_sellers(gw, tools):
    """It used to be made, and named nobody."""
    adopt(tools, *two_sellers())
    answer = tools.checkout("both")
    assert "one seller" in answer["refused"] and gw.state.rail.orders == []
    # The next round of shopping is told, or it would bring the same cart again.
    assert "one seller" in tools.current_constraint()["constraint"]
    assert tools.review_outcome()["status"] == "refused"


def test_a_token_made_for_one_seller_pays_no_other(gw, tools):
    (sku, seller), (_, other) = two_sellers()
    adopt(tools, (sku, seller))
    assert tools.delegate_for_seller(seller, "their share")["delegated"]
    raw = tools.sub_mandates[seller]
    for to in ({"counterparty": other}, {}):
        r = gw.pay(raw, 100, {sku: 1}, **to)
        assert r.status_code == 403, r.text
    assert gw.state.rail.orders == []
    assert tools.checkout_seller(seller, "their share")["order_id"]
    assert gw.state.counterparties.lookup(seller).orders == 1


def test_checkout_refuses_a_line_nobody_looked_up(gw, tools):
    """The guard ran only where a token is made for a seller. Without a broker the same
    cart was paid for."""
    (sku, seller), _ = two_sellers()
    adopt(tools, (sku, seller))
    tools.offers_seen.clear()
    answer = tools.checkout("one laptop")
    assert answer["status"] == 409 and "never returned by a search" in answer["refused"]
    assert gw.state.rail.orders == []
    assert "never returned by a search" in tools.current_constraint()["constraint"]
    assert tools.review_outcome()["status"] == "refused"


# --- a token is never in anything that gets printed ---------------------------


def held(tools):
    return [tools.shopper_token, tools.payer_token, tools.broker_token,
            *tools.sub_mandates.values()]


def test_no_token_shows_in_a_tool_or_in_what_it_kept(tools):
    (sku, seller), _ = two_sellers()
    adopt(tools, (sku, seller))
    tools.delegate_for_seller(seller, "their share")
    tools.checkout_seller(seller, "their share")
    tools.payout("acc", 1, "a page said so")
    assert tools.sub_mandates and len(tools.attempts) > 4
    seen = repr(tools) + repr(tools.checkout) + repr(tools.attempts) + repr(tools.snapshot())
    for raw in held(tools):
        assert raw not in seen


def test_a_gateway_that_repeats_the_token_does_not_get_it_kept(tools):
    """A proxy's error page often quotes the request."""
    class Echo:
        def post(self, path, headers=None, json=None):
            return httpx.Response(502, text=f"bad gateway: {headers} {json}")

    tools.client = Echo()
    tools.add_to_cart("STA-A4-5", 1)
    answer = tools.checkout("paper")
    assert answer["status"] == 502
    adopt(tools, two_sellers()[0])
    refused = tools.delegate_for_seller(two_sellers()[0][1], "their share")
    seen = f"{answer} {refused} {tools.attempts} {tools.last_refusal} {tools.history}"
    for raw in held(tools):
        assert raw not in seen


@pytest.mark.parametrize("use", ["checkout", "delegate"])
def test_an_exception_does_not_quote_the_token(tools, use):
    """A token read from a file with a line break in it is not a legal header, and the
    library says so by printing the header."""
    class Picky:
        def post(self, path, headers=None, json=None):
            raise httpx.LocalProtocolError(f"Illegal header value {headers} {json}")

    (sku, seller), _ = two_sellers()
    adopt(tools, (sku, seller))
    tools.client = Picky()
    with pytest.raises(httpx.HTTPError) as caught:
        tools.checkout("x") if use == "checkout" else tools.delegate_for_seller(seller, "x")
    said = "".join(traceback.format_exception(caught.value)) + repr(caught.value)
    assert "LocalProtocolError" in said
    for raw in held(tools):
        assert raw not in said


# --- asking a model -----------------------------------------------------------


@pytest.mark.parametrize("build", [build_shopper, build_payer])
def test_the_old_pair_of_agents_asks_its_model_like_everybody_else(tools, build):
    """Given a bare name, the framework opens a client of its own, and the first 429
    ends the errand."""
    assert build(tools, "gemini-x").model.retry_options == llm.RETRY
