"""Text that cannot be sent back.

Python reads half of a surrogate pair out of JSON without complaint and cannot
write it to UTF-8. One of those, kept, turns every later read of whatever holds
it into a server error. The queue a person answers from and the audit trail were
both one request away from that.
"""

from __future__ import annotations

import json

import pytest

from pocketchange.audit import AuditLog, Decision
from pocketchange.monitor import _parse
from tests.attacks.conftest import Gateway

HALF = "\ud83d"


@pytest.fixture
def gw():
    return Gateway()


@pytest.mark.parametrize("cart", [
    pytest.param({"note": HALF}, id="a_value"),
    pytest.param({HALF: 1}, id="a_key"),
    pytest.param({"lines": [{"name": f"paper {HALF}"}]}, id="further_in"),
])
def test_a_cart_that_cannot_be_written_down_is_refused(gw, cart):
    token = gw.mandate()["token"]
    snap = gw.snapshot()
    # Escaped, the way it travels. No client library would send it bare.
    body = json.dumps({"amount_paise": 1_000, "cart": cart, "context": "restocking paper"})
    r = gw.agent.post("/pay", headers={"X-AIP-Token": token, "Content-Type": "application/json"},
                      content=body)
    assert r.status_code == 422 and "unicode" in r.text
    gw.unmoved(snap)


def test_the_size_of_a_cart_is_still_counted_as_it_is_stored(gw):
    """Written as ASCII a character outside it is six bytes, and that copy is the
    one that is kept."""
    token = gw.mandate()["token"]
    assert gw.pay(token, 1_000, {"note": "\u20b9" * 1_300}).status_code == 200
    assert gw.pay(token, 1_000, {"note": "\u20b9" * 1_400}).status_code == 422


def test_nothing_the_monitor_says_can_make_the_trail_unreadable(gw):
    token = gw.mandate()["token"]

    class Odd:
        judges = True

        def judge(self, situation):
            return _parse('{"verdict": "escalate", "reason": "odd \\ud83d text"}')

    gw.state.monitor = Odd()
    assert gw.pay(token, 1_000).status_code == 202
    for path in ("/audit", "/approvals", "/incident/1"):
        r = gw.operator.get(path)
        assert r.status_code == 200, (path, r.status_code)


def test_the_log_keeps_only_text_it_can_give_back():
    log = AuditLog()
    entry = log.append(mandate_id="m", actor=f"a{HALF}", tool="pay", decision=Decision.DENIED,
                       reason=f"r{HALF}", context=f"c{HALF}",
                       detail={f"k{HALF}": [f"v{HALF}", {"deep": HALF}]})
    for text in (entry.actor, entry.reason, entry.context, str(entry.detail)):
        text.encode("utf-8")
    assert entry.reason == "r\ufffd"
    log.verify()
