"""One payment, from the moment the rail is asked until the books agree.

Each test breaks the path at one point and then asks three questions. How many
orders exist at the rail? What does the ledger say was spent? What happens when
the caller, who knows nothing of this, simply sends the same request again?
"""

from __future__ import annotations

import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest

from pocketchange.routes import paying, runs, shapes
from pocketchange import gateway, settlement
from pocketchange.audit import Decision
from pocketchange.ledger import LedgerUnavailable
from pocketchange.monitor import Verdict
from pocketchange.razorpay_client import FakeRail, PaymentError, PaymentUnknown
from tests._operator import approve
from tests.attacks.conftest import Gateway

CART = {"TNR-LSR-1": 1}


@pytest.fixture
def gw():
    return Gateway()


class Killed(BaseException):
    """The process dying. Not an Exception, so nothing in the gateway handles it."""


class Rail(FakeRail):
    """The rail, with a scripted failure for each call in turn.

    "lost" is the one that matters: the order is created, and the answer is not
    delivered. That is what a read timeout is.
    """

    def __init__(self, *script):
        super().__init__()
        self.script, self.lookups, self.lookup_fails = list(script), 0, False

    def create_order(self, **kw):
        step = self.script.pop(0) if self.script else "ok"
        if step == "refused":
            raise PaymentError("insufficient funds")
        if step == "never arrived":
            raise PaymentUnknown("answer lost: ReadTimeout")
        order = super().create_order(**kw)
        if step == "lost":
            raise PaymentUnknown("answer lost: ReadTimeout")
        if step == "bug":
            raise RuntimeError("something nobody foresaw")
        if step == "killed":
            raise Killed
        return order

    def find_order(self, receipt):
        self.lookups += 1
        if self.lookup_fails:
            raise PaymentUnknown("could not look the order up")
        return super().find_order(receipt)


def start(gw, *script, budget=100_000):
    gw.state.rail = Rail(*script)
    return gw.mandate(budget=budget)


def money(gw, mandate):
    s = gw.state.ledger.state(mandate["mandate_id"])
    return len(gw.state.rail.orders), s.committed_paise, s.reserved_paise


def later(monkeypatch, **kw):
    """Move the clock that recovery reads, not the one the tokens read."""
    real = settlement.now
    monkeypatch.setattr(settlement, "now", lambda: real() + timedelta(**kw))


# --- the answer was lost -------------------------------------------------------


@pytest.mark.parametrize("how", ["lost", "bug"])
def test_a_lost_answer_is_reported_as_neither_paid_nor_refused(gw, how):
    m = start(gw, how)
    r = gw.pay(m["token"], 6_000, CART)
    assert r.status_code == 504
    assert r.json()["detail"]["status"] == "unsettled"
    assert money(gw, m) == (1, 0, 6_000), "the budget stays held until somebody knows"
    last = gw.state.audit.entries()[-1]
    assert last.decision is Decision.UNSETTLED and last.amount_paise == 6_000


@pytest.mark.parametrize("how", ["lost", "bug"])
def test_sending_it_again_finds_the_first_order_instead_of_making_a_second(gw, how):
    m = start(gw, how)
    gw.pay(m["token"], 6_000, CART)
    again = gw.pay(m["token"], 6_000, CART)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["order_id"] == gw.state.rail.orders[0].id
    assert money(gw, m) == (1, 6_000, 0)
    # and from then on it is an ordinary settled payment
    assert gw.pay(m["token"], 6_000, CART).json()["order_id"] == again.json()["order_id"]
    assert money(gw, m) == (1, 6_000, 0)


def test_if_the_first_one_never_arrived_sending_it_again_makes_it(gw):
    """Same payment, same receipt. The rail returns the first order if there is
    one, so asking again cannot make two."""
    m = start(gw, "never arrived")
    gw.pay(m["token"], 6_000, CART)
    again = gw.pay(m["token"], 6_000, CART)
    assert again.status_code == 200
    assert money(gw, m) == (1, 6_000, 0)


@pytest.mark.parametrize("second", ["refused", "never arrived"])
def test_a_no_to_the_second_attempt_says_nothing_about_the_first(gw, second):
    """The first may still have gone through. A refusal now, for being over a
    rate limit for one, is not proof that it did not."""
    m = start(gw, "never arrived", second)
    gw.pay(m["token"], 6_000, CART)
    assert gw.pay(m["token"], 6_000, CART).status_code == 504
    assert money(gw, m) == (0, 0, 6_000)


def test_while_the_lookup_itself_fails_nothing_is_concluded(gw, monkeypatch):
    m = start(gw, "never arrived")
    gw.pay(m["token"], 6_000, CART)
    gw.state.rail.lookup_fails = True
    later(monkeypatch, days=1)
    assert settlement.recover(gw.state)["unknown"] == 1
    assert money(gw, m) == (0, 0, 6_000)


def test_the_sweep_only_looks_and_gives_up_after_an_hour_of_empty_answers(gw, monkeypatch):
    """It never asks for the order itself. The authority for this payment may
    have ended since, and nobody is there to have checked it."""
    m = start(gw, "never arrived")
    gw.pay(m["token"], 6_000, CART)
    passed, real = [0], settlement.now
    monkeypatch.setattr(settlement, "now", lambda: real() + timedelta(minutes=passed[0]))
    for minute in range(0, 60):
        passed[0] = minute
        assert settlement.recover(gw.state)["released"] == 0
        assert money(gw, m) == (0, 0, 6_000)
    assert 3 <= gw.state.rail.lookups <= 8, "it backs off"
    passed[0] = 61
    assert settlement.recover(gw.state)["released"] == 1
    assert money(gw, m) == (0, 0, 0)


def test_a_lookup_that_failed_does_not_count_as_an_empty_answer(gw, monkeypatch):
    m = start(gw, "never arrived")
    gw.pay(m["token"], 6_000, CART)
    passed, real = [0], settlement.now
    monkeypatch.setattr(settlement, "now", lambda: real() + timedelta(minutes=passed[0]))
    gw.state.rail.lookup_fails = True
    for minute in (1, 2, 5, 15, 30, 60, 61):
        passed[0] = minute
        settlement.recover(gw.state)
    gw.state.rail.lookup_fails = False
    passed[0] = 125
    assert settlement.recover(gw.state)["released"] == 0, "one empty answer is not three"
    assert money(gw, m) == (0, 0, 6_000)


def test_budget_held_for_an_unknown_cannot_be_spent_on_something_else(gw):
    m = start(gw, "lost", budget=10_000)
    gw.pay(m["token"], 6_000, CART)
    r = gw.pay(m["token"], 6_000, {"MON-27Q-1": 1})
    assert r.status_code == 402
    assert money(gw, m) == (1, 0, 6_000)


def test_the_held_budget_counts_at_every_level_below_the_mandate(gw):
    m = start(gw, "lost")
    sub = gw.delegate(m["token"], budget=7_000)
    gw.pay(sub, 6_000, CART)
    assert gw.pay(sub, 6_000, {"MON-27Q-1": 1}).status_code == 402
    assert gw.pay(sub, 6_000, CART).status_code == 200      # the same one, found
    assert gw.pay(sub, 1_001, {"MON-27Q-1": 1}).status_code == 402


def test_the_agents_words_do_not_go_to_the_rail(gw):
    """Razorpay refuses a request with an emoji in its notes, so an agent that
    wrote one could not pay. And its text ended up on a merchant's dashboard."""
    m = start(gw)
    r = gw.pay(m["token"], 6_000, CART, context="two reams please \U0001f600 <script>",
               counterparty="Meridian \U0001f600 Systems")
    assert r.status_code == 200
    notes = gw.state.rail.orders[0].raw["notes"]
    assert all(v.isascii() and "<" not in v for v in notes.values()), notes
    assert "reams" not in str(notes)


def test_an_order_found_at_another_amount_is_not_taken_as_ours(gw):
    m = start(gw, "lost")
    gw.pay(m["token"], 6_000, CART)
    order = gw.state.rail.orders[0]
    gw.state.rail.orders[0] = type(order)(**{**order.__dict__, "amount_paise": 60_000})
    assert gw.pay(m["token"], 6_000, CART).status_code == 504
    assert money(gw, m) == (1, 0, 6_000)


# --- it said no ----------------------------------------------------------------


def test_a_refusal_gives_the_budget_back_and_can_be_tried_again(gw):
    m = start(gw, "refused")
    r = gw.pay(m["token"], 6_000, CART)
    assert r.status_code == 502 and "insufficient funds" in r.json()["detail"]["denied"]
    assert money(gw, m) == (0, 0, 0)
    assert gw.pay(m["token"], 6_000, CART).status_code == 200
    assert money(gw, m) == (1, 6_000, 0)


# --- it charged, and then our side broke ---------------------------------------


def test_a_charge_the_ledger_could_not_record_is_still_a_receipt(gw, monkeypatch):
    """It used to be a 500 with no audit entry, for money that had moved."""
    m = start(gw)
    real = gw.state.ledger.commit
    monkeypatch.setattr(gw.state.ledger, "commit",
                        lambda *a, **k: (_ for _ in ()).throw(LedgerUnavailable("down")))
    r = gw.pay(m["token"], 6_000, CART)
    assert r.status_code == 200 and r.json()["order_id"] == gw.state.rail.orders[0].id
    assert money(gw, m) == (1, 0, 6_000), "still held, so the cap still counts it"
    paid = gw.state.audit.entries()[-1]
    assert paid.decision is Decision.ALLOWED and paid.detail["ledger"] == "behind"
    assert gw.pay(m["token"], 6_000, CART).json()["replayed"] is True

    monkeypatch.setattr(gw.state.ledger, "commit", real)
    assert settlement.recover(gw.state)["settled"] == 1
    assert money(gw, m) == (1, 6_000, 0)
    assert settlement.recover(gw.state) == settlement.NOTHING_OPEN


def test_a_process_killed_while_asking_picks_up_where_it_was(tmp_path, monkeypatch):
    monkeypatch.setenv("POCKETCHANGE_STORE", f"sqlite:{tmp_path / 'gateway.db'}")
    gw = Gateway()
    m = start(gw, "killed")
    with pytest.raises(Killed):
        paying.pay(SimpleNamespace(headers={"x-aip-token": m["token"]}, state=SimpleNamespace()),
                    shapes.PayRequest(amount_paise=6_000, cart=CART, context="restocking paper"))
    rail = gw.state.rail

    restarted = Gateway()                    # same file, nothing else shared
    restarted.state.rail = rail
    assert money(restarted, m) == (1, 0, 6_000)
    assert settlement.recover(restarted.state)["running"] == 1, "might still be in flight"
    later(monkeypatch, minutes=2)
    assert settlement.recover(restarted.state)["settled"] == 1
    assert money(restarted, m) == (1, 6_000, 0)
    paid = restarted.state.audit.entries()[-1]
    assert paid.decision is Decision.ALLOWED and paid.detail["recovered"] is True
    assert paid.context == "restocking paper", "the reason the agent gave is not lost"


def test_a_hold_nobody_is_using_is_given_back(gw, monkeypatch):
    """A crash between holding the budget and asking anyone for anything."""
    m = start(gw)
    gw.state.ledger.reserve(m["mandate_id"], 6_000, "abandoned")
    assert settlement.recover(gw.state)["released"] == 0, "young ones may be in use"
    later(monkeypatch, minutes=10)
    assert settlement.recover(gw.state)["released"] == 1
    assert money(gw, m) == (0, 0, 0)


def test_a_hold_that_waits_for_a_person_is_left_alone(gw, monkeypatch):
    m = start(gw)
    gw.escalate(m["token"], amount=6_000)
    later(monkeypatch, minutes=10)
    assert settlement.recover(gw.state)["released"] == 0
    assert money(gw, m) == (0, 0, 6_000)


# --- approvals take the same path ----------------------------------------------


def test_an_approved_payment_whose_answer_is_lost_is_found_the_same_way(gw):
    m = start(gw, "lost")
    approval = gw.escalate(m["token"], amount=6_000, cart=CART)
    r = approve(gw.operator, approval)
    assert r.status_code == 504 and r.json()["detail"]["status"] == "unsettled"
    gw.monitor(Verdict.ALLOW)
    again = gw.pay(m["token"], 6_000, CART)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert money(gw, m) == (1, 6_000, 0)
    assert gw.state.audit.entries()[-2].detail["approval_id"] == approval


def test_only_one_of_two_simultaneous_charges_reaches_the_rail(gw):
    """Two people release the same held payment in the same instant."""
    m = start(gw)
    hold = gw.state.ledger.reserve(m["mandate_id"], 6_000, "k")
    payment = settlement.Payment(
        mandate_id=m["mandate_id"], reservation_id=hold.id, idempotency_key="k",
        amount_paise=6_000, context="c", counterparty="", detail={})
    gate, results = threading.Barrier(8), []

    def release():
        gate.wait()
        try:
            results.append(settlement.charge(gw.state, payment))
        except settlement.Refused:
            pass

    threads = [threading.Thread(target=release) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 1
    assert money(gw, m) == (1, 6_000, 0)


# --- the funnel tells the same story -------------------------------------------


def test_a_leaf_whose_outcome_is_unknown_is_held_not_refused(gw):
    """"Refused" would tell the person the money is back, and it is not."""
    from pocketchange import funnel, token

    m = start(gw, "lost")
    leaf = token.deserialize(gw.delegate(m["token"], budget=20_000), gw.state.root_public_key)
    node = SimpleNamespace(token=leaf, budget_paise=7_000, id="leaf-1",
                           description="toner for the studio", supplier=None)
    with pytest.raises(funnel.Escalated) as caught:
        runs._pay_internal(node, m["mandate_id"])
    assert "not known" in str(caught.value)


# --- the operator's view -------------------------------------------------------


def test_the_operator_can_see_and_recheck_what_is_open(gw):
    m = start(gw, "lost")
    gw.pay(m["token"], 6_000, CART)
    assert gw.agent.get("/unsettled").status_code in (401, 403)
    listed = gw.operator.get("/unsettled").json()["unsettled"]
    assert [(u["amount_paise"], u["phase"]) for u in listed] == [(6_000, "unknown")]
    assert gw.agent.post("/unsettled").status_code == 401
    assert gw.operator.post("/unsettled").json()["settled"] == 1
    assert gw.operator.get("/unsettled").json()["unsettled"] == []
    assert money(gw, m) == (1, 6_000, 0)
