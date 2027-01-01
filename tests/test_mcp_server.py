"""What an agent sees when it is given pocket change over MCP."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("mcp", reason="the mcp extra is not installed")

from mcp import Client  # noqa: E402

from pocketchange import gateway, mcp_server  # noqa: E402
from pocketchange.client import Purse  # noqa: E402
from pocketchange.monitor import Verdict  # noqa: E402
from tests.attacks.conftest import Gateway  # noqa: E402

PAPER = {"amount_rupees": "450", "to": "Apex Traders", "items": {"A4 paper": 3}, "why": "the studio"}


@pytest.fixture
def gw():
    return Gateway()


@pytest.fixture
def raw(gw):
    return gw.mandate(budget=100_000)["token"]


def ask(raw, *calls):
    """Each call's (is it an error, what the model reads)."""
    purse = Purse("http://gateway", raw, http=TestClient(
        gateway.app, base_url="http://gateway", raise_server_exceptions=False))

    async def talk():
        async with Client(mcp_server.build(purse)) as client:
            answers = [await client.call_tool(name, arguments) for name, arguments in calls]
            return [(bool(a.is_error), a.content[0].text) for a in answers], await client.list_tools()
    return asyncio.run(talk())


def test_it_offers_two_tools_and_says_which_one_spends(raw):
    _, listed = ask(raw)
    tools = {t.name: t for t in listed.tools}
    assert set(tools) == {"pay", "what_is_left"}
    assert tools["what_is_left"].annotations.read_only_hint is True
    assert tools["pay"].annotations.read_only_hint is False
    assert tools["pay"].annotations.destructive_hint is True


def test_paying_and_asking_what_is_left(gw, raw):
    (paid, again, left), _ = ask(raw, ("pay", PAPER), ("pay", PAPER), ("what_is_left", {}))
    assert paid == (False, f"Paid. Order {gw.state.rail.orders[0].id}. ₹550.00 is left.")
    assert again[1].startswith("This was already paid") and len(gw.state.rail.orders) == 1
    assert left == (False, "₹550.00 is left.")


@pytest.mark.parametrize("amount,paise", [("450", 45_000), ("450.5", 45_050), ("0.05", 5)])
def test_rupees_are_exact(gw, raw, amount, paise):
    ask(raw, ("pay", {**PAPER, "amount_rupees": amount}))
    assert gw.state.rail.orders[0].amount_paise == paise


@pytest.mark.parametrize("change", [
    {"amount_rupees": "-5"}, {"amount_rupees": "1e6"}, {"amount_rupees": "4.505"},
    {"amount_rupees": "ten"}, {"items": {}}, {"to": ""}, {"why": ""}])
def test_what_makes_no_sense_never_reaches_the_gateway(gw, raw, change):
    before = len(gw.state.audit)
    (answer,), _ = ask(raw, ("pay", {**PAPER, **change}))
    assert answer[0] is True and len(gw.state.audit) == before


def test_a_refusal_is_an_error_the_model_can_read(gw, raw):
    (answer,), _ = ask(raw, ("pay", {**PAPER, "amount_rupees": "5000"}))
    assert answer[0] is True and "over this token's budget" in answer[1]
    assert gw.state.rail.orders == []


def test_waiting_is_not_an_error_and_says_to_leave_it_alone(gw, raw):
    gw.monitor(Verdict.ESCALATE, "an odd amount")
    (answer,), _ = ask(raw, ("pay", PAPER))
    assert answer[0] is False and "waiting for a person" in answer[1]
    assert "Do not send it again" in answer[1]


def test_the_model_never_sees_the_token(gw, raw):
    gw.operator.post("/freeze", json={"reason": "stop"})
    answers, listed = ask(raw, ("pay", PAPER), ("what_is_left", {}))
    assert raw[:30] not in str(answers) + str(listed)


def test_it_does_not_start_without_a_token(monkeypatch, tmp_path):
    for name in ("POCKETCHANGE_TOKEN", "POCKETCHANGE_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit, match="pocketchange sign"):
        mcp_server.purse_from_env()
    (tmp_path / "token").write_text("abc\n")
    monkeypatch.setenv("POCKETCHANGE_TOKEN_FILE", str(tmp_path / "token"))
    monkeypatch.setenv("POCKETCHANGE_URL", "https://pay.example")
    made = mcp_server.purse_from_env()
    assert (made.token, made.url, made.key) == ("abc", "https://pay.example", None)
