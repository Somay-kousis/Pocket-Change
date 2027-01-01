"""What this process is running: its stores, its keys, and how it was told to behave.

`state` is replaced as a whole when a gateway starts again in the same process, as the
tests do. So it is always reached through this module, never imported from it.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Mapping

from . import (
    access, config, counterparties, identity, keys, memory as memory_bank, notify, providers,
)
from .approvals import ApprovalStore
from .audit import AuditKey, AuditLog
from .idempotency import ReplayStore
from .monitor import from_env as monitor_from_env, judges as monitor_judges
from .razorpay_client import from_env
from .records import from_env as stores_from_env, put
from .registry import AgentCard, AgentRegistry
from .revocations import Revocations


# Payments at one time, and threads for all requests together. See _lifespan.
MAX_PAYING = 64


class Intents:
    """Mandate id -> what the human authorised, in their words.

    Kept so the monitor can compare an action against the original request, and
    so an investigation can still read it after a restart.
    """

    def __init__(self, records) -> None:
        self._records = records

    def __setitem__(self, mandate_id: str, purpose: str) -> None:
        put(self._records, "intents", mandate_id, {"purpose": purpose})

    def get(self, mandate_id: str, default: str = "unknown") -> str:
        row = self._records.get("intents", mandate_id)
        return row["purpose"] if row else default


class State:
    """Everything the gateway owns.

    The root key lives here and nowhere else. In a real deployment it would sit
    in a KMS and the principal would sign with a hardware-backed key. The agent
    never holds it either way.
    """

    def __init__(self) -> None:
        # Kept across restarts unless told otherwise, so that a restart is not a
        # silent revocation of every mandate. See keys.from_env.
        self.keys = keys.from_env()
        self.principal = identity.web(
            "pocketchange.dev", "principal", keypair=self.keys.signing
        )
        self.root_public_key = self.keys.signing.public_key
        # Memory, one local file, or Firestore. Everything below that has to
        # outlive this process sits on the same one. See records.from_env.
        stores = stores_from_env()
        self.ledger, self.records = stores.ledger, stores.records
        self.durable = stores.durable
        self.replays = ReplayStore(records=self.records)
        self.audit = AuditLog(
            self.records if stores.durable else None,
            AuditKey(keys.audit_seed(), os.environ.get("POCKETCHANGE_AUDIT_ORIGIN", "").strip()))
        self.audit.listener = notify.from_env(lambda: len(self.approvals.pending()))
        self.rail = from_env()
        self.monitor = monitor_from_env()
        self.intents = Intents(self.records)
        self.approvals = ApprovalStore(records=self.records)
        self.registry = _standard_fleet(self.records)
        # Who we have actually paid. A reputation that resets every deploy is
        # not one, so this is as durable as the ledger.
        self.counterparties = counterparties.Counterparties(self.records)
        self.memory = memory_bank.StandingOrders(self.records)
        self.revocations = Revocations(self.records)
        self.sessions = access.Sessions(self.records)
        self.strangers = access.Strangers()
        self.paying = threading.BoundedSemaphore(MAX_PAYING)


def _standard_fleet(records) -> AgentRegistry:
    """The agents a procurement department deploys, published and approved.

    Seeded rather than empty so the registry is a live control from the first
    request. Ephemeral sub-agents are not here on purpose - they are minted per
    purchase and bounded by attenuation, and pre-registering something that lives
    for ten minutes would be paperwork rather than governance.
    """
    registry = AgentRegistry(records)
    if len(registry):
        return registry                  # a restart; the operator's cards stand
    for card in (
        AgentCard(
            name="procurement-shopper", version="1.0.0", department="engineering",
            owner="platform-team", identity="aip:web:pocketchange.dev/shopper",
            capabilities=("search", "cart"), max_budget_paise=600_000 * 100,
            description="Reads supplier catalogues and proposes requisitions. Cannot spend.",
        ),
        AgentCard(
            name="procurement-broker", version="1.0.0", department="finance",
            owner="treasury", identity="aip:web:pocketchange.dev/broker",
            capabilities=("delegate", "pay"), max_budget_paise=600_000 * 100,
            description="Splits an approved requisition and mints one capped mandate per supplier.",
        ),
    ):
        registry.publish(card)
    return registry


# Read .env BEFORE the state is built. Everything that decides whether this
# gateway is live - the Razorpay rail, the Firestore ledger, the Gemini monitor -
# reads os.environ inside State(), and until now nothing loaded the file. The
# effect was quiet and total: a fully configured project still reported
# {"rail": "fake"} because the keys were on disk and never in the process.
CONFIGURED = config.load()
state = State()


# --- the demo gate -----------------------------------------------------------
#
# NOT authentication, and the difference matters enough to name. This is one
# shared secret that ships inside a public web page, so anyone determined has it.
# What it stops is the realistic failure for a hackathon demo: a crawler or a
# shared link finding POST /runs and draining a 15-request-per-minute free tier
# in the middle of judging.
#
# Opening the console to everybody is a second switch, and has to be said. The
# token alone used to do it, and a token reads like one more lock: somebody who
# set one on a private gateway would have published its trail, its queue and the
# button that spends. What a public demo shows, visitors can also write to, the
# supplier book included. Do not point one at books that matter.


def demo_settings(env: Mapping[str, str]) -> tuple[str, bool]:
    """(the demo token, whether this is a public demo)"""
    token = env.get("POCKETCHANGE_DEMO_TOKEN", "").strip()
    public = env.get("POCKETCHANGE_PUBLIC_DEMO", "").strip() == "1"
    if public and not token:
        raise ValueError("POCKETCHANGE_PUBLIC_DEMO=1 opens the console to everybody, so it "
                         "needs POCKETCHANGE_DEMO_TOKEN to slow them down")
    return token, public


DEMO_TOKEN, PUBLIC_DEMO = demo_settings(os.environ)


def local_operator_headers() -> dict[str, str]:
    """For in-process demos and evals that play the operator themselves.

    Uses the configured token, or sets a random one for this process only. Never
    reachable over HTTP: a script holding the gateway object already holds the
    root key, so this grants it nothing it did not have.
    """
    import secrets

    token = os.environ.get("POCKETCHANGE_OPERATOR_TOKEN", "").strip()
    if len(token) < access.MIN_CREDENTIAL_CHARS:
        token = secrets.token_urlsafe(24)
        os.environ["POCKETCHANGE_OPERATOR_TOKEN"] = token
    return {"X-Operator-Token": token}


# Two paths, one handler. Google's edge intercepts /healthz on Cloud Run and
# answers it with its own 404 before the request reaches the container - the
# giveaway is a response carrying neither `server: Google Frontend` nor a trace
# header, unlike every route that does arrive. /status is the one to use on a
# deployment; /healthz stays for local runs and anything expecting that name.
def have_model() -> bool:
    """Is there any model this process can actually reach?"""
    return providers.model_reachable()


def capabilities() -> dict[str, Any]:
    """What is actually live in this process, named plainly.

    Every layer here degrades quietly by design - no key means a deterministic
    decomposer, a monitor that cannot judge, no critic, and a fake rail - and
    each of those is the right failure. What was NOT right is that the console
    could not tell the difference, so a run with none of them looked like a run
    with all of them.

    A deployment that cannot say which of its layers are real is not a system
    anyone should trust with money, so this is a first-class endpoint rather
    than a debug aid.
    """
    model = have_model()
    live = not getattr(state.rail, "is_simulated", False)
    return {
        # The rail is the one that decides whether money is a simulation.
        "rail": "razorpay-test" if live else "fake",
        "payments_are_real": False,          # test mode, always. Never live keys.
        "model": model,
        "decomposer": "model" if model else "departmental",
        "monitor": "gemini" if monitor_judges(state.monitor) else "unconfigured",
        "critic": "gemini" if model else "unconfigured",
        "search": bool(os.environ.get("TAVILY_API_KEY")),
        # Whether anybody hears of it when a payment waits for a person.
        "notify": state.audit.listener is not None,
        # One sentence a console can print without having to reason about the
        # combination itself.
        "degraded": _degraded_because(model, live),
    }


def _degraded_because(model: bool, live_rail: bool) -> str | None:
    missing = []
    if not model:
        missing.append("no model is configured, so tasks split by a fixed "
                       "department list, nothing judges a payment, and no critic "
                       "reads a plan")
    elif not providers.doors("judge"):
        missing.append("only stand-in models are configured, and a payment they have no "
                       "objection to still counts as one nobody judged")
    if not live_rail:
        missing.append("no Razorpay test keys, so orders are simulated")
    elif not state.durable:
        missing.append("orders are real test orders, and what was spent is forgotten when "
                       "this stops: set POCKETCHANGE_STORE")
    return "; ".join(missing) + "." if missing else None
