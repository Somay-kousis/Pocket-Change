"""The standing branch: an instruction that keeps running.

Two properties carry it, and both are about restraint rather than capability:

  a tick buys nothing when nothing is below its reorder point
  the period budget survives a restart, so a fresh mandate does not reset it

A standing order that finds something to buy every time it runs is not a policy,
it is a leak.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from agent.graph import NotSupported, interpret, register_standing
from agent.nodes import tick
from agent.nodes.intake_node import IntakeCommands, IntakeOutput, intake_chain
from agent.nodes.standing_node import PolicyLine, StandingPolicy, establish, standing_chain
from merchant import stock
from tests._operator import approve
from pocketchange.routes import books
from pocketchange.memory import StandingOrders, ReorderRule, new_order

RUPEE = 100

RULES = (
    ReorderRule("STA-A4-5", reorder_point=3, target_level=12),
    ReorderRule("TNR-LSR-1", reorder_point=2, target_level=6),
    ReorderRule("CBL-CAT6-1", reorder_point=4, target_level=20),
)


def order(budget=50_000 * RUPEE, period="month", approved=True):
    """An approved policy by default - most tests are about what a running one does.

    Approval itself is exercised separately below.
    """
    made = new_order(
        instruction="keep the stationery cupboard stocked", department="operations",
        period=period, period_budget_paise=budget, rules=RULES,
    )
    return replace(made, approved=approved) if approved else made


def full_cupboard():
    return tuple(
        stock.StockLevel(l.sku, l.target_level, l.reorder_point, l.target_level)
        for l in stock.levels()
    )


# --- restraint --------------------------------------------------------------


def test_a_full_cupboard_buys_nothing():
    """The normal outcome, and the one an unattended agent must get right."""
    got = tick(order(), full_cupboard())
    assert not got.acts
    assert got.due == ()
    assert "nothing is below" in got.reason


def test_only_lines_below_their_reorder_point_are_bought():
    got = tick(order())
    bought = {line["sku"] for line in got.due}
    assert bought == {"STA-A4-5", "TNR-LSR-1"}     # CBL is above its point
    assert got.acts


def test_it_tops_up_to_the_target_not_by_one():
    got = tick(order())
    paper = next(line for line in got.due if line["sku"] == "STA-A4-5")
    assert paper["quantity"] == 12 - 2


def test_an_unaffordable_tick_buys_nothing_rather_than_some():
    """Partial spending is a decision nobody authorised."""
    got = tick(order(budget=1_000 * RUPEE))
    assert not got.affordable
    assert not got.acts
    assert got.due != ()          # it still reports what it wanted
    assert "left this month" in got.reason


def test_a_rule_for_something_not_stocked_is_skipped():
    o = replace(order(), rules=(ReorderRule("SRV-RCK-1", 1, 5),))
    assert tick(o).due == ()


# --- memory across sessions -------------------------------------------------


def test_the_period_budget_survives_between_ticks():
    """Each tick mints a fresh mandate; without memory the cap would reset."""
    bank = StandingOrders()
    o = bank.remember(order())
    o = bank.record_check(o.id, spent_paise=41_500 * RUPEE, note="topped up")
    assert o.remaining_paise == 8_500 * RUPEE

    with pytest.raises(Exception, match="left this month"):
        bank.record_check(o.id, spent_paise=20_000 * RUPEE, note="again")


def test_the_period_rolls_and_the_budget_resets_once():
    bank = StandingOrders()
    o = bank.remember(order())
    o = bank.record_check(o.id, spent_paise=40_000 * RUPEE, note="first")
    assert o.remaining_paise == 10_000 * RUPEE

    stale = replace(o, period_started_at=datetime.now(timezone.utc) - timedelta(days=40))
    bank.remember(stale)
    rolled = bank.record_check(o.id, spent_paise=40_000 * RUPEE, note="new period")
    assert rolled.remaining_paise == 10_000 * RUPEE


def test_checks_and_notes_are_remembered():
    bank = StandingOrders()
    o = bank.remember(order())
    for n in range(3):
        o = bank.record_check(o.id, spent_paise=100 * RUPEE, note=f"tick {n}")
    assert o.checks == 3
    assert o.notes[-1] == "tick 2"


def test_only_approved_orders_are_listed():
    """The list is what may actually run, not what has been drafted."""
    bank = StandingOrders()
    bank.remember(order(approved=False))
    assert bank.standing_orders("operations") == []
    bank.remember(order())
    assert [o.department for o in bank.standing_orders("operations")] == ["operations"]
    assert bank.standing_orders("engineering") == []


# --- setting one up ---------------------------------------------------------


def policy(*lines):
    return StandingPolicy(
        reasoning="a small office gets through paper and toner",
        assumptions=["assumed roughly one ream a week"],
        lines=[PolicyLine(sku=s, reorder_point=r, target_level=t, rationale="because")
               for s, r, t in lines],
    )


def test_establish_writes_down_a_policy(monkeypatch):
    monkeypatch.setattr(standing_chain, "invoke",
                        lambda _v: policy(("STA-A4-5", 3, 12), ("TNR-LSR-1", 2, 6)))
    got = establish(instruction="keep the cupboard stocked", department="operations",
                    period="month", budget_paise=50_000 * RUPEE)
    assert {rule.sku for rule in got.rules} == {"STA-A4-5", "TNR-LSR-1"}
    assert got.remaining_paise == 50_000 * RUPEE


def test_invented_skus_and_nonsense_levels_are_dropped(monkeypatch):
    """A target at or below the reorder point would reorder forever."""
    monkeypatch.setattr(standing_chain, "invoke", lambda _v: policy(
        ("STA-A4-5", 3, 12), ("MADE-UP-1", 1, 5), ("TNR-LSR-1", 5, 5)))
    got = establish(instruction="x", department="operations", period="month",
                    budget_paise=50_000 * RUPEE)
    assert {rule.sku for rule in got.rules} == {"STA-A4-5"}


def test_a_policy_covering_nothing_is_refused(monkeypatch):
    monkeypatch.setattr(standing_chain, "invoke", lambda _v: policy(("MADE-UP-1", 1, 5)))
    with pytest.raises(ValueError, match="no usable reorder rules"):
        establish(instruction="keep the servers stocked", department="ops",
                  period="month", budget_paise=50_000 * RUPEE)


def test_the_branch_produces_a_policy_not_a_purchase(monkeypatch):
    monkeypatch.setattr(intake_chain, "invoke", lambda _v: IntakeOutput(
        task_kind="standing", goal="keep the cupboard stocked", items=[],
        commands=IntakeCommands(budget_paise=50_000 * RUPEE), reasoning="recurring",
    ))
    monkeypatch.setattr(standing_chain, "invoke",
                        lambda _v: policy(("STA-A4-5", 3, 12), ("TNR-LSR-1", 2, 6)))

    intent = interpret("keep the stationery cupboard stocked", department="operations")
    assert intent.kind == "standing"
    assert intent.cart == {}                  # a policy, not a purchase
    assert intent.standing_order is not None
    assert intent.summary()["standing_order"]["id"] == intent.standing_order.id

    bank = StandingOrders()
    saved, first = register_standing(intent, bank)
    assert bank.recall(saved.id).instruction.startswith("keep the stationery")

    # Inert until a person says so, even though the cupboard really is low.
    assert not saved.approved
    assert not first.acts
    assert "not been approved" in first.reason

    approved = bank.approve(saved.id, by="somay")
    assert tick(approved).acts


# --- approval gate ----------------------------------------------------------


def test_an_unapproved_policy_does_nothing():
    """A standing order creates recurring authority from one sentence, in the
    one mode where nobody is watching. That is where approval belongs."""
    got = tick(order(approved=False))
    assert not got.acts
    assert got.due == ()
    assert "not been approved" in got.reason


def test_approval_makes_it_run():
    bank = StandingOrders()
    o = bank.remember(order(approved=False))
    assert not tick(bank.recall(o.id)).acts
    assert tick(bank.approve(o.id, by="somay")).acts


def test_approval_is_recorded_on_the_order():
    bank = StandingOrders()
    o = bank.remember(order(approved=False))
    assert "approved by somay" in bank.approve(o.id, by="somay").notes


# --- a tick that has grown too large ----------------------------------------


def test_a_large_tick_escalates_rather_than_acting(monkeypatch):
    """Prices move, several lines come due at once. A tick that has grown into
    a critical-tier purchase should meet the same threshold a person would."""
    import agent.nodes.standing_node as node
    from agent.tiers import Tier, policy_for

    class Loud:
        tier = Tier.CRITICAL
        policy = policy_for(Tier.CRITICAL)

    monkeypatch.setattr(node, "triage", lambda **kwargs: Loud())
    got = tick(order())
    assert not got.acts
    assert "needs a person" in got.reason
    assert got.due != ()          # it still reports what it wanted to buy


# --- bounds on what a policy may say ----------------------------------------


def test_a_stockpile_target_is_refused():
    from agent.nodes import bound_rules

    kept, rejected = bound_rules(
        [PolicyLine(sku="STA-A4-5", reorder_point=3, target_level=400, rationale="x")],
        50_000 * RUPEE,
    )
    assert kept == ()
    assert "tops up by 397" in rejected[0].reason


def test_a_standing_order_over_infrastructure_is_refused():
    """Consumables run out. Rack servers do not, and a recurring order for one
    would be alarming however reasonable its numbers looked."""
    from agent.nodes import bound_rules

    kept, rejected = bound_rules(
        [PolicyLine(sku="SRV-RCK-1", reorder_point=1, target_level=3, rationale="x")],
        5_000_000 * RUPEE,
    )
    assert kept == ()
    assert "not something a standing order may cover" in rejected[0].reason


def test_rejections_are_recorded_for_the_approver(monkeypatch):
    """Someone approving a policy should see what it does NOT cover."""
    monkeypatch.setattr(standing_chain, "invoke", lambda _v: policy(
        ("STA-A4-5", 3, 12), ("SRV-RCK-1", 1, 3)))
    got = establish(instruction="keep things stocked", department="operations",
                    period="month", budget_paise=50_000 * RUPEE)
    assert any("rejected SRV-RCK-1" in note for note in got.notes)


def test_a_policy_awaiting_approval_is_invisible_by_default_and_findable_on_request():
    """The tick loop must only ever see policies a person authorised, so the
    default stays narrow. But "inert until approved" is the whole security story
    here, and a policy waiting on a human was invisible to every reader - which
    made the most interesting state the one nothing could show."""
    from datetime import datetime, timezone

    from pocketchange import memory

    bank = memory.StandingOrders()
    order = memory.new_order(
        instruction="keep the cupboard stocked", department="operations",
        period="month", period_budget_paise=600_000,
        rules=(memory.ReorderRule("STA-A4-5", 5, 20),),
    )
    bank.remember(order)

    assert bank.standing_orders() == []                      # nothing may run yet
    pending = bank.standing_orders(include_pending=True)
    assert len(pending) == 1 and not pending[0].approved

    bank.approve(order.id)
    assert len(bank.standing_orders()) == 1                  # now it may run
    assert len(bank.standing_orders(include_pending=True)) == 1


def line(sku="STA-A4-5", point=3, target=12):
    return PolicyLine(sku=sku, reorder_point=point, target_level=target, rationale="x")


def test_a_target_above_the_limit_is_refused_whatever_the_reorder_point_is():
    """64 less 40 is 24, which passed. Two boxes on the shelf, and a tick bought 62."""
    from agent.nodes import bound_rules

    kept, rejected = bound_rules([line(point=40, target=64)], 5_00_000 * RUPEE)
    assert kept == ()
    assert "64 at once" in rejected[0].reason and "limit is 24" in rejected[0].reason
    assert bound_rules([line(target=24)], 5_00_000 * RUPEE)[0]          # the limit itself is fine


def test_an_item_listed_twice_is_bought_once():
    from agent.nodes import bound_rules

    kept, rejected = bound_rules([line(), line(target=20)], 50_000 * RUPEE)
    assert [(rule.sku, rule.target_level) for rule in kept] == [("STA-A4-5", 12)]
    assert [(r.sku, r.reason) for r in rejected] == [("STA-A4-5", "listed twice")]


def one_rule(**rule):
    return replace(order(budget=5_00_000 * RUPEE),
                   rules=(ReorderRule(**{"sku": "STA-A4-5", "reorder_point": 3,
                                         "target_level": 12, **rule}),))


def test_a_tick_checks_the_limit_again():
    """A policy from before the limit covered the whole target, or a changed record."""
    got = tick(one_rule(reorder_point=40, target_level=64))
    assert not got.acts and got.due
    assert "62 of STA-A4-5" in got.reason and "needs a person" in got.reason


# --- the price a person said yes to -----------------------------------------


@pytest.fixture
def price(monkeypatch):
    """Paper cost 1,450 rupees when the policies here were approved."""
    from merchant import catalog

    def becomes(paise):
        product = replace(catalog.BY_SKU["STA-A4-5"], price_paise=paise)
        monkeypatch.setitem(catalog.BY_SKU, "STA-A4-5", product)

    return becomes


def test_a_price_that_has_risen_too_far_waits_for_a_person(price):
    price(1_595_01)                                  # a paisa over ten percent
    got = tick(one_rule(price_paise=1_450_00))
    assert not got.acts and got.due
    assert "1,595.01" in got.reason and "1,450.00" in got.reason
    assert "needs a person" in got.reason


@pytest.mark.parametrize("today", [1_595_00, 1_450_00, 100_00])
def test_a_price_within_a_tenth_or_lower_is_fine(price, today):
    price(today)
    assert tick(one_rule(price_paise=1_450_00)).acts


def test_the_price_approved_is_the_one_on_the_day_it_was_drafted(monkeypatch, price):
    monkeypatch.setattr(standing_chain, "invoke", lambda _v: policy(("STA-A4-5", 3, 12)))
    made = establish(instruction="paper", department="operations", period="month",
                     budget_paise=50_000 * RUPEE)
    bank = StandingOrders()
    bank.remember(made)
    approved = bank.approve(made.id)
    assert tick(approved).acts
    price(2_900_00)
    assert not tick(approved).acts


# --- what is on its way -----------------------------------------------------


def days_later(monkeypatch, days):
    """Move the clock that decides what is still on its way."""
    from pocketchange import memory

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=days)

    monkeypatch.setattr(memory, "datetime", Later)


def bought_once():
    bank = StandingOrders()
    o = bank.remember(order())
    first = tick(o)
    assert first.acts
    bank.record_check(o.id, spent_paise=first.total_paise, note="first", bought=first.to_cart())
    return bank, o.id


def test_the_same_empty_shelf_is_not_filled_twice():
    bank, order_id = bought_once()
    again = tick(bank.recall(order_id))
    assert again.due == () and not again.acts


def test_what_never_came_is_ordered_again_after_a_week(monkeypatch):
    bank, order_id = bought_once()
    days_later(monkeypatch, 6.9)
    assert tick(bank.recall(order_id)).due == ()
    days_later(monkeypatch, 7.1)
    assert {line["sku"] for line in tick(bank.recall(order_id)).due} == {"STA-A4-5", "TNR-LSR-1"}


def test_only_what_is_still_missing_is_bought():
    """Four are coming and two are here, under a target of twelve."""
    bank = StandingOrders()
    o = bank.remember(one_rule(reorder_point=8))
    o = bank.record_check(o.id, spent_paise=0, note="", bought={"STA-A4-5": 4})
    assert tick(o).to_cart() == {"STA-A4-5": 6}


def test_a_check_that_buys_nothing_does_not_forget_what_is_coming():
    bank, order_id = bought_once()
    bank.record_check(order_id, spent_paise=0, note="nothing due")
    assert tick(bank.recall(order_id)).due == ()


def test_what_is_coming_counts_towards_the_reorder_point():
    """Two are here, which is the reorder point, and four are coming. Six is enough."""
    bank = StandingOrders()
    o = bank.remember(one_rule(reorder_point=2))
    assert tick(o).due
    o = bank.record_check(o.id, spent_paise=0, note="", bought={"STA-A4-5": 4})
    assert tick(o).due == ()


def test_what_arrived_long_ago_is_not_kept(monkeypatch):
    bank, order_id = bought_once()
    days_later(monkeypatch, 8)
    assert bank.record_check(order_id, spent_paise=0, note="nothing due").ordered == ()


def test_an_order_written_before_any_of_this_is_still_read():
    from pocketchange.memory import _as_row
    from pocketchange.records import MemoryRecords, put

    records, old = MemoryRecords(), order()
    row = _as_row(old)
    del row["ordered"]
    row["rules"] = [{k: v for k, v in rule.items() if k != "price_paise"} for rule in row["rules"]]
    put(records, "standing", old.id, row)
    assert StandingOrders(records).recall(old.id) == old
    assert tick(StandingOrders(records).recall(old.id)).acts


def test_a_new_period_starts_with_the_whole_budget():
    """Only a purchase used to start one, and an order with nothing left cannot buy."""
    spent = replace(order(), spent_this_period_paise=50_000 * RUPEE)
    assert not tick(spent).acts
    later = replace(spent, period_started_at=datetime.now(timezone.utc) - timedelta(days=45))
    got = tick(later)
    assert got.acts and got.remaining_paise == 50_000 * RUPEE


# --- what a person is asked, and what is listed -------------------------------


@pytest.fixture
def desk(monkeypatch):
    """A gateway whose model always drafts the same policy: paper and toner."""
    from tests.attacks.conftest import Gateway

    monkeypatch.setattr(standing_chain, "invoke",
                        lambda _v: policy(("STA-A4-5", 3, 12), ("TNR-LSR-1", 2, 6)))
    return Gateway()


def draft(desk):
    return desk.operator.post("/standing", json={
        "instruction": "keep the cupboard stocked", "department": "operations",
        "period": "month", "budget_paise": 50_000 * RUPEE})


def listed(desk):
    return [o["id"] for o in
            desk.operator.get("/standing?include_pending=true").json()["orders"]]


def test_a_person_is_shown_the_rules_and_the_yes_is_for_them(desk):
    draft(desk)
    waiting = desk.state.approvals.pending()[0]
    assert waiting.cart == {"period": "month", "rules": [
        {"sku": "STA-A4-5", "reorder_point": 3, "target_level": 12, "price_paise": 1_450_00},
        {"sku": "TNR-LSR-1", "reorder_point": 2, "target_level": 6, "price_paise": 5_400_00}]}
    assert desk.operator.get("/approvals").json()["pending"][0]["cart"] == waiting.cart
    shown = waiting.digest
    waiting.cart["rules"][0]["target_level"] = 24
    assert waiting.digest != shown


def test_an_item_another_policy_covers_is_refused(desk, monkeypatch):
    first = draft(desk).json()["standing_order"]["id"]
    again = draft(desk)                              # while the first one still waits
    assert again.status_code == 422 and first in again.json()["detail"]

    monkeypatch.setattr(standing_chain, "invoke",
                        lambda _v: policy(("STA-A4-5", 3, 12), ("CBL-CAT6-1", 4, 20)))
    made = draft(desk).json()["standing_order"]
    assert [rule["sku"] for rule in made["rules"]] == ["CBL-CAT6-1"]
    assert f"rejected STA-A4-5: {first} already covers it" in made["notes"]


def test_two_policies_drafted_at_once_are_not_both_approved(desk, monkeypatch):
    """A double click. Each was checked before the other had been written down."""
    import threading

    from agent.nodes import standing_node

    real, both = standing_node.without_covered, threading.Barrier(2)

    def together(made, others):
        left = real(made, others)
        both.wait(5)
        return left

    monkeypatch.setattr(standing_node, "without_covered", together)
    made = []
    threads = [threading.Thread(target=lambda: made.append(draft(desk).json())) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    def say(body, decision):
        waiting = desk.state.approvals.get(body["approval_id"])
        return desk.operator.post(f"/approvals/{waiting.id}", json={
            "decision": decision, "digest": waiting.digest})

    first, second = made
    assert say(first, "approve").status_code == 200
    refused = say(second, "approve")
    assert refused.status_code == 409
    assert first["standing_order"]["id"] in refused.text and "STA-A4-5" in refused.text
    assert [o.id for o in desk.state.memory.standing_orders()] == [first["standing_order"]["id"]]
    assert say(second, "deny").json()["status"] == "denied"          # it can still be put away


def test_two_yeses_at_once_make_one_policy(desk, monkeypatch):
    """The check and the yes are one step, or both would find nothing in the way."""
    import threading
    import time

    from agent.nodes import standing_node
    from pocketchange.routes import people

    monkeypatch.setattr(standing_node, "without_covered", lambda made, others: made)
    waiting = [desk.state.approvals.get(draft(desk).json()["approval_id"]) for _ in range(2)]
    real = books.policies

    def slowly(*args, **kwargs):
        found = real(*args, **kwargs)
        time.sleep(0.2)
        return found

    monkeypatch.setattr(people, "policies", slowly)
    said = []
    threads = [threading.Thread(target=lambda a=a: said.append(desk.operator.post(
        f"/approvals/{a.id}", json={"decision": "approve", "digest": a.digest}).status_code))
        for a in waiting]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(said) == [200, 409]
    assert len(desk.state.memory.standing_orders()) == 1


def test_a_refused_policy_is_not_waiting_and_covers_nothing(desk):
    body = draft(desk).json()
    assert listed(desk) == [body["standing_order"]["id"]]
    said = desk.operator.post(f"/approvals/{body['approval_id']}", json={"decision": "deny"})
    assert said.json()["status"] == "denied" and "released" not in said.text
    assert listed(desk) == []
    assert not desk.state.memory.recall(body["standing_order"]["id"]).active
    assert draft(desk).status_code == 200


def test_a_running_policy_can_be_stopped_and_then_replaced(desk):
    """An item a policy covers is refused to the next one, and nothing could end a policy.
    One that waits on a price that has risen could not be written again either."""
    first = draft(desk).json()
    policy, stop = first["standing_order"]["id"], {"reason": "a new price"}
    path = f"/standing/{policy}/stop"
    assert desk.operator.post(path, json=stop).status_code == 404, "it is not running yet"
    assert approve(desk.operator, first["approval_id"]).status_code == 200
    assert desk.agent.post(path, json=stop).status_code == 401 and listed(desk) == [policy]
    assert desk.operator.post(path, json=stop).status_code == 200
    assert listed(desk) == []
    assert desk.operator.post(path, json=stop).status_code == 404
    second = draft(desk).json()
    assert approve(desk.operator, second["approval_id"]).status_code == 200
    assert listed(desk) == [second["standing_order"]["id"]]


def test_an_expired_policy_is_not_waiting_and_covers_nothing(desk):
    body = draft(desk).json()
    desk.let_expire(body["approval_id"])
    assert listed(desk) == []
    assert draft(desk).status_code == 200


def test_the_list_shows_a_new_period_as_unspent(desk):
    desk.state.memory.remember(replace(
        order(), spent_this_period_paise=50_000 * RUPEE,
        period_started_at=datetime.now(timezone.utc) - timedelta(days=45)))
    shown = desk.operator.get("/standing").json()["orders"][0]
    assert shown["spent_this_period_paise"] == 0
    assert shown["remaining_paise"] == 50_000 * RUPEE


def test_a_stopped_policy_buys_nothing_however_it_is_loaded():
    done = tick(replace(order(), active=False))
    assert not done.acts and "stopped" in done.reason


def test_an_empty_reading_is_not_replaced_with_the_sample_one():
    """It bought from figures that somebody had made up for the demo."""
    assert tick(order(), ()).to_cart() == {}
