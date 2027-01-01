"""A token that is no use to whoever steals it.

A Biscuit token carries what is needed to add a block to it. So naming a key in
the last block protects nothing by itself: a thief adds one more block, names a
key of their own, and holds the result quite properly. The rule has to be about
the block after. Once a token is made out to a key, only that key can add to it,
and using it means adding a last block that says exactly what is being asked for.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from biscuit_auth import Algorithm, BlockBuilder, KeyPair, PrivateKey

from pocketchange import holder, identity, token
from pocketchange.policy import Grant
from tests.attacks.conftest import Gateway

CART = {"KVM-DCK-1": 1}
A, B, C, THIEF = (KeyPair() for _ in range(4))


@pytest.fixture
def gw():
    return Gateway()


@pytest.fixture
def mandate(gw):
    return gw.mandate(budget=100_000, depth=6)


def body(amount=5_000, cart=None, context="restock the KVM for bay 4 — ₹50", **extra):
    return {"amount_paise": amount, "cart": cart or CART, "context": context, **extra}


def parse(gw, raw):
    return token.deserialize(raw, gw.state.keys.verify_with)


def made_out_to(gw, parent, key, *, by=None, tools=("pay",), budget=20_000, **grant):
    """Hand a token on offline, the way an agent would."""
    return holder.delegate(parent, root=gw.state.root_public_key, my_key=by, to="agent://x",
                           tools=tools, budget_paise=budget, context="narrowed",
                           holder=holder.public(key) if key else None, **grant)


def sign(gw, raw, key, asked, tool="pay", **kw):
    return holder.signed(raw, key, root=gw.state.root_public_key, tool=tool, body=asked, **kw)


def send(gw, raw, asked, path="/pay"):
    return gw.agent.post(path, headers={"X-AIP-Token": raw}, json=asked)


def refused(gw, raw, asked, status=(401, 403)):
    snap = gw.snapshot()
    gw.blocked(send(gw, raw, asked), status, snap, audit="pay")


# --- the honest way ------------------------------------------------------------


def test_the_holder_pays_by_signing_the_request(gw, mandate):
    mine = made_out_to(gw, mandate["token"], A)
    r = send(gw, sign(gw, mine, A, body()), body())
    assert r.status_code == 200, r.text
    assert gw.state.audit.entries()[-1].detail["held_by_key"] == holder.public(A).hex()[:16]


@pytest.mark.parametrize("carry", ["mcp", "http", "a2a"])
def test_every_way_of_sending_a_token_carries_the_proof(gw, mandate, carry):
    """It is inside the token, so there is nothing new to send."""
    asked = body()
    raw = sign(gw, made_out_to(gw, mandate["token"], A), A, asked)
    headers = {"mcp": {"X-AIP-Token": raw}, "http": {"Authorization": f"AIP {raw}"}, "a2a": {}}
    sent = {**asked, "aip_token": raw} if carry == "a2a" else asked
    assert gw.agent.post("/pay", headers=headers[carry], json=sent).status_code == 200


def test_it_is_handed_on_by_whoever_holds_it(gw, mandate):
    a = made_out_to(gw, mandate["token"], A, tools=("delegate", "pay"))
    b = made_out_to(gw, a, B, by=A, budget=6_000)
    assert send(gw, sign(gw, b, B, body()), body()).status_code == 200
    back = made_out_to(gw, made_out_to(gw, a, B, by=A, tools=("delegate", "pay")), A, by=B)
    assert send(gw, sign(gw, back, A, body(1_000)), body(1_000)).status_code == 200


def test_the_mandate_itself_can_be_made_out_to_a_key(gw):
    m = gw.operator.post("/mandates", json={"budget_paise": 9_000, "purpose": "paper",
                                            "holder": holder.public(A).hex()}).json()
    refused(gw, m["token"], body())
    assert send(gw, sign(gw, m["token"], A, body()), body()).status_code == 200


def test_the_gateway_makes_one_out_to_a_key_when_asked(gw, mandate):
    r = gw.agent.post("/delegate", json={"token": mandate["token"], "tools": ["pay"],
                                         "budget_paise": 9_000, "context": "x",
                                         "holder": holder.public(A).hex()})
    raw = r.json()["token"]
    refused(gw, raw, body())
    assert send(gw, sign(gw, raw, A, body()), body()).status_code == 200


def test_the_gateway_cannot_hand_on_what_is_made_out_to_somebody(gw, mandate):
    mine = made_out_to(gw, mandate["token"], A, tools=("delegate", "pay"))
    r = gw.agent.post("/delegate", json={"token": mine, "tools": ["pay"], "budget_paise": 100,
                                         "context": "x"})
    assert r.status_code == 409 and "only its holder" in r.json()["detail"]["denied"]


# --- the thief has the token ---------------------------------------------------


def test_a_stolen_token_cannot_be_spent(gw, mandate):
    mine = made_out_to(gw, mandate["token"], A, tools=("delegate", "pay"))
    refused(gw, mine, body())
    refused(gw, sign(gw, mine, THIEF, body()), body())


@pytest.mark.parametrize("signed_by_thief", [False, True], ids=["unsigned", "signed_by_itself"])
def test_a_thief_cannot_make_it_out_to_itself(gw, mandate, signed_by_thief):
    """The trap. Without the rule about the next block, this is all it takes."""
    mine = made_out_to(gw, mandate["token"], A, tools=("delegate", "pay"))
    theirs = made_out_to(gw, mine, THIEF, by=THIEF if signed_by_thief else None)
    refused(gw, sign(gw, theirs, THIEF, body()), body())


def test_a_thief_cannot_hand_it_to_nobody(gw, mandate):
    mine = made_out_to(gw, mandate["token"], A, tools=("delegate", "pay"))
    refused(gw, made_out_to(gw, mine, None), body())
    refused(gw, made_out_to(gw, mine, None, by=THIEF), body())


def test_an_earlier_holder_cannot_stand_in_for_a_later_one(gw, mandate):
    """A, then B, then A again, then B. Each signature counts for its own place."""
    chain = mandate["token"]
    for key, by in ((A, None), (B, A), (A, B)):
        chain = made_out_to(gw, chain, key, by=by, tools=("delegate", "pay"))
    last = made_out_to(gw, chain, C, by=A)
    for key in (A, B, THIEF):
        refused(gw, sign(gw, last, key, body()), body())
    assert send(gw, sign(gw, last, C, body()), body()).status_code == 200


def test_it_is_refused_while_it_is_read_and_not_only_when_it_is_used(gw, mandate):
    """The checks in the blocks catch this too, at the moment of paying. What a token
    says is acted on before that: who it is from, how deep it is, what it may hand on."""
    bound = made_out_to(gw, mandate["token"], A, tools=("delegate", "pay"))
    for signer in (THIEF, None):
        longer = token.attenuate(parse(gw, bound), to="agent://thief", context="mine now",
                                 grant=Grant(("pay",), 1_000), signer=signer)
        with pytest.raises(token.Denied, match="was not added by the key"):
            token.read(longer)


# --- the thief has a request that was sent -------------------------------------


@pytest.mark.parametrize("change", [
    {"amount_paise": 6_000}, {"cart": {"MON-27Q-1": 1}}, {"context": "something else"},
    {"counterparty": "clearline"}, {"repurchase": True}, {"divergence": 3},
], ids=lambda c: next(iter(c)))
def test_a_sent_request_cannot_be_changed(gw, mandate, change):
    raw = sign(gw, made_out_to(gw, mandate["token"], A), A, body())
    refused(gw, raw, {**body(), **change})


def test_a_sent_request_works_once(gw, mandate):
    raw = sign(gw, made_out_to(gw, mandate["token"], A), A, body())
    assert send(gw, raw, body()).status_code == 200
    refused(gw, raw, body(), 409)


def test_signing_again_gets_the_same_receipt(gw, mandate):
    """What an honest retry looks like."""
    mine = made_out_to(gw, mandate["token"], A)
    first = send(gw, sign(gw, mine, A, body()), body()).json()
    again = send(gw, sign(gw, mine, A, body()), body()).json()
    assert again["order_id"] == first["order_id"] and again["replayed"] is True


def test_the_same_signature_under_a_new_block_is_still_the_same_request(gw, mandate):
    """Somebody with the bare token and a request that was sent can attach the
    signed part again. The block gets a new id. What was signed does not change."""
    asked, mine = body(), made_out_to(gw, mandate["token"], A)
    bare = parse(gw, mine)
    block = holder.request_block(bare, A, tool="pay", body=asked)
    one, two = (token.serialize(bare.append_third_party(A.public_key, block)) for _ in range(2))
    assert parse(gw, one).revocation_ids[-1] != parse(gw, two).revocation_ids[-1]
    assert send(gw, one, asked).status_code == 200
    refused(gw, two, asked, 409)


@pytest.mark.parametrize("seconds,status", [(-121, 401), (-60, 200), (20, 200), (60, 401)],
                         ids=["too_old", "recent", "a_clock_a_little_ahead", "from_the_future"])
def test_a_request_is_good_for_two_minutes(gw, mandate, seconds, status):
    at = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    raw = sign(gw, made_out_to(gw, mandate["token"], A), A, body(), at=at)
    assert send(gw, raw, body()).status_code == status


def test_a_request_for_one_thing_is_not_good_for_another(gw, mandate):
    raw = sign(gw, made_out_to(gw, mandate["token"], A), A, body())
    for path, sent in (("/payout", {"account": "a", "amount_paise": 5_000, "context": "x"}),
                       ("/revoke", {"token": raw, "reason": "x"})):
        r = gw.agent.post(path, headers={"X-AIP-Token": raw}, json=sent)
        assert r.status_code in (401, 403), path


@pytest.mark.parametrize("extra", ["request", "delegation", "raw"])
def test_nothing_can_follow_a_signed_request(gw, mandate, extra):
    raw = sign(gw, made_out_to(gw, mandate["token"], A, tools=("delegate", "pay")), A, body())
    if extra == "request":
        more = sign(gw, raw, THIEF, body())
    elif extra == "delegation":
        more = made_out_to(gw, raw, THIEF, by=THIEF)
    else:
        more = token.serialize(parse(gw, raw).append(BlockBuilder('delegate("T")')))
    refused(gw, more, body())


def test_a_signed_request_on_an_ordinary_token_proves_nothing_extra(gw, mandate):
    """Anybody can sign for a token that was made out to nobody. It is taken for
    what it is, and what it says still has to be true."""
    raw = sign(gw, gw.delegate(mandate["token"], budget=9_000), THIEF, body())
    refused(gw, raw, body(4_999))
    assert send(gw, raw, body()).status_code == 200
    assert gw.state.audit.entries()[-1].detail["held_by_key"] == ""


# --- a gateway that takes nothing else -----------------------------------------


def test_a_gateway_can_insist_on_keys(gw, monkeypatch):
    plain = gw.mandate()
    monkeypatch.setenv("POCKETCHANGE_REQUIRE_HOLDER", "1")
    refused(gw, plain["token"], body())
    refused(gw, sign(gw, plain["token"], THIEF, body()), body())
    r = gw.operator.post("/mandates", json={"budget_paise": 100, "purpose": "x"})
    assert r.status_code == 422
    r = gw.agent.post("/delegate", json={"token": plain["token"], "tools": ["pay"],
                                         "budget_paise": 100, "context": "x"})
    assert r.status_code in (401, 422)
    mine = gw.operator.post("/mandates", json={"budget_paise": 9_000, "purpose": "x",
                                               "holder": holder.public(A).hex()}).json()
    assert send(gw, sign(gw, mine["token"], A, body()), body()).status_code == 200


def test_a_verifier_that_knows_nothing_of_this_refuses_the_token(gw, mandate):
    """The rule is written as a check, so an older gateway, or somebody else's,
    fails closed instead of treating it as an ordinary token."""
    from biscuit_auth import AuthorizationError, AuthorizerBuilder

    bound = parse(gw, made_out_to(gw, mandate["token"], A))
    old = AuthorizerBuilder("""tool("pay"); budget(1); depth(1); time({now}); payee("");
                               allow if true;""", {"now": datetime.now(timezone.utc)})
    with pytest.raises(AuthorizationError):
        old.build(bound).authorize()


# --- what exactly is signed ----------------------------------------------------


def test_the_digest_is_fixed_so_others_can_compute_it():
    """A golden value. If this changes, every client written in another language
    stops working."""
    asked = {"amount_paise": 5000, "cart": {"b": 1, "a": [1, "₹"]}, "context": "x", "€": True}
    assert holder.canonical_json({"tool": "pay", "body": asked}).decode() == (
        '{"body":{"amount_paise":5000,"cart":{"a":[1,"₹"],"b":1},"context":"x","€":true},'
        '"tool":"pay"}')
    assert holder.digest("pay", asked).hex() == (
        "eb488ad2182d0e991d71424cd005523f0131cb8fc9b9c631f5256e5b288fc46e")


def test_keys_are_ordered_the_way_the_standard_says():
    """RFC 8785 orders by UTF-16, which is not the order of code points."""
    keys = ["\u20ac", "\r", "\ufb33", "1", "\U0001f600", "\u0080", "\u00f6"]
    want = ["\r", "1", "\u0080", "\u00f6", "\u20ac", "\U0001f600", "\ufb33"]
    import json
    assert list(json.loads(holder.canonical_json({k: 1 for k in keys}))) == want


@pytest.mark.parametrize("value", [1.5, float("nan"), 2**53, -(2**53), {"a": [0.1]}])
def test_numbers_that_languages_write_differently_cannot_be_signed(value):
    with pytest.raises(ValueError):
        holder.digest("pay", {"cart": value})


def test_a_signed_request_with_such_a_number_is_refused_cleanly(gw, mandate):
    raw = sign(gw, made_out_to(gw, mandate["token"], A), A, body())
    refused(gw, raw, body(cart={"kilos": 1.5}), (401, 422))


@pytest.mark.parametrize("key", ["", "abcd", "zz" * 32, "00" * 31, "00" * 33])
def test_a_holder_is_a_whole_public_key(gw, mandate, key):
    r = gw.agent.post("/delegate", json={"token": mandate["token"], "tools": ["pay"],
                                         "budget_paise": 1, "context": "x", "holder": key})
    assert r.status_code == 422


def test_only_ed25519_signatures_are_taken(gw, mandate):
    """The other kind the library reads has two valid forms of each signature, so
    one block could be given a second id, and with it a fresh allowance."""
    assert token.read(parse(gw, mandate["token"]))
    p256 = KeyPair.from_private_key(PrivateKey.from_bytes(bytes(range(1, 33)), Algorithm.Secp256r1))
    other = identity.web("pocketchange.dev", "principal", keypair=p256)
    signed = token.mint(other, budget_paise=1_000, expires=datetime.now(timezone.utc)
                        + timedelta(hours=1))
    with pytest.raises(token.Denied, match="a kind of key this gateway does not take"):
        token.read(token.deserialize(token.serialize(signed), other.public_key))


def test_a_leaf_of_the_funnel_cannot_be_spent_from_its_token_alone(gw):
    from pocketchange import events, funnel

    root = parse(gw, gw.mandate(budget=3_000_000, depth=4)["token"])
    tree = funnel.Funnel(root, description="kit out the studio", budget_paise=3_000_000,
                         bus=events.EventBus(),
                         bounds=funnel.Bounds(decompose_floor_paise=2_000_000))
    leaf = tree.split(tree.root, [funnel.SubTask("desks", 1_000_000)])[0]
    assert leaf.key is not None and token.read(leaf.token).leaf.holder == holder.public(leaf.key)
    refused(gw, token.serialize(leaf.token), body())
