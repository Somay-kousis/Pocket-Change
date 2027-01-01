"""How long a payment takes here, measured rather than assumed.

Two figures, because one would hide the finding. The rules are checked on every
payment and take about a millisecond, with the ledger in memory. A judge is a model
call, which takes seconds, and can be switched off without losing one of the rules.

No model is asked here. A stand-in answers at once, so the second figure is what this
gateway adds around a judge - gathering the facts and putting the question - and not how
long a model thinks. Nothing is bought either: the payment rail is a stand-in
too, whatever keys are in the environment.

Run:  python -m eval.latency
"""

from __future__ import annotations

import statistics
from time import perf_counter

from fastapi.testclient import TestClient

from pocketchange import running
from pocketchange import gateway
from pocketchange.monitor import ScriptedMonitor, Verdict
from pocketchange.policy import RUPEE
from pocketchange.razorpay_client import FakeRail

ROUNDS = 50


def measure() -> dict:
    running.state = running.State()
    # Pinned, not inherited. State() takes the live rail when there are keys, and this
    # makes fifty orders.
    running.state.rail = FakeRail()
    running.state.monitor = ScriptedMonitor(Verdict.ALLOW, "a stand-in that answers at once")

    client = TestClient(gateway.app, headers=running.local_operator_headers())
    mandate = client.post("/mandates", json={
        "budget_paise": 100_000 * RUPEE, "purpose": "latency measurement",
        "ttl_seconds": 3600,
    }).json()

    wall, rules, judging = [], [], []
    for n in range(ROUNDS):
        started = perf_counter()
        r = client.post("/pay", headers={"X-AIP-Token": mandate["token"]}, json={
            "amount_paise": 100 * RUPEE, "cart": {"LAP-STD-1": n + 1},
            "context": "measuring the check order",
        })
        wall.append((perf_counter() - started) * 1000)
        r.raise_for_status()             # a refusal is quick, and not what this is about
        detail = [e for e in client.get("/audit").json()["entries"]
                  if e["seq"] == r.json()["audit_seq"]][0]["detail"]
        rules.append(detail["enforcement_ms"])
        judging.append(detail["monitor_ms"])

    return {"rules": statistics.median(rules), "around_a_judge": statistics.median(judging),
            "whole_request": statistics.median(wall)}


def main() -> int:
    got = measure()
    print(f"""
  {ROUNDS} payments through every check, medians. Stand-ins for the rail and the judge.

    the rules             {got['rules']:>8.3f} ms   signatures, scope, budget, replay, the hold
    around a judge        {got['around_a_judge']:>8.3f} ms   our own work, not a model's own time
    the whole request     {got['whole_request']:>8.3f} ms   with HTTP, the order and the audit

  A real judge is a model call and adds seconds to the second line. That buys the one
  check rules cannot express, and it can be switched off.

  For comparison, AIP reports 0.049 ms to verify a token (Rust, a plain JWT, the token
  and nothing else) and +2.35 ms end to end. Our first line covers a ledger and a hold
  as well, so it is not the same measurement and should not be quoted as one.
""")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
