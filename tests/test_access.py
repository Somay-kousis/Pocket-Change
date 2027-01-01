"""Who may call what.

Every route used to be open unless somebody remembered to close it, and the ones
nobody remembered were the audit trail, the approvals queue and the button that
starts a run. Now a route is closed until access.py says otherwise, and the
first test here fails when a route is added without saying.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from pocketchange import running
from pocketchange import access, gateway
from tests._operator import OPERATOR_HEADERS, OPERATOR_TOKEN, approve
from tests.attacks.conftest import Gateway


@pytest.fixture
def gw():
    return Gateway()


@pytest.fixture
def stranger(gw):
    return TestClient(gateway.app, raise_server_exceptions=False)


@pytest.fixture
def demo(monkeypatch):
    monkeypatch.setattr(running, "DEMO_TOKEN", "public-demo")
    monkeypatch.setattr(running, "PUBLIC_DEMO", True)


def routes():
    """From the published description, which lists them however they are put together."""
    return sorted({(method.upper(), path) for path, methods in gateway.app.openapi()["paths"].items()
                   for method in methods})


# --- the table -----------------------------------------------------------------


@pytest.mark.parametrize("path,body", [
    ("/pay", {"amount_paise": 100, "cart": {"a": 1}, "context": "no token at all"}),
    ("/payout", {"amount_paise": 100, "account": "x", "context": "no token at all"})])
@pytest.mark.parametrize("sent", [None, "x" * 20_000], ids=["none", "far_too_long"])
def test_an_attempt_to_pay_without_a_token_is_written_down(gw, stranger, path, body, sent):
    """"Every denial is written down" had these two exceptions, and nobody knew."""
    before = len(gw.state.audit)
    r = stranger.post(path, json=body, headers={"X-AIP-Token": sent} if sent else {})
    assert r.status_code == 401
    (entry,) = gw.state.audit.entries()[before:]
    assert entry.tool == path[1:] and entry.decision.value == "denied"
    assert len(str(entry.detail)) < 400, "what a stranger sent is not kept whole"


def test_every_route_says_who_it_is_for():
    missing = [r for r in routes() if r not in access.ACCESS]
    assert not missing, f"add these to access.ACCESS: {missing}"
    stale = [r for r in access.ACCESS if r not in routes()]
    assert not stale, f"these routes no longer exist: {stale}"


def test_what_a_stranger_can_reach_is_a_short_list():
    open_to_all = {r for r, who in access.ACCESS.items() if who == access.OPEN}
    assert open_to_all == {("GET", "/status"), ("GET", "/healthz"), ("GET", "/facts"),
                           ("GET", "/session"), ("POST", "/session"), ("DELETE", "/session"),
                           ("GET", "/audit/checkpoint"), ("GET", "/audit/consistency")}


BODIES = {
    "/runs": {"task": "kit out the studio", "budget_paise": 1_000_000, "critic": False,
              "monitor": False},
    "/intake": {"text": "buy two chairs"},
    "/events": {"node_id": "root", "kind": "spawned"},
    "/standing": {"instruction": "keep paper stocked", "department": "ops", "budget_paise": 100},
    "/standing/{order_id}/stop": {"reason": "x"},
    "/mandates": {"budget_paise": 100, "purpose": "x"},
    "/freeze": {"reason": "x"},
    "/agents": {"name": "a", "version": "1", "department": "d", "owner": "o", "identity": "i",
                "capabilities": ["pay"], "max_budget_paise": 1},
    "/approvals/{approval_id}": {"decision": "approve"},
}


@pytest.mark.parametrize("method,path", [
    r for r, who in access.ACCESS.items() if who in (access.OPERATOR, access.CONSOLE)])
def test_a_stranger_is_turned_away_from_everything_else(gw, stranger, method, path):
    snap = gw.snapshot()
    url = (path.replace("{audit_seq}", "0").replace("{", "").replace("}", ""))
    r = stranger.request(method, url, json=BODIES.get(path, {}) if method == "POST" else None)
    assert r.status_code == 401, (r.status_code, r.text[:200])
    gw.unmoved(snap)


def test_an_unlisted_route_is_closed(gw, stranger):
    """The default is what protects the route somebody adds next month."""
    @gateway.app.get("/added-in-a-hurry")
    def added():
        return {"secret": True}

    at_the_end = gateway.app.router.routes               # behind the console's catch-all mount
    at_the_end.insert(0, at_the_end.pop())
    try:
        assert stranger.get("/added-in-a-hurry").status_code == 401
        assert gw.operator.get("/added-in-a-hurry").status_code == 200
    finally:
        gateway.app.router.routes[:] = [
            r for r in gateway.app.router.routes
            if getattr(r, "path", "") != "/added-in-a-hurry"]


# --- a public demo -------------------------------------------------------------


def test_a_demo_shows_its_console_to_everybody(gw, stranger, demo):
    for path in ("/audit", "/approvals", "/counterparties", "/agents", "/standing", "/events"):
        assert stranger.get(path).status_code == 200, path


def test_a_demo_still_keeps_every_decision_with_the_operator(gw, stranger, demo):
    headers = {"X-Demo-Token": "public-demo"}
    for (method, path), who in access.ACCESS.items():
        if who == access.OPERATOR:
            url = path.replace("{", "").replace("}", "")
            r = stranger.request(method, url, headers=headers,
                                 json=BODIES.get(path, {}) if method == "POST" else None)
            assert r.status_code == 401, (method, path, r.status_code)


# --- signing in ----------------------------------------------------------------


def sign_in(client, token=OPERATOR_TOKEN):
    return client.post("/session", headers={"X-Operator-Token": token})


def test_the_console_signs_in_once_and_the_page_never_holds_the_credential(gw, stranger):
    r = sign_in(stranger)
    assert r.status_code == 200 and OPERATOR_TOKEN not in r.text
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and OPERATOR_TOKEN not in cookie
    assert stranger.get("/audit").status_code == 200
    assert stranger.get("/session").json() == {"signed_in": True, "needed": True}


def test_a_wrong_credential_gets_no_session_and_is_recorded(gw, stranger):
    assert sign_in(stranger, "guess").status_code == 401
    assert "set-cookie" not in sign_in(stranger, "guess").headers
    assert stranger.get("/audit").status_code == 401
    assert gw.state.audit.entries()[-1].reason == "operator credential required"


def test_a_session_can_be_ended(gw, stranger):
    sign_in(stranger)
    kept = dict(stranger.cookies)
    stranger.delete("/session")
    stranger.cookies.update(kept)                          # a copy of the cookie is no use now
    assert stranger.get("/audit").status_code == 401


def test_a_session_ends_by_itself(gw, stranger):
    sign_in(stranger)
    for key, row in gw.state.records.all("sessions"):
        gw.state.records.update("sessions", key, lambda r: {**r, "until": "2001-01-01T00:00:00+00:00"})
    assert stranger.get("/audit").status_code == 401


def test_changing_the_operator_credential_ends_every_session(gw, stranger, monkeypatch):
    sign_in(stranger)
    monkeypatch.setenv("POCKETCHANGE_OPERATOR_TOKEN", "a-new-one-of-a-proper-length")
    assert stranger.get("/audit").status_code == 401


def test_a_session_alone_cannot_make_a_change(gw, stranger):
    """A cookie is sent by the browser whoever asked for the request. A header is
    not, and another site cannot add one."""
    m = gw.mandate()
    approval = gw.escalate(m["token"])
    sign_in(stranger)
    snap = gw.snapshot()
    r = approve(stranger, approval)
    assert r.status_code == 401
    gw.unmoved(snap)
    shown, = stranger.get("/approvals").json()["pending"]
    r = stranger.post(f"/approvals/{approval}", headers={"X-Console": "1"},
                      json={"decision": "approve", "digest": shown["digest"]})
    assert r.status_code == 200


def test_the_store_does_not_hold_anything_that_signs_in(gw, stranger):
    sign_in(stranger)
    stored = json.dumps(gw.state.records.all("sessions"))
    assert OPERATOR_TOKEN not in stored
    assert all(value not in stored for value in stranger.cookies.values())


# --- the size of a request -----------------------------------------------------


def chunks(total, size=8_192):
    for _ in range(total // size):
        yield b"x" * size


def test_a_body_that_does_not_say_its_size_is_still_limited(gw, stranger):
    """Only Content-Length was checked. Sent in chunks there is none, and the
    whole body was read into memory."""
    sent = []

    def body():
        for piece in chunks(4_000_000):
            sent.append(len(piece))
            yield piece

    r = stranger.post("/pay", content=body(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413


@pytest.mark.parametrize("length", ["70000", "-1", "many"])
def test_a_declared_size_is_checked_before_reading(stranger, length):
    r = stranger.post("/pay", content=b"{}", headers={"Content-Length": length})
    assert r.status_code == 413


def test_an_ordinary_body_in_chunks_is_fine(gw):
    m = gw.mandate()
    body = json.dumps({"amount_paise": 100, "cart": {"a": 1}, "context": "x"}).encode()
    r = gw.agent.post("/pay", content=iter([body[:20], body[20:]]),
                      headers={"Content-Type": "application/json", "X-AIP-Token": m["token"]})
    assert r.status_code == 200, r.text


# --- a flood from nobody -------------------------------------------------------


def test_strangers_cannot_fill_the_audit(gw, stranger):
    """Each request with a made-up token became an entry with two thousand
    characters of the sender's choosing, kept for good."""
    before = len(gw.state.audit)
    answers = [stranger.post("/pay", headers={"X-AIP-Token": "AAAA"}, json={
        "amount_paise": 1, "cart": {}, "context": "x" * 2_000}).status_code for _ in range(200)]
    fresh = gw.state.audit.entries()[before:]
    assert answers[0] == 401 and answers[-1] == 429
    assert len(fresh) <= access.STRANGERS_PER_MINUTE + 1
    assert all(len(e.context) <= 200 for e in fresh)


def test_what_was_not_recorded_is_counted(gw, stranger, monkeypatch):
    for _ in range(access.STRANGERS_PER_MINUTE + 5):
        stranger.post("/pay", headers={"X-AIP-Token": "AAAA"},
                      json={"amount_paise": 1, "cart": {}, "context": "x"})
    real = access.clock
    monkeypatch.setattr(access, "clock", lambda: real() + 61)
    stranger.post("/pay", headers={"X-AIP-Token": "AAAA"},
                  json={"amount_paise": 1, "cart": {}, "context": "x"})
    reasons = [e.reason for e in gw.state.audit.entries()]
    assert "5 more requests without a valid credential were refused" in reasons


def test_a_flood_of_strangers_does_not_slow_down_a_real_token(gw, stranger):
    m = gw.mandate()
    for _ in range(access.STRANGERS_PER_MINUTE + 5):
        stranger.post("/pay", headers={"X-AIP-Token": "AAAA"},
                      json={"amount_paise": 1, "cart": {}, "context": "x"})
    assert gw.pay(m["token"], 1_000).status_code == 200
    assert gw.operator.get("/audit").status_code == 200


# --- what the browser is told --------------------------------------------------


@pytest.mark.parametrize("path", ["/status", "/audit", "/nothing-here", "/pay"])
def test_every_answer_carries_the_same_protections(gw, path):
    h = gw.operator.get(path).headers
    assert h["x-content-type-options"] == "nosniff"
    assert h["referrer-policy"] == "no-referrer"
    assert h["x-frame-options"] == "DENY"
    policy = h["content-security-policy"]
    assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy
    assert "unsafe" not in policy and "http" not in policy


def test_answers_with_data_in_them_are_not_kept_by_the_browser(gw):
    assert gw.operator.get("/audit").headers["cache-control"] == "no-store"


def test_no_other_site_is_allowed_to_read_answers(gw):
    r = gw.operator.get("/audit", headers={"Origin": "http://localhost:5173"})
    assert "access-control-allow-origin" not in r.headers


def test_facts_does_not_tell_a_stranger_how_much_business_there_is(gw, stranger):
    gw.mandate()
    assert stranger.get("/facts").json()["live"] == {}
    assert gw.operator.get("/facts").json()["live"]["mandates"] == 1


def test_a_credential_short_enough_to_guess_is_not_one(gw, stranger, monkeypatch):
    monkeypatch.setenv("POCKETCHANGE_OPERATOR_TOKEN", "admin")
    r = stranger.get("/audit", headers={"X-Operator-Token": "admin"})
    assert r.status_code == 503


def test_an_operator_credential_in_the_headers_still_works_everywhere(gw):
    client = TestClient(gateway.app, headers=OPERATOR_HEADERS)
    assert client.get("/audit").status_code == 200


def test_a_cookie_does_not_buy_the_next_cookie(gw):
    """A session ends after eight hours. Whoever had a copy of one could keep renewing it,
    past that and past the owner signing out."""
    browser = TestClient(gateway.app)
    assert browser.post("/session", headers=OPERATOR_HEADERS).status_code == 200
    again = browser.post("/session", headers={"X-Console": "1"})
    assert again.status_code == 401 and "set-cookie" not in again.headers


def test_a_wrong_credential_is_written_down_here_as_everywhere(gw):
    before = len(gw.state.audit)
    assert gw.agent.get("/session", headers={"X-Operator-Token": "x" * 30}).status_code == 401
    assert len(gw.state.audit) == before + 1
    assert gw.agent.get("/session").status_code == 200 and len(gw.state.audit) == before + 1


def test_who_stopped_it_is_named(gw, monkeypatch):
    monkeypatch.setenv("POCKETCHANGE_OPERATORS", f"asha:{access.hash_credential('a' * 24)}")
    m = gw.mandate()
    r = gw.agent.post("/revoke", headers={"X-Operator-Token": "a" * 24},
                      json={"mandate_id": m["mandate_id"], "reason": "x"})
    assert r.status_code == 200
    assert gw.state.audit.entries()[-1].actor == "asha"
