"""Intake classification: the branch everything else hangs off.

The chain is stubbed. These assert the node's contract - guards, defaults, the
shape of the slice it returns - not the model's judgement, which is measured
separately by running it against real requests.
"""

import pytest

from agent.nodes import intake_node
from agent.nodes.intake_node import (
    IntakeCommands,
    IntakeOutput,
    RequestedItem,
    build_task,
    intake_chain,
)
from pocketchange import intake


def make(kind="errand", budget=None, items=(), goal="buy the things"):
    return IntakeOutput(
        task_kind=kind,
        goal=goal,
        items=[RequestedItem(name=n, quantity=q) for n, q in items],
        commands=IntakeCommands(budget_paise=budget),
        reasoning="because",
    )


def test_build_task_shape():
    slice_ = build_task(make(items=[("rice", "4 kg")]))
    assert slice_["task_kind"] == "errand"
    assert slice_["items"] == [{"name": "rice", "quantity": "4 kg"}]
    assert slice_["commands"]["budget_paise"] is None


def test_intake_runs_once(monkeypatch):
    """A cycle back through the graph must not re-classify."""
    calls = []

    def spy(_variables):
        calls.append(1)
        return make()

    monkeypatch.setattr(intake_chain, "invoke", spy)

    first = intake_node({"request": "buy rice"})
    assert first["task_kind"] == "errand"
    assert len(calls) == 1

    again = intake_node({"request": "buy rice", **first})
    assert again == {}
    assert len(calls) == 1


def test_empty_request_defaults_to_errand_without_calling_the_model(monkeypatch):
    def explode(_variables):
        raise AssertionError("should not call the model on an empty request")

    monkeypatch.setattr(intake_chain, "invoke", explode)
    out = intake_node({"request": "   "})
    assert out["task_kind"] == "errand"
    assert out["items"] == []


@pytest.mark.parametrize("kind", ["errand", "target", "standing"])
def test_every_kind_round_trips(monkeypatch, kind):
    monkeypatch.setattr(intake_chain, "invoke", lambda _v: make(kind=kind))
    assert intake_node({"request": "x"})["task_kind"] == kind


def test_budget_is_carried_in_paise(monkeypatch):
    monkeypatch.setattr(intake_chain, "invoke", lambda _v: make(budget=150_000))
    out = intake_node({"request": "stock the kitchen under 1500 rupees"})
    assert out["commands"]["budget_paise"] == 150_000


def test_unstated_budget_stays_none(monkeypatch):
    """Inventing a cap would be inventing permission to spend."""
    monkeypatch.setattr(intake_chain, "invoke", lambda _v: make())
    out = intake_node({"request": "buy rice"})
    assert out["commands"]["budget_paise"] is None


@pytest.mark.parametrize("said", [
    "Buy laptops. Avoid anything under Rs 40,000", "Buy chairs, nothing under Rs 3,000",
    "Buy 10 chairs. Do not buy any chair under Rs 3,000",
    "Buy a desk. Never spend 5,000 on one chair",
    "Buy chairs. Never spend over Rs 5,000 on one chair", "Buy paper. You must not spend 5000 on ink"])
def test_a_rule_with_a_no_in_it_is_not_the_ceiling(said):
    """Taken out as one, each left the opposite of what was said: "Avoid anything"."""
    read = intake.read(said, {"ceiling_rupees": "50000", "sourcing": "catalogue"})
    assert read.proposal["task"].startswith(said)


@pytest.mark.parametrize("said", ["Buy paper, do not spend more than Rs 5,000 on it",
                                  "Never spend over Rs 5,000 on paper for the studio"])
def test_a_ceiling_said_with_a_no_is_still_the_ceiling(said):
    read = intake.read(said, {"ceiling_rupees": "5000", "sourcing": "catalogue"})
    assert "5,000" not in read.proposal["task"]
