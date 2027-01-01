"""Reading a token before believing it.

Any holder can append a block, and the library lets that block say anything that
parses. The gateway used to search the printed text of such blocks for the lines
it cared about. So a cap written with another variable name was not a cap, and a
block with a large enough join in it stopped the whole process. Now a block is
either exactly what attenuate() writes, or the token is refused before any of it
is evaluated.
"""

from __future__ import annotations

import base64
import time
from datetime import datetime, timedelta, timezone

import pytest
from biscuit_auth import Biscuit, BlockBuilder, KeyPair

from pocketchange import identity, token
from pocketchange.policy import Grant, Operation
from tests.attacks.conftest import Gateway

LATER = datetime.now(timezone.utc) + timedelta(hours=1)


@pytest.fixture
def root():
    me = identity.web("pocketchange.dev", "principal", keypair=KeyPair())
    return token.mint(me, budget_paise=10_000, max_depth=4, expires=LATER,
                      tools=("cart", "delegate", "pay", "search"))


@pytest.fixture
def gw():
    return Gateway()


def child(parent, tools=("pay",), budget=1_000, to="aip:web:pocketchange.dev/payer/a", **kw):
    return token.attenuate(parent, to=to, context=kw.pop("context", "for the studio"),
                           grant=Grant(tools, budget, **kw))


# --- reading back what was written ---------------------------------------------


def test_a_block_is_read_back_exactly(root):
    made = child(root, ("delegate", "pay"), 5_000, expires=LATER, payees=("Meridian", "apex"))
    link, = token.read(made).links
    assert link.name == "aip:web:pocketchange.dev/payer/a"
    assert link.context == "for the studio"
    assert link.tools == ("delegate", "pay") and link.budget_paise == 5_000
    assert link.payees == ("meridian", "apex")
    assert abs(link.expires - LATER) < timedelta(seconds=1)
    assert link.id == made.revocation_ids[1]


def test_what_nobody_limited_reads_as_no_limit(root):
    link, = token.read(child(root)).links
    assert link.payees is None and link.expires is None


@pytest.mark.parametrize("text", [
    'a 24" monitor', 'x");\ncheck if budget($b), $b <= 1;', "two\nlines", "tab\there",
    "back\\slash", "nul\x00", "₹ and 中文", 'ends with "', "\x1b[2J", "a" * 2_000,
], ids=["a_quote", "a_forged_line", "a_line_break", "a_tab", "a_backslash", "a_nul",
        "other_scripts", "a_last_quote", "an_escape_code", "a_long_one"])
def test_no_text_can_change_how_a_block_reads(root, text):
    """The library prints strings without escaping them."""
    made = child(root, budget=700, context=text)
    link, = token.read(made).links
    assert link.budget_paise == 700 and link.tools == ("pay",)
    token.verify(made, Operation("pay", 700))
    with pytest.raises(token.Denied):
        token.verify(made, Operation("pay", 701))


@pytest.mark.parametrize("name", ['x");\ndelegate("y', "a\nb", 'quo"te', "back\\slash", "\x1b[1m", ""])
def test_a_name_that_could_be_misread_is_not_a_name(root, name):
    with pytest.raises(ValueError):
        child(root, to=name)


@pytest.mark.parametrize("tools", [("pay\n",), ('pay"',), ("PAY",), ("",), ("pay it",)])
def test_a_tool_is_a_plain_word(root, tools):
    with pytest.raises(ValueError):
        child(root, tools=tools)


# --- anything else is refused --------------------------------------------------


GOOD = ('delegate("x");\ncontext("c");\ncheck if tool($t), ["pay"].contains($t);\n'
        "check if budget($b), $b <= 1000;")


def test_the_template_itself_is_accepted(root):
    token.verify(root.append(BlockBuilder(GOOD)), Operation("pay", 1_000))


@pytest.mark.parametrize("source", [
    "budget(1);", "check if true;", "max_depth(100);", "",
    GOOD.replace("$b), $b", "$x), $x"),
    GOOD.replace("<= 1000", "< 1001"),
    GOOD.replace("check if budget", "reject if budget"),
    GOOD + "\ntool(\"payout\");",
    GOOD + "\ncheck if budget($b), $b <= 5;",
    GOOD + "\ncheck if resource($r);",
    GOOD.replace('context("c");\n', ""),
    GOOD.replace('["pay"]', '["pay", 3]'),
    GOOD.replace('check if tool($t), ["pay"].contains($t);\n', ""),
    GOOD.replace("check if budget($b), $b <= 1000;",
                 "check if budget($b), $b <= 1000 or true;"),
], ids=["a_bare_fact", "a_check_that_always_holds", "a_deeper_depth", "nothing",
        "another_variable", "another_comparison", "another_kind_of_check", "an_extra_fact",
        "two_caps", "a_check_of_its_own", "no_reason", "a_mixed_list", "no_tools",
        "a_way_around"])
def test_any_other_block_is_refused(root, source):
    with pytest.raises(token.Denied) as caught:
        token.verify(root.append(BlockBuilder(source)), Operation("pay", 1))
    assert "block 1" in str(caught.value)


def test_a_block_that_trusts_more_than_ours_gains_nothing(root):
    """The one thing the printed block does not show. It widens which earlier
    facts a check can see, and no block may hold a fact our checks ask about."""
    made = root.append(BlockBuilder("trusting previous;\n" + GOOD))
    token.verify(made, Operation("pay", 1_000))
    for op in (Operation("pay", 1_001), Operation("search", 1), Operation("pay", 1, depth=9)):
        with pytest.raises(token.Denied):
            token.verify(made, op)


def test_a_cap_cannot_be_written_so_that_it_is_not_counted(gw):
    """It was a real cap on each payment, and no total was kept for it."""
    m = gw.mandate(budget=10_000)
    parent = token.deserialize(m["token"], gw.state.root_public_key)
    odd = token.serialize(parent.append(BlockBuilder(GOOD.replace("$b), $b", "$x), $x"))))
    snap = gw.snapshot()
    gw.blocked(gw.pay(odd, 1_000), 403, snap, audit="pay")


def test_a_block_cannot_stop_the_gateway(root):
    """A hundred facts in a three-way join held the interpreter for half a second
    on a quiet machine, and the library's time limit is not looked at inside a
    join. One more term and nobody would have been served for hours."""
    facts = "".join(f"n({i});" for i in range(120))
    hostile = root.append(BlockBuilder(
        facts + "check if n($a), n($b), n($c), n($d), $a + $b + $c + $d == 1000000;"))
    started = time.perf_counter()
    with pytest.raises(token.Denied):
        token.verify(hostile, Operation("pay", 1))
    assert time.perf_counter() - started < 0.25


# --- who may hand on, who may pay ----------------------------------------------


def test_whoever_can_hand_authority_on_cannot_spend_it(gw):
    """It used to go by the name: anything with /broker in it. Any other name, or
    a block with no name, and the same holder could pay."""
    m = gw.mandate()
    for name in ("aip:web:pocketchange.dev/broker", "aip:web:pocketchange.dev/buyer", None):
        both = gw.delegate(m["token"], tools=("delegate", "pay"), budget=5_000, to=name)
        snap = gw.snapshot()
        gw.blocked(gw.pay(both, 1_000), 403, snap, audit="pay")


def test_an_ordinary_payer_is_not_refused_for_its_name(gw):
    m = gw.mandate()
    sub = gw.delegate(m["token"], budget=5_000, to="aip:web:pocketchange.dev/payer/brokerage-ltd")
    assert gw.pay(sub, 1_000).status_code == 200


def test_a_payer_cannot_hand_its_authority_to_somebody_else(gw):
    """funnel.py says a leaf cannot manufacture accomplices. Through /delegate it
    could not. Offline it could."""
    m = gw.mandate()
    leaf = token.deserialize(gw.delegate(m["token"], budget=5_000), gw.state.root_public_key)
    helper = token.serialize(child(leaf, to="aip:web:pocketchange.dev/helper"))
    snap = gw.snapshot()
    gw.blocked(gw.pay(helper, 500), 403, snap, audit="pay")


def test_offline_delegation_by_somebody_who_may_still_works(gw):
    m = gw.mandate()
    branch = token.deserialize(gw.delegate(m["token"], tools=("delegate", "pay"), budget=5_000),
                               gw.state.root_public_key)
    assert gw.pay(token.serialize(child(branch, budget=800)), 800).status_code == 200


def test_a_mandate_does_not_cover_what_nobody_asked_for(gw):
    """A root token had no list of tools, so it was good for anything, payout
    included. The last line of a handler was all that stood in the way."""
    m = gw.mandate()
    r = gw.agent.post("/delegate", json={"token": m["token"], "tools": ["payout"],
                                         "budget_paise": 100, "context": "x"})
    assert r.status_code == 403
    r = gw.agent.post("/payout", headers={"X-AIP-Token": m["token"]}, json={
        "account": "acc", "amount_paise": 100, "context": "x"})
    assert r.status_code == 403


# --- who may be paid -----------------------------------------------------------


def test_a_token_can_name_who_may_be_paid(gw):
    m = gw.mandate()
    r = gw.agent.post("/delegate", json={
        "token": m["token"], "tools": ["pay"], "budget_paise": 9_000, "context": "groceries",
        "payees": ["Meridian Systems", "apex"]})
    tok = r.json()["token"]
    for name in ("apex", "APEX", " meridian  systems "):
        assert gw.pay(tok, 1_000, {"n": name}, counterparty=name).status_code == 200, name
    for name in ("clearline", "apex-ltd", "", None):
        snap = gw.snapshot()
        gw.blocked(gw.pay(tok, 1_000, {"to": name or "?"}, counterparty=name), 403, snap,
                   audit="pay")


def test_the_mandate_itself_can_name_them(gw):
    r = gw.operator.post("/mandates", json={"budget_paise": 9_000, "purpose": "groceries only",
                                            "payees": ["apex"]})
    sub = gw.delegate(r.json()["token"], budget=5_000)
    assert gw.pay(sub, 1_000, counterparty="apex").status_code == 200
    snap = gw.snapshot()
    gw.blocked(gw.pay(sub, 1_000, {"x": 1}, counterparty="clearline"), 403, snap, audit="pay")


def test_a_child_can_drop_a_payee_and_never_add_one(gw):
    m = gw.mandate()
    body = {"tools": ["delegate", "pay"], "budget_paise": 9_000, "context": "x"}
    pair = gw.agent.post("/delegate", json={**body, "token": m["token"],
                                            "payees": ["apex", "meridian"]}).json()["token"]
    one = gw.agent.post("/delegate", json={**body, "tools": ["pay"], "token": pair,
                                           "payees": ["apex"]})
    assert one.status_code == 200
    wider = gw.agent.post("/delegate", json={**body, "tools": ["pay"], "token": pair,
                                             "payees": ["apex", "clearline"]})
    assert wider.status_code == 403
    offline = child(token.deserialize(pair, gw.state.root_public_key), payees=("clearline",))
    snap = gw.snapshot()
    gw.blocked(gw.pay(token.serialize(offline), 100, counterparty="clearline"), 403, snap,
               audit="pay")


# --- what the answer and the record say ----------------------------------------


def test_a_child_is_not_said_to_outlive_its_mandate(gw):
    m = gw.mandate(ttl=60)
    r = gw.agent.post("/delegate", json={"token": m["token"], "tools": ["pay"], "budget_paise": 100,
                                         "context": "x", "ttl_seconds": 3600})
    assert datetime.fromisoformat(r.json()["expires"]) <= datetime.fromisoformat(
        m["expires"].replace("Z", "+00:00")) + timedelta(seconds=1)


def test_it_ends_with_the_first_of_its_blocks_to_end(root):
    """Not with the last one, which is the only one its holder can choose."""
    soon = datetime.now(timezone.utc) + timedelta(minutes=5)
    broker = child(root, ("delegate", "pay"), 5_000, expires=soon)
    payer = child(broker, budget=100, to="agent://payer", expires=LATER)
    assert abs(token.read(payer).expires - soon) < timedelta(seconds=1)


def test_a_child_of_a_child_is_not_said_to_outlive_either(gw):
    broker = gw.delegate(gw.mandate(ttl=3600)["token"], ("delegate", "pay"), ttl=120)
    told = gw.agent.post("/delegate", json={
        "token": broker, "tools": ["pay"], "budget_paise": 100, "context": "x",
        "ttl_seconds": 3000}).json()["expires"]
    left = datetime.fromisoformat(told) - datetime.now(timezone.utc)
    assert left < timedelta(seconds=121)


def test_a_card_counts_for_a_block_that_never_came_past_the_gateway(gw):
    """Blocks are added offline. Asked only at /delegate, a card said nothing about
    the agent that simply wrote the block itself."""
    shopper = "aip:web:pocketchange.dev/shopper"             # its card: never pay
    mine = token.deserialize(gw.mandate()["token"], gw.state.keys.verify_with)
    for name, status in (("agent://nobody-knows", 200), (shopper, 403)):
        snap = gw.snapshot()
        r = gw.pay(token.serialize(child(mine, to=name)), 100, {"STA-A4-5": 1})
        assert r.status_code == status, r.text
        if status == 403:
            gw.blocked(r, 403, snap, audit="pay")
    # and one further down in the chain, under a name that has no card
    below = child(child(mine, ("delegate", "pay"), to=shopper), budget=100, to="agent://other")
    snap = gw.snapshot()
    gw.blocked(gw.pay(token.serialize(below), 50), 403, snap, audit="pay")


@pytest.mark.parametrize("more", [b"\xa2\x06\x03abc", b"\xa0\x06\x01"], ids=["text", "a_number"])
def test_a_token_has_one_spelling(gw, more):
    """The signatures cover the blocks and not the envelope around them, so something
    can be added out there and everything still verifies. Kept as text anywhere, in a
    log or a list of stopped ones, that is another token."""
    raw = gw.mandate()["token"]
    plain = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    altered = base64.urlsafe_b64encode(plain + more).decode().rstrip("=")
    key = gw.state.root_public_key
    assert Biscuit.from_base64(altered, key).revocation_ids == \
        Biscuit.from_base64(raw, key).revocation_ids, "or this is not the case to test"
    with pytest.raises(token.Forged, match="altered outside its signed part"):
        token.deserialize(altered, key)
    snap = gw.snapshot()
    gw.blocked(gw.pay(altered, 100), 401, snap, audit="pay")
    assert gw.pay(raw, 100).status_code == 200


def test_the_audit_says_which_agent_paid_and_which_was_refused(gw):
    """Payments were recorded as made by "gateway", refusals as "unknown"."""
    m = gw.mandate()
    name = "aip:web:pocketchange.dev/payer/apex"
    sub = gw.delegate(m["token"], budget=5_000, to=name)
    gw.pay(sub, 1_000)
    gw.pay(sub, 90_000)
    paid, refused = gw.state.audit.entries()[-2:]
    assert paid.actor == refused.actor == name
    leaf = token.deserialize(sub, gw.state.root_public_key).revocation_ids[-1]
    assert paid.detail["token"] == refused.detail["token"] == leaf[:32]


def test_a_child_too_long_to_use_is_not_handed_out(gw):
    m = gw.mandate(depth=8)
    tok = m["token"]
    for n in range(8):
        r = gw.agent.post("/delegate", json={           # a text used twice is stored once
            "token": tok, "tools": ["delegate", "pay"], "budget_paise": 100,
            "context": str(n) * 2_000})
        if r.status_code != 200:
            break
        tok = r.json()["token"]
        assert gw.agent.post("/delegate", json={"token": tok, "tools": ["pay"], "budget_paise": 1,
                                                "context": "x"}).status_code in (200, 403, 413)
    assert r.status_code == 413
