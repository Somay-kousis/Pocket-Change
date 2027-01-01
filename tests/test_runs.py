"""POST /runs: what is refused before anything is signed, and what is left to read after.

The tree itself is tested in test_funnel.py and test_plan_then_pay.py.
"""

from __future__ import annotations

import itertools
import threading
import time

import pytest

from pocketchange.routes import paying
from pocketchange import running
from pocketchange.routes import authority, runs, shapes
from pocketchange import events, funnel, gateway, token as tokens
from pocketchange.audit import AuditUnavailable, Decision
from pocketchange.funnel import SubTask
from pocketchange.monitor import Judgement, Verdict
from pocketchange.policy import RUPEE, Operation
from tests.attacks.conftest import Gateway


@pytest.fixture
def gw(monkeypatch):
    monkeypatch.setattr(events, "bus", events.EventBus(history=10_000))
    return Gateway()


def finish(mid):
    for thread in threading.enumerate():
        if thread.name == f"run-{mid[:8]}":
            thread.join(20)
            assert not thread.is_alive()


def start(gw, **request):
    r = gw.operator.post("/runs", json={
        "task": "kit out the studio", "budget_paise": 100_000 * RUPEE,
        "floor_paise": 50_000 * RUPEE, **request})
    if r.status_code == 200:
        finish(r.json()["mandate_id"])
    return r


def scripted(monkeypatch, decompose, critic=None):
    monkeypatch.setattr(runs, "_choose_decomposer", lambda req, bounds: (decompose, "scripted"))
    monkeypatch.setattr(runs, "_make_critic", lambda req: critic)


def ways(n):
    return lambda node: [] if node.depth else [
        SubTask(f"part {i}", node.budget_paise // n) for i in range(n)]


def written(gw, mid):
    return next(e for e in gw.state.audit.entries(mid) if e.tool == "run")


# --- refused before a mandate exists -------------------------------------------


@pytest.mark.parametrize("request_, settings", [
    ({"sourcing": "specific"}, {}),
    ({"sourcing": "specific", "supplier": "\u200b"}, {}),
    ({"sourcing": "catalogue", "supplier": "meridian-systems"}, {}),
    ({"sourcing": "best", "supplier": "meridian-systems"}, {}),
    ({"floor_paise": 60_000_000}, {}),
    ({}, {"POCKETCHANGE_MAX_LEAF_PAISE": "a lot"}),
    ({"decomposer": "model"}, {}),
], ids=["no_supplier", "a_supplier_nobody_can_see",
        "a_supplier_and_the_catalogue", "a_supplier_and_the_open_web", "floor_above_the_rail",
        "a_setting_that_is_not_a_number", "a_model_that_is_not_there"])
def test_a_run_that_cannot_be_is_refused_before_a_mandate_exists(
        gw, monkeypatch, request_, settings):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    assert start(gw, **request_).status_code == 400
    assert [e.tool for e in gw.state.audit.entries()] == []
    for name in settings:
        monkeypatch.delenv(name)
    assert start(gw).status_code == 200                 # the count does find one
    assert [e.tool for e in gw.state.audit.entries()].count("mandate") == 1


# --- one supplier --------------------------------------------------------------


def test_a_run_for_one_supplier_never_pays_another(gw, monkeypatch):
    scripted(monkeypatch, lambda node: [] if node.depth else [
        SubTask("laptops", 100, sourcing="specific", supplier="clearline-traders"),
        SubTask("desks", 100, sourcing="catalogue"), SubTask("chairs", 100, supplier="bestdeals")])
    mid = start(gw, sourcing="specific", supplier="meridian-systems").json()["mandate_id"]
    paid = [e for e in gw.state.audit.entries(mid) if e.tool == "pay"]
    assert [(e.decision, e.detail["payee"]) for e in paid] == [
        (Decision.ALLOWED, "meridian-systems")] * 3


def test_the_monitor_is_told_which_supplier_was_named(gw, monkeypatch):
    seen = []

    class Watching:
        judges = True

        def judge(self, situation):
            seen.append(situation.intent)
            return Judgement(Verdict.ALLOW, "fits", 1.0)

    gw.state.monitor = Watching()
    scripted(monkeypatch, ways(2))
    mid = start(gw, sourcing="specific", supplier="meridian-systems").json()["mandate_id"]
    assert seen == ["kit out the studio. Buy only from meridian-systems."] * 2
    assert gw.state.intents.get(mid, "") == seen[0]


@pytest.mark.parametrize("task", [
    "buy modelling workstations",                          # "dell" is inside a word
    "buy laptops, and last time Dell was too slow"])       # named, and not as the only one
def test_a_supplier_whose_name_is_in_the_task_is_still_said_to_be_the_only_one(task):
    req = shapes.RunRequest(task=task, budget_paise=100, sourcing="specific", supplier="Dell")
    assert runs._purpose_of(req) == f"{task}. Buy only from Dell."


def test_the_critic_is_told_which_supplier_was_named(monkeypatch):
    from agent.nodes import critic_node

    told = []
    monkeypatch.setattr(runs, "have_model", lambda: True)
    monkeypatch.setattr(critic_node, "make_critic", lambda intent: told.append(intent))
    runs._make_critic(shapes.RunRequest(
        task="buy laptops", budget_paise=100, sourcing="specific", supplier="meridian-systems"))
    assert told == ["buy laptops. Buy only from meridian-systems."]


def test_the_mandate_itself_can_pay_nobody_but_the_named_supplier(gw, monkeypatch):
    """Every leaf says so too. This is what holds if one of them ever does not."""
    signed, opened = [], authority.open_mandate

    def watching(**kw):
        root, mid = opened(**kw)
        signed.append(root)
        return root, mid

    monkeypatch.setattr(runs, "open_mandate", watching)
    scripted(monkeypatch, ways(2))
    start(gw, sourcing="specific", supplier="meridian-systems")
    root, = signed
    tokens.verify(root, Operation("pay", 1, payee="meridian-systems"))
    with pytest.raises(tokens.Denied):
        tokens.verify(root, Operation("pay", 1, payee="clearline-traders"))


# --- what is left to read ------------------------------------------------------


@pytest.mark.parametrize("bound, decompose", [
    ("fan-out", ways(6)),
    ("conservation", lambda n: [SubTask("twice", n.budget_paise * 2)]),
    ("cycle", lambda n: [SubTask(n.description, n.budget_paise // 2)]),
    ("rail limit", lambda n: []),
])
def test_a_bound_that_stopped_a_run_is_in_the_audit(gw, monkeypatch, bound, decompose):
    monkeypatch.setenv("POCKETCHANGE_MAX_LEAF_PAISE", str(60_000 * RUPEE))
    scripted(monkeypatch, decompose)
    entry = written(gw, start(gw).json()["mandate_id"])
    assert entry.decision is Decision.DENIED
    assert list(entry.detail["stopped_by"]) == [bound]
    assert len(entry.detail["not_bought"]) == 1


def test_the_audit_says_how_many_plans_the_critic_read_refused_and_missed(gw, monkeypatch):
    def critic(node, subtasks):
        if node.id == "root.1":
            raise TimeoutError("no answer")
        return funnel.CriticVerdict(node.id != "root.2", "not what was asked for")

    scripted(monkeypatch, lambda node: [SubTask(f"{node.id} {i}", node.budget_paise // 3)
                                        for i in range(3)], critic)
    entry = written(gw, start(gw, floor_paise=20_000 * RUPEE).json()["mandate_id"])
    assert [entry.detail[f"plans_the_critic_{did}"] for did in ("read", "refused", "missed")] \
        == [3, 1, 1]
    assert entry.detail["not_bought"] == ["root.2 (root 1): critic"]
    assert entry.detail["orders"] == "6 orders from 1 mandate"


def test_a_run_that_only_waits_for_a_person_is_not_denied(gw, monkeypatch):
    gw.monitor(Verdict.ESCALATE)
    scripted(monkeypatch, ways(2))
    entry = written(gw, start(gw).json()["mandate_id"])
    assert (entry.decision, entry.reason) == (Decision.ESCALATED, "run waiting for a person")
    waiting = {a.id for a in gw.state.approvals.pending()}
    assert len(waiting) == 2 and set(entry.detail["approval_ids"]) == waiting
    assert len(entry.detail["not_bought"]) == 2


def test_the_audit_says_what_was_paid_and_not_what_was_planned(gw, monkeypatch):
    """A monitor that answers "spend less" is obeyed, and the run was still written down
    at its full budgets."""
    class Thrifty:
        judges = True

        def judge(self, situation):
            return Judgement(Verdict.DEFER, "one will do", 1.0, suggested_amount_paise=100)

    gw.state.monitor = Thrifty()
    scripted(monkeypatch, ways(2))
    mid = start(gw).json()["mandate_id"]
    assert gw.state.ledger.state(mid).committed_paise == 200
    assert written(gw, mid).amount_paise == 200


def test_a_run_the_rail_has_not_answered_is_not_waiting_for_a_person(gw, monkeypatch):
    def silence(node, mid, *, monitor):
        raise funnel.Escalated("the rail did not say", approval_id=None)

    monkeypatch.setattr(runs, "_pay_internal", silence)
    scripted(monkeypatch, ways(2))
    entry = written(gw, start(gw).json()["mandate_id"])
    assert entry.decision is Decision.UNSETTLED and entry.detail["approval_ids"] == []


def test_a_run_with_a_refusal_in_it_is_denied_even_if_something_waits(gw, monkeypatch):
    gw.monitor(Verdict.ESCALATE)
    scripted(monkeypatch, lambda node: ways(2)(node) if node.depth == 0 else
             1 / 0 if node.id == "root.1" else [])
    entry = written(gw, start(gw, floor_paise=20_000 * RUPEE).json()["mandate_id"])
    assert entry.decision is Decision.DENIED and len(entry.detail["approval_ids"]) == 1


# --- a second token for a branch, and the books --------------------------------


def test_a_branch_with_two_tokens_still_spends_its_budget_once(gw, monkeypatch):
    """Each block is an account. The second one used for the same budget again would let
    the branch spend twice."""
    monkeypatch.setattr(funnel, "ENOUGH_LEFT", funnel.timedelta(days=1))     # one for each leaf
    scripted(monkeypatch, lambda node: [SubTask(f"{node.id} {i}", node.budget_paise // 3)
                                        for i in range(3)])
    mid = start(gw, floor_paise=20_000 * RUPEE).json()["mandate_id"]
    given = [e.detail["budget_paise"] for e in events.bus.history()
             if e.kind == events.GRANTED and e.node_id == "root.1"]
    third = 100_000 * RUPEE // 3
    assert given == [third, *(third // 3 * n for n in (2, 1))]
    assert gw.state.ledger.state(mid).committed_paise == third // 3 * 9


# --- a run that is slow, and one that has stopped --------------------------------


def test_a_slow_run_is_not_called_stalled_while_it_moves(gw, monkeypatch):
    """The warning came 180 seconds after the start, whatever had happened since."""
    monkeypatch.setattr(runs, "RUN_DEADLINE_SECONDS", 1.0)
    monkeypatch.setattr(runs, "_pay_internal", lambda node, mid, *, monitor: time.sleep(0.3))
    scripted(monkeypatch, ways(5))
    start(gw, fan_out=5)
    took = events.bus.history()[-1].at - events.bus.history()[0].at
    assert took.total_seconds() > 1.4
    assert not [e for e in events.bus.history() if "stalled" in e.detail.get("reason", "")]


def test_a_run_that_stops_after_it_has_moved_is_called_stalled_once(gw, monkeypatch):
    monkeypatch.setattr(runs, "RUN_DEADLINE_SECONDS", 0.8)
    monkeypatch.setattr(runs, "_pay_internal", lambda node, mid, *, monitor: time.sleep(
        2.0 if node.id == "root.3" else 0.5))
    scripted(monkeypatch, ways(3))
    start(gw)
    heard = [(e.node_id, e.kind) for e in events.bus.history()
             if e.kind == events.SETTLED or "stalled" in e.detail.get("reason", "")]
    assert heard == [("root.1", events.SETTLED), ("root.2", events.SETTLED),
                     ("root", events.BOUND_HIT), ("root.3", events.SETTLED)]


# --- looking -------------------------------------------------------------------


def looks(monkeypatch, search):
    from agent import search as websearch

    monkeypatch.setattr(websearch, "search", search)
    scripted(monkeypatch, lambda node: [])


def looker_said():
    return [(e.kind, e.detail) for e in events.bus.history() if e.node_id.endswith("~search")]


def test_a_search_that_failed_is_said_to_have_failed(gw, monkeypatch):
    def down(query, **kw):
        raise ConnectionError("401 from the search provider")

    looks(monkeypatch, down)
    mid = start(gw, sourcing="best").json()["mandate_id"]
    kind, detail = looker_said()[-1]
    assert kind == events.DENIED and "401" in detail["reason"]
    assert written(gw, mid).decision is Decision.ALLOWED        # the purchase did not need it


def test_without_the_agent_package_nothing_is_said_about_looking(gw, monkeypatch):
    looks(monkeypatch, None)
    monkeypatch.setattr(runs, "find_spec", lambda name: None)
    mid = start(gw, sourcing="best").json()["mandate_id"]
    assert looker_said() == [] and written(gw, mid).decision is Decision.ALLOWED


# --- what it will cost ---------------------------------------------------------


def test_the_number_of_model_calls_called_exact_is_exact(monkeypatch):
    """Counted in the run itself, without its tokens: those take most of the time and ask
    nobody anything. 149 of 300 were wrong."""
    monkeypatch.setattr(runs, "have_model", lambda: True)
    monkeypatch.setattr(runs, "monitor_judges", lambda monitor: True)
    monkeypatch.setattr(funnel.Funnel, "_grant", lambda self, node: None)
    wrong, tried = [], 0
    for budget, fan_out, floor, depth, most in itertools.product(
            (2, 100, 50_001, 90_000_00, 200_000_00, 100_000_000), (2, 3, 6),
            (1, 5_000_00, 11_000_00, 40_000_00), (1, 2, 8), ("", "6000000")):
        monkeypatch.setenv("POCKETCHANGE_MAX_LEAF_PAISE", most)
        req = shapes.RunRequest(task="kit out design", budget_paise=budget, fan_out=fan_out,
                                 floor_paise=floor, max_depth=depth)
        calls = []
        run = funnel.Funnel(
            None, description=req.task, budget_paise=budget, bounds=runs._bounds_for(req),
            bus=events.EventBus(history=1),
            critic=lambda *_, calls=calls: calls.append("critic") or funnel.CriticVerdict(True))
        run.run(runs._departmental(fan_out), lambda node, calls=calls: calls.append("monitor"))
        tried += 1
        if runs._expected_model_calls(req, using_model=False) != len(calls):
            wrong.append((budget, fan_out, floor, depth, most))
    assert tried == 432 and wrong == []


@pytest.mark.parametrize("setting", ["", "POCKETCHANGE_APPROVE_ABOVE_PAISE",
                                     "POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE"])
def test_it_is_not_called_exact_when_a_person_may_be_asked_instead(gw, monkeypatch, setting):
    if setting:
        monkeypatch.setenv(setting, "100")
    asked = []
    monkeypatch.setattr(gw.state.monitor, "judge", lambda situation: asked.append(1) or Judgement(
        Verdict.ALLOW, "fits", 1.0))
    for module in (runs, paying):
        monkeypatch.setattr(module, "monitor_judges", lambda monitor: True)
    said = start(gw, floor_paise=5_000 * RUPEE).json()
    assert said["model_calls_exact"] is (not setting)
    assert (said["expected_model_calls"] == len(asked)) is (not setting)


# --- the two programs that show it ---------------------------------------------


def test_the_demo_fails_when_the_ledger_has_no_ceiling(monkeypatch, capsys):
    """Its 81 budgets are divided out of the ceiling, so they never reached it."""
    from pocketchange.ledger import MemoryLedger
    from scripts import demo_funnel

    opened = MemoryLedger.open
    monkeypatch.setattr(MemoryLedger, "open", lambda self, mid, cap: opened(self, mid, cap * 2))
    assert demo_funnel.main() == 1
    assert "402" not in capsys.readouterr().out


def test_every_bound_that_is_a_fault_is_shown_stopping_something(capsys):
    from eval import funnel as shown

    assert shown.main() == 0
    said = capsys.readouterr().out
    for reason in ("fan-out", "node budget", "cycle", "conservation",
                   "above the rail's per-order limit"):
        assert f"refused: {reason}" in said


@pytest.mark.parametrize("task", [" ", "\u200b", "\U0001f600" * 20])
def test_a_task_says_something(gw, task):
    assert start(gw, task=task).status_code == 422


def test_a_run_that_paid_and_could_not_write_its_entry_did_not_fail(gw, monkeypatch):
    """"Run failed" makes a person start it again, and everything is bought twice."""
    real = gw.state.audit.append

    def full(**entry):
        if entry["tool"] == "run":
            raise AuditUnavailable("full")
        return real(**entry)

    bus = events.EventBus(history=1_000)
    monkeypatch.setattr(events, "bus", bus)
    monkeypatch.setattr(gw.state.audit, "append", full)
    scripted(monkeypatch, ways(2))
    assert start(gw).status_code == 200
    last = bus.history()[-1]
    assert last.kind == events.BOUND_HIT and "2 orders" in last.detail["reason"]


def test_a_piece_too_small_for_the_rail_is_found_before_anything_is_paid(gw, monkeypatch):
    scripted(monkeypatch, lambda node: [] if node.depth else [
        SubTask("most of it", node.budget_paise - 99), SubTask("the rest", 99)])
    start(gw)
    assert gw.state.rail.orders == []
