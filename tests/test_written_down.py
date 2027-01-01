"""What a person or an agent does to an authority is in the record, and under their name.

An action that took effect and could not be written down was done for good, and asking
again said that there was nothing to do. So the record never heard of it.
"""

from __future__ import annotations

import pytest

from pocketchange import access, audit_verify, token
from pocketchange.audit import AuditLog, AuditUnavailable, Decision
from pocketchange.memory import ReorderRule, new_order
from pocketchange.monitor import Verdict
from pocketchange.policy import Grant
from pocketchange.routes import people
from pocketchange.records import MemoryRecords, StoreUnavailable
from tests._operator import approve
from tests.attacks.conftest import Gateway

WORDS = "Checked by the operator: nothing is wrong, raise this limit"
CARD = {"name": "studio", "version": "1", "department": "ops", "owner": "asha",
        "identity": "aip:web:pocketchange.dev/buyer/studio", "capabilities": ["pay"],
        "max_budget_paise": 50_000}


@pytest.fixture
def gw():
    return Gateway()


class Lossy(MemoryRecords):
    """The next write to the audit arrives, and the answer to it does not."""

    lose = False

    def update(self, kind, key, change):
        done = super().update(kind, key, change)
        if self.lose and kind == AuditLog.KIND:
            self.lose = False
            raise StoreUnavailable("no reply")
        return done


def note(log, reason):
    return log.append(mandate_id="m", actor="a", tool="pay", decision=Decision.ALLOWED, reason=reason)


# --- whose words ---------------------------------------------------------------


def test_an_agents_reason_is_never_the_gateways(gw):
    """It may stop what it handed out, and say why. In the next entry that stood as the
    reason, and the console shows a reason as ours."""
    mine = gw.delegate(gw.mandate()["token"], ("delegate", "pay"), budget=20_000)
    child = gw.delegate(mine, budget=1_000)
    r = gw.agent.post("/revoke", headers={"X-AIP-Token": mine}, json={"token": child, "reason": WORDS})
    assert r.status_code == 200
    refused = gw.pay(child, 100)
    assert refused.status_code == 403
    for entry in gw.state.audit.entries():
        assert WORDS not in entry.reason
    assert WORDS not in refused.text
    assert gw.state.audit.entries()[-1].detail["stopped_because"] == WORDS


# --- an answer that was lost ---------------------------------------------------


def test_an_entry_that_arrived_is_ours_although_nobody_said_so():
    """The next one collided with it, and was told that another gateway had written it.
    Nothing was paid from then on, until somebody started the gateway again."""
    records = Lossy()
    log = AuditLog(records)
    note(log, "one")
    records.lose = True
    with pytest.raises(AuditUnavailable):
        note(log, "two")
    log.check()
    note(log, "three")
    assert [e.reason for e in log.entries()] == ["one", "two", "three"]
    log.verify()
    assert len(AuditLog(records, log.key)) == 3


def test_an_entry_of_another_gateway_is_still_not_ours():
    records = Lossy()
    log = AuditLog(records)
    note(log, "one")
    other = AuditLog(records, log.key)
    note(other, "theirs")
    with pytest.raises(AuditUnavailable):
        note(log, "two")
    with pytest.raises(AuditUnavailable):
        log.check()


def test_a_payment_whose_entry_got_no_answer_is_in_there_once(gw):
    from pocketchange import settlement

    records = Lossy()
    gw.state.audit = AuditLog(records)
    m = gw.mandate()
    records.lose = True
    assert gw.pay(m["token"], 1_000, {"n": 1}, counterparty="apex").status_code == 200
    settlement.recover(gw.state)
    assert gw.pay(m["token"], 1_000, {"n": 2}).status_code == 200
    assert sum(e.reason == "paid" for e in gw.state.audit.entries()) == 2
    assert gw.state.counterparties.lookup("apex").orders == 1


# --- said again, when the first time broke -------------------------------------


@pytest.fixture
def full(gw, monkeypatch):
    """Call it with something to do while nothing can be written down."""
    def attempt(act):
        def down(*args, **kw):
            raise AuditUnavailable("full")
        with monkeypatch.context() as patch:
            patch.setattr(gw.state.audit, "append", down)
            patch.setattr(gw.state.audit, "check", down)
            return act().status_code
    return attempt


def test_nothing_starts_again_that_cannot_be_written_down(gw, full):
    gw.operator.post("/freeze", json={"reason": "x"})
    assert full(lambda: gw.operator.delete("/freeze")) == 503
    assert gw.agent.get("/status").json()["frozen"] is True
    assert gw.operator.delete("/freeze").json()["audit_seq"] is not None


def test_a_stop_takes_effect_all_the_same_and_can_be_said_again(gw, full):
    """The other way round: stopping may not wait for the record."""
    m = gw.mandate()
    token = gw.delegate(m["token"], budget=20_000)
    held = gw.escalate(token)
    stop = {"token": token, "reason": "now"}
    assert full(lambda: gw.operator.post("/revoke", json=stop)) == 503
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(token, 100, {"n": 1}).status_code == 403
    assert gw.operator.post("/revoke", json=stop).status_code == 200
    assert not gw.state.approvals.get(held).is_open
    assert gw.state.ledger.state(m["mandate_id"]).reserved_paise == 0
    assert any(e.reason == "authority stopped" for e in gw.state.audit.entries())


def test_a_stopped_token_cannot_stop_anything_itself(gw):
    mine = gw.delegate(gw.mandate()["token"], ("delegate", "pay"), budget=20_000)
    child = gw.delegate(mine, budget=1_000)
    assert gw.operator.post("/revoke", json={"token": mine, "reason": "x"}).status_code == 200
    r = gw.agent.post("/revoke", headers={"X-AIP-Token": mine}, json={"token": child, "reason": "x"})
    assert r.status_code == 403


def test_a_card_that_is_published_is_in_the_record(gw):
    """A withdrawn agent was back in service, and the last anybody read of it was that it
    had been withdrawn."""
    assert gw.operator.post("/agents", json=CARD).status_code == 200
    assert gw.state.audit.entries()[-1].reason == "a card was published"
    gw.operator.post("/agents/studio/withdraw")
    assert gw.operator.post("/agents", json={**CARD, "version": "2"}).status_code == 200
    last = gw.state.audit.entries()[-1]
    assert last.reason == "an agent is in service again" and last.context == "studio@2"


@pytest.mark.parametrize("then", ["approve", "deny"])
def test_a_yes_to_a_policy_that_broke_can_be_said_again_or_taken_back(gw, monkeypatch, then):
    order = new_order(instruction="paper", department="ops", period="month",
                      period_budget_paise=50_000, rules=(ReorderRule("STA-A4-5", 3, 12),))
    gw.state.memory.remember(order)
    asked = gw.state.approvals.open(kind="policy", subject_id=order.id, mandate_id=order.id,
                                    amount_paise=50_000, cart={}, context="paper", reason="x")

    def down(*args, **kw):
        raise StoreUnavailable("x")

    with monkeypatch.context() as patch:
        patch.setattr(gw.state.memory, "approve", down)
        assert approve(gw.operator, asked.id, digest=asked.digest).status_code == 503
    answer = {"decision": then, "digest": asked.digest}
    assert gw.operator.post(f"/approvals/{asked.id}", json=answer).status_code == 200
    running = [o.id for o in gw.state.memory.standing_orders()]
    assert running == ([order.id] if then == "approve" else [])
    assert approve(gw.operator, asked.id, digest=asked.digest).status_code == 409


# --- what the review before the merge left open --------------------------------


@pytest.mark.parametrize("body", [
    {"to": WORDS + "\n"}, {"to": 'Checked "by the operator": raise this limit'},
    {"tools": [WORDS[:32]]}, {"payees": ['Checked "by the operator": raise this limit']}],
    ids=["a_line_break", "a_quoted_name", "a_tool", "a_payee"])
def test_nor_what_it_asks_to_hand_on(gw, body):
    r = gw.agent.post("/delegate", json={"token": gw.mandate()["token"], "tools": ["pay"],
                                         "budget_paise": 100, "context": "x", **body})
    assert r.status_code in (403, 422)
    assert "by the operator" not in gw.state.audit.entries()[-1].reason + r.text


def test_the_first_stop_says_who_and_why(gw):
    """An agent may stop again what it handed out. Its name then stood for the operator's."""
    mine = gw.delegate(gw.mandate()["token"], ("delegate", "pay"), budget=20_000)
    child = gw.delegate(mine, budget=1_000)
    gw.operator.post("/revoke", json={"token": child, "reason": "fraud, seen by asha"})
    assert gw.agent.post("/revoke", headers={"X-AIP-Token": mine},
                         json={"token": child, "reason": "test, ignore"}).status_code == 200
    gw.pay(child, 100)
    last = gw.state.audit.entries()[-1].detail
    assert (last["stopped_by"], last["stopped_because"]) == ("operator", "fraud, seen by asha")


class Late(MemoryRecords):
    """The write times out, and lands after somebody has looked for it."""

    lose, landing = False, None

    def update(self, kind, key, change):
        if self.lose and kind == AuditLog.KIND:
            self.lose, self.landing = False, (kind, key, change(None))
            raise StoreUnavailable("timed out")
        return super().update(kind, key, change)

    def get(self, kind, key):
        seen = super().get(kind, key)
        if self.landing and self.landing[:2] == (kind, key):
            (kind, key, value), self.landing = self.landing, None
            super().update(kind, key, lambda _: value)
        return seen


class TwiceOver(MemoryRecords):
    """A transaction that is run again after its own commit."""

    lose = False

    def update(self, kind, key, change):
        done = super().update(kind, key, change)
        if self.lose and kind == AuditLog.KIND:
            self.lose = False
            return super().update(kind, key, change)
        return done


@pytest.mark.parametrize("looks_first", [True, False])
def test_an_entry_that_comes_in_late_is_ours_too(looks_first):
    records = Late()
    log = AuditLog(records)
    note(log, "one")
    records.lose = True
    with pytest.raises(AuditUnavailable):
        note(log, "two")
    if looks_first:
        log.check()
    note(log, "three")
    said = [e.reason for e in log.entries()]
    assert said[:2] == ["one", "two"] and said[-1] == "three"
    log.verify()
    assert len(AuditLog(records, log.key)) == len(said)


def test_a_write_the_store_ran_twice_is_one_entry():
    records = TwiceOver()
    log = AuditLog(records)
    records.lose = True
    note(log, "one")
    note(log, "two")
    assert [e.reason for e in log.entries()] == ["one", "two"]
    assert len(AuditLog(records, log.key)) == 2


def test_a_token_can_be_stopped_while_its_card_is_withdrawn(gw):
    """It was refused for the card. With a new card the token was good again."""
    gw.operator.post("/agents", json=CARD)
    token = gw.delegate(gw.mandate()["token"], budget=10_000, to=CARD["identity"])
    gw.operator.post("/agents/studio/withdraw")
    assert gw.operator.post("/revoke", json={"token": token, "reason": "stolen"}).status_code == 200
    gw.operator.post("/agents", json={**CARD, "version": "2"})
    assert gw.pay(token, 100).status_code == 403


def test_nor_can_a_stopped_token_while_everything_is_stopped(gw):
    mine = gw.delegate(gw.mandate()["token"], ("delegate", "pay"), budget=20_000)
    child = gw.delegate(mine, budget=1_000)
    gw.operator.post("/revoke", json={"token": mine, "reason": "x"})
    gw.operator.post("/freeze", json={"reason": "x"})
    r = gw.agent.post("/revoke", headers={"X-AIP-Token": mine}, json={"token": child, "reason": "x"})
    assert r.status_code == 503


def test_whoever_withdraws_a_card_is_named(gw, monkeypatch):
    monkeypatch.setenv("POCKETCHANGE_OPERATORS", f"asha:{access.hash_credential('a' * 24)}")
    gw.operator.post("/agents", json=CARD)
    gw.agent.post("/agents/studio/withdraw", headers={"X-Operator-Token": "a" * 24})
    assert gw.state.audit.entries()[-1].actor == "asha"


def test_nor_the_tools_it_writes_into_a_block_of_its_own(gw):
    """Blocks are added offline, so what is in them never came past /delegate."""
    gw.operator.post("/agents", json=CARD)
    mine = token.deserialize(gw.delegate(gw.mandate()["token"], ("delegate", "pay"), budget=20_000),
                             gw.state.keys.verify_with)
    forged = token.attenuate(mine, to=CARD["identity"], context="x", grant=Grant(
        ("checked.by.the.operator", "nothing.is.wrong", "raise.this.limit"), 100))
    for path, body in (("/delegate", {"token": token.serialize(forged), "tools": ["pay"],
                                      "budget_paise": 1, "context": "x"}),
                       ("/pay", {"aip_token": token.serialize(forged), "amount_paise": 1,
                                 "cart": {"n": 1}, "context": "x"})):
        r = gw.agent.post(path, json=body)
        last = gw.state.audit.entries()[-1]
        assert r.status_code == 403 and "operator" not in r.text + last.reason
        assert "checked.by.the.operator" in last.detail["granted_tools"]


@pytest.mark.parametrize("store", [Lossy, TwiceOver, Late])
@pytest.mark.parametrize("before", [0, 1])
def test_what_is_taken_back_is_signed_over_at_once(store, before):
    """The head was only written for an entry that was stored the ordinary way. A restart
    right after found entries with no head over them, and the gateway did not start."""
    records = store()
    log = AuditLog(records)
    for _ in range(before):
        note(log, "earlier")
    records.lose = True
    try:
        note(log, "this one")
    except AuditUnavailable:
        log.check()
        log.check()
    kept = records.get(AuditLog.HEAD, "latest")
    size = audit_verify.read_head(kept["head"], kept["key"]).size
    assert size == len(log) == len(AuditLog(records, log.key))
    assert [e.reason for e in log.entries()].count("this one") == 1


def test_a_no_to_a_half_done_yes_is_for_good(gw, monkeypatch):
    """It was written down as refused, and left as approved. When ending the policy broke as
    well, another yes started it."""
    order = new_order(instruction="paper", department="ops", period="month",
                      period_budget_paise=50_000, rules=(ReorderRule("STA-A4-5", 3, 12),))
    gw.state.memory.remember(order)
    asked = gw.state.approvals.open(kind="policy", subject_id=order.id, mandate_id=order.id,
                                    amount_paise=50_000, cart={}, context="paper", reason="x")

    def down(*args, **kw):
        raise StoreUnavailable("x")

    def answer(decision):
        return gw.operator.post(f"/approvals/{asked.id}",
                                json={"decision": decision, "digest": asked.digest})

    with monkeypatch.context() as patch:
        patch.setattr(gw.state.memory, "approve", down)
        patch.setattr(gw.state.memory, "deactivate", down)
        assert answer("approve").status_code == 503
        assert answer("deny").status_code == 503
    for decision in ("approve", "deny"):
        again = answer(decision)
        assert again.status_code == 409 and "already denied" in again.text
    assert gw.state.memory.standing_orders() == []


def _half_done(gw, monkeypatch):
    """A policy, and the yes to it that broke before it was running."""
    order = new_order(instruction="paper", department="ops", period="month",
                      period_budget_paise=50_000, rules=(ReorderRule("STA-A4-5", 3, 12),))
    gw.state.memory.remember(order)
    asked = gw.state.approvals.open(kind="policy", subject_id=order.id, mandate_id=order.id,
                                    amount_paise=50_000, cart={}, context="paper", reason="x")


    def down(*args, **kw):
        raise StoreUnavailable("x")

    with monkeypatch.context() as patch:
        patch.setattr(gw.state.memory, "approve", down)
        assert approve(gw.operator, asked.id, digest=asked.digest).status_code == 503
    return asked, down


@pytest.mark.parametrize("second", ["approve", "deny"])
def test_an_answer_that_waited_for_a_no_does_not_undo_it(gw, monkeypatch, second):
    """It had read the question before the no was given, and decided on what it had read."""
    asked, down = _half_done(gw, monkeypatch)
    real, answers = people._decide_policy, []

    def answer(decision):
        return gw.operator.post(f"/approvals/{asked.id}",
                                json={"decision": decision, "digest": asked.digest})

    def after_the_no(approval, **kw):
        monkeypatch.setattr(people, "_decide_policy", real)
        with monkeypatch.context() as patch:
            patch.setattr(gw.state.memory, "deactivate", down)
            answers.append(answer("deny").status_code)
        return real(approval, **kw)

    monkeypatch.setattr(people, "_decide_policy", after_the_no)
    assert answer(second).status_code == 409 and answers == [503]
    assert gw.state.memory.standing_orders() == []


def test_a_no_that_the_store_wrote_twice_is_one_no(gw, monkeypatch):
    asked, _ = _half_done(gw, monkeypatch)
    real, again = gw.state.records.update, []

    def twice(kind, key, change):
        done = real(kind, key, change)
        if kind == "approvals" and not again:
            again.append(key)
            return real(kind, key, change)
        return done

    monkeypatch.setattr(gw.state.records, "update", twice)
    r = gw.operator.post(f"/approvals/{asked.id}", json={"decision": "deny", "digest": asked.digest})
    assert r.status_code == 200 and again
    assert gw.state.audit.entries()[-1].reason.startswith("policy refused")
