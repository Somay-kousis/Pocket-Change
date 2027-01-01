"""The names in a token are claims, and there are a few that may not be made.

A name ends up in the audit, on the card a person approves from, and in the
registry that says what an agent may hold. It proves nothing by itself. But one
agent should not have two spellings, and nobody should carry the name of the
person who signed.
"""

from __future__ import annotations

import pytest

from pocketchange import running
from pocketchange import gateway, identity, token
from pocketchange.policy import Grant
from tests.attacks.conftest import Gateway

SHOPPER = "aip:web:pocketchange.dev/shopper"      # its card: search and cart, never pay


@pytest.fixture
def gw():
    return Gateway()


def ask(gw, parent, to, tools=("pay",)):
    return gw.agent.post("/delegate", json={"token": parent, "tools": list(tools), "to": to,
                                            "budget_paise": 1_000, "context": "narrowing"})


OTHER_SPELLINGS = [
    f"{SHOPPER}/", f"{SHOPPER} ", " " + SHOPPER, "aip:web:POCKETCHANGE.dev/shopper",
    "AIP:web:pocketchange.dev/shopper", "aip:web:pocketchange.dev//shopper",
    "aip:web:pocketchange.dev/%73hopper", "aip:web:pocketchange.dev:443/shopper",
    "aip:web:pocketchange.dev/./shopper", "aip:web:pocketchange.dev/x/../shopper",
    "aip:web:pocketchange.dev/shopper?x=1", "aip:web:pocketchange.dev/shopper#x",
    "aip:web:pocketchange.dev./shopper", "aip:web:pocketchange.dev/\uff53hopper",
]


@pytest.mark.parametrize("name", OTHER_SPELLINGS)
def test_an_agent_has_one_spelling(gw, name):
    m = gw.mandate()
    assert ask(gw, m["token"], SHOPPER).status_code == 403          # its card says no
    snap = gw.snapshot()
    # 403 when it still reads as the shopper, and then its card says no.
    gw.blocked(ask(gw, m["token"], name), {403, 422}, snap, audit="delegate")


@pytest.mark.parametrize("name", ["aip:web:", "aip:", "aip:key:ed25519:AAAA", "aip:ftp:x/y",
                                  "aip:key:ed25519:" + "!" * 43])
def test_an_aip_name_that_is_not_one_is_refused(gw, name):
    m = gw.mandate()
    snap = gw.snapshot()
    gw.blocked(ask(gw, m["token"], name), 422, snap, audit="delegate")


@pytest.mark.parametrize("name", [SHOPPER.replace("shopper", "payer/apex"),
                                  "aip:web:agents.example.co.in/team-1/buyer_2.v3",
                                  identity.ephemeral().aip_id, "agent://packing/7"])
def test_ordinary_names_are_fine(gw, name):
    assert ask(gw, gw.mandate()["token"], name).status_code == 200


def test_a_block_added_offline_is_held_to_the_same_spelling(gw):
    """The registry compares names, so a second spelling was a way round a card."""
    m = gw.mandate()
    parent = token.deserialize(m["token"], running.state.root_public_key)
    for name in (f"{SHOPPER}/", "aip:web:pocketchange.dev//shopper"):
        with pytest.raises(ValueError):
            token.attenuate(parent, to=name, grant=Grant(("pay",), 1_000), context="c")


def test_nobody_else_carries_the_name_of_whoever_signed(gw):
    m = gw.mandate()
    snap = gw.snapshot()
    principal = running.state.principal.aip_id
    gw.blocked(ask(gw, m["token"], principal), 403, snap, audit="delegate")
    parent = token.deserialize(m["token"], running.state.root_public_key)
    offline = token.serialize(token.attenuate(
        parent, to=principal, grant=Grant(("pay",), 1_000), context="it was me"))
    gw.blocked(gw.pay(offline, 500), 403, snap, audit="pay")


def test_a_card_is_published_under_the_one_spelling(gw):
    card = {"name": "buyer", "version": "1", "department": "ops", "owner": "asha",
            "capabilities": ["pay"], "max_budget_paise": 1_000}
    for name in (f"{SHOPPER} ", "shopper", "aip:web:"):
        r = gw.operator.post("/agents", json={**card, "identity": name})
        assert r.status_code == 422, name
    assert gw.operator.post("/agents", json={**card, "identity": SHOPPER}).status_code == 200


# --- a mandate we signed is not enough ------------------------------------------


def test_nothing_is_delegated_from_a_mandate_the_ledger_never_opened(gw):
    """Its signature is ours, so it used to get a child and an audit line saying
    "delegated pay" for any amount. That is what a leaked or retired key is good
    for, or any old mandate after a restart without a store."""
    from datetime import datetime, timedelta, timezone

    stray = token.mint(running.state.principal, budget_paise=10**9,
                       expires=datetime.now(timezone.utc) + timedelta(hours=1),
                       key_id=running.state.keys.key_id, tools=("cart", "delegate", "pay", "search"))
    snap = gw.snapshot()
    gw.blocked(ask(gw, token.serialize(stray), "aip:web:pocketchange.dev/payer/x"), 404, snap,
               audit="delegate")


def test_the_record_keeps_the_whole_line_of_names(gw):
    """The last name is the holder's own claim. Who handed it on is in the blocks
    before it, and those it could not choose."""
    broker, payer = "aip:web:pocketchange.dev/broker", "aip:web:pocketchange.dev/payer/apex"
    inner = gw.delegate(gw.mandate()["token"], ("delegate", "pay"), 20_000, to=broker)
    gw.pay(gw.delegate(inner, budget=5_000, to=payer), 1_000)
    paid = gw.state.audit.entries()[-1]
    assert paid.actor == payer
    assert paid.detail["path"] == [broker, payer]
