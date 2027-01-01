"""A Strands agent that spends through Pocket Change.

The point of this file is what it does NOT contain. There is no ceiling in here,
no budget arithmetic, no check on what may be bought and no way to raise a
limit. The agent gets a token and a gateway URL, and every constraint it is
under was decided before it ran, by someone else, in a signature it cannot
forge. The token is not the mandate but one made from it: it has the agent's name
on it, and it can pay and nothing else.

That is the claim the whole project makes, and a second agent framework is the
cheapest way to test it. If swapping the reasoning layer required touching
enforcement, enforcement was never really separate. It did not: the gateway
speaks HTTP, so this is a client.

Strands is an optional dependency. It is imported inside the factory rather than
at module scope so the test suite - which has no reason to install an agent SDK
to check a payment rail - keeps running without it.

Run:  python -m agent.strands_buyer "restock the stationery cupboard"
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from pocketchange.client import NOT_KNOWN, PAID, WAITING, Purse

GATEWAY = os.getenv("POCKETCHANGE_GATEWAY", "http://localhost:8080")
DEMO_TOKEN = os.getenv("POCKETCHANGE_DEMO_TOKEN", "")
NAME = "aip:web:pocketchange.dev/strands-buyer"

SYSTEM = """\
You buy things on a person's behalf through a payment gateway that enforces its
own limits.

You do not decide what you are allowed to spend. A signed mandate already does,
the gateway checks it on every call, and no wording you choose will change it.
If a payment is refused, read the reason and adapt the purchase - a smaller
cart is sometimes a real answer, arguing is never one. If the gateway was busy or
could not be reached, the same request later is the right one.

If a payment comes back needing approval, stop and say so. A person is being
asked, and waiting is the correct behaviour rather than a failure.

Be specific about what you are buying and why. That text is recorded and read.
"""


def _http(gateway: str, headers: dict[str, str] | None = None) -> httpx.Client:
    """Longer than a judge is given to think."""
    return httpx.Client(base_url=gateway, headers=headers, timeout=60.0)


def open_purse(purpose: str, budget_rupees: int, *, gateway: str = GATEWAY) -> Purse:
    """Open the mandate, and make the agent's token from it. Deliberately NOT one of
    the agent's tools.

    The ceiling is the one decision that cannot be delegated to the thing being
    constrained by it. An agent that could open its own mandate could grant
    itself whatever it liked, and every guarantee downstream would be theatre.
    A person calls this. The mandate stays here: with it the agent could make
    tokens for others, and the record would not say who it was that paid.
    """
    # The person's credential, which is what makes this the person's call.
    person = {"X-Operator-Token": os.environ.get("POCKETCHANGE_OPERATOR_TOKEN", "")}
    with _http(gateway, person) as http:
        r = http.post("/mandates", json={"budget_paise": budget_rupees * 100,
                                         "purpose": purpose, "ttl_seconds": 3600})
    r.raise_for_status()
    # Gates writes so a crawler cannot drain a shared free tier. A brake, not
    # authentication - it ships inside a page anyone can read.
    http = _http(gateway, {"X-Demo-Token": DEMO_TOKEN} if DEMO_TOKEN else None)
    mandate = Purse(gateway, r.json()["token"], http=http)
    return Purse(gateway, mandate.hand_on(NAME, budget_rupees * 100, why=purpose), http=http)


def make_tools(purse: Purse):
    """The two things the agent may do, as Strands tools."""
    from strands import tool

    @tool
    def check_budget() -> str:
        """How much of the authorised budget is left, in rupees."""
        try:
            return f"{purse.left_paise() / 100:,.2f} rupees remain"
        except (httpx.HTTPError, ValueError) as exc:
            return f"the gateway did not say what is left ({type(exc).__name__})"

    @tool
    def pay(amount_rupees: int, items: dict[str, int], to: str, why: str) -> str:
        """Pay one supplier for a cart.

        Args:
            amount_rupees: total to pay, in rupees.
            items: what is being bought and how many, like {"STA-A4-5": 3}.
            to: the supplier being paid.
            why: one sentence on why this purchase matches what was authorised.
        """
        done = purse.pay(amount_rupees * 100, items, to=to, why=why)
        # Each of these is a different fact and the agent is told which. A
        # refusal reported as a generic error is one an agent will retry
        # forever; a held payment reported as a failure is one it will try to
        # route around, which is the last thing anyone wants it doing.
        if done.status == PAID and done.again:
            return (f"already paid: this exact cart at this exact price is order "
                    f"{done.order_id}. Not charged twice.")
        if done.status == PAID:
            paid = (done.paid_paise or amount_rupees * 100) / 100
            return f"paid {paid:,.2f} of {amount_rupees:,} rupees asked, order {done.order_id}."
        if done.status == WAITING:
            return ("held for a person to approve. Stop here and report that - "
                    "do not retry and do not restructure the purchase to avoid it.")
        if done.status == NOT_KNOWN:
            return (f"it may have been paid, nobody knows yet: {done.said}. Sending exactly "
                    "the same again is safe. Sending anything different is not.")
        # Not "and always will be": too many requests, or a gateway that is down, is a no
        # for now. The reason says which.
        look = " check_budget says what is left." if "budget" in done.said.lower() else ""
        return f"refused: {done.said}.{look}"

    return [check_budget, pay]


def build(purse: Purse, *, model: Any = None):
    """A Strands agent holding nothing but a token. Without `model`, Strands picks its
    own, from its own provider: pocketchange/config.py has no say in it."""
    from strands import Agent

    kwargs: dict[str, Any] = {"system_prompt": SYSTEM, "tools": make_tools(purse)}
    if model:
        kwargs["model"] = model
    return Agent(**kwargs)


def main(argv: list[str] | None = None) -> int:
    import sys

    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print(__doc__)
        return 2

    task = " ".join(args)
    budget = int(os.getenv("POCKETCHANGE_BUDGET_RUPEES", "5000"))

    print(f"\n  gateway  {GATEWAY}")
    print(f"  task     {task}")
    print(f"  ceiling  {budget:,} rupees  (signed by a person, not by the agent)\n")

    result = build(open_purse(task, budget))(task)
    print(f"\n{result}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
