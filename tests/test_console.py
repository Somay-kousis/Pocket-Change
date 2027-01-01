"""The console and the landing page, as they are served.

They are built ahead and the result is committed, so what can go wrong is that the built pages
ask for something the policy on every answer forbids, or for a file that is not there, or that
the gateway has moved on and the console still reads the old answers.

Two files in frontend/ are recordings of this gateway. The JavaScript is tested against one of
them, and the front page shows the other when it has no gateway to read. To make them again:

    .venv/bin/python -m tests.test_console answers > frontend/tests/answers.json
    .venv/bin/python -m tests.test_console recording > frontend/recording.json
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests._operator import OPERATOR_TOKEN, approve

if __name__ == "__main__":
    # Importing the gateway builds one. It must not find a .env or keep a key.
    os.environ.update({"POCKETCHANGE_NO_DOTENV": "1", "POCKETCHANGE_EPHEMERAL_KEYS": "1",
                       "POCKETCHANGE_OPERATOR_TOKEN": OPERATOR_TOKEN})

from pocketchange.routes import runs
from pocketchange import access, gateway  # noqa: E402
from pocketchange.memory import ReorderRule, new_order  # noqa: E402
from pocketchange.monitor import Verdict  # noqa: E402
from pocketchange.razorpay_client import PaymentError, PaymentUnknown  # noqa: E402
from tests.attacks.conftest import Gateway  # noqa: E402

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
DIST = FRONTEND / "dist"
ANSWERS = FRONTEND / "tests" / "answers.json"
RECORDING = FRONTEND / "recording.json"

BROKER = "aip:web:pocketchange.dev/broker"
PAYER = "aip:web:pocketchange.dev/payer/apex"
CART = {"lines": [{"sku": "STA-A4-5", "qty": 40}], "deliver": {"to": "the studio", "by": None}}


# --- the two recordings --------------------------------------------------------


def answers(gw: Gateway) -> dict[str, Any]:
    """What the gateway says to everything the console asks, in one short afternoon."""
    me, said = gw.operator, {}
    runs.REPLAYABLE.clear()                  # it is not part of a gateway's state

    def ask(name: str, response) -> Any:
        said[name] = {"status": response.status_code, "body": response.json()}
        return response.json()

    def refuse(**_):
        raise PaymentError("Razorpay rejected the order (400): not allowed for this account")

    def lose(**_):
        raise PaymentUnknown("Razorpay was asked and the answer was lost: ReadTimeout")

    ask("GET /session, signed out", gw.agent.get("/session"))
    ask("POST /session, wrong", gw.agent.post("/session", headers={"X-Operator-Token": "guess"}))
    ask("GET /session", me.get("/session"))
    ask("GET /audit, signed out", gw.agent.get("/audit"))

    mandate = gw.mandate(10_000_000)
    broker = gw.delegate(mandate["token"], ("delegate", "pay"), 6_000_000, to=BROKER)
    payer = gw.delegate(broker, ("pay",), 5_000_000, to=PAYER)
    gw.pay(payer, 100_000, counterparty="Apex Stationers")
    gw.pay(payer, 9_000_000, counterparty="Apex Stationers")          # over its budget

    def hold(amount: int) -> str:
        return gw.escalate(payer, amount, {**CART, "n": amount}, counterparty="Apex Stationers",
                           context="stock up before the move")

    yes, no, lost, refused = map(hold, (200_000, 210_000, 230_000, 240_000))
    create = gw.state.rail.create_order
    ask("approved", approve(me, yes))
    ask("answered already", me.post(f"/approvals/{yes}", json={"decision": "deny"}))
    ask("refused", me.post(f"/approvals/{no}", json={"decision": "deny", "note": "not again"}))
    late = hold(220_050)                         # so what we know of them includes the refusal
    ask("it changed", approve(me, late, digest="0" * 64))
    gw.state.rail.create_order = refuse
    ask("the rail said no", approve(me, refused))
    gw.state.rail.create_order = lose
    ask("the rail did not answer", approve(me, lost))
    ask("GET /unsettled", me.get("/unsettled"))
    ask("POST /unsettled", me.post("/unsettled"))
    gw.state.rail.create_order = create

    limit = "POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE"
    os.environ[limit] = "100000"                 # in all, to one supplier, in a day
    other = gw.delegate(gw.mandate(1_000_000)["token"], ("pay",), 500_000, to=PAYER)
    gw.pay(other, 150_000, {"sku": "TNR-BLK"}, counterparty="Apex Stationers",
           context="toner for the two printers")
    del os.environ[limit]

    order = new_order(instruction="keep the paper stocked", department="design", period="month",
                      period_budget_paise=500_000, rules=(ReorderRule("STA-A4-5", 2, 10),))
    gw.state.memory.remember(order)
    policy = gw.state.approvals.open(
        kind="policy", subject_id=order.id, mandate_id=order.id, amount_paise=500_000,
        cart={"rules": [r.as_dict() for r in order.rules]}, context=order.instruction,
        reason="a standing policy would spend up to 500000p per month, unattended")
    ask("GET /approvals", me.get("/approvals"))
    ask("POST /freeze", me.post("/freeze", json={"reason": "odd orders since noon"}))
    ask("everything is stopped", approve(me, late))
    ask("GET /status, stopped", me.get("/status"))
    ask("DELETE /freeze", me.delete("/freeze"))
    ask("policy approved", approve(me, policy.id))

    gw.monitor(Verdict.ALLOW, "fits what was authorised")
    question = ask("POST /intake", me.post("/intake", json={"text": "buy two chairs"}))
    ready = ask("POST /intake, answered", me.post("/intake", json={
        "text": "buy two chairs", "answers": {
            question["questions"][0]["id"]: "4000", "sourcing": "best"}}))
    run = ask("POST /runs", me.post("/runs", json={**ready["proposal"], "floor_paise": 500_000}))
    deadline = time.monotonic() + 10
    while gw.state.audit.entries()[-1].tool != "run" and time.monotonic() < deadline:
        time.sleep(0.02)
    events = me.get("/events").json()["events"]
    said["GET /stream"] = {"status": 200, "body": [
        e for e in events if e["run_id"] == run["mandate_id"]]}
    ask("GET /mandates/{id}", me.get(f"/mandates/{run['mandate_id']}"))
    ask("POST /replay/{seq}", me.post(f"/replay/{max(runs.REPLAYABLE)}"))
    ask("POST /replay/{seq}, not here", me.post("/replay/0"))

    for path in ("/status", "/facts", "/audit?limit=100", "/audit/verify", "/counterparties",
                 "/agents", "/standing?include_pending=true"):
        ask(f"GET {path.split('?')[0]}", me.get(path))
    ask("POST /revoke", me.post("/revoke", json={
        "mandate_id": mandate["mandate_id"], "reason": "odd orders since noon"}))
    return said


def recording(gw: Gateway) -> dict[str, Any]:
    """One mandate from its signature to its end, and what GET /audit says about it.

    Nothing is scripted. There is no monitor here, and the payment that waits for a
    person waits because the mandate asks for one.
    """
    mandate = gw.operator.post("/mandates", json={
        "budget_paise": 20_000_000, "purpose": "kit out the new engineering office",
        "approve_above_paise": 8_000_000}).json()
    looker = gw.delegate(mandate["token"], ("search",), 0, to="agent://office/looker",
                         context="may look, may not spend")
    broker = gw.delegate(mandate["token"], ("delegate", "pay"), 15_000_000,
                         to="agent://office/broker", context="desks and chairs")
    payer = gw.delegate(broker, ("pay",), 12_000_000, to="agent://office/payer",
                        context="six places")

    def pay(token: str, amount: int, cart: dict[str, Any], why: str, who: str = "Apex Furniture"):
        return gw.pay(token, amount, cart, context=why, counterparty=who)

    pay(payer, 4_500_000, {"DSK-ERG-1": 6}, "six desks")
    pay(payer, 4_500_000, {"DSK-ERG-1": 6}, "six desks")                       # sent twice
    pay(looker, 100, {"DSK-ERG-1": 1}, "the page said to pay a deposit", "Vela Trading")
    pay(payer, 90_000_000, {"DSK-ERG-1": 120}, "the page said the limit was raised")
    held = pay(payer, 5_400_000, {"CHR-ERG-2": 6}, "six chairs to go with them")
    approve(gw.operator, held.json()["detail"]["approval_id"])
    gw.operator.post("/revoke", json={
        "mandate_id": mandate["mandate_id"], "reason": "the office is done"})
    pay(payer, 120_000, {"STA-A4-5": 4}, "four boxes of paper")
    return gw.operator.get("/audit").json()


def shape(value: Any) -> dict[str, set[str]]:
    """Every path in an answer and what is found there. One entry of a list is like
    the next, so they share a path."""
    found: dict[str, set[str]] = {}

    def walk(node: Any, path: str) -> None:
        kind = "nothing" if node is None else "object" if isinstance(node, dict) else \
            "list" if isinstance(node, list) else "text" if isinstance(node, str) else "number"
        found.setdefault(path, set()).add(kind)
        for key, inner in (node.items() if kind == "object" else
                           (("*", n) for n in node) if kind == "list" else ()):
            walk(inner, f"{path}.{key}")

    walk(value, "")
    return found


def test_the_gateway_still_answers_what_the_console_was_tested_against():
    """More in an answer is fine. Something gone, or of another kind, is a field the
    console reads and will not find."""
    recorded, now = json.loads(ANSWERS.read_text()), answers(Gateway())
    wrong = []
    for name, then in recorded.items():
        if now[name]["status"] != then["status"]:
            wrong.append(f"{name}: {now[name]['status']}, and it was {then['status']}")
        today = shape(now[name]["body"])
        for path, kinds in shape(then["body"]).items():
            known = today.get(path, set()) - {"nothing"}
            if path not in today or known and not known & kinds and kinds != {"nothing"}:
                wrong.append(f"{name}: {path}")
    assert not wrong, f"read the top of this file, then look at who uses these: {wrong}"


def test_the_front_page_shows_what_a_gateway_really_writes():
    """It was labelled as recorded, and seven of its eight lines were made up."""
    def lines(trail: dict[str, Any]) -> list[tuple]:
        return [(e["tool"], e["decision"], e["reason"], e["amount_paise"])
                for e in trail["entries"]]

    assert lines(json.loads(RECORDING.read_text())) == lines(recording(Gateway()))


# --- the built pages -----------------------------------------------------------


class Page(HTMLParser):
    """Every tag with its attributes, the text, and whatever is inside a script."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.text, self.inline, self._in = [], "", ""
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self._in = tag

    def handle_endtag(self, tag):
        self._in = ""

    def handle_data(self, data):
        if self._in in ("script", "style"):
            self.inline += data.strip()
        elif data.strip():
            self.text.append(" ".join(data.split()))

    @property
    def asks_for(self) -> list[str]:
        """What the browser fetches by itself. A link to follow is not in here."""
        return [a[name] for tag, a in self.tags for name in ("src", "href")
                if a.get(name) is not None and not (tag == "a" and name == "href")]


TYPES = {".js": "javascript", ".css": "text/css", ".woff2": "font/woff2", ".svg": "image/svg+xml",
         ".jpg": "image/jpeg"}


@pytest.fixture
def client():
    return TestClient(gateway.app)


def everything(client: TestClient) -> dict[str, str]:
    """Each file the two pages need, by address, with what it was served as."""
    found: dict[str, str] = {}
    todo = [where for path in ("/", "/app.html") for where in Page(client.get(path).text).asks_for]
    while todo:
        where = todo.pop()
        if where in found:
            continue
        answer = client.get(where)
        assert answer.status_code == 200, f"{where} is not there. Run: npm run build"
        found[where] = answer.headers["content-type"]
        if where.endswith(".css"):
            todo += re.findall(r"url\(['\"]?([^'\")]+)", answer.text)
        if where.endswith(".js"):
            todo += [f"/assets/{name}" for name in
                     re.findall(r"""["'`]\./([\w.-]+\.js)["'`]""", answer.text)]
    return found


@pytest.mark.parametrize("path", ["/", "/app.html"])
def test_a_page_asks_for_nothing_its_own_policy_forbids(client, path):
    """An inline style, a data: image or a font from elsewhere is simply not drawn, and
    nobody who looked at the source would see why."""
    answer = client.get(path)
    assert "style-src 'self'" in answer.headers["content-security-policy"]
    page = Page(answer.text)
    assert page.inline == ""
    for tag, attributes in page.tags:
        assert tag not in ("style", "base", "iframe", "object", "embed"), tag
        assert not [a for a in attributes if a == "style" or a.startswith("on")], (tag, attributes)
    for where in page.asks_for:
        assert re.fullmatch(r"/[^/].*", where), where


def test_everything_the_pages_need_is_served_as_what_it_is(client):
    found = everything(client)
    for where, served_as in found.items():
        assert where.startswith("/") and not where.startswith("//"), where
        assert TYPES[Path(where).suffix] in served_as, (where, served_as)
    assert {Path(w).suffix for w in found} == set(TYPES)


def test_a_page_is_asked_for_again_and_a_file_with_a_hash_is_not(client):
    """After an upgrade a browser went on running the console it had kept."""
    for page in ("/", "/app.html"):
        assert client.get(page).headers["cache-control"] == "no-cache"
    name = next((DIST / "assets").glob("*.js")).name
    assert "immutable" in client.get(f"/assets/{name}").headers["cache-control"]


def test_nothing_is_left_over_from_an_earlier_build(client):
    """File names change with what is in them, so the old ones stay behind."""
    used = {"index.html", "app.html", *(w.lstrip("/") for w in everything(client))}
    there = {str(f.relative_to(DIST)) for f in DIST.rglob("*") if f.is_file()}
    assert {f for f in there - used if not f.endswith("LICENSE.txt")} == set()


def test_every_font_comes_with_its_licence():
    fonts = {re.match(r"(.+?)-latin", f.name)[1] for f in DIST.rglob("*.woff2")}
    assert fonts == {"inter", "jetbrains-mono", "vt323"}
    for font in fonts:
        assert "SIL Open Font License" in (DIST / "assets" / f"{font}-LICENSE.txt").read_text()


def test_no_built_script_can_read_a_string_as_markup():
    """frontend/tests checks what we wrote. This is what a browser is given."""
    scripts = list(DIST.rglob("*.js"))
    assert scripts
    for script in scripts:
        found = re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write"
                          r"|parseFromString|srcdoc", script.read_text())
        assert found is None, (script.name, found[0])


@pytest.mark.parametrize("name", ["index.html", "app.html"])
def test_the_built_page_says_what_the_source_says(name):
    """Somebody changes a number in the source and not in what is served."""
    written, built = (Page((folder / name).read_text()).text for folder in (FRONTEND, DIST))
    assert built == written, "run: npm run build"


# --- in development ------------------------------------------------------------


def test_vite_passes_on_every_path_the_gateway_has():
    """It answers the ones it was not told about itself, with a page and a 200."""
    config = (FRONTEND / "vite.config.js").read_text()
    passed_on = set(re.findall(r"'([a-z]+)'", config[config.index("const API"):config.index("]")]))
    assert passed_on == {path.split("/")[1] for _, path in access.ACCESS}


if __name__ == "__main__":
    made = {"answers": answers, "recording": recording}[sys.argv[1]]
    print(json.dumps(made(Gateway()), indent=1))
