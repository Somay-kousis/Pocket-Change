"""What the gateway tells whoever asks, and what asking can cost it."""

from __future__ import annotations

import asyncio
import time

import pytest
from anyio import to_thread
from biscuit_auth import KeyPair
from fastapi.testclient import TestClient

from fastapi import HTTPException
from pocketchange import running
from pocketchange.routes import paying, reading, runs
from pocketchange import events, gateway, holder
from pocketchange.events import EventBus, RemoteBus
from tests.attacks.conftest import Gateway, public_demo  # noqa: F401

RUN = {"task": "kit out the studio", "budget_paise": 1_000_000, "critic": False, "monitor": False}


@pytest.fixture
def gw():
    return Gateway()


@pytest.fixture
def bus(monkeypatch):
    fresh = EventBus()
    monkeypatch.setattr(events, "bus", fresh)
    return fresh


# --- the live view -------------------------------------------------------------


def read(stream, wanted: int) -> list[str]:
    async def some():
        out = []
        async for chunk in stream:
            out.append(chunk)
            if len(out) == wanted:
                break
        await stream.aclose()
        return out
    return asyncio.run(asyncio.wait_for(some(), 5))


def test_watching_does_not_take_a_thread(gw, bus):
    """Every open page held one of the forty threads that also make payments. At
    forty idle pages a payment took half a minute."""
    async def borrowed():
        pages = [runs.stream().body_iterator for _ in range(5)]
        for page in pages:
            await anext(page)
        waiting = [asyncio.ensure_future(anext(page)) for page in pages]
        await asyncio.sleep(0.2)
        taken = to_thread.current_default_thread_limiter().borrowed_tokens
        for one in waiting:
            one.cancel()
        return taken
    assert asyncio.run(borrowed()) == 0


def test_a_late_watcher_sees_what_already_happened_and_then_what_happens(gw, bus):
    bus.emit("root", events.SPAWNED, run_id="r")

    async def watch():
        stream = runs.stream().body_iterator
        first = [await anext(stream), await anext(stream)]
        bus.emit("root", events.SETTLED, run_id="r")
        first.append(await asyncio.wait_for(anext(stream), 2))
        await stream.aclose()
        return first
    hello, before, after = asyncio.run(watch())
    assert hello.startswith(":") and '"spawned"' in before and '"settled"' in after
    assert bus.subscribers == 0, "a page that was closed is still being written to"


def test_an_idle_page_is_kept_open_without_an_event(bus):
    assert read(bus.follow(replay=False, keep_alive=0.05), 2) == [None, None]


def test_there_is_a_limit_to_how_many_can_watch(gw, bus, monkeypatch):
    monkeypatch.setattr(runs, "MAX_STREAMS", 1)
    bus.subscribe()
    with pytest.raises(HTTPException) as refused:
        runs.stream()
    assert refused.value.status_code == 503


# --- who may write to it -------------------------------------------------------


def draw(gw, raw=None, **body):
    headers = {"X-AIP-Token": raw} if raw else {}
    return gw.agent.post("/events", json={"node_id": "root", "kind": "spawned", **body},
                         headers=headers)


def test_a_run_draws_itself_and_nobody_elses(gw, bus):
    """The operator's credential does not belong in the agent's process, and the
    run's own token already says which run it is."""
    mine, other = gw.mandate(), gw.mandate()
    assert draw(gw, mine["token"], run_id=other["mandate_id"]).status_code == 200
    assert bus.history()[-1].run_id == mine["mandate_id"]
    assert draw(gw).status_code == 401


def test_a_finished_run_draws_nothing_more(gw, bus):
    mine = gw.mandate()
    gw.operator.post("/revoke", json={"mandate_id": mine["mandate_id"], "reason": "over"})
    assert draw(gw, mine["token"]).status_code == 403


def test_a_run_in_another_process_sends_its_token(gw, bus, monkeypatch):
    """`pocketchange watch` was empty for the one kind of run it was written for."""
    mine = gw.mandate()
    sent = []
    monkeypatch.setattr("httpx.post", lambda url, **kw: sent.append(kw) or gw.agent.post(
        "/events", json=kw["json"], headers=kw["headers"]))
    RemoteBus("http://gateway", token=mine["token"]).emit("root", events.SPAWNED)
    assert bus.history()[-1].run_id == mine["mandate_id"]
    assert sent[0]["headers"]["X-AIP-Token"] == mine["token"]


# --- a mandate, read by whoever holds it ---------------------------------------


def balance(gw, mandate_id, raw=None):
    return gw.agent.get(f"/mandates/{mandate_id}", headers={"X-AIP-Token": raw} if raw else {})


def test_a_holder_can_ask_what_is_left(gw):
    m = gw.mandate(budget=100_000)
    gw.pay(m["token"], 30_000)
    assert balance(gw, m["mandate_id"], m["token"]).json()["available_paise"] == 70_000
    assert balance(gw, m["mandate_id"]).status_code == 401


@pytest.mark.parametrize("header", ["Bearer eyJhbGciOi", "Basic YWRtaW46eA==", "AIP "])
def test_a_header_some_proxy_added_is_not_a_token(gw, header):
    """Behind a login page every request carries one, and the console's own reads
    were refused for not having an AIP token in it."""
    m = gw.mandate()
    r = gw.operator.get(f"/mandates/{m['mandate_id']}", headers={"Authorization": header})
    assert r.status_code == 200, r.text
    r = gw.operator.post("/events", json={"node_id": "root", "kind": "spawned"},
                         headers={"Authorization": header})
    assert r.status_code == 200, r.text


def test_it_is_told_about_its_own_part_and_no_other(gw):
    m, other = gw.mandate(budget=100_000), gw.mandate()
    payer = gw.delegate(m["token"], budget=5_000)
    gw.pay(payer, 1_000)
    seen = balance(gw, m["mandate_id"], payer).json()
    assert (seen["cap_paise"], seen["committed_paise"], seen["available_paise"]) == (
        5_000, 1_000, 4_000)
    assert balance(gw, other["mandate_id"], payer).status_code == 403


def test_with_a_key_it_has_to_show_that_too(gw):
    key = KeyPair()
    m = gw.operator.post("/mandates", json={
        "budget_paise": 50_000, "purpose": "paper", "holder": holder.public(key).hex()}).json()
    assert balance(gw, m["mandate_id"], m["token"]).status_code == 401
    signed = holder.signed(m["token"], key, root=running.state.root_public_key, tool="balance",
                           body={"mandate_id": m["mandate_id"]})
    assert balance(gw, m["mandate_id"], signed).json()["available_paise"] == 50_000


# --- the trail, in pieces ------------------------------------------------------


@pytest.fixture
def long_trail(gw):
    token = gw.mandate()["token"]
    for n in range(12):
        gw.pay(token, 100 + n, {"n": n})
    return gw


def test_the_newest_part_comes_first_and_says_where_the_rest_is(long_trail):
    page = long_trail.operator.get("/audit?limit=5").json()
    assert [e["seq"] for e in page["entries"]] == [8, 9, 10, 11, 12]
    assert (page["count"], page["older"]) == (13, 8)
    page = long_trail.operator.get("/audit?limit=5&before=8").json()
    assert [e["seq"] for e in page["entries"]] == [3, 4, 5, 6, 7] and page["older"] == 3
    page = long_trail.operator.get("/audit?limit=5&before=3").json()
    assert [e["seq"] for e in page["entries"]] == [0, 1, 2] and page["older"] is None


def test_it_cannot_all_be_taken_at_once(long_trail):
    assert long_trail.operator.get("/audit?limit=100000").status_code == 422
    assert reading.AUDIT_PAGE <= reading.MAX_AUDIT_PAGE <= 1_000


def test_one_mandate_can_be_read_by_itself(long_trail):
    other = long_trail.mandate()
    page = long_trail.operator.get(f"/audit?mandate_id={other['mandate_id']}").json()
    assert page["count"] == 1 and page["entries"][0]["reason"] == "mandate opened"


def test_asking_often_does_not_mean_checking_the_whole_chain_often(long_trail, monkeypatch):
    """Every page that is open asks every few seconds, and /facts asks for anybody."""
    checks = []
    real = long_trail.state.audit.verify
    monkeypatch.setattr(long_trail.state.audit, "verify", lambda: checks.append(1) or real())
    for _ in range(5):
        assert long_trail.operator.get("/audit").json()["intact"] is True
        assert long_trail.agent.get("/facts").status_code == 200
    assert len(checks) <= 1
    assert long_trail.operator.get("/audit/verify").json()["ok"] is True
    assert len(checks) == 2, "asked to check, it checks"


# --- what it says about itself -------------------------------------------------


def test_a_repeat_is_not_counted_as_a_payment(gw):
    token = gw.mandate()["token"]
    for _ in range(4):
        gw.pay(token, 1_000)
    assert gw.operator.get("/facts").json()["live"]["payments"] == 1


def test_it_says_where_its_books_are(gw, tmp_path, monkeypatch):
    books = gw.agent.get("/status").json()["books"]
    assert books == {"store": "memory", "survives_restart": False, "key": "thrown away on exit"}

    monkeypatch.setenv("POCKETCHANGE_STORE", f"sqlite:{tmp_path / 'books.db'}")
    monkeypatch.setenv("POCKETCHANGE_KEY_DIR", str(tmp_path / "keys"))
    monkeypatch.delenv("POCKETCHANGE_EPHEMERAL_KEYS")
    kept = Gateway().agent.get("/status").json()["books"]
    assert kept == {"store": "sqlite", "survives_restart": True, "key": "kept"}


def test_a_live_rail_with_forgetful_books_is_called_what_it_is(gw, monkeypatch):
    """Money that can move, and a ledger that will not remember that it did."""
    class Live:
        is_simulated = False

    gw.state.rail = Live()
    said = gw.agent.get("/status").json()["capabilities"]["degraded"]
    assert "forgotten" in said


# --- a replay, while other payments go on --------------------------------------


def test_a_replay_is_judged_by_its_own_payer_not_by_the_whole_mandate(gw, bus, monkeypatch):
    """It compared the mandate's spending before and after, so another payment that
    settled in between was reported as this one having been charged twice."""
    body = gw.operator.post("/runs", json=RUN).json()
    deadline = time.monotonic() + 10
    while not runs.REPLAYABLE and time.monotonic() < deadline:
        time.sleep(0.02)
    seq = next(iter(runs.REPLAYABLE))
    real, landed = paying.pay, []

    def and_meanwhile(request, req):
        books = gw.state.ledger._mandates[body["mandate_id"]]
        books.committed_paise += 500                     # somebody else's payment lands
        landed.append(req)
        return real(request, req)

    monkeypatch.setattr(runs, "pay", and_meanwhile)
    out = gw.operator.post(f"/replay/{seq}").json()
    assert landed, "or nothing was tested"
    assert out["same_order"] is True and out["charged_twice"] is False
    assert out["committed_before_paise"] == out["committed_after_paise"]


# --- questions that used to be server errors -----------------------------------


@pytest.mark.parametrize("answers", [
    pytest.param({"ceiling_rupees": 50_00_000, "sourcing": "catalogue"}, id="over_the_limit"),
    pytest.param({"ceiling_rupees": 50_000, "sourcing": "specific", "supplier": 7},
                 id="a_supplier_that_is_a_number"),
    pytest.param({"ceiling_rupees": 50_000, "sourcing": "specific", "supplier": ["apex"]},
                 id="a_supplier_that_is_a_list"),
    pytest.param({"ceiling_rupees": 50_000, "sourcing": "specific", "supplier": "a" * 121},
                 id="a_supplier_that_is_too_long"),
    pytest.param({"ceiling_rupees": 50_000, "sourcing": ["best"]}, id="a_source_that_is_a_list"),
])
def test_an_answer_that_cannot_be_used_is_asked_again(gw, answers):
    r = gw.operator.post("/intake", json={"text": "buy two chairs", "answers": answers})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["proposal"] is None and body["questions"], body


def test_a_policy_nobody_could_draft_is_not_a_server_error(gw, monkeypatch):
    r = gw.operator.post("/standing", json={"instruction": "keep paper stocked",
                                            "department": "ops", "budget_paise": 100_000})
    assert r.status_code == 503 and "draft" in r.json()["detail"]["denied"]


def test_reading_requests_cannot_use_up_the_models_everybody_shares(gw, public_demo, monkeypatch):
    """The judge uses the same quota, so whoever empties it switches the judge off."""
    asked = []
    monkeypatch.setattr(runs, "_extractor", lambda: lambda text: asked.append(text) or 1 / 0)
    for _ in range(runs.INTAKE_LIMIT + 15):
        r = gw.agent.post("/intake", json={"text": "buy two chairs"})
        assert r.status_code == 200 and r.json()["questions"]
    assert len(asked) == runs.INTAKE_LIMIT


# --- a demo is a switch of its own ---------------------------------------------


def test_a_demo_token_by_itself_opens_nothing(gw, monkeypatch):
    """It reads like one more lock. It used to be what opened the trail, the
    queue and the button that spends to everybody."""
    monkeypatch.setattr(running, "DEMO_TOKEN", "one more lock")
    gw.agent.headers["X-Demo-Token"] = "one more lock"
    for path in ("/audit", "/approvals", "/counterparties"):
        assert gw.agent.get(path).status_code == 401, path
    assert gw.agent.post("/runs", json=RUN).status_code == 401


def test_a_public_demo_without_its_token_does_not_start():
    with pytest.raises(ValueError, match="POCKETCHANGE_DEMO_TOKEN"):
        running.demo_settings({"POCKETCHANGE_PUBLIC_DEMO": "1"})
    assert running.demo_settings({}) == ("", False)
    assert running.demo_settings({"POCKETCHANGE_DEMO_TOKEN": "t"}) == ("t", False)
    assert running.demo_settings({"POCKETCHANGE_DEMO_TOKEN": "t",
                                  "POCKETCHANGE_PUBLIC_DEMO": "1"}) == ("t", True)


# --- whose page is this --------------------------------------------------------


@pytest.mark.parametrize("host,status", [
    ("localhost:8080", 200), ("127.0.0.1:8080", 200), ("[::1]:8080", 200),
    ("rebound.example", 421), ("localhost.evil.example", 421), ("", 421),
])
def test_on_this_machine_only_its_own_names_are_answered(gw, monkeypatch, host, status):
    """A page elsewhere can have its name point here, and is then the same origin
    as the console to the browser."""
    monkeypatch.setenv("POCKETCHANGE_HOSTS", "localhost,127.0.0.1,[::1]")
    client = TestClient(gateway.app, headers={"Host": host})
    assert client.get("/status").status_code == status


def test_without_a_list_every_name_is_answered(gw):
    assert TestClient(gateway.app, headers={"Host": "pay.example"}).get("/status").status_code == 200
