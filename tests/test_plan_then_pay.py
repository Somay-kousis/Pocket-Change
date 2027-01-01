"""A run plans everything, checks it, and only then pays.

It used to do all three at once. What was small was paid for before anybody knew that
the rest could not be, and tokens expired in the queue they were made for.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agent.nodes.decompose_node import Decomposition, ProposedSubTask, make_decomposer
from pocketchange import events, funnel, identity, token as tokens
from pocketchange.funnel import SubTask
from pocketchange.policy import RUPEE, Operation

FLOOR = 10_000 * RUPEE
BUDGET = 600_000 * RUPEE


class Clock(datetime):
    """The time the funnel reads, moved by hand."""

    start = datetime.now(timezone.utc)
    passed = 0.0

    @classmethod
    def now(cls, tz=None):
        return cls.start + timedelta(seconds=cls.passed)


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(Clock, "start", datetime.now(timezone.utc))
    monkeypatch.setattr(Clock, "passed", 0.0)
    monkeypatch.setattr(funnel, "datetime", Clock)
    return Clock


def make(budget=BUDGET, *, floor=FLOOR, **kw):
    limits = {"decompose_floor_paise": floor,
              **{k: kw.pop(k) for k in ("max_nodes", "max_depth", "max_leaf_paise", "max_fanout")
                 if k in kw}}
    root = tokens.mint(identity.ephemeral(), budget_paise=budget, max_depth=8,
                       expires=datetime.now(timezone.utc) + timedelta(hours=1))
    return funnel.Funnel(root, description="equip the new office", budget_paise=budget,
                         bounds=funnel.Bounds(**limits), bus=events.EventBus(history=10_000), **kw)


def ways(n):
    def decompose(node):
        return [SubTask(f"{node.description} / {i}", node.budget_paise // n) for i in range(n)]
    return decompose


def once(*pieces):
    """Divides the task like this, and nothing below it."""
    return lambda node: [] if node.depth else list(pieces)


def paid(node):
    return "paid"


def happened(f, *kinds):
    return [(e.kind, e.node_id) for e in f.bus.history() if e.kind in kinds]


# --- plan, check, then pay -----------------------------------------------------


def test_no_token_is_made_until_the_whole_tree_is_planned():
    f = make()
    seen = []

    def watching(node):
        seen.append(any(n.token for n in f.root.walk() if n is not f.root))
        return ways(3)(node)

    f.run(watching, paid)
    assert len(seen) == 40 and not any(seen)


def test_a_token_is_made_when_its_turn_comes_and_not_before():
    f = make()

    def pay(node):
        later = [n for n in f.root.walk() if n.state == funnel.PENDING and n is not node]
        assert node.token and not any(n.token for n in later)

    assert f.run(ways(3), pay).complete


def test_it_pays_depth_first():
    f, order = make(60_000 * RUPEE), []
    f.run(ways(3), lambda node: order.append(node.id))
    assert order == [f"root.{i}.{j}" for i in (1, 2, 3) for j in (1, 2, 3)]


def test_a_piece_too_big_for_the_rail_is_found_before_anything_is_paid():
    def uneven(node):
        if node.depth == 0:
            return [SubTask("pens", 4_000 * RUPEE), SubTask("servers", 90_000 * RUPEE)]
        return [SubTask("one server", 80_000 * RUPEE)]

    bought = []
    f = make(100_000 * RUPEE, floor=5_000 * RUPEE, max_depth=2, max_leaf_paise=50_000 * RUPEE)
    result = f.run(uneven, lambda node: bought.append(node.description))
    assert bought == [] and happened(f, events.GRANTED) == []
    assert result.refusals == [("root.2.1", "above the rail's per-order limit")]
    assert result.stopped == {"rail limit": ["root.2.1"]}
    why = {n.description: n.refusal for n in result.not_bought}
    assert set(why) == {"pens", "one server"}
    assert "root.2.1" in why["pens"]


def test_a_node_appears_when_it_is_planned_and_is_granted_when_it_has_a_token():
    f = make(29_997 * RUPEE)
    f.run(ways(3), paid)
    told = happened(f, events.SPAWNED, events.GRANTED, events.PAYING, events.SETTLED)
    assert told[:4] == [(events.SPAWNED, n) for n in ("root", "root.1", "root.2", "root.3")]
    assert told[4:7] == [(k, "root.1") for k in (events.GRANTED, events.PAYING, events.SETTLED)]


def test_the_last_thing_said_of_a_branch_is_that_it_divided(clock):
    """The console goes by the last word. A branch left at "granted" never finishes."""
    f = make()

    def slow(node):
        clock.passed += 30
        return "paid"

    f.run(ways(3), slow)
    last = {e.node_id: e.kind for e in f.bus.history()}
    assert {last[n.id] for n in f.root.walk() if n.children} == {events.DECOMPOSED}


# --- tokens that last long enough, and no longer -------------------------------


def good_now(node, clock):
    node.may(Operation("pay", node.budget_paise, depth=node.depth, at=clock.now()))


def test_every_leaf_of_a_slow_run_is_paid(clock):
    """Two seconds for a model and 3.6 for a payment. 61 of 81 used to expire."""
    def decompose(node):
        clock.passed += 2
        return ways(3)(node)

    def pay(node):
        clock.passed += 3.6
        good_now(node, clock)

    result = make().run(decompose, pay)
    assert clock.passed > 300
    assert len(result.executed) == 81 and result.complete


def test_a_branch_that_outlives_its_token_gets_another(clock):
    """At 40 seconds each, the 27 leaves of one branch take longer than its token has."""
    f, made = make(), {}

    def pay(node):
        for n in (f._above(node), f._above(f._above(node))):
            made.setdefault(n.id, {})[id(n.token)] = n.token
        clock.passed += 40
        good_now(node, clock)

    result = f.run(ways(3), pay)
    assert len(result.executed) == 81
    again = {name: list(tokens_.values()) for name, tokens_ in made.items() if len(tokens_) > 1}
    assert again, "nothing outlived its token, so this shows nothing"
    for name, chain in again.items():
        links = [tokens.read(t).leaf for t in chain]
        assert len({link.id for link in links}) == len(links)
        # Each is an account of its own in the ledger. Together they must not come to more
        # than the branch was given, beyond what the first had not handed on yet.
        handed_on = [a.budget_paise - b.budget_paise for a, b in zip(links, links[1:], strict=False)]
        assert all(paise > 0 for paise in handed_on), name


def test_a_second_token_covers_only_what_is_not_handed_on_yet(clock):
    f = make(89_991 * RUPEE)

    def pay(node):
        clock.passed += 430            # a branch at depth 1 has 900 seconds

    f.run(ways(3), pay)
    given = [e.detail["budget_paise"] for e in f.bus.history()
             if e.kind == events.GRANTED and e.node_id == "root.1"]
    # Two of its three were made from the first. 40 seconds are not enough for a third.
    assert given == [29_997 * RUPEE, 9_999 * RUPEE]


def test_no_token_lives_longer_than_it_used_to(clock):
    f = make()

    def pay(node):
        clock.passed += 20

    f.run(ways(3), pay)
    for e in f.bus.history():
        if e.kind == events.GRANTED:
            left = datetime.fromisoformat(e.detail["expires"]) - clock.start
            assert left.total_seconds() <= clock.passed + 1800 // 2 ** e.depth
    spans = {n.depth: 1800 // 2 ** n.depth for n in f.root.walk() if n.depth}
    first = next(e for e in f.bus.history() if e.kind == events.GRANTED)
    assert datetime.fromisoformat(first.detail["expires"]) - clock.start \
        == timedelta(seconds=spans[1])


# --- what was not bought -------------------------------------------------------


def test_every_piece_that_was_not_bought_is_named_with_the_reason():
    def decompose(node):
        if node.id == "root.2":
            raise RuntimeError("no answer")
        return ways(3)(node) if node.depth == 0 else []

    def pay(node):
        if node.id.startswith("root.3"):
            raise funnel.Escalated("a person has to see this", approval_id="a-1")
        return "paid"

    result = make().run(decompose, pay)
    assert {n.id: n.refusal for n in result.not_bought} == {
        "root.2": "decomposition failed: no answer", "root.3.1": "a person has to see this"}
    assert result.approvals == ["a-1"]
    assert funnel.PENDING not in {n.state for n in result.root.walk()}


# --- the supplier a person named -----------------------------------------------


@pytest.mark.parametrize("answer", [
    {"sourcing": "catalogue"}, {"sourcing": "best"}, {"supplier": "bestdeals-procurement"},
    {"sourcing": "specific", "supplier": "clearline-traders"}, {}])
def test_a_named_supplier_stays_whatever_the_decomposer_answers(answer):
    f = make(sourcing="specific", supplier="meridian-systems")
    result = f.run(once(SubTask("laptops", BUDGET // 2, **answer), SubTask("desks", BUDGET // 2)),
                   paid)
    assert {(n.sourcing, n.supplier) for n in result.root.walk()} == {
        ("specific", "meridian-systems")}
    for leaf in result.executed:
        leaf.may(Operation("pay", 1, depth=leaf.depth, payee="meridian-systems"))
        with pytest.raises(tokens.Denied):
            leaf.may(Operation("pay", 1, depth=leaf.depth, payee="clearline-traders"))


def test_only_under_best_may_a_piece_name_a_supplier():
    piece = SubTask("laptops", BUDGET // 2, sourcing="specific", supplier="clearline-traders")
    for sourcing, named in (("best", "clearline-traders"), ("catalogue", None)):
        result = make(sourcing=sourcing).run(once(piece, SubTask("desks", 100)), paid)
        assert result.root.children[0].supplier == named


# --- one piece is not a division -----------------------------------------------


@pytest.mark.parametrize("name", ["one studio camera", "equip the new office"])
def test_one_piece_with_the_whole_budget_is_bought(name):
    f = make(50_000 * RUPEE)
    result = f.run(lambda node: [SubTask(name, node.budget_paise)], paid)
    assert result.complete and result.nodes == 2
    payer, = result.executed
    assert (payer.id, payer.description, payer.budget_paise) == ("root.1", name, 50_000 * RUPEE)
    with pytest.raises(tokens.Denied):
        payer.may(Operation("delegate", 0, depth=payer.depth))


def test_a_model_that_is_shown_whole_rupees_can_still_say_one_item():
    """Three laptops at 40,000 out of 1,00,000 are scaled down to 33,333.33 each. Asked
    about one of them, the model can only answer 33,333, and that was called a cycle."""
    class Chain:
        def invoke(self, asked):
            named, share = [asked["description"]], asked["budget_rupees"]
            if asked["depth"] == 0:
                named, share = [f"laptop {c}" for c in "abc"], 40_000
            return Decomposition(subtasks=[
                ProposedSubTask(description=name, budget_rupees=share) for name in named])

    f = make(100_000 * RUPEE, floor=5_000 * RUPEE)
    result = f.run(make_decomposer(f.bounds, Chain()), paid)
    assert result.refusals == []
    assert [(n.description, n.budget_paise) for n in result.executed] == [
        (f"laptop {c}", 33_333 * RUPEE) for c in "abc"]


@pytest.mark.parametrize("short, refusals", [(99, []), (100, [("root", "cycle")])])
def test_a_task_restated_for_less_is_a_cycle_from_one_rupee_on(short, refusals):
    f = make(50_000 * RUPEE)
    result = f.run(lambda node: [SubTask(node.description, node.budget_paise - short)], paid)
    assert result.refusals == refusals


def test_one_piece_for_half_the_budget_is_paid_half():
    result = make(50_000 * RUPEE).run(
        lambda node: [SubTask("one studio camera", 25_000 * RUPEE)], paid)
    assert [n.budget_paise for n in result.executed] == [25_000 * RUPEE]


def test_one_child_each_cannot_go_on(clock):
    asked = []

    def stall(node):
        asked.append(node.id)
        return [SubTask(f"{node.description}, again", node.budget_paise - 1)]

    result = make(50_000 * RUPEE).run(stall, paid)
    assert asked == ["root"] and result.summary()["max_depth_reached"] == 1


def test_a_branch_that_does_not_divide_is_bought_by_a_child_that_can_only_pay():
    """Three laptops. Each was big enough to split, so each held `delegate`, and the
    gateway refuses a payment from whatever holds that."""
    f = make(200_000 * RUPEE)
    result = f.run(once(*(SubTask(f"laptop {i}", 60_000 * RUPEE) for i in (1, 2, 3))), paid)
    assert [n.id for n in result.executed] == ["root.1.1", "root.2.1", "root.3.1"]
    assert result.nodes == 7 and result.complete
    assert not any(tokens.read(n.token).hands_on for n in result.executed)
    assert [n.description for n in result.executed] == ["laptop 1", "laptop 2", "laptop 3"]


def test_the_payer_has_to_find_room_as_well():
    f = make(200_000 * RUPEE, max_nodes=5)
    result = f.run(once(*(SubTask(f"laptop {i}", 60_000 * RUPEE) for i in (1, 2, 3))), paid)
    assert result.nodes == 5 and len(result.executed) == 1
    assert result.stopped == {"node budget": ["root.2", "root.3"]}


@pytest.mark.parametrize("task, one, other", [
    ("स्टूडियो का सामान", "दो कुर्सी", "दो कुर्सा"),          # these two differ in one vowel sign
    ("அலுவலக பொருட்கள்", "மேசை", "நாற்காலி"), ("办公设备", "桌子", "椅子")])
def test_a_task_in_any_script_is_divided_and_its_loops_are_found(task, one, other):
    """Only a to z and digits were compared, so all of these were the same empty text."""
    f = make(floor=200_000 * RUPEE)
    f.root.description = task
    assert f.run(once(SubTask(one, 100), SubTask(other, 100)), paid).complete
    f = make()
    f.root.description = task
    looping = f.run(once(SubTask(f" {task}!", 100), SubTask(other, 100)), paid)
    assert looping.refusals == [("root", "cycle")]


# --- one bad answer ------------------------------------------------------------


@pytest.mark.parametrize("answer", [
    lambda: [None], lambda: [{"description": "pens", "budget_paise": 1}], lambda: 7,
    lambda: None, lambda: [SubTask("half a paisa", 100.5)],
    lambda: [SubTask("nobody knows", float("nan")), SubTask("pens", 1)],
    lambda: [SubTask("half a \ud83d character", 100)], lambda: [SubTask("\x00", 100)],
    lambda: [SubTask("for nothing", 0), SubTask("pens", 1)], lambda: [SubTask("x" * 5_000, 100)],
    lambda: [SubTask("pens", 100, supplier=7)],
])
def test_a_bad_answer_refuses_one_node_and_the_rest_goes_on(answer):
    f = make(floor=200_000 * RUPEE)
    result = f.run(lambda node: answer() if node.id == "root.1" else ways(2)(node), paid)
    assert [node for node, _ in result.refusals] == ["root.1"]
    assert {n.id for n in result.executed} == {"root.2.1", "root.2.2"}


@pytest.mark.parametrize("answer", [None, "approve", funnel.CriticVerdict("no")])
def test_a_critic_that_answers_nonsense_refuses_one_node(answer):
    def critic(node, subtasks):
        return answer if node.id == "root.1" else funnel.CriticVerdict(True)

    result = make(floor=200_000 * RUPEE, critic=critic).run(ways(2), paid)
    assert result.refusals == [("root.1", "critic")]
    assert {n.id for n in result.executed} == {"root.2.1", "root.2.2"}
    assert (result.reviewed, len(result.critiques), result.unreviewed) == (3, 1, 0)


# --- lookers -------------------------------------------------------------------


def test_a_looker_is_a_node_and_counts():
    looked = []
    f = make(sourcing="best", search=lambda node: looked.append(node.id) or [])
    result = f.run(ways(3), paid)
    assert len(looked) == 81
    assert result.nodes == 202 == len(list(result.root.walk())) <= result.bounds.max_nodes == 256


def test_a_full_run_buys_without_looking_and_says_so():
    looked = []
    f = make(sourcing="best", max_nodes=128, search=lambda node: looked.append(node.id) or [])
    result = f.run(ways(3), paid)
    assert result.nodes == 128 and len(looked) == 7
    assert len(result.executed) == 81 and result.complete
    said = [e.node_id for e in f.bus.history() if "without looking" in e.detail.get("reason", "")]
    assert len(said) == 74
    assert result.stopped == {"node budget": [f"{name}~search" for name in said]}


def test_a_plan_the_critic_refused_takes_no_places():
    def critic(node, subtasks):
        return funnel.CriticVerdict(node.id != "root.1", "no")

    result = make(floor=200_000 * RUPEE, critic=critic).run(ways(3), paid)
    assert result.nodes == len(list(result.root.walk())) == 1 + 3 + 6


def test_a_search_that_failed_is_not_one_that_found_nothing():
    def down(node):
        raise ConnectionError("401 from the search provider")

    f = make(5_000 * RUPEE, sourcing="best", search=down)
    result = f.run(ways(3), paid)
    assert happened(f, events.DENIED) == [("denied", "root.1~search")]
    assert "401" in f.root.helpers[0].refusal
    assert result.complete and len(result.executed) == 1
    assert result.not_bought == []


# --- what is said afterwards ---------------------------------------------------


@pytest.mark.parametrize("budget, said", [(5_000, "1 order"), (29_997, "3 orders from 1 mandate")])
def test_a_number_of_orders_comes_with_the_number_of_mandates(budget, said):
    assert make(budget * RUPEE).run(ways(3), paid).orders() == said


def test_the_bounds_are_seven_everywhere():
    from agent.prompts import critic_prompt, decompose_prompt

    listed = [line.split()[0] for line in funnel.__doc__.splitlines()
              if line[:3].strip().isdigit() and line.startswith("  ") and line[3:5] == "  "]
    assert listed == [str(n) for n in range(1, 8)]
    for text in (funnel.__doc__, critic_prompt.__doc__, decompose_prompt.__doc__):
        assert "seven bounds" in text
