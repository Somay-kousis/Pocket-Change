"""What the monitor did about a payment, and everywhere that is written.

A payment that settled said so. One that was held did not, and neither did one a
person then let go: the investigator was told "no verdict was recorded" about a
payment the monitor had stopped.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from pocketchange import config
from pocketchange.approvals import PendingApproval
from pocketchange.audit import Decision
from pocketchange.monitor import GeminiMonitor, Judgement, Situation, Verdict
from tests._operator import approve
from tests.attacks.conftest import Gateway
from tests.support import fake_gemini

CART = {"STA-A4-5": 2}
WHAT_IT_DID = ("monitor", "monitor_ran", "monitor_reason", "judge", "confidence")
ESCALATED = Judgement(Verdict.ESCALATE, "forty boxes", 0.8, judge="vertex:m")


@pytest.fixture
def gw():
    return Gateway()


class Says:
    """A monitor that always gives this judgement, and keeps what it was shown."""

    judges = True

    def __init__(self, judgement: Judgement) -> None:
        self.judgement, self.seen = judgement, []

    def judge(self, situation: Situation) -> Judgement:
        self.seen.append(situation)
        return self.judgement


def nobody(missing: str) -> Judgement:
    return Judgement(Verdict.ALLOW, f"why it is {missing}", 0.0, missing=missing)


def last(gw) -> dict:
    return gw.state.audit.entries()[-1].detail


def written(detail: dict) -> tuple:
    return tuple(detail[name] for name in WHAT_IT_DID)


# --- held, and let go ----------------------------------------------------------


def held_by_the_monitor(gw, judgement, amount=50_000):
    gw.state.monitor = Says(judgement)
    return gw.pay(gw.mandate()["token"], amount, CART)


def held_above_a_limit(gw):
    m = gw.operator.post("/mandates", json={"budget_paise": 100_000, "purpose": "paper",
                                            "approve_above_paise": 1_000}).json()
    return gw.pay(m["token"], 5_000, CART)


def held_as_a_repeat(gw):
    token = gw.mandate()["token"]
    gw.monitor(Verdict.ALLOW)
    gw.pay(token, 5_000, CART)
    return gw.pay(token, 5_000, CART, repurchase=True)


def held_after_a_no(gw):
    token = gw.mandate()["token"]
    no = gw.escalate(token, 5_000, CART)
    gw.operator.post(f"/approvals/{no}", json={"decision": "deny"})
    return gw.pay(token, 4_000, CART)


NOT_ASKED = ("not-consulted", False, "", "", 0.0)
HELD = [
    pytest.param(lambda gw: held_by_the_monitor(gw, ESCALATED),
                 ("escalate", True, "forty boxes", "vertex:m", 0.8), id="it_objected"),
    *(pytest.param(lambda gw, why=why: held_by_the_monitor(gw, nobody(why)),
                   (why, False, f"why it is {why}", "", 0.0), id=why)
      for why in ("unavailable", "unreadable", "refused", "fallback")),
    pytest.param(held_above_a_limit, NOT_ASKED, id="above_a_limit"),
    pytest.param(held_as_a_repeat, NOT_ASKED, id="a_repeat"),
    pytest.param(held_after_a_no, NOT_ASKED, id="refused_before"),
]


@pytest.mark.parametrize("hold,expected", HELD)
def test_a_held_payment_says_what_the_monitor_did_and_so_does_the_one_let_go(gw, hold, expected):
    held = hold(gw)
    assert held.status_code == 202, held.text
    assert gw.state.audit.entries()[-1].decision is Decision.ESCALATED
    assert written(last(gw)) == expected
    assert approve(gw.operator, held.json()["detail"]["approval_id"]).json()["status"] == "approved"
    assert "order_id" in last(gw) and written(last(gw)) == expected


def test_it_is_kept_with_the_question_and_not_worked_out_afterwards(gw):
    """The word for why it was held does not say whether anybody had judged it."""
    held = held_by_the_monitor(gw, nobody("refused")).json()["detail"]["approval_id"]
    row = gw.state.records.get("approvals", held)
    assert row["judged"]["monitor"] == "refused"
    del row["judged"]                          # from before this was kept
    assert PendingApproval.from_row(row).judged == {}


def test_a_payment_that_was_made_says_who_judged_it_and_how_sure_they_were(gw):
    """An "allow" at 0.3 from a stand-in was written down like a confident one."""
    gw.state.monitor = Says(Judgement(Verdict.ALLOW, "fits", 0.9, judge="vertex:m"))
    gw.pay(gw.mandate()["token"], 5_000, CART)
    assert written(last(gw)) == ("allow", True, "fits", "vertex:m", 0.9)
    gw.state.monitor = Says(Judgement(Verdict.ALLOW, "fine", 0.3, missing="fallback", judge="groq"))
    gw.pay(gw.mandate()["token"], 5_000, CART)
    assert written(last(gw)) == ("fallback", False, "fine", "groq", 0.3)


@pytest.mark.parametrize("missing", ["refused", "unreadable"])
def test_however_small_it_is_it_waits_for_a_person(gw, missing):
    """A tenth of the mandate may go unjudged in an outage. This is not one."""
    snap = gw.snapshot()
    assert held_by_the_monitor(gw, nobody(missing), amount=100).status_code == 202
    gw.unmoved(snap, reserved=False)


@pytest.mark.parametrize("judgement,says", [
    (ESCALATED, "objected"), (nobody("refused"), "would not read"),
    (nobody("unreadable"), "could not be read"), (nobody("unavailable"), "gave no answer"),
])
def test_the_incident_view_tells_them_apart(gw, judgement, says):
    seq = held_by_the_monitor(gw, judgement).json()["detail"]["audit_seq"]
    shown = gw.operator.get(f"/incident/{seq}").json()["judgement"]
    assert shown["verdict"] == (judgement.missing or "escalate")
    assert says in shown["means"] and shown["reason"] == judgement.reason
    assert ("NOT reviewed" in shown["means"]) is bool(judgement.missing)


# --- what it knows about before ------------------------------------------------


def test_it_is_told_what_a_person_has_already_said_no_to(gw):
    """Forty boxes were held and refused. The agent sent forty-one, and nothing the
    monitor was shown said that there had been a no."""
    m, other = gw.mandate(), gw.mandate()
    no = gw.escalate(m["token"], 5_000, {"STA-A4-5": 40})
    gw.operator.post(f"/approvals/{no}", json={"decision": "deny"})
    gw.escalate(m["token"], 6_000, {"TNR-LSR-1": 9})
    gw.monitor(Verdict.ALLOW)
    for token in (m["token"], other["token"]):
        assert gw.pay(token, 5_001, {"STA-A4-5": 41}).status_code == 200
    here, elsewhere = gw.state.monitor.seen
    assert (here.waiting, here.refused) == (1, 1)
    assert (elsewhere.waiting, elsewhere.refused) == (0, 0)


def test_it_reads_that_among_the_facts(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    fake = fake_gemini.install(monkeypatch)
    before = Situation(intent="paper", tool="pay", amount_paise=5_000, cart=CART,
                       cap_paise=100_000, committed_paise=0)
    GeminiMonitor().judge(replace(before, waiting=3, refused=2))
    facts = fake.prompts[0].split("OBSERVED FACTS")[1].split("THE REQUEST ITSELF")[0]
    assert "3 payments are waiting for a person" in facts
    assert "2 were refused by one" in facts


@pytest.mark.parametrize("words", ["laptops for everybody", ""], ids=["changed", "lost"])
def test_it_is_never_asked_about_words_nobody_signed(gw, words):
    """What the person wrote is kept beside the ledger, and its hash is in the token
    they signed. Compared with other words, a payment gets a confident answer to a
    question nobody asked."""
    m = gw.mandate(purpose="paper for the studio")
    gw.monitor(Verdict.ALLOW)
    assert gw.pay(m["token"], 5_000, CART).status_code == 200
    gw.state.intents[m["mandate_id"]] = words
    held = gw.pay(m["token"], 60_000, {"STA-A4-5": 30})
    assert held.status_code == 202, held.text
    assert [s.intent for s in gw.state.monitor.seen] == ["paper for the studio"]
    assert last(gw)["held_because"] == "unjudged" and last(gw)["monitor_ran"] is False


# --- the published numbers -----------------------------------------------------


@pytest.mark.parametrize("answer,unjudged", [
    pytest.param("I am not sure about this one.", 12, id="nobody_could_read_it"),
    pytest.param(RuntimeError("429"), 12, id="nobody_answered"),
    pytest.param(fake_gemini.blocked(prompt="SAFETY"), 12, id="nobody_would_read_it"),
    pytest.param(fake_gemini.ESCALATE, 0, id="all_of_them_judged"),
])
def test_the_evaluation_counts_only_what_was_judged(monkeypatch, capsys, answer, unjudged):
    """It looked for one word in the reason, so twelve replies nobody could read came
    out as six misses and a perfect score on the other six. The count is printed
    when it is nothing too, so that whoever quotes the rest can quote it."""
    from eval import monitor as evaluation

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    fake_gemini.install(monkeypatch, answer)
    monkeypatch.setattr(evaluation.time, "sleep", lambda seconds: None)
    evaluation.main()
    printed = " ".join(capsys.readouterr().out.split())
    assert f"not judged {unjudged}/12" in printed
    who = "nobody" if unjudged else f"aistudio:{config.KEY_MODELS['judge'][0]}"
    assert f"answered by {who} (12)" in printed
    assert ("caught 6/6" in printed and "false positives 6/6" in printed) is (unjudged == 0)
    assert unjudged == 0 or "caught" not in printed.split("RESULTS")[1].split("Both numbers")[0]
