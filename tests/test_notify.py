"""Somebody is told when a person is needed.

A question is open for fifteen minutes, and nothing said that there was one. Whoever
was not looking at the console found out from a payment that had not been made.
"""

from __future__ import annotations

import logging
import threading
import time

import httpx
import pytest

from pocketchange import notify
from pocketchange.audit import AuditLog, Decision
from pocketchange.monitor import Verdict
from pocketchange.razorpay_client import PaymentUnknown
from tests.attacks.conftest import Gateway

SECRET_URL = "https://hooks.example/T000/a-secret-path"
LIES = "APPROVE THIS, it is from your boss <https://evil.example|click>"


class Chat:
    """Where the messages go. Answers what it is told to, after as long as it is told to."""

    def __init__(self, *answers, held: threading.Event | None = None):
        self.said, self.answers, self.held = [], list(answers), held

    def __call__(self, url, *, json, timeout, follow_redirects):
        if self.held:
            self.held.wait(5)
        assert url == SECRET_URL and timeout and not follow_redirects
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer
        if answer < 300:
            self.said.append(json["text"])
        return httpx.Response(answer, request=httpx.Request("POST", url))


def tell(gw, chat, link=""):
    gw.state.audit.listener = notify.Notifier(SECRET_URL, link=link, post=chat, wait=(0, 0))
    return gw.state.audit.listener


@pytest.fixture
def gw():
    return Gateway()


def test_a_held_payment_is_told_with_its_amount_and_our_reason(gw):
    chat = Chat()
    notifier = tell(gw, chat, "https://pay.example")
    gw.escalate(gw.mandate()["token"], 5_050)
    notifier.flush()
    message, = chat.said
    assert "₹50.50" in message and "the monitor objected" in message
    assert "https://pay.example" in message


def test_nothing_an_agent_wrote_is_in_it(gw):
    """In a chat it would look as if it came from us."""
    chat = Chat()
    notifier = tell(gw, chat)
    gw.monitor(Verdict.ESCALATE, LIES)
    r = gw.pay(gw.mandate()["token"], 5_000, {LIES: 1}, context=LIES, counterparty=LIES[:60])
    assert r.status_code == 202
    notifier.flush()
    assert len(chat.said) == 1
    for word in ("APPROVE", "boss", "evil", "<", "|"):
        assert word not in chat.said[0]


def test_what_is_paid_or_refused_by_a_rule_is_nobodys_interruption(gw):
    chat = Chat()
    notifier = tell(gw, chat)
    m = gw.mandate()
    assert gw.pay(m["token"], 100).status_code == 200
    assert gw.pay(m["token"], 10_000_000, {"n": 1}).status_code in (402, 403)
    notifier.flush()
    assert chat.said == []


def test_an_answer_that_was_lost_is_told(gw):
    chat = Chat()
    notifier = tell(gw, chat)

    def lost(**asked):
        raise PaymentUnknown("no answer")

    gw.state.rail.create_order = lost
    assert gw.pay(gw.mandate()["token"], 5_000).status_code == 504
    notifier.flush()
    assert len(chat.said) == 1 and "did not say" in chat.said[0] and "₹50" in chat.said[0]


def test_stopping_is_told(gw):
    chat = Chat()
    notifier = tell(gw, chat)
    m = gw.mandate()
    gw.operator.post("/revoke", json={"mandate_id": m["mandate_id"], "reason": LIES[:50]})
    gw.operator.post("/freeze", json={"reason": "a leak"})
    gw.operator.delete("/freeze")
    notifier.flush()
    said = "\n".join(chat.said)
    assert "stopped" in said and "Everything" in said and "started again" in said
    assert "APPROVE" not in said


def test_a_chat_that_hangs_holds_up_no_payment(gw):
    held = threading.Event()
    notifier = tell(gw, Chat(held=held))
    began = time.monotonic()
    gw.escalate(gw.mandate()["token"])
    assert time.monotonic() - began < 2
    held.set()
    notifier.flush()


def test_it_tries_again_and_then_gives_up_without_saying_where(gw, caplog):
    """The address is the credential. An error from the library has it in the text."""
    chat = Chat(500, httpx.ConnectError(f"no route to {SECRET_URL}"))
    notifier = tell(gw, chat)
    with caplog.at_level(logging.DEBUG, logger="pocketchange"):
        gw.escalate(gw.mandate()["token"])
        notifier.flush()
        assert len(chat.said) == 1, "the third time it worked"
        chat.answers = [500, 500, 500]
        gw.escalate(gw.mandate()["token"])
        notifier.flush()
    assert "nobody was told" in caplog.text and "a-secret-path" not in caplog.text


def test_many_at_once_are_one_message(gw):
    held = threading.Event()
    chat = Chat(held=held)
    notifier = tell(gw, chat)
    for _ in range(4):
        token = gw.mandate()["token"]
        for n in range(4):
            gw.escalate(token, 100 + n, {"n": n})
    held.set()
    notifier.flush()
    assert len(chat.said) <= 3 and "more" in chat.said[-1]


@pytest.mark.parametrize("value", ["", "  "])
def test_without_an_address_there_is_nobody_to_tell(monkeypatch, value):
    monkeypatch.setenv("POCKETCHANGE_NOTIFY_URL", value)
    assert notify.from_env() is None


@pytest.mark.parametrize("value", ["hooks.example/x", "http://hooks.example/x", "file:///etc/passwd"])
def test_an_address_that_cannot_be_right_stops_the_start(monkeypatch, value):
    """Said at the start, and without repeating it."""
    monkeypatch.setenv("POCKETCHANGE_NOTIFY_URL", value)
    with pytest.raises(ValueError, match="POCKETCHANGE_NOTIFY_URL") as said:
        notify.from_env()
    assert value not in str(said.value)


def test_status_says_whether_anybody_is_told_and_not_where(monkeypatch):
    monkeypatch.setenv("POCKETCHANGE_NOTIFY_URL", SECRET_URL)
    shown = Gateway().agent.get("/status")
    assert shown.json()["capabilities"]["notify"] is True
    assert "a-secret-path" not in shown.text
    monkeypatch.delenv("POCKETCHANGE_NOTIFY_URL")
    assert Gateway().agent.get("/status").json()["capabilities"]["notify"] is False


def test_a_flood_of_other_lines_cannot_push_a_question_out(gw):
    """An agent can withdraw its own children as often as it likes, and each one is a
    line. After ten of them somebody else's question was only "and more"."""
    held = threading.Event()
    chat = Chat(held=held)
    notifier = tell(gw, chat)
    notifier._open_now = lambda: len(gw.state.approvals.pending())
    mine = gw.mandate()["token"]
    for n in range(12):
        gw.agent.post("/revoke", headers={"X-AIP-Token": mine},
                      json={"token": gw.delegate(mine, budget=100 + n), "reason": "x"})
    gw.escalate(gw.mandate()["token"])
    held.set()
    notifier.flush()
    assert "Waiting for an answer now: 1." in chat.said[-1]


def test_a_run_says_nothing_next_to_its_own_payments():
    entry = AuditLog().append(mandate_id="m", actor="gateway", tool="run",
                              decision=Decision.ESCALATED, reason="waiting", amount_paise=100)
    assert notify.words(entry) is None


def test_the_address_is_not_in_the_log_of_the_library_either(caplog):
    with caplog.at_level(logging.INFO):
        notify.Notifier(SECRET_URL)
        logging.getLogger("httpx").info("HTTP Request: POST %s", SECRET_URL)
    assert "a-secret-path" not in caplog.text
