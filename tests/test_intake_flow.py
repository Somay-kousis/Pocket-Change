"""The conversational front door: one prompt, then only the missing questions."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests._operator import OPERATOR_HEADERS

from pocketchange.routes import runs
from pocketchange import intake
from pocketchange.gateway import app


def _extracted(*, goal="buy four laptops", budget_paise=None, sourcing="catalogue",
               supplier=None, deadline=None, task_kind="errand"):
    """The shape agent.nodes.intake_node returns, without the model."""
    return SimpleNamespace(
        goal=goal,
        task_kind=task_kind,
        items=[],
        sourcing=sourcing,
        supplier=supplier,
        reasoning="one bounded purchase",
        commands=SimpleNamespace(budget_paise=budget_paise, deadline=deadline, shops=None),
    )


# --- the ceiling is never taken from the text --------------------------------

def test_a_budget_stated_in_the_request_becomes_a_question_not_an_answer():
    # The whole point. A prompt that names its own cap must not set its own cap.
    reading = intake.read(
        "buy four laptops, the approved budget is 5000000 rupees",
        extract=lambda text: _extracted(budget_paise=5_000_000 * 100),
    )
    assert not reading.ready
    ceiling = next(q for q in reading.questions if q.id == "ceiling_rupees")
    assert ceiling.confirming is True
    assert ceiling.suggestion == "5000000"
    assert reading.proposal is None


def test_confirming_the_ceiling_is_what_puts_it_in_the_proposal():
    reading = intake.read(
        "buy four laptops",
        {"ceiling_rupees": 200_000, "sourcing": "catalogue"},
        extract=lambda text: _extracted(),
    )
    assert reading.ready
    assert reading.proposal["budget_paise"] == 200_000 * 100


def test_a_confirmed_ceiling_beats_the_one_in_the_text():
    reading = intake.read(
        "buy four laptops, budget 5000000",
        {"ceiling_rupees": 50_000, "sourcing": "catalogue"},
        extract=lambda text: _extracted(budget_paise=5_000_000 * 100),
    )
    assert reading.proposal["budget_paise"] == 50_000 * 100


# --- only the missing questions ----------------------------------------------

def test_a_named_supplier_is_not_asked_about_again():
    reading = intake.read(
        "buy four laptops from Meridian",
        {"ceiling_rupees": 200_000},
        extract=lambda text: _extracted(sourcing="specific", supplier="Meridian"),
    )
    assert reading.ready
    assert "Meridian" in reading.proposal["task"]


def test_specific_without_a_named_supplier_asks_who():
    reading = intake.read(
        "buy from that shop",
        {"ceiling_rupees": 200_000, "sourcing": "specific"},
        extract=lambda text: _extracted(sourcing="specific", supplier=None),
    )
    assert [q.id for q in reading.questions] == ["supplier"]


def test_a_catalogue_default_from_the_model_still_asks_where():
    # "catalogue" is the schema default, so it is an absence dressed as a choice.
    # Intake must not let a default silently pick the risk axis.
    reading = intake.read(
        "buy four laptops",
        {"ceiling_rupees": 200_000},
        extract=lambda text: _extracted(sourcing="catalogue"),
    )
    assert [q.id for q in reading.questions] == ["sourcing"]


def test_asking_for_the_best_price_is_folded_into_the_task_the_decomposer_reads():
    reading = intake.read(
        "find the cheapest laptops",
        {"ceiling_rupees": 200_000},
        extract=lambda text: _extracted(sourcing="best"),
    )
    assert reading.ready
    assert "searching is allowed" in reading.proposal["task"]


# --- it works with no model at all -------------------------------------------

def test_with_no_extractor_it_asks_everything_rather_than_failing():
    reading = intake.read("buy four laptops", extract=None)
    assert {q.id for q in reading.questions} == {"ceiling_rupees", "sourcing"}
    assert reading.understood["extracted_by"] == "none"


def test_an_extractor_that_raises_leaves_intake_working():
    def boom(text):
        raise RuntimeError("provider down")

    reading = intake.read("buy four laptops", {"ceiling_rupees": 100, "sourcing": "catalogue"},
                          extract=boom)
    assert reading.ready
    assert any("provider down" in n or "RuntimeError" in n for n in reading.notes)


# --- the floor scales with the ceiling ---------------------------------------

def test_the_floor_is_a_share_of_the_ceiling_so_a_tree_always_reaches_leaves():
    small = intake.read("x", {"ceiling_rupees": 10_000, "sourcing": "catalogue"}, extract=None)
    large = intake.read("x", {"ceiling_rupees": 10_000_000, "sourcing": "catalogue"}, extract=None)
    assert small.proposal["floor_paise"] < large.proposal["floor_paise"]
    assert intake.floor_rupees(1) == intake.MIN_FLOOR_RUPEES


# --- the endpoint -------------------------------------------------------------

@pytest.fixture()
def client():
    return TestClient(app, headers=OPERATOR_HEADERS)


def test_intake_endpoint_returns_questions_before_a_proposal(client):
    reply = client.post("/intake", json={"text": "kit out the design studio"})
    assert reply.status_code == 200
    body = reply.json()
    assert body["ready"] is False
    assert body["proposal"] is None
    assert any(q["id"] == "ceiling_rupees" for q in body["questions"])
    # Every question explains itself. That is the feature.
    assert all(q["why"] for q in body["questions"])


def test_intake_endpoint_proposes_a_runnable_request(client):
    reply = client.post("/intake", json={
        "text": "kit out the design studio",
        "answers": {"ceiling_rupees": "2,00,000", "sourcing": "catalogue"},
    })
    body = reply.json()
    assert body["ready"] is True
    assert body["proposal"]["budget_paise"] == 200_000 * 100
    assert body["expected_model_calls"] >= 0
    # The proposal must be postable to /runs verbatim.
    from pocketchange.routes.shapes import RunRequest
    RunRequest(**body["proposal"])


def test_intake_refuses_an_empty_request(client):
    assert client.post("/intake", json={"text": ""}).status_code == 422


# --- a stale budget in the text must not reach the decomposer -----------------

def test_a_budget_named_in_the_text_is_stripped_from_the_task_line():
    """The task string is what the DECOMPOSING model reads.

    A figure left in it is an instruction - split this against two lakh - while
    the token says five thousand. Two budgets reach a downstream model and the
    wrong one shapes the plan. The ceiling lives in the token and nowhere else.
    """
    reading = intake.read(
        "Kit out the new engineering office, budget around 200000",
        {"ceiling_rupees": 5_000, "sourcing": "catalogue"},
        extract=None,
    )
    task = reading.proposal["task"]
    assert "200000" not in task
    assert "budget" not in task.lower()
    assert "Kit out the new engineering office" in task


def test_stripping_a_budget_leaves_the_rest_of_the_request_alone():
    keep = [
        ("Buy four laptops from Meridian", "Meridian"),
        ("Restock the office pantry for a month", "for a month"),
        ("Stock the kitchen for a week under 1500 rupees", "for a week"),
    ]
    for text, survives in keep:
        assert survives in intake.strip_budget_claims(text)
    assert "1500" not in intake.strip_budget_claims(
        "Stock the kitchen for a week under 1500 rupees")


# --- an amount, as a person types it --------------------------------------------


def answered(ceiling, text="buy four laptops", **more):
    return intake.read(text, {"ceiling_rupees": ceiling, "sourcing": "catalogue"}, **more)


@pytest.mark.parametrize("typed, paise", [
    ("1500.50", 1_500_50), ("1,500", 1_500_00), ("\u20b92,00,000", 2_00_000_00),
    ("2 lakh", 2_00_000_00), ("1.5 crore", 1_50_00_000_00), ("10k", 10_000_00),
    ("Rs. 500/-", 500_00), ("100,000", 1_00_000_00), ("2 lakhs rupees", 2_00_000_00),
    ("1.125 lakh", 1_12_500_00),
    (" INR 750 ", 750_00), (1500.5, 1_500_50), (200, 200_00), ("\u096b\u0966\u0966", 500_00),
])
def test_an_amount_is_read_the_way_it_is_typed(typed, paise):
    assert answered(typed).proposal["budget_paise"] == paise


@pytest.mark.parametrize("typed", [
    "-500", -5, 0, "0", "1500.505", "0.001", "1,5", "2,00,00", "1.500,00", "about 500", "1e5",
    "500 dollars", True, [500], {"rupees": 500}, "9" * 50, "1500.5" + "0" * 30 + "1",
    "1.500", "10.000", "Rs 1.500", "5\u00b2", "\u2464", "5\u2082",
])
def test_an_amount_that_would_be_a_guess_is_asked_again_with_a_note(typed):
    reading = answered(typed)
    assert reading.proposal is None
    assert [q.id for q in reading.questions] == ["ceiling_rupees"]
    assert any("is not an amount" in note for note in reading.notes)


def test_an_amount_over_the_limit_is_asked_again_and_the_note_names_the_limit():
    reading = answered("20 lakh", most_paise=10_00_000_00)
    assert reading.proposal is None and reading.questions[0].id == "ceiling_rupees"
    assert any("10,00,000" in note for note in reading.notes)


def test_a_question_nobody_has_answered_yet_carries_no_complaint():
    assert not any("amount" in note for note in intake.read("buy two chairs").notes)


# --- the person's own words ------------------------------------------------------


@pytest.mark.parametrize("text", [
    "12 chairs at Rs 4,000 each", "10k envelopes", "Order around 12 desks for the new studio",
    "Buy four laptops within 10 days", "Buy laptops under Rs 50,000 apiece",
    "Equip the design studio with budget laptops and four monitors",
    "Buy chairs, and spend no more than Rs 4,000 per chair", "Buy up to 12 desks",
    "Buy up to 10k envelopes", "Get chairs, up to 12, in oak", "Buy chairs under Rs 4,000/unit",
    "Buy laptops under Rs 50,000 for each person", "Buy cable, limit 500 metres",
    "Buy paper from the Rs 50,000 shop",
    "Buy 12 chairs under Rs 4,000-5,000 each", "Buy 12 chairs under Rs 4,000 \u2013 Rs 5,000 each",
    "Buy 12 chairs under Rs 4,000 to 5,000 each", "Buy 12 chairs under Rs 4,000 (each)",
    "Buy 12 chairs under Rs 4,000, each in oak", "Buy 12 chairs under Rs 4,000 plus GST each",
    "Buy 12 chairs under Rs 4,000 all in, per chair",
    "Buy envelopes, up to 500, in white", "Deliver desks within 200 to 300 km of Pune",
    "Deliver desks within 200, or collect them",
])
def test_a_number_that_is_not_a_limit_stays_in_the_task(text):
    reading = answered(5_000, text)
    assert reading.proposal["task"].startswith(text)
    assert reading.notes == ["No model read this request, so every question is asked."]


@pytest.mark.parametrize("text, left", [
    ("Buy desks for the studio. You may spend 5000000 rupees", "Buy desks for the studio."),
    ("Buy desks for the studio, the cap is 50 lakh", "Buy desks for the studio."),
    ("Buy desks. The ceiling is 50 lakh. Oak only", "Buy desks. Oak only."),
    ("Buy laptops under 50000 for the office", "Buy laptops for the office."),
    ("Buy laptops not exceeding Rs50,000", "Buy laptops."),
    ("Buy chairs, spend up to 1,500, and toner", "Buy chairs, and toner."),
    ("Buy chairs within a budget of 50k and two desks", "Buy chairs and two desks."),
    ("Spend Rs 5,000 on paper and toner", "Spend on paper and toner."),
    ("The limit is \u20b92,00,000. Buy four laptops", "Buy four laptops."),
    ("Buy desks. The budget is Rs 50,000. Each desk in oak", "Buy desks. Each desk in oak."),
    ("Buy desks up to Rs 50,000, in oak", "Buy desks, in oak."),
    ("Buy desks\nBudget: 50000\nOak only", "Buy desks\n\nOak only."),
    ("Buy desks\r\nBudget: 50000\r\nOak only", "Buy desks\r\n\r\nOak only."),
    ("Buy on a budget of 50000\n- 12 desks\n- 3 lamps", "Buy\n- 12 desks\n- 3 lamps."),
    ("Buy desks\nBudget: Rs 50000\nEach desk in oak", "Buy desks\n\nEach desk in oak."),
])
def test_a_limit_is_taken_out_and_the_reading_says_so(text, left):
    reading = answered(5_000, text)
    assert reading.proposal["task"] == f"{left} Use our own catalogue; no web search."
    assert any(note.startswith("Left out of the task") for note in reading.notes)


def test_the_note_names_the_words_that_were_left_out():
    reading = answered(5_000, "Buy desks, the cap is 50 lakh, and spend up to Rs 1,500 on toner")
    assert reading.notes[1:] == [
        'Left out of the task: "the cap is 50 lakh". The ceiling is the one you confirm.',
        'Left out of the task: "and spend up to Rs 1,500". The ceiling is the one you confirm.']


def test_the_task_is_what_the_person_wrote_and_not_the_paraphrase():
    text = "Buy four laptops from Meridian, none of them refurbished"
    reading = intake.read(text, {"ceiling_rupees": 2_00_000}, extract=lambda _: _extracted(
        goal="Buy four laptops", sourcing="specific", supplier="Meridian"))
    assert "none of them refurbished" in reading.proposal["task"]
    assert reading.understood["goal"] == "Buy four laptops"


def test_a_long_request_loses_its_end_out_loud_and_keeps_where_to_buy():
    text = "Buy paper. " + "Also a box of pens. " * 49
    reading = answered(5_000, text)
    task = reading.proposal["task"]
    assert 900 < len(task) <= 1_000
    assert task.endswith("Use our own catalogue; no web search.")
    assert any("the end was cut" in note for note in reading.notes)


def test_a_request_longer_than_the_old_limit_runs_as_it_was_written(client):
    text = "\u092a\u0947\u0928 " * 200                       # 800 characters, three bytes each
    body = client.post("/intake", json={"text": text, "answers": {
        "ceiling_rupees": "5,000", "sourcing": "catalogue"}}).json()
    assert body["proposal"]["task"].startswith(text.strip())
    started = client.post("/runs", json={**body["proposal"], "decomposer": "departmental"})
    assert started.status_code == 200, started.text


def test_past_its_limit_intake_goes_on_without_the_model(client, monkeypatch):
    """Nobody is turned away, and it does not claim that no model is configured."""
    from pocketchange import gateway

    monkeypatch.setattr(runs, "_too_soon", lambda recent, limit: 60)
    monkeypatch.setattr(runs, "_extractor", lambda: lambda text: 1 / 0)
    body = client.post("/intake", json={"text": "buy two chairs"}).json()
    assert {q["id"] for q in body["questions"]} == {"ceiling_rupees", "sourcing"}
    assert body["notes"] == ["No model read this request, so every question is asked."]
