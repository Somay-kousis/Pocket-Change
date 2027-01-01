"""The landing page reads what the system is, instead of being told.

Its headline numbers were typed into the HTML and went three releases stale: 258
tests against 372, 9 of 12 SoK vectors against 10, and an enforcement figure that
only ever held for the in-memory ledger while the console beside it showed
something twenty times larger. Each drifted because a person had to remember.
"""

import pathlib
import re
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from tests._operator import OPERATOR_HEADERS

from pocketchange import running
from pocketchange import funnel, gateway
from pocketchange.audit import Decision
from pocketchange.monitor import Verdict

ROOT = pathlib.Path(__file__).resolve().parent.parent
INDEX = ROOT / "frontend" / "index.html"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("RAZORPAY_KEY_ID", raising=False)
    running.state = running.State()
    return TestClient(gateway.app, headers=OPERATOR_HEADERS)


def test_facts_derives_the_bound_count_rather_than_stating_it():
    """Adding a bound to funnel.Bounds must change the front page without
    anyone editing the front page."""
    from fastapi.testclient import TestClient as TC

    body = TC(gateway.app).get("/facts").json()
    assert body["bounds"] == len(funnel.Bounds.__dataclass_fields__) + 2


def test_facts_reports_the_real_sok_coverage(client):
    """One number could only say "defended", so a gap had nowhere to go."""
    from eval.vectors import VECTORS, counts

    sok = client.get("/facts").json()["sok"]
    assert sok == {"defended": counts()["defended"], "partly": counts()["partly"],
                   "open": counts()["open"], "not_applicable": counts()["not applicable"],
                   "total": len(VECTORS)}


def test_facts_lists_every_verdict_that_exists(client):
    """`defer` was in this enum and unhandled for most of the project's life.
    If a fourth is ever added, the page should say so on its own."""
    assert client.get("/facts").json()["verdicts"] == [v.value for v in Verdict]


def test_facts_says_which_rail_is_actually_in_use(client):
    assert client.get("/facts").json()["rail"] == "fake"      # no keys in tests


def test_facts_survives_a_broken_store(client, monkeypatch):
    """The front page must not fail to render because a counter is unavailable."""
    class Broken:
        def all(self):
            raise RuntimeError("firestore unreachable")

    monkeypatch.setattr(running.state, "counterparties", Broken())
    body = client.get("/facts").json()
    assert body["bounds"] and "counterparties" not in body["live"]


@pytest.mark.parametrize("decision,name", [(Decision.ESCALATED, "held"), (Decision.DENIED, "refused")])
def test_a_run_is_not_counted_next_to_its_own_payments(client, decision, name):
    """Two payments waiting for a person were shown as three."""
    for tool in ("pay", "pay", "run"):
        running.state.audit.append(mandate_id="m", actor="a", tool=tool, decision=decision, reason="x")
    assert client.get("/facts").json()["live"][name] == 2


# --- the one number that cannot be derived ---------------------------------


def test_the_landing_page_does_not_claim_more_tests_than_there_are():
    """`tests offline` is a fact about this repository, not about the running
    system, so /facts cannot supply it.

    It is a floor. As an exact number it was wrong after every new test, and the
    check for it failed whenever somebody ran a part of the suite. Collected by
    itself for the same reason.
    """
    claimed = re.search(r'id="stat-tests">([\d,]+)\+?<', INDEX.read_text())
    assert claimed, "the landing page no longer states a test count"
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=ROOT, capture_output=True, text=True, check=True).stdout
    there_are = sum("::" in line for line in collected.splitlines())
    assert 0 < int(claimed[1].replace(",", "")) <= there_are


# --- the console must ask for a path the deployment actually answers --------

GATEWAY_JS = ROOT / "frontend" / "gateway.js"


def test_the_console_health_check_avoids_the_edge_intercepted_path():
    """Google's edge answers /healthz with its own 404 before the request
    reaches the container, so a console that polls it concludes there is no
    gateway and shows "No gateway at " on a service that is perfectly healthy.

    That is exactly what shipped: the backend grew /status as the alias, the
    console was never moved across, and the deployed page told every visitor
    the system was down. Both routes share one handler, so /status is correct
    locally too and there is no reason to name the other one here.
    """
    source = GATEWAY_JS.read_text()
    health = re.search(r"export const health\s*=\s*\(\)\s*=>\s*json\('([^']+)'\)",
                       source)
    assert health, "frontend/gateway.js no longer exports a health check"
    assert health.group(1) == "/status", (
        f"the console polls {health.group(1)}; Cloud Run's edge intercepts "
        "/healthz, so the health check must use /status."
    )
