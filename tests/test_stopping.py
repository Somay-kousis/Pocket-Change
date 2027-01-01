"""Stopping it: one token, a whole mandate, or everything at once.

Waiting for a token to expire was the only way, and a mandate can live a day.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from biscuit_auth import KeyPair
from fastapi.testclient import TestClient

from pocketchange import running
from pocketchange import gateway, holder, token
from pocketchange.audit import Decision
from pocketchange.monitor import Judgement, Verdict
from pocketchange.policy import Grant
from pocketchange.routes import paying
from tests._operator import approve
from tests.attacks.conftest import Gateway

PAYER = "aip:web:pocketchange.dev/payer/apex"
BROKER = "aip:web:pocketchange.dev/broker"


@pytest.fixture
def gw():
    return Gateway()


def stop(gw, *, as_agent: str | None = None, **what):
    """Withdraw something, as the operator or as whoever holds `as_agent`."""
    who = gw.agent if as_agent else gw.operator
    headers = {"X-AIP-Token": as_agent} if as_agent else {}
    return who.post("/revoke", json={"reason": "it leaked", **what}, headers=headers)


def narrowed_offline(raw: str) -> str:
    """What a holder can do alone, without the gateway ever hearing about it."""
    parent = token.deserialize(raw, running.state.root_public_key)
    return token.serialize(token.attenuate(
        parent, to=PAYER, grant=Grant(("pay",), 2_000), context="handed on offline"))


# --- a mandate -----------------------------------------------------------------


def test_stopping_a_mandate_stops_everything_ever_made_from_it(gw):
    m = gw.mandate()
    broker = gw.delegate(m["token"], ("delegate", "pay"), 20_000, to=BROKER)
    payer, before = gw.delegate(broker, budget=5_000), narrowed_offline(broker)
    assert gw.pay(payer, 1_000).status_code == 200

    assert stop(gw, mandate_id=m["mandate_id"]).status_code == 200
    after = narrowed_offline(broker)
    snap = gw.snapshot()
    for raw in (m["token"], payer, before, after):
        gw.blocked(gw.pay(raw, 1_000, {"STA-A4-5": 9}), 403, snap, audit="pay")
    r = gw.agent.post("/delegate", json={"token": broker, "tools": ["pay"], "budget_paise": 10,
                                         "context": "one more"})
    gw.blocked(r, 403, snap, audit="delegate")


def test_the_mandate_next_to_it_is_untouched(gw):
    one, two = gw.mandate(), gw.mandate()
    stop(gw, mandate_id=one["mandate_id"])
    assert gw.pay(two["token"], 1_000).status_code == 200


def test_only_the_operator_can_stop_a_mandate_by_its_id(gw):
    m = gw.mandate()
    r = gw.agent.post("/revoke", json={"mandate_id": m["mandate_id"], "reason": "why not"})
    assert r.status_code == 401
    assert gw.pay(m["token"], 1_000).status_code == 200


def test_a_mandate_nobody_opened_cannot_be_stopped(gw):
    assert stop(gw, mandate_id="f" * 128).status_code == 404


@pytest.mark.parametrize("body", [
    {"reason": "nothing named"},
    {"reason": "both", "mandate_id": "x", "token": "y"},
    {"mandate_id": "x"},
])
def test_it_has_to_say_what_and_why(gw, body):
    assert gw.operator.post("/revoke", json=body).status_code == 422


# --- one branch ----------------------------------------------------------------


def test_a_branch_is_stopped_and_the_one_beside_it_is_not(gw):
    m = gw.mandate()
    one, two = (gw.delegate(m["token"], budget=5_000, context=c) for c in ("one", "two"))
    assert stop(gw, token=one).status_code == 200
    assert gw.pay(one, 1_000).status_code == 403
    assert gw.pay(two, 1_000).status_code == 200


def test_whoever_handed_it_out_can_take_it_back(gw):
    broker = gw.delegate(gw.mandate()["token"], ("delegate", "pay"), 20_000, to=BROKER)
    payer = gw.delegate(broker, budget=5_000)
    assert stop(gw, as_agent=broker, token=payer).status_code == 200
    assert gw.pay(payer, 1_000).status_code == 403
    assert gw.state.audit.entries()[-2].actor == BROKER


def test_an_agent_can_stop_its_own_token(gw):
    payer = gw.delegate(gw.mandate()["token"], budget=5_000)
    assert stop(gw, as_agent=payer, token=payer).status_code == 200
    assert gw.pay(payer, 1_000).status_code == 403


@pytest.mark.parametrize("target", ["its_parent", "its_sibling"])
def test_nobody_can_stop_upwards_or_sideways(gw, target):
    broker = gw.delegate(gw.mandate()["token"], ("delegate", "pay"), 20_000, to=BROKER)
    me, sibling = (gw.delegate(broker, budget=5_000, context=c) for c in ("me", "sibling"))
    r = stop(gw, as_agent=me, token={"its_parent": broker, "its_sibling": sibling}[target])
    assert r.status_code == 403
    assert gw.pay(sibling, 1_000).status_code == 200


def test_an_agent_with_a_key_has_to_sign_that_too(gw):
    """Otherwise a copy of its token could be used to stop the real one."""
    key = KeyPair()
    m = gw.operator.post("/mandates", json={
        "budget_paise": 50_000, "purpose": "paper", "holder": holder.public(key).hex()}).json()
    body = {"token": m["token"], "reason": "I am done"}
    copied = gw.agent.post("/revoke", json=body, headers={"X-AIP-Token": m["token"]})
    assert copied.status_code == 401
    signed = holder.signed(m["token"], key, root=running.state.root_public_key, tool="revoke",
                           body=body)
    assert gw.agent.post("/revoke", json=body, headers={"X-AIP-Token": signed}).status_code == 200


# --- what was waiting, or being decided ----------------------------------------


def test_what_was_waiting_on_a_person_is_refused_and_its_budget_comes_back(gw):
    m = gw.mandate()
    waiting = gw.escalate(m["token"], 5_000)
    done = stop(gw, mandate_id=m["mandate_id"]).json()
    assert done["payments_refused"] == 1
    assert gw.state.ledger.state(m["mandate_id"]).reserved_paise == 0
    snap = gw.snapshot()
    assert approve(gw.operator, waiting).status_code == 409
    gw.unmoved(snap)


def test_a_payment_being_judged_when_it_is_stopped_is_not_made(gw):
    """A model takes seconds. Whoever presses stop in those seconds means it."""
    m = gw.mandate()

    class Slow:
        judges = True

        def judge(self, situation):
            stop(gw, mandate_id=m["mandate_id"])
            return Judgement(Verdict.ALLOW, "looks fine", 1.0)

    gw.state.monitor = Slow()
    snap = gw.snapshot()
    gw.blocked(gw.pay(m["token"], 1_000), 403, snap, audit="pay")


def test_a_payment_whose_token_ran_out_while_it_was_judged_is_not_made(gw, monkeypatch):
    """It was good when it was checked. Twenty-five seconds later it may not be."""
    m = gw.mandate()

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    class Slow:
        judges = True

        def judge(self, situation):
            monkeypatch.setattr(paying, "datetime", Later)
            return Judgement(Verdict.ALLOW, "looks fine", 1.0)

    gw.state.monitor = Slow()
    snap = gw.snapshot()
    gw.blocked(gw.pay(m["token"], 1_000), 403, snap, audit="pay")


# --- everything ----------------------------------------------------------------


def test_everything_stops_at_once_and_starts_again(gw):
    one, two = gw.mandate()["token"], gw.mandate()["token"]
    waiting = gw.escalate(one, 5_000)
    gw.monitor(Verdict.ALLOW)
    assert gw.operator.post("/freeze", json={"reason": "something is wrong"}).status_code == 200
    assert gw.agent.get("/status").json()["frozen"] is True

    snap = gw.snapshot()
    for raw in (one, two):
        gw.blocked(gw.pay(raw, 1_000), 503, snap, audit="pay")
    gw.blocked(gw.agent.post("/delegate", json={
        "token": two, "tools": ["pay"], "budget_paise": 10, "context": "c"}), 503, snap)
    gw.blocked(approve(gw.operator, waiting), 503, snap, audit=False)
    gw.blocked(gw.operator.post("/runs", json={
        "task": "kit out the studio", "budget_paise": 1_000_000, "critic": False}), 503, snap,
        audit=False)

    assert gw.operator.delete("/freeze").status_code == 200
    assert gw.agent.get("/status").json()["frozen"] is False
    assert gw.pay(two, 1_000).status_code == 200
    # The question was not answered while nothing could be, so it still stands.
    assert approve(gw.operator, waiting).json()["status"] == "approved"


def test_only_the_operator_can_stop_or_start_everything(gw):
    for method in ("post", "delete"):
        r = gw.agent.request(method.upper(), "/freeze", json={"reason": "no"})
        assert r.status_code == 401
    assert gw.pay(gw.mandate()["token"], 1_000).status_code == 200


def test_both_are_written_down_with_who_and_why(gw):
    gw.operator.post("/freeze", json={"reason": "odd orders since noon"})
    gw.operator.delete("/freeze")
    froze, thawed = gw.state.audit.entries()[-2:]
    assert (froze.tool, froze.decision, froze.reason) == (
        "freeze", Decision.ALLOWED, "everything stopped")
    assert froze.context == "odd orders since noon"
    assert (thawed.tool, thawed.reason) == ("freeze", "everything started again")


def test_it_is_still_stopped_after_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("POCKETCHANGE_STORE", f"sqlite:{tmp_path / 'books.db'}")
    monkeypatch.setenv("POCKETCHANGE_KEY_DIR", str(tmp_path / "keys"))
    monkeypatch.delenv("POCKETCHANGE_EPHEMERAL_KEYS")
    gw = Gateway()
    raw = gw.mandate()["token"]
    gw.operator.post("/freeze", json={"reason": "overnight"})
    running.state = running.State()
    agent = TestClient(gateway.app, raise_server_exceptions=False)
    r = agent.post("/pay", headers={"X-AIP-Token": raw},
                   json={"amount_paise": 1_000, "cart": {"a": 1}, "context": "after the restart"})
    assert r.status_code == 503


def test_a_stop_is_kept_for_as_long_as_the_token_could_have_lived(gw):
    m = gw.mandate()
    stop(gw, mandate_id=m["mandate_id"])
    gw.state.revocations.purge()
    assert gw.pay(m["token"], 1_000).status_code == 403
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    gw.state.records.update("revoked", m["mandate_id"], lambda row: {**row, "until": past})
    gw.state.revocations.purge()
    assert gw.state.revocations.find([m["mandate_id"]]) is None
