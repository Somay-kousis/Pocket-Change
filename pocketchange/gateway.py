"""The policy enforcement point. Holds the only real payment credential.

Everything the agent wants to do passes through here, and the order the checks
run in *is* the specification. Cheap cryptography first, expensive state last, so
a forged token never reaches the database and a denied payment never reaches
Razorpay.

  1  extract   token from one of three protocol bindings
  2  authenticate  signature chain against the root key      -> Forged
  3  context    non-empty, because the monitor will need it
  4  authorise  expiry, depth, scope, per-token budget       -> Denied
  5  reserve    cumulative spend + idempotency, under a lock -> InsufficientBudget
  6  charge     Razorpay, the only place a credential is used
  7  settle     commit on success, release on failure
  8  record     audit entry either way

Every path is fail-closed: an exception anywhere denies, and every denial is
written to the audit trail with its reason. A log that only records successes
cannot show that an attack was stopped.
"""

from __future__ import annotations

import base64
import contextvars
import json
import logging
import math
import os
import threading
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from importlib.util import find_spec
from pathlib import Path
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Annotated, Any, Callable, Literal, Mapping

from anyio import to_thread
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.requests import Request as _Request
from pydantic import (
    BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator, model_validator)

from . import access, config, counterparties, events, funnel as funnels, holder, identity, intake
from . import keys
from . import notify
from . import providers
from . import token
from . import memory as memory_bank
from . import settlement
from .approvals import AlreadyResolved, ApprovalStore, PendingApproval, UnknownApproval
from .audit import AuditKey, AuditLog, AuditTampered, AuditUnavailable, Decision
from .idempotency import MAX_MANDATE_LIFETIME, ReplayStore, canonical, derive_key, for_payee
from .ledger import (
    HELD, AlreadySettled, InFlight, InsufficientBudget, LedgerError, LedgerState,
    LedgerUnavailable, Reservation, UnknownMandate, UnknownReservation)
from .monitor import Judgement, Situation, Verdict
from .monitor import from_env as monitor_from_env
from .monitor import judges as monitor_judges
from .policy import MANDATE_TOOLS, MAX_PAYEES, Grant, Operation, payee_list
from .registry import AgentCard, AgentRegistry, ExceedsCard, RegistryError, UnknownAgent
from .razorpay_client import from_env
from .records import RecordExists, StoreUnavailable, create, delete, put
from .revocations import EVERYTHING, Revocations, Withdrawal
from .records import from_env as stores_from_env

log = logging.getLogger("pocketchange")

# How often the gateway goes through its own unfinished business.
SWEEP_SECONDS = 30.0
# Payments at one time, and threads for all requests together. See _lifespan.
MAX_PAYING = 64
THREADS = 100


@asynccontextmanager
async def _lifespan(_: FastAPI):
    """Finish what the last process started, then keep doing so.

    A hold left by a crash, an approval nobody answered and a payment whose
    answer was lost all keep budget locked until something looks at them. That
    used to happen only when a person opened the approvals page.
    """
    # Payments wait on a model and on the rail, and each one holds a thread while
    # it does. There have to be threads left for whoever wants to stop them.
    to_thread.current_default_thread_limiter().total_tokens = THREADS
    stop = threading.Event()

    def sweep() -> None:
        while True:
            try:
                _sweep_expired()
                settlement.recover(state)
                state.replays.purge()
                state.sessions.purge()
                state.revocations.purge()
                state.approvals.purge()
                _forget_old_signatures()
            except Exception:  # noqa: BLE001 - the next round tries again
                log.exception("the sweep did not finish")
            if stop.wait(SWEEP_SECONDS):
                return

    threading.Thread(target=sweep, daemon=True, name="sweep").start()
    yield
    stop.set()


async def _admit(request: Request) -> None:
    """Run before every route. Closed unless access.ACCESS says otherwise.

    HOLDER and OPERATOR routes check their own credential, because what they
    write down about a refusal depends on what was asked for.
    """
    route = request.scope.get("route")
    who = access.ACCESS.get((request.method, getattr(route, "path", "")))
    if who in (access.OPEN, access.HOLDER, access.OPERATOR):
        return
    _for_the_console(request)


def _for_the_console(request: Request) -> None:
    """The operator's, or everyone's on a public demo. See demo_settings."""
    if not (PUBLIC_DEMO and DEMO_TOKEN):
        require_operator(request, tool="console", context=f"{request.method} {request.url.path}")


app = FastAPI(
    title="Pocket Change",
    description="Bounded, revocable spending authority for AI agents.",
    version="0.1.0",
    lifespan=_lifespan,
    dependencies=[Depends(_admit)],
    # The interactive docs load their script from a public CDN, onto the origin
    # an operator signs in to. /openapi.json is still there.
    docs_url=None, redoc_url=None,
)

# The biggest body any route here legitimately takes is a few kilobytes. The
# per-field limits below are the real bounds; this one stops a 2 MB body before
# anything parses it.
MAX_BODY_BYTES = 64 * 1024

# No CORS. The console is served by this gateway, and in development Vite passes
# its calls through, so no other origin has a reason to read an answer.
app.add_middleware(access.DemoGate, token=lambda: DEMO_TOKEN)
app.add_middleware(access.BodyLimit, max_bytes=MAX_BODY_BYTES)
app.add_middleware(access.OwnHosts)
app.add_middleware(access.SafeHeaders)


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
        self.audit.listener = notify.from_env()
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

# Whether the semantic monitor runs for THIS call. A context variable rather
# than a request field on purpose: a field would let any external caller turn the
# monitor off, which is the one control an untrusted agent must never hold. Only
# _pay_internal sets it, only for the thread driving that run, and an HTTP
# request that arrives from outside never touches it - so the default is always
# "monitor runs".
# The verdict recorded when judgement was deliberately skipped. Not an "allow"
# the monitor issued - the audit entry says monitor_ran: false beside it.
_ALLOW_UNJUDGED = Judgement(Verdict.ALLOW, "monitor not run for this payment", 0.0)

# And the one recorded when there was no monitor to run. Separate wording,
# because "you turned it off" and "there was never anything there" are different
# facts about a payment, and a reader of the trail is entitled to both.
_ALLOW_UNCONFIGURED = Judgement(
    Verdict.ALLOW, "no monitor configured - nothing judged this payment", 0.0)


# How long a run may go without finishing before the console is told it has
# stalled. Generous: a wide tree with a live model and a live rail legitimately
# takes a while. This is a liveness signal, not a timeout on the work.
RUN_DEADLINE_SECONDS = 180.0

MONITOR_ON = contextvars.ContextVar("pocketchange_monitor_on", default=True)

# audit seq -> (the leaf that paid, what it produced). Server-side only: these
# hold live tokens and keys, which is precisely why they never travel to a browser.
_REPLAYABLE: dict[int, tuple["_Leaf", dict[str, Any]]] = {}
MAX_REPLAYABLE = 256

state = State()


# --- entry points ----------------------------------------------------------


def _shows_a_token(request: Request) -> bool:
    """One of ours. A proxy with a login in front adds an Authorization of its own."""
    other = request.headers.get("authorization", "")
    return bool(request.headers.get("x-aip-token", "").strip()
                or other.startswith("AIP ") and other[4:].strip())


def bearer_token(request: Request) -> str:
    """Pull the token from whichever binding the caller used.

    AIP defines three, and they all land here so the checks below never learn
    which transport a request arrived on:

      MCP    X-AIP-Token: <token>
      HTTP   Authorization: AIP <token>
      A2A    aip_token in task metadata (request body)

    Headers are read off the request rather than declared as FastAPI Header
    parameters, because this is called directly from the handler rather than
    through Depends - declared parameters would silently arrive as None.
    """
    found = None
    mcp = request.headers.get("x-aip-token")
    if mcp and mcp.strip():
        found = mcp.strip()

    authorization = request.headers.get("authorization")
    if found is None and authorization and authorization.startswith("AIP "):
        candidate = authorization[4:].strip()
        if candidate:
            found = candidate

    a2a = getattr(request.state, "a2a_token", None)
    if found is None and a2a:
        found = a2a

    if found is None:
        raise _turn_away("no AIP token", 401, tool=request.url.path.strip("/"),
                         hint="use X-AIP-Token, Authorization: AIP, or aip_token")
    # A depth-8 chain is about 3KB. Anything far past that is not a token this
    # gateway minted, and parsing it is work an unauthenticated caller chose.
    if len(found) > MAX_TOKEN_CHARS:
        raise _turn_away(f"token longer than {MAX_TOKEN_CHARS} characters", 401,
                         tool=request.url.path.strip("/"))
    return found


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

# A sliding window, per process. Cloud Run may run several instances, so this is
# a brake rather than a guarantee - and a brake is what the free tier needs.
RUN_WINDOW_SECONDS = 600
RUN_LIMIT = 8
_recent_runs: list[float] = []
# A run asks a model a few times and a question once, so there can be more of them.
INTAKE_LIMIT = 40
_recent_questions: list[float] = []
_runs_lock = threading.Lock()
_policy_lock = threading.Lock()


@app.exception_handler(RequestValidationError)
async def refuse_malformed(request: Request, exc: RequestValidationError) -> Response:
    """422 without echoing the input back.

    FastAPI's default reply quotes every offending value. That turned a 2 MB
    context into a 2 MB response, and a lone surrogate into a 500, because the
    echo could not be encoded. The caller already knows what it sent.
    """
    errors = [
        {"loc": [str(part) for part in e.get("loc", ())],
         "msg": str(e.get("msg", "")), "type": str(e.get("type", ""))}
        for e in exc.errors()
    ]
    return Response(
        content=json.dumps({"detail": errors}, ensure_ascii=True),
        status_code=422, media_type="application/json",
    )


@app.exception_handler(StoreUnavailable)
@app.exception_handler(AuditUnavailable)
@app.exception_handler(LedgerUnavailable)
async def refuse_without_books(request: Request, exc: Exception) -> Response:
    """No books, no payment.

    A gateway that cannot write down what it does must not do it. Everything
    after the money has moved handles this itself, in settlement.py, so reaching
    here means nothing was charged.
    """
    return JSONResponse(status_code=503, content={"detail": {
        "denied": "the gateway cannot reach its own records, so it will not act",
        "cause": type(exc).__name__}})


# --- the operator credential --------------------------------------------------
#
# The one secret the agent never holds. Approving a held payment, minting a root
# mandate and publishing an agent card are all things a person does, and until
# now none of them asked who was asking: an agent could escalate a payment and
# approve it itself, or simply mint itself a fresh mandate with any budget.
#
# Read per request, not at import, so rotating it needs no restart. Unset means
# refused, never open: a gateway that forgot to configure its operator must not
# quietly let anyone be one.

OPERATOR_HEADER = "x-operator-token"


def _operators() -> dict[str, str]:
    """Everyone who may decide things here. Empty when nobody is configured."""
    return access.operators(os.environ.get("POCKETCHANGE_OPERATOR_TOKEN", "").strip(),
                            os.environ.get("POCKETCHANGE_OPERATORS", ""))


def _not_the_operator(request: Request) -> tuple[str, int] | None:
    """Why this caller is not an operator, or None if it is one.

    Who it is ends up in request.state.operator, read off the credential.
    """
    known = _operators()
    if not known:
        return ("no operator credential is configured on this gateway "
                f"(at least {access.MIN_CREDENTIAL_CHARS} characters)"), 503
    offered = (request.headers.get(OPERATOR_HEADER) or "").strip()
    if offered:
        request.state.operator = access.whose(offered, known)
        if request.state.operator:
            return None
        return "operator credential does not match", 401
    session = request.cookies.get(access.COOKIE)
    request.state.operator = state.sessions.holds(session, known) if session else None
    if request.state.operator:
        # A browser sends the cookie with any request to this origin, whoever
        # caused it. It cannot be made to add a header from another site.
        if request.method in access.SAFE_METHODS or request.headers.get("x-console") == "1":
            return None
        return "a signed-in console has to send X-Console with a change", 401
    return "operator credential required", 401


def _who_decided(request: Request, says: str) -> str:
    """The name to write down for a decision.

    A person with a credential of their own is named by it, whatever the request
    says. One shared credential cannot say who used it, so there the request's own
    word is all there is.
    """
    name = getattr(request.state, "operator", None)
    return says if name in (None, access.SHARED_OPERATOR) else name


def require_operator(request: Request, *, tool: str, mandate_id: str = "operator",
                     context: str = "") -> None:
    refusal = _not_the_operator(request)
    if refusal:
        reason, status = refusal
        raise _turn_away(reason, status, tool=tool, mandate_id=mandate_id, context=context,
                         hint="send X-Operator-Token, or sign in at the console")


def _turn_away(reason: str, status: int, *, tool: str, mandate_id: str = "unknown",
               context: str = "", amount_paise: int = 0,
               detail: dict[str, Any] | None = None, hint: str = "") -> HTTPException:
    """Refuse a caller nobody knows, without letting it write the record.

    See access.Strangers. What it sent is cut short, and past the first few a
    minute it is counted instead of kept.
    """
    written, missed = state.strangers.note()
    if missed:
        state.audit.append(
            mandate_id="unknown", actor="unknown", tool="gateway", decision=Decision.DENIED,
            reason=f"{missed} more requests without a valid credential were refused")
    if not written:
        return HTTPException(429, {
            "denied": "too many requests without a valid credential",
            "retry_after_seconds": 60}, headers={"Retry-After": "60"})
    entry = state.audit.append(
        mandate_id=mandate_id, actor="unknown", tool=tool, decision=Decision.DENIED,
        reason=reason[:300], context=context[:200], amount_paise=amount_paise,
        detail=detail or {})
    body = {"denied": reason, "audit_seq": entry.seq}
    return HTTPException(status, {**body, "hint": hint} if hint else body)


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


def rate_limit_runs() -> None:
    """Cap how often a run may be started, so quota survives being found.

    Tied to the demo gate rather than always on: the limit exists to protect one
    shared free tier on a public URL. Locally, and in the test suite, there is
    nothing to protect and a cap is only noise.
    """
    wait = _too_soon(_recent_runs, RUN_LIMIT)
    if wait:
        raise HTTPException(429, {
            "denied": f"{RUN_LIMIT} runs per {RUN_WINDOW_SECONDS // 60} minutes",
            "retry_after_seconds": wait,
            "why": "a shared free tier, and a demo that has to survive judging",
        })


def _too_soon(recent: list[float], limit: int) -> int:
    """Count one more in this window, or say how many seconds until there is room."""
    if not DEMO_TOKEN:
        return 0
    now = perf_counter()
    with _runs_lock:
        recent[:] = [t for t in recent if t > now - RUN_WINDOW_SECONDS]
        if len(recent) >= limit:
            return max(1, int(RUN_WINDOW_SECONDS - (now - recent[0])))
        recent.append(now)
    return 0


# --- request and response shapes -------------------------------------------


# --- bounds on everything a caller can send -----------------------------------
#
# Money is a strict integer here. Lax parsing turned `true` into one paisa and
# "100" into a hundred, and a value past i64 reached Biscuit and came back as a
# 500. The ceiling is far above any real mandate and far below i64.
MAX_PAISE = 1_000_000_000_000          # Rs 1,000 crore
MAX_CONTEXT_CHARS = 2_000
MAX_TOKEN_CHARS = 16_384
MAX_IDENTITY_CHARS = 200
MAX_TOOLS = 16
MAX_TOOL_CHARS = 32
MAX_CART_BYTES = 8_192
MAX_CART_DEPTH = 4

Paise = Annotated[StrictInt, Field(gt=0, le=MAX_PAISE)]
PaiseOrZero = Annotated[StrictInt, Field(ge=0, le=MAX_PAISE)]
Context = Annotated[str, Field(min_length=1, max_length=MAX_CONTEXT_CHARS)]
ToolName = Annotated[str, Field(min_length=1, max_length=MAX_TOOL_CHARS)]
TokenString = Annotated[str, Field(min_length=1, max_length=MAX_TOKEN_CHARS)]
PayeeName = Annotated[str, Field(min_length=1, max_length=MAX_IDENTITY_CHARS)]
PublicKeyHex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def _bounded_json(value: Any, *, what: str, max_bytes: int, max_depth: int) -> Any:
    """Small, shallow, finite. Raises ValueError for pydantic to report.

    A cart is fingerprinted, stored in the audit, sent to the monitor and to
    the rail's notes, so its size is paid for four times over.
    """
    def walk(node: Any, depth: int) -> None:
        if depth > max_depth:
            raise ValueError(f"{what} nested deeper than {max_depth}")
        if isinstance(node, float) and not math.isfinite(node):
            raise ValueError(f"{what} holds a non-finite number")
        if isinstance(node, dict):
            for item in node.values():
                walk(item, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

    walk(value, 1)
    try:
        # canonical() writes ASCII, so it accepts half a surrogate pair, and the
        # first answer that quotes the cart cannot.
        json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{what} is not valid unicode") from exc
    size = len(canonical(value))
    if size > max_bytes:
        raise ValueError(f"{what} is {size} bytes, limit {max_bytes}")
    return value


class MandateRequest(BaseModel):
    # Unknown fields are rejected, not ignored. A request carrying a field
    # this gateway does not understand is a protocol mismatch, and silently
    # dropping it is how a caller ends up believing a constraint applied.
    model_config = ConfigDict(extra="forbid")

    budget_paise: Paise = Field(description="Ceiling for everything under this mandate")
    # 8, not 5: a recursive funnel needs room to decompose. Biscuit was probed
    # to depth 10 - the token grows ~324 base64 chars per layer, ~3KB at depth 8,
    # and verified at every level. That is well inside an 8KB header limit.
    max_depth: StrictInt = Field(default=3, ge=1, le=8)
    # Tied to the replay window: a token that outlived it could be charged twice.
    ttl_seconds: StrictInt = Field(
        default=3600, gt=0, le=int(MAX_MANDATE_LIFETIME.total_seconds()))
    purpose: str = Field(min_length=1, max_length=1_000,
                         description="What the human is authorising")
    payees: list[PayeeName] | None = Field(
        default=None, min_length=1, max_length=MAX_PAYEES,
        description="The only parties that may be paid. Left out, anyone may be.")
    approve_above_paise: Paise | None = Field(
        default=None,
        description="Ask a person from this amount on, counted since the last one they approved.")
    holder: PublicKeyHex | None = Field(
        default=None, description="Make it out to this Ed25519 public key. Each use must then "
                                  "be signed by it, so a copy of the token is no use.")


class MandateResponse(BaseModel):
    mandate_id: str
    token: str
    budget_paise: int
    expires: datetime
    purpose: str


class DelegateRequest(BaseModel):
    # Unknown fields are rejected, not ignored. A request carrying a field
    # this gateway does not understand is a protocol mismatch, and silently
    # dropping it is how a caller ends up believing a constraint applied.
    model_config = ConfigDict(extra="forbid")

    token: TokenString
    tools: list[ToolName] = Field(min_length=1, max_length=MAX_TOOLS)
    budget_paise: PaiseOrZero
    context: Context = Field(description="Why this delegation is happening")
    to: str | None = Field(default=None, min_length=1, max_length=MAX_IDENTITY_CHARS)
    depth: StrictInt | None = Field(
        default=None, ge=0, le=64,
        description="Ignored; depth is derived from the token chain, not claimed.",
    )
    payees: list[PayeeName] | None = Field(
        default=None, min_length=1, max_length=MAX_PAYEES,
        description="The only parties the child may pay. It can drop some, never add one.")
    holder: PublicKeyHex | None = Field(
        default=None, description="Make the child out to this Ed25519 public key.")
    ttl_seconds: StrictInt | None = Field(
        default=None, gt=0, le=3600,
        description="Optional short life for the child, so an unused mandate expires.",
    )


class RevokeRequest(BaseModel):
    """One of the two: a token, or a mandate by its id."""

    model_config = ConfigDict(extra="forbid")

    token: TokenString | None = Field(
        default=None, description="Stop this one and everything made from it.")
    mandate_id: str | None = Field(default=None, min_length=1, max_length=256)
    reason: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def _exactly_one(self) -> "RevokeRequest":
        if (self.token is None) == (self.mandate_id is None):
            raise ValueError("name a token or a mandate_id, and only one of them")
        return self


class PayRequest(BaseModel):
    # Unknown fields are rejected, not ignored. A request carrying a field
    # this gateway does not understand is a protocol mismatch, and silently
    # dropping it is how a caller ends up believing a constraint applied.
    model_config = ConfigDict(extra="forbid")

    amount_paise: Paise
    cart: dict[str, Any] = Field(description="What is being bought; fingerprinted for replay")
    context: Context = Field(description="Why the agent believes it should pay")
    depth: StrictInt | None = Field(
        default=None, ge=0, le=64,
        description="Ignored; depth is derived from the token chain, not claimed.",
    )
    aip_token: TokenString | None = Field(default=None, description="A2A binding")
    # Reported by the buyer, so untrusted - but a signal worth keeping.
    # 0 means every parallel shopper produced an identical cart, which is the
    # monoculture failure D4 describes appearing inside our own system: same
    # model family, same catalogue, same answer. Unanimity is evidence, not
    # comfort. Recorded here so an independent observer can act on it later.
    divergence: StrictInt | None = Field(
        default=None, ge=0, le=64,
        description="How many distinct carts the parallel shoppers produced, minus one.",
    )
    # Who is being paid. Agent-supplied, so the NAME is untrusted - but what we
    # record against that name is ours, and a seller cannot inflate it.
    counterparty: str | None = Field(
        default=None, max_length=200,
        description="Identifier of the party being paid, e.g. a supplier id.",
    )
    # Agent-supplied, and safe to be, because of what it cannot do. Setting it
    # never settles anything: it routes a request that would otherwise be
    # replayed to a person, instead of handing back the original receipt. An
    # agent that sets it on every call earns itself a human reading every
    # payment, which is the opposite of an escape hatch.
    #
    # This is the distinction that matters. `derive_key` refuses a caller-chosen
    # idempotency KEY, because an agent could defeat replay protection by
    # picking a fresh one. A caller-chosen FLAG is fine so long as its only
    # reachable effect is to demand more authorisation than the default path,
    # never less.
    repurchase: bool = Field(
        default=False, strict=True,
        description="Ask a person to authorise buying this same cart again.",
    )

    @field_validator("cart")
    @classmethod
    def _cart_is_bounded(cls, cart: dict[str, Any]) -> dict[str, Any]:
        return _bounded_json(cart, what="cart", max_bytes=MAX_CART_BYTES,
                             max_depth=MAX_CART_DEPTH)


class PayResponse(BaseModel):
    order_id: str
    amount_paise: int
    # As the request named them. "" when it named nobody.
    payee: str = ""
    mandate_id: str
    # What the token that paid can still spend. None only when the money moved and
    # our own books could not be read at that moment. A made-up figure would be
    # worse than none.
    remaining_paise: int | None
    replayed: bool
    audit_seq: int | None
    # The signed head of the audit log, with this payment in it. Keep it: the log
    # can never again be shown without this payment and still match it.
    audit_head: str | None = None


# --- who is asking -------------------------------------------------------------


@dataclass(frozen=True)
class Caller:
    """Whoever sent this request, as far as its token can show."""

    bearer: Any
    chain: token.Chain
    # Digest of the request its key signed, once we have checked it is this one.
    asked: bytes | None = None

    @property
    def mandate_id(self) -> str:
        return self.chain.root.id

    @property
    def name(self) -> str:
        return self.chain.leaf.name

    @property
    def token_id(self) -> str:
        """Enough of the last block's id to find it again. It is not a secret."""
        return self.chain.leaf.id[:32]

    @property
    def key(self) -> str:
        """The key that was shown to hold this token, or "" if none was."""
        return self.chain.leaf.holder.hex()[:16] if self.chain.held_by_key else ""


# Refuses this caller: (reason, status, more detail) -> the exception to raise.
Deny = Callable[..., HTTPException]


def _identify(raw: str, *, tool: str, context: str, amount_paise: int = 0,
              detail: dict[str, Any] | None = None,
              asked: dict[str, Any] | None = None) -> tuple[Caller, Deny]:
    """Is this token ours, made of what we write, not withdrawn, and held by an
    agent still in service? Asked in that order, before anything is asked of it.

    `asked` is the request, for a route where the token is being used. Left out,
    the token is only being looked at, and no proof of who holds it is needed.

    While everything is stopped, a token can still be used to stop one thing more.

    Every route that takes a token comes through here, so a check added here is
    added to all of them. Returns the caller, and the one way to refuse it: with
    who it was, which token, and why, written down each time.
    """
    try:
        bearer = token.deserialize(raw, state.keys.verify_with)
    except token.Forged as exc:
        raise _turn_away("forged token", 401, tool=tool, context=context,
                         amount_paise=amount_paise,
                         detail={**(detail or {}), "why": str(exc)[:300]}) from exc

    ids = bearer.revocation_ids
    who, path = "unknown", []

    def deny(reason: str, status: int, extra: dict[str, Any] | None = None) -> HTTPException:
        # The supplier this request names is not touched. Every refusal here is
        # about the agent - a spent budget, a scope it never had - and holding
        # those against the supplier let any agent ruin a competitor by naming it
        # in payments it knew would fail.
        entry = state.audit.append(
            mandate_id=ids[0], actor=who, tool=tool, decision=Decision.DENIED, reason=reason,
            context=context, amount_paise=amount_paise,
            detail={**(detail or {}), "path": path, "token": ids[-1][:32], **(extra or {})})
        return HTTPException(status, {"denied": reason, "audit_seq": entry.seq},
                             headers={"Retry-After": "30"} if status == 503 else None)

    try:
        chain = token.read(bearer)
    except token.Denied as exc:
        raise deny(f"unreadable token: {exc.why}", 403) from exc
    who, path = chain.leaf.name, chain.path

    stopped = state.revocations.find(chain.ids)
    if stopped and not (stopped.id == EVERYTHING and tool == "revoke"):
        raise deny(*_because_stopped(stopped))
    for link in chain.links:
        # Every name in the chain, not only the newest. A block added offline
        # never came past /delegate, and a card withdrawn since then has to count
        # for what was granted before.
        try:
            state.registry.check_grant(link.name, link.tools or (), link.budget_paise)
        except ExceedsCard as exc:
            raise deny(str(exc), 403) from exc

    # The monitor will read it, and an empty one makes both audit and monitor
    # worthless.
    if not context.strip():
        raise deny("empty context", 400)
    digest = _check_signature(chain, tool, asked, deny) if asked is not None else None
    return Caller(bearer, chain, digest), deny


def _because_stopped(stopped: Withdrawal) -> tuple[str, int, dict[str, Any]]:
    """Why, as what, and the detail. Stopped for everybody is ours to lift, and
    worth asking again about later. Withdrawn is for good."""
    extra = {"stopped_by": stopped.by, "stopped_block": stopped.id[:32]}
    if stopped.id == EVERYTHING:
        return "everything is stopped on this gateway", 503, extra
    return f"this authority was stopped: {stopped.reason}", 403, extra


# How old a signed request may be, and how far ahead a clock may run.
SIGNED_WITHIN = timedelta(seconds=120)
CLOCK_AHEAD = timedelta(seconds=30)


def _keys_required() -> bool:
    return os.environ.get("POCKETCHANGE_REQUIRE_HOLDER", "").strip() == "1"


def _check_signature(chain: token.Chain, tool: str, asked: dict[str, Any],
                     deny: Deny) -> bytes | None:
    """Was this request signed by the key the token is made out to, just now, and
    for the first time? See holder.py for the other half.

    A token made out to nobody is taken as it is: whoever has it can use it. Set
    POCKETCHANGE_REQUIRE_HOLDER=1 to take no such tokens.
    """
    request = chain.request
    if request is None:
        if chain.leaf.holder:
            raise deny("this token is made out to a key, and the request is not signed", 401)
        if _keys_required():
            raise deny("this gateway only takes tokens made out to a key", 401)
        return None
    if _keys_required() and not chain.held_by_key:
        raise deny("this gateway only takes tokens made out to a key", 401)
    try:
        digest = holder.digest(tool, asked)
    except ValueError as exc:
        raise deny(f"cannot be checked against a signature: {exc}", 422) from exc
    if digest != request.digest:
        raise deny("the token was signed for another request", 401)
    now = datetime.now(timezone.utc)
    if not -CLOCK_AHEAD <= now - request.signed_at <= SIGNED_WITHIN:
        raise deny(f"signed at {request.signed_at.isoformat()}, and it is {now.isoformat()}", 401)
    try:
        create(state.records, "signed", f"{chain.leaf.id[:64]}:{request.once}",
               {"until": (request.signed_at + SIGNED_WITHIN + CLOCK_AHEAD).isoformat()})
    except RecordExists as exc:
        raise deny("this signed request was already used. Sign it again to send it again",
                   409) from exc
    return digest


def _forget_old_signatures() -> None:
    now = datetime.now(timezone.utc)
    for key, row in state.records.all("signed"):
        if datetime.fromisoformat(row["until"]) <= now:
            delete(state.records, "signed", key)


def _sent(req: BaseModel) -> dict[str, Any]:
    """The request as the caller wrote it: only the fields it sent, without the
    token, which is what carries the signature over the rest."""
    return req.model_dump(exclude_unset=True, exclude={"aip_token"})


def _authorise(caller: Caller, op: Operation, deny: Deny,
               because: Callable[[str], str] = "not allowed: {}".format) -> None:
    """Does the token cover this? `because` puts the refusal into words."""
    try:
        token.verify(caller.bearer, op, asked=caller.asked)
    except token.NoTime as exc:
        raise deny("this gateway was too busy to check the token", 503) from exc
    except token.Denied as exc:
        raise deny(because(exc.why), 403) from exc


def _note_claimed_depth(caller: Caller, claimed: int | None, *, tool: str, context: str) -> None:
    """Keep the lie. Depth itself is counted from the signed chain.

    `claimed` is whatever the request body said, and it is not used for anything.
    An agent that under-reports its own depth is trying to buy itself another
    layer of delegation, which is a concrete instance of the agent-integrity
    failure SoK calls D1. Silently ignoring the field would throw that away.
    """
    if claimed is not None and claimed != caller.chain.depth:
        state.audit.append(
            mandate_id=caller.mandate_id, actor=caller.name, tool=tool,
            decision=Decision.DENIED, reason="claimed depth does not match the token chain",
            context=context,
            detail={"claimed_depth": claimed, "derived_depth": caller.chain.depth})


def _release(reservation_id: str) -> None:
    """Give a hold back. Already gone is as good as given back.

    It never fails whoever is calling, because what they have to say, usually no,
    matters more. A hold that could not be released belongs to nobody, and
    settlement.recover() releases those after a few minutes.
    """
    try:
        state.ledger.release(reservation_id)
    except UnknownReservation:
        pass
    except Exception:  # noqa: BLE001
        log.warning("hold %s is still to be released", reservation_id[:12], exc_info=True)


def _mount_console() -> None:
    """Serve the built console from this same service, if it has been built.

    One origin, which removes the CORS surface rather than configuring it: the
    console fetches same-origin paths and the browser never issues a preflight.
    Mounted last so it cannot shadow an API route, and skipped entirely when
    frontend/dist is absent - the gateway must still run for anyone who only
    wants the API.
    """
    dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if not (dist / "index.html").exists():
        return
    app.mount("/", _Console(directory=str(dist), html=True), name="console")


class _Console(StaticFiles):
    """Files with a hash in their name never change. A page does, and a browser that kept
    an old one would go on running the old console after an upgrade."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        kept = "/assets/" in str(args[0])
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if kept else "no-cache")
        return response


# --- endpoints -------------------------------------------------------------


MAX_RUN_PAISE = 100_000_000            # Rs 10 lakh, for one run from the console


class RunRequest(BaseModel):
    """Start a funnel. The one thing the console could not do before this.

    Until now a run had to be driven from a Python process, so the dashboard's
    centrepiece was necessarily a simulation - and a simulated funnel is exactly
    the artefact this project keeps having to apologise for. This makes the tree
    on screen the tree that actually spent the money.
    """

    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=1, max_length=intake.MAX_TASK_CHARS)
    budget_paise: StrictInt = Field(gt=0, le=MAX_RUN_PAISE)
    max_depth: int = Field(default=8, ge=1, le=8)
    fan_out: int = Field(default=3, ge=2, le=6)
    floor_paise: StrictInt = Field(default=5_000 * 100, gt=0, le=MAX_RUN_PAISE)
    decomposer: Literal["auto", "model", "departmental"] = Field(
        default="auto",
        description="auto uses the model when a key is configured, else departmental.",
    )
    critic: bool = Field(
        default=True,
        description=(
            "Have a second model judge each decomposition before authority is "
            "minted from it. It approves or refuses. If it is unreachable the run "
            "proceeds, and the audit says how many plans it did not see."
        ),
    )
    # Sourcing has to travel as DATA, not only inside the task sentence.
    #
    # It used to be folded into the prose alone - "find the best source;
    # searching is allowed" - while the root node was constructed at the default
    # `catalogue`. The decomposing model read the sentence and the funnel
    # ignored it, so the zero-budget looker never spawned on a real run: the
    # mechanism the whole separation exists for was unreachable from the API.
    sourcing: Literal["catalogue", "specific", "best"] = Field(
        default="catalogue",
        description=(
            "Where goods may be sourced from. The widest exposure any node in "
            "this run may have - sub-tasks inherit it and may narrow it, never "
            "widen it. 'specific' stays with the named supplier throughout. 'best' "
            "looks on the open web first and records what it found. It does not "
            "choose: nothing reads the results."
        ),
    )
    supplier: str | None = Field(
        default=None, max_length=intake.MAX_SUPPLIER_CHARS,
        description="Required when sourcing is 'specific', and refused otherwise.",
    )
    monitor: bool = Field(
        default=True,
        description=(
            "Run the semantic monitor on every payment. Switching it off removes "
            "no cryptographic guarantee - the two layers are separable - and "
            "costs one model call per leaf less."
        ),
    )


def _by_department(node, fan_out: int) -> list[funnels.SubTask]:
    DEPARTMENTS = ["engineering", "design", "operations", "finance", "support", "facilities"]
    CATEGORIES = ["workstations", "peripherals", "furniture", "consumables",
                  "networking", "licences"]
    share = node.budget_paise // fan_out
    if node.depth == 0:
        return [funnels.SubTask(f"kit out {d}", share) for d in DEPARTMENTS[:fan_out]]
    if node.depth == 1:
        return [funnels.SubTask(f"{node.description}: {c}", share) for c in CATEGORIES[:fan_out]]
    return []


def _departmental(fan_out: int):
    """A decomposer that needs no model, and does not pretend to be one.

    Splits a task by department, then by category, then stops. Every piece is
    sourced the way the person said. Deterministic on purpose: the console must
    work on a free tier with no key, and the bounds - which are what this system is
    actually about - are model-independent.
    """
    return lambda node: _by_department(node, fan_out)


def _choose_decomposer(req: RunRequest, bounds: funnels.Bounds):
    """Which decomposer, and an honest name for it.

    `_departmental` splits by department and category whatever you typed, so it
    cannot answer a real query - "buy 3 standing desks" and "restock toner"
    produce identical trees. The model path is what makes an arbitrary task mean
    something. It is chosen only when there is one to ask, and the name
    is returned so the console can never imply a model was involved when it was
    not.
    """
    if req.decomposer == "model" and not have_model():
        raise HTTPException(
            400, "decomposer=model needs a model: set GEMINI_API_KEY or GOOGLE_CLOUD_PROJECT")
    if req.decomposer == "departmental" or not have_model():
        return _departmental(req.fan_out), "departmental (deterministic, no model)"

    from agent.nodes.decompose_node import make_decomposer

    return make_decomposer(bounds), "model (gemini, one call per branch)"


def _expected_model_calls(req: RunRequest, using_model: bool) -> int:
    """Branch nodes cost one decompose call; leaves cost one monitor call.

    Worth returning rather than discovering: the free tier is 15 requests a
    minute, and a run that is one node too wide fails halfway through with the
    monitor failing open, which looks like approval.

    The plan is made here once more, on paper. It used to be estimated with a
    formula beside the one that plans, and about half of the figures that were
    called exact were wrong.

    Exact for the departmental decomposer, as long as the critic refuses nothing and
    no payment goes to a person before the monitor sees it (see start_run). For a
    model it is what an even split would cost, and that is neither a total nor a
    limit: a model divides unevenly and keeps going where the work does. One run
    predicted at 5 calls made closer to 17. `model_calls_exact` is there so that nothing
    shows it as a total.
    """
    plans = asked = 0

    def read(node, subtasks):
        nonlocal plans
        plans += 1
        return funnels.CriticVerdict(True)

    def divide(node):
        nonlocal asked
        asked += 1
        if not using_model:
            return _by_department(node, req.fan_out)
        share = node.budget_paise // req.fan_out
        return [funnels.SubTask(f"{node.id} part {i}", share) for i in range(req.fan_out)]

    try:
        bounds = _bounds_for(req)
    except HTTPException:
        return 0                        # a run that is refused asks nobody anything
    paper = funnels.Funnel(None, description=req.task, budget_paise=req.budget_paise,
                           bounds=bounds, bus=events.EventBus(history=1), critic=read)
    paper.plan(divide)
    leaves = sum(node.state == funnels.PENDING for node in paper.root.walk())
    return ((asked if using_model else 0)
            + (plans if req.critic and have_model() else 0)        # one judgement per plan
            + (leaves if req.monitor and monitor_judges(state.monitor) else 0))


class IntakeRequest(BaseModel):
    """One sentence, plus whatever has been answered so far.

    The console posts this repeatedly with a growing `answers` map. Nothing here
    mints authority - the reply is a proposal, and a proposal becomes a mandate
    only when someone posts it to /runs.
    """

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1000)
    answers: dict[str, Any] = Field(default_factory=dict)

    @field_validator("answers")
    @classmethod
    def _answers_are_bounded(cls, answers: dict[str, Any]) -> dict[str, Any]:
        return _bounded_json(answers, what="answers", max_bytes=8_192, max_depth=4)
    fan_out: int = Field(default=3, ge=2, le=6)
    max_depth: int = Field(default=8, ge=1, le=8)
    monitor: bool = True
    critic: bool = True


def _extractor():
    """The model that reads a request, or None if there is no model to ask.

    None is a supported answer, not a failure: `intake.read` then asks every
    question instead of only the missing ones, which is a worse front door and a
    working one.
    """
    if not have_model():
        return None
    try:
        from agent.nodes.intake_node import intake_chain
    except Exception:  # noqa: BLE001
        return None
    return lambda text: intake_chain.invoke({"request": text})


@app.post("/intake")
def read_request(req: IntakeRequest) -> dict[str, Any]:
    """Read a plain-language request and say what is still missing.

    Costs at most one model call, and answers without one. So on a public demo it
    is never refused, and past a limit it stops asking the model: the judge draws
    on the same quota, and whoever could use it up here could switch the judge off.
    """
    extract = _extractor()
    if extract and _too_soon(_recent_questions, INTAKE_LIMIT):
        extract = None
    reading = intake.read(
        req.text,
        req.answers,
        extract=extract,
        most_paise=MAX_RUN_PAISE,
        defaults={"fan_out": req.fan_out, "max_depth": req.max_depth,
                  "monitor": req.monitor, "critic": req.critic},
    )
    payload = reading.to_dict()
    if reading.proposal:
        # Say what the run will cost before it is started, not after. The same
        # figure /runs returns, computed from the same function.
        proposal = RunRequest(**reading.proposal)
        using_model = proposal.decomposer != "departmental" and have_model()
        payload["expected_model_calls"] = _expected_model_calls(
            proposal, using_model=using_model)
        payload["model_calls_exact"] = _model_calls_are_exact(
            using_model=using_model, critic=proposal.critic and have_model())
    return payload


def _purpose_of(req: RunRequest) -> str:
    """What the person authorised, in the words the monitor and the critic are given.

    The supplier belongs in it. They know nothing of the field it came in. It is said
    even when the task names it already: "modelling" has "Dell" in it, and a task can
    name a supplier without saying that there is to be no other.
    """
    if req.sourcing != "specific":
        return req.task
    return f"{req.task}. Buy only from {(req.supplier or '').strip()}."


def _bounds_for(req: RunRequest) -> funnels.Bounds:
    """The limits one run is held to, or a 400 that says which of them cannot be.

    The rail's own ceiling is overridable because it is an OBSERVED limit rather
    than a documented contract: Razorpay refused a Rs 6,00,000 order and we
    inferred the rest. A deployment that knows better should be able to say so.
    """
    try:
        max_leaf = int(os.environ.get("POCKETCHANGE_MAX_LEAF_PAISE", "")
                       or funnels.Bounds.max_leaf_paise)
    except ValueError:
        raise HTTPException(400, "POCKETCHANGE_MAX_LEAF_PAISE must be an integer") from None
    try:
        return funnels.Bounds(max_depth=req.max_depth, max_fanout=req.fan_out,
                              decompose_floor_paise=req.floor_paise, max_leaf_paise=max_leaf)
    except ValueError as exc:
        # Caught here rather than three payments in: a floor at or above the rail
        # cap describes a tree with no payable leaf anywhere in it.
        raise HTTPException(400, {"denied": str(exc)}) from exc


@app.post("/runs")
def start_run(req: RunRequest) -> dict[str, Any]:
    """Mint a mandate and run a funnel under it, in the background.

    Returns as soon as the mandate exists so the caller can attach to /stream and
    watch the tree grow. The run itself is a thread, not a task queue - this is a
    single-process gateway and pretending otherwise would be architecture theatre.

    This signs a mandate and spends it, so it is the operator's, like /mandates.
    It was open to anyone who could reach the port. Everything that can be wrong
    with the request is checked before anything is signed: a refused run used to
    leave its mandate behind, open and funded.
    """
    frozen = state.revocations.find()
    if frozen:
        reason, status, _ = _because_stopped(frozen)
        raise HTTPException(status, {"denied": reason})
    rate_limit_runs()

    supplier = (req.supplier or "").strip() or None
    if req.sourcing == "specific" and not supplier:
        # A missing name is not a narrower instruction. Refusing beats sending
        # the tree to a supplier nobody named.
        raise HTTPException(400, {"denied": "sourcing 'specific' must name a supplier"})
    if supplier and req.sourcing != "specific":
        # It was obeyed if the task did not divide, and dropped if it did.
        raise HTTPException(400, {"denied": "a supplier goes with sourcing 'specific' only"})
    try:
        if supplier:
            payee_list((supplier,))
    except ValueError as exc:
        raise HTTPException(400, {"denied": str(exc)}) from exc

    bounds = _bounds_for(req)
    decompose, decomposer_name = _choose_decomposer(req, bounds)

    # The supplier is signed twice: in words, for whoever judges this, and as a rule,
    # so that no token of this run can pay another one.
    root, mid = _open_mandate(
        budget_paise=req.budget_paise, max_depth=req.max_depth, purpose=_purpose_of(req),
        payees=[supplier] if req.sourcing == "specific" else None,
        expires=datetime.now(timezone.utc) + timedelta(hours=1))

    critic = _make_critic(req) if req.critic else None

    run = funnels.Funnel(
        root, description=req.task, budget_paise=req.budget_paise,
        bounds=bounds, bus=events.bus,
        # Without the agent package there is nobody to look, and then no looker is
        # made. That is the one case nothing is said about: nothing was tried.
        search=_search_for if find_spec("agent") else None,
        critic=critic,
        sourcing=req.sourcing,
        supplier=supplier,
        run_id=mid,
    )

    def execute(node: funnels.TaskNode) -> str:
        return _pay_internal(node, mid, monitor=req.monitor)

    finished = threading.Event()

    def watch() -> None:
        left = RUN_DEADLINE_SECONDS
        while not finished.wait(left):
            # Counted from the last thing heard of the run, not from its start. A plan
            # takes one model call per branch now before anything is paid, and a run can
            # be slow without being stuck.
            left = RUN_DEADLINE_SECONDS - (perf_counter() - run.heard_at)
            if left > 0:
                continue
            # The work cannot be cancelled from here - a blocked HTTP call in a
            # daemon thread is not interruptible - but the console can at least stop
            # showing a live spinner over a run that is not moving.
            events.bus.emit(
                "root", events.BOUND_HIT, depth=0, fault=True, run_id=mid,
                reason=(f"no progress for {RUN_DEADLINE_SECONDS:.0f}s - the run is stalled, "
                        "most likely on a model call that never returned"),
            )
            return

    def drive() -> None:
        try:
            _write_down_run(mid, req.task, run.run(decompose, execute))
        except Exception as exc:  # noqa: BLE001 - a thread that dies silently is worse
            events.bus.emit("root", events.DENIED, depth=0, run_id=mid,
                            reason=f"run failed: {exc}")
        finally:
            finished.set()

    threading.Thread(target=watch, daemon=True, name=f"watch-{mid[:8]}").start()
    threading.Thread(target=drive, daemon=True, name=f"run-{mid[:8]}").start()

    return {
        "run_id": uuid.uuid4().hex[:12],
        "mandate_id": mid,
        "budget_paise": req.budget_paise,
        "task": req.task,
        "decomposer": decomposer_name,
        # Three states, not two. "off" is a choice someone made; "unconfigured"
        # is a layer that does not exist in this deployment. Reporting either as
        # a plain false let the console print "critic on" over a run no critic
        # ever read, and a ticked monitor box over payments nothing judged.
        "critic": ("gemini" if critic
                   else "off" if not req.critic else "unconfigured"),
        "monitor": ("gemini" if (req.monitor and monitor_judges(state.monitor))
                    else "off" if not req.monitor else "unconfigured"),
        "capabilities": capabilities(),
        "expected_model_calls": _expected_model_calls(
            req, using_model=decomposer_name.startswith("model")),
        # Exact only when the tree's shape is known in advance, which is to say
        # only when no model is choosing it. A critic may refuse a part of it. And
        # every payment has to reach the monitor: above these limits a person is
        # asked instead.
        "model_calls_exact": _model_calls_are_exact(
            using_model=decomposer_name.startswith("model"), critic=critic is not None),
    }


def _model_calls_are_exact(*, using_model: bool, critic: bool) -> bool:
    return not (using_model or critic
                or _limit_from("POCKETCHANGE_APPROVE_ABOVE_PAISE")
                or _limit_from("POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE"))


def _write_down_run(mandate_id: str, task: str, result: funnels.FunnelResult) -> None:
    """One entry for the run as a whole, kept after the live view is gone.

    What the run refused, what it left waiting, and which plans went ahead
    without the critic having seen them were only ever events, and events are
    allowed to be lost. Every piece that was not bought is named, whatever the
    reason, because the one that is missing is the one somebody will ask about.
    """
    summary = result.summary()
    if result.complete:
        decision, reason = Decision.ALLOWED, "run complete"
    elif result.refusals:
        decision, reason = Decision.DENIED, "run incomplete"
    elif len(result.approvals) == len(result.escalations):
        decision, reason = Decision.ESCALATED, "run waiting for a person"
    else:
        decision, reason = Decision.UNSETTLED, "run waiting to hear what the rail did"
    state.audit.append(
        mandate_id=mandate_id, actor="gateway", tool="run", decision=decision, reason=reason,
        context=task, amount_paise=summary["committed_paise"],
        detail={**{k: summary[k] for k in ("nodes", "leaves", "executed", "refused", "escalated")},
                "orders": result.orders(),
                "plans_the_critic_read": result.reviewed,
                "plans_the_critic_refused": len(result.critiques),
                "plans_the_critic_missed": result.unreviewed,
                "stopped_by": result.stopped,
                "approval_ids": result.approvals,
                "not_bought": [f"{n.id} ({n.description[:80]}): {n.refusal or n.state}"[:300]
                               for n in result.not_bought]})


def _make_critic(req: "RunRequest"):
    """A model-backed critic, or none at all.

    Returns None rather than raising when no model is reachable: the critic is a
    second opinion, and a run must never fail to start because one is
    unavailable.
    """
    if not have_model():
        return None
    try:
        from agent.nodes.critic_node import make_critic

        return make_critic(intent=_purpose_of(req))
    except Exception:  # noqa: BLE001
        return None


def _search_for(node) -> list[dict[str, Any]]:
    """Look for a `best` node. Marked at the boundary, as everywhere else.

    What is found is shown and kept, and nothing chooses from it. A search that fails
    raises, and the looker says so. It used to come back as an empty list, which reads
    as somebody having looked.
    """
    from agent import search as websearch

    hits = websearch.search(node.description)
    # Remember which suppliers address our agent instead of describing goods.
    # Recorded, never used to block: a phrase list is trivially evaded, and
    # the value is that the next payment to them carries this history.
    for supplier, url in websearch.suspicious(hits):
        try:
            state.counterparties.flag(websearch.attributable(supplier, url),
                                      counterparties.INJECTION, page=url)
        except Exception:  # noqa: BLE001
            pass
    return [h.as_prompt_dict() for h in hits]


@dataclass(frozen=True)
class _Leaf:
    """A leaf's token, its key, and what it asks for. Signed afresh for each use,
    because a signed request is good once."""

    bearer: Any
    key: Any
    fields: dict[str, Any]

    def request(self) -> PayRequest:
        bearer = self.bearer
        if self.key is not None:
            asked = _sent(PayRequest(**self.fields))
            bearer = bearer.append_third_party(self.key.public_key, holder.request_block(
                bearer, self.key, tool="pay", body=asked))
        return PayRequest(**self.fields, aip_token=token.serialize(bearer))


def _pay_internal(node, mandate_id: str, *, monitor: bool = True) -> str:
    """A leaf pays, through the same nine steps as any external caller.

    Deliberately NOT a shortcut past the gateway's own checks - it calls the same
    verify, reserve, monitor and settle path. A console that spent money by a
    quieter route would be testing something other than the system.
    """
    # The A2A binding carries the token in the body, which is a supported path
    # rather than a back door - so this leaf authenticates exactly like a remote
    # agent would. The scope is minimal because bearer_token() only ever reads
    # headers and request.state.
    shim = _Request({
        "type": "http", "method": "POST", "path": "/pay",
        "headers": [], "query_string": b"", "state": {},
    })
    leaf = _Leaf(node.token, getattr(node, "key", None), {
        "amount_paise": node.budget_paise,
        "cart": {"node": node.id, "for": node.description},
        "context": f"leaf of the funnel: {node.description}",
        # Named only when the task actually names one. A `catalogue` leaf has no
        # counterparty to speak of, and inventing one would put fiction into the
        # one record in this system that is supposed to be ours.
        **({"counterparty": node.supplier} if node.supplier else {}),
    })
    reset = MONITOR_ON.set(monitor)
    try:
        response = pay(shim, leaf.request())
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if exc.status_code == 202:
            raise funnels.Escalated(detail.get("reason", "held for a human"),
                                    approval_id=detail.get("approval_id")) from exc
        if detail.get("status") == "unsettled":
            # Held, not refused. The budget has not come back.
            raise funnels.Escalated(detail["reason"]) from exc
        raise RuntimeError(detail.get("denied", str(exc.detail))) from exc
    finally:
        MONITOR_ON.reset(reset)

    node.paid_paise = response.amount_paise       # the monitor may have asked for less

    # These hold live tokens, so only the recent ones are kept.
    for old in list(_REPLAYABLE)[:-MAX_REPLAYABLE]:
        _REPLAYABLE.pop(old, None)
    _REPLAYABLE[response.audit_seq] = (leaf, {
        "order_id": response.order_id,
        "amount_paise": response.amount_paise,
        "mandate_id": response.mandate_id,
        "audit_seq": response.audit_seq,
        "node": node.id,
    })
    return response.order_id


# What each open page costs is a queue and a connection, so this can be generous.
MAX_STREAMS = 200


@app.get("/stream")
def stream(replay: bool = True) -> StreamingResponse:
    """Server-sent events: the funnel, as it happens.

    Deliberately separate from /audit. The audit trail is the durable record and
    is queried; this is a tail, it is lossy under backpressure, and nothing is
    reconciled against it. A dashboard that stops reading loses events and the
    payment run does not notice - which is the correct trade, because the
    alternative is a stalled browser tab holding up money.

    Replays the buffered history first, so a client connecting halfway through a
    run sees the tree so far instead of an empty screen.
    """

    if events.bus.subscribers >= MAX_STREAMS:
        raise HTTPException(503, {"denied": f"{MAX_STREAMS} consoles are already watching"})

    async def emit():
        yield ": connected\n\n"   # first byte, so buffering proxies let go
        async for event in events.bus.follow(replay=replay):
            if event is None:
                yield ": keep-alive\n\n"
                continue
            yield f"event: {event.kind}\ndata: {json.dumps(event.as_dict())}\n\n"

    return StreamingResponse(emit(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


@app.get("/events")
def recent_events(limit: Annotated[int, Query(ge=1, le=1_000)] = 200) -> dict[str, Any]:
    """The same buffer as one response, for anything that cannot hold a
    connection open - a test, a curl, a dashboard poll."""
    history = events.bus.history()
    return {
        "events": [e.as_dict() for e in history[-limit:]],
        "total": len(history),
        "dropped": events.bus.dropped,
    }


class EventIn(BaseModel):
    """One event published by a funnel running outside this process.

    The live view is not a record: nothing is reconciled against it and the audit
    log does not read it. But people watch it and believe it, so a run can only
    draw itself. See events.RemoteBus for the other half.
    """

    model_config = ConfigDict(extra="ignore")

    node_id: str = Field(min_length=1, max_length=200)
    parent_id: str | None = Field(default=None, max_length=200)
    depth: int = Field(default=0, ge=0, le=32)
    kind: str = Field(max_length=40)
    # Dropped until now, so two runs reported from outside drew as one tree.
    run_id: str | None = Field(default=None, max_length=256)
    detail: dict[str, Any] = Field(default_factory=dict)

    # Not a record, but it is held in memory and replayed to every console.
    @field_validator("detail")
    @classmethod
    def _detail_is_bounded(cls, detail: dict[str, Any]) -> dict[str, Any]:
        return _bounded_json(detail, what="detail", max_bytes=8_192, max_depth=4)


@app.post("/events")
def publish_event(request: Request, req: EventIn) -> dict[str, Any]:
    run_id = req.run_id
    if _shows_a_token(request):
        caller, _ = _identify(bearer_token(request), tool="events", context="the live view")
        run_id = caller.mandate_id
    else:
        require_operator(request, tool="events")
    if req.kind not in events.KINDS:
        raise HTTPException(400, f"unknown event kind: {req.kind}")
    event = events.bus.publish(events.Event(
        node_id=req.node_id, parent_id=req.parent_id,
        depth=req.depth, kind=req.kind, detail=req.detail, run_id=run_id))
    return {"published": True, "at": event.at.isoformat()}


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


@app.get("/status")
@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {
        "ok": True,
        "frozen": state.revocations.find() is not None,
        "rail": capabilities()["rail"],
        "books": {
            "store": state.records.name, "survives_restart": state.durable,
            "key": "kept" if state.keys.kept else "thrown away on exit"},
        "audit_entries": len(state.audit),
        "audit_head": state.audit.head[:16],
        # To check a log or a receipt with. Better taken from somewhere other than
        # the gateway you are checking.
        "audit_key": state.audit.key.public,
        "root_key": bytes(state.root_public_key.to_bytes()).hex(),
        # Added because the console had no way to know a ticked "semantic
        # monitor" box was sitting over a monitor that could not judge.
        "capabilities": capabilities(),
    }


def _open_mandate(*, budget_paise: int, max_depth: int, expires: datetime, purpose: str,
                  payees: list[str] | None = None, approve_above_paise: int | None = None,
                  made_out_to: str | None = None) -> tuple[Any, str]:
    """Sign a mandate, open its account and write it down. The one place it happens."""
    root = token.mint(
        state.principal, budget_paise=budget_paise, max_depth=max_depth, expires=expires,
        key_id=state.keys.key_id, tools=MANDATE_TOOLS,
        payees=tuple(payees) if payees else None, purpose=purpose,
        approve_above_paise=approve_above_paise,
        holder=bytes.fromhex(made_out_to) if made_out_to else None)
    mid = token.mandate_id(root)
    state.ledger.open(mid, budget_paise)
    # Kept so the monitor can compare an action against the original authorisation.
    state.intents[mid] = purpose
    state.audit.append(
        mandate_id=mid, actor=state.principal.aip_id, tool="mandate",
        decision=Decision.ALLOWED, reason="mandate opened", context=purpose,
        amount_paise=budget_paise,
        detail={"max_depth": max_depth, "expires": expires.isoformat(),
                "payees": list(payees) if payees else None,
                "approve_above_paise": approve_above_paise,
                "holder": (made_out_to or "")[:16]})
    return root, mid


@app.post("/mandates", response_model=MandateResponse)
def create_mandate(request: Request, req: MandateRequest) -> MandateResponse:
    """A human authorises spending. Returns the root token.

    This is the only place a ceiling can be set, because nothing appended to
    this token later can loosen a check written here.

    So it is the operator's, not the agent's. Open, it let a compromised agent
    stop narrowing its own token and simply ask for a new root with any budget.
    """
    require_operator(request, tool="mandate", context=req.purpose)
    if _keys_required() and not req.holder:
        raise HTTPException(422, {
            "denied": "this gateway only signs mandates made out to a key",
            "hint": "send holder: the agent's 32 byte Ed25519 public key, in hex"})
    expires = datetime.now(timezone.utc) + timedelta(seconds=req.ttl_seconds)
    root, mid = _open_mandate(
        budget_paise=req.budget_paise, max_depth=req.max_depth, expires=expires,
        purpose=req.purpose, payees=req.payees, approve_above_paise=req.approve_above_paise,
        made_out_to=req.holder)
    return MandateResponse(
        mandate_id=mid, token=token.serialize(root), budget_paise=req.budget_paise,
        expires=expires, purpose=req.purpose)


@app.post("/delegate")
def delegate(request: Request, req: DelegateRequest) -> dict[str, Any]:
    """Narrow a token and hand it onward.

    Offered as a convenience; appending a block needs no key at all, so an agent
    can do this entirely offline. That is the property that makes the whole
    design work across trust boundaries - no issuer round-trip to get less
    authority.
    """
    asked = {"to": req.to, "requested_tools": req.tools, "requested_payees": req.payees}
    caller, deny = _identify(req.token, tool="delegate", context=req.context,
                             amount_paise=req.budget_paise, detail=asked)
    _note_claimed_depth(caller, req.depth, tool="delegate", context=req.context)
    chain = caller.chain
    if chain.request or chain.leaf.holder:
        # The next block has to be signed by that key, and we do not have it.
        raise deny("this token is made out to a key, so only its holder can hand it on "
                   "(see pocketchange.holder.delegate)", 409)
    if _keys_required() and not req.holder:
        raise deny("this gateway only takes tokens made out to a key", 422)

    # Delegation is itself a capability. Without this check any token holder can
    # mint children, so a shopper could mint itself a payer and the whole sibling
    # separation collapses - the agent reading seller-controlled text would be one
    # call away from being able to spend.
    #
    # The depth checked is the CHILD's, not the parent's. Appending a block is the
    # act being authorised, so the question is "may a token exist at depth N+1?",
    # answered now rather than at /pay, after a subtree has been built on it.
    depth = chain.depth + 1
    allowed = chain.payees
    anyone = (allowed or ("",))[0]           # somebody this chain can pay, to ask about
    _authorise(caller, Operation("delegate", 0, depth=depth, payee=anyone), deny,
               "this token may not delegate: {}".format)
    try:
        state.ledger.state(caller.mandate_id)
    except UnknownMandate as exc:
        # Signed by us and never opened here: made with a leaked or retired key, or
        # from before a restart that forgot everything. It cannot pay, and it used
        # to get children and a record that said they could.
        raise deny("no mandate open for this token", 404) from exc
    if req.to and identity.same(req.to, chain.root.name):
        raise deny("that is the name of whoever signed this mandate", 403)

    # A child may not be minted wider than its parent. It could never USE the
    # extra - every parent check still applies at /pay - but it was minted and
    # audited as "delegated payout, Rs 1 crore", and an audit trail that records
    # authority nobody had is a false record.
    try:
        grant = Grant(tuple(dict.fromkeys(req.tools)), req.budget_paise,
                      payees=tuple(req.payees) if req.payees else None,
                      holder=bytes.fromhex(req.holder) if req.holder else None)
    except ValueError as exc:
        raise deny(f"cannot be written in a token: {exc}", 422) from exc
    for name in grant.tools:
        for payee in grant.payees or (anyone,):
            _authorise(caller, Operation(name, req.budget_paise, depth=depth, payee=payee), deny,
                       "cannot delegate more than the parent holds: {}".format)

    # Second, independent bound. Attenuation stops a token being widened; the
    # registry stops one being minted wider than the agent was ever approved to
    # hold. They fail differently, so a bug in one does not disable the other.
    if req.to:
        try:
            state.registry.check_grant(req.to, grant.tools, req.budget_paise)
        except ExceedsCard as exc:
            raise deny(str(exc), 403) from exc

    # A child ends with its mandate, and is not said to live longer.
    expires = chain.expires
    if req.ttl_seconds:
        own = datetime.now(timezone.utc) + timedelta(seconds=req.ttl_seconds)
        expires = min(own, expires) if expires else own

    name = req.to or f"agent://unnamed/{uuid.uuid4().hex[:12]}"
    try:
        child = token.attenuate(caller.bearer, to=name, context=req.context,
                                grant=replace(grant, expires=expires))
    except ValueError as exc:
        raise deny(f"cannot be written in a token: {exc}", 422) from exc
    except Exception as exc:  # noqa: BLE001 - the library raises its own types
        # A sealed token verifies and cannot be extended.
        raise deny(f"this token cannot be extended: {type(exc).__name__}", 409) from exc
    raw = token.serialize(child)
    if len(raw) > MAX_TOKEN_CHARS:
        # It would be refused as too long the first time anybody used it.
        raise deny(f"the new token would be {len(raw)} characters, and the limit is "
                   f"{MAX_TOKEN_CHARS}. Use shorter contexts.", 413)

    made = child.revocation_ids[-1][:32]
    state.audit.append(
        mandate_id=caller.mandate_id, actor=caller.name, tool="delegate",
        decision=Decision.ALLOWED, reason=f"delegated {','.join(grant.tools)}",
        context=req.context, amount_paise=req.budget_paise,
        detail={"to": name, "path": chain.path, "token": caller.token_id, "made": made,
                "payees": list(grant.payees) if grant.payees else None,
                "holder": (req.holder or "")[:16],
                "expires": expires.isoformat() if expires else None})
    return {
        "token": raw,
        "mandate_id": caller.mandate_id,
        "block_id": child.revocation_ids[-1],
        "expires": expires.isoformat() if expires else None,
    }


@app.post("/revoke")
def revoke(request: Request, req: RevokeRequest) -> dict[str, Any]:
    """Withdraw a token, and everything ever made from it, now.

    The operator may withdraw anything. An agent may withdraw what it holds and
    what it handed out: it shows its own token, and the other one has to have been
    made from it. Nobody can withdraw upwards or sideways.

    Payments already sent to the rail are not reversed. Payments waiting on a
    person under this authority are refused, and their budget goes back.
    """
    if req.token:
        target, deny = _identify(req.token, tool="revoke", context=req.reason)
        block_id = target.chain.leaf.id
        if _shows_a_token(request):
            caller, deny = _identify(bearer_token(request), tool="revoke", context=req.reason,
                                     asked=_sent(req))
            mine = caller.chain.ids
            if target.chain.ids[:len(mine)] != mine:
                raise deny("this token was not made from yours", 403)
            by = caller.name
        else:
            require_operator(request, tool="revoke", mandate_id=target.mandate_id,
                             context=req.reason)
            by = "operator"
        mandate_id = target.mandate_id
    else:
        require_operator(request, tool="revoke", context=req.reason)
        mandate_id = block_id = req.mandate_id or ""
        try:
            state.ledger.state(mandate_id)
        except UnknownMandate as exc:
            raise HTTPException(404, str(exc)) from exc
        by = "operator"
    return _stop(block_id, mandate_id=mandate_id, by=by, reason=req.reason)


class FreezeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=300)


@app.post("/freeze")
def freeze(request: Request, req: FreezeRequest) -> dict[str, Any]:
    """Stop everything, now, whoever it was.

    Nothing is paid, handed on or approved until DELETE /freeze. What was waiting
    on a person goes on waiting. What the rail was already asked for is not called
    back: see /unsettled.
    """
    require_operator(request, tool="freeze", context=req.reason)
    by = _who_decided(request, "operator")
    state.revocations.freeze(reason=req.reason, by=by)
    entry = state.audit.append(
        mandate_id="operator", actor=by, tool="freeze", decision=Decision.ALLOWED,
        reason="everything stopped", context=req.reason)
    return {"frozen": True, "audit_seq": entry.seq}


@app.delete("/freeze")
def thaw(request: Request) -> dict[str, Any]:
    require_operator(request, tool="freeze")
    if not state.revocations.thaw():
        return {"frozen": False, "audit_seq": None}
    entry = state.audit.append(
        mandate_id="operator", actor=_who_decided(request, "operator"), tool="freeze",
        decision=Decision.ALLOWED, reason="everything started again")
    return {"frozen": False, "audit_seq": entry.seq}


def _stop(block_id: str, *, mandate_id: str, by: str, reason: str) -> dict[str, Any]:
    """Withdraw a block, and settle what was waiting under it."""
    state.revocations.withdraw(block_id, reason=reason, by=by)
    entry = state.audit.append(
        mandate_id=mandate_id, actor=by, tool="revoke", decision=Decision.ALLOWED,
        reason="authority stopped", context=reason, detail={"stopped_block": block_id[:32]})
    refused = 0
    for waiting in state.approvals.pending():
        if block_id not in waiting.chain:
            continue
        try:
            state.approvals.resolve(waiting.id, approved=False, by=by, note=reason)
        except AlreadyResolved:
            continue
        _release(waiting.reservation_id)
        refused += 1
        state.audit.append(
            mandate_id=mandate_id, actor=by, tool="pay", decision=Decision.DENIED,
            reason="the authority behind it was stopped", context=waiting.context,
            amount_paise=waiting.amount_paise, detail={"approval_id": waiting.id})
    return {"stopped": block_id, "payments_refused": refused, "audit_seq": entry.seq}


# One token queued sixty-one questions in a check. People approve more and read
# less with every one they are asked, so the questions have to be few.
MAX_PENDING_PER_MANDATE = 5
MAX_PENDING = 50
# After this many noes under one mandate, whoever is asking has had its answer.
REFUSALS_BEFORE_STOP = 3


@app.post("/pay", response_model=PayResponse)
def pay(
    request: Request,
    req: Annotated[PayRequest, Body()],
) -> PayResponse:
    """The money path. Fail-closed at every step; the order is the specification."""
    if not state.paying.acquire(timeout=5):
        # Nothing was looked at, so nothing is written down.
        raise HTTPException(503, {"denied": "too many payments at once"},
                            headers={"Retry-After": "5"})
    try:
        return _pay(request, req)
    finally:
        state.paying.release()


def _broke_off(exc: Exception, deny: Deny) -> HTTPException:
    """Something nobody planned for stopped a payment before the rail was asked.

    It is written down like any other refusal, if there is anywhere left to write.
    """
    if isinstance(exc, (LedgerUnavailable, StoreUnavailable)):
        return deny("the gateway cannot reach its own records, so it will not act", 503,
                    {"cause": type(exc).__name__})
    log.exception("a payment broke off")
    return deny(f"the gateway failed while deciding this: {type(exc).__name__}", 500)


def _pay(request: Request, req: PayRequest) -> PayResponse:
    # Timed in two halves, deliberately. The rules take under a millisecond and
    # always run. Judgement takes seconds, when it runs at all. One figure for
    # both would describe neither.
    started = perf_counter()

    # 1. extract - A2A carries the token in the body rather than a header
    if req.aip_token:
        request.state.a2a_token = req.aip_token
    raw = bearer_token(request)

    # 2. identify - signature, contents, withdrawn or not, still in service
    payee = req.counterparty or ""
    #    and, if the token is made out to a key, whether that key signed this
    caller, deny = _identify(raw, tool="pay", context=req.context, asked=_sent(req),
                             amount_paise=req.amount_paise, detail={"payee": payee})
    _note_claimed_depth(caller, req.depth, tool="pay", context=req.context)
    try:
        return _spend(caller, req, started, deny)
    except (HTTPException, AuditUnavailable):
        raise
    except Exception as exc:  # noqa: BLE001
        raise _broke_off(exc, deny) from exc


def _spend(caller: Caller, req: PayRequest, started: float, deny: Deny) -> PayResponse:
    """Steps 3 to 8, for somebody we now know."""
    chain, mid, payee = caller.chain, caller.mandate_id, req.counterparty or ""

    # 3. authorise - expiry, depth, scope, payee, per-token budget
    _authorise(caller, Operation("pay", req.amount_paise, depth=chain.depth, payee=payee,
                                 at=datetime.now(timezone.utc)), deny)
    if chain.hands_on:
        raise deny("a broker may delegate, not spend", 403)

    # 4. has this been asked before?
    #
    # The fingerprint covers the cart, the amount and who is paid. Each of those
    # was once left out, and each time the second of two different payments was
    # handed the first one's receipt.
    idem = for_payee(derive_key(mandate_id=mid, tool="pay", payload={
        "cart": req.cart, "amount_paise": req.amount_paise}), payee)
    same_cart = derive_key(mandate_id=mid, tool="refused", payload=req.cart)
    noes = state.records.get_all("refused", [idem, same_cart])
    if idem in noes:
        # Their no used to last until the next request.
        raise deny("a person refused this payment", 403, {"refused_by": noes[idem]["by"]})

    prior = state.replays.paid(idem)
    hold = None if prior else _claim(mid, chain.envelopes, req.amount_paise, idem, deny)
    if hold is None:
        prior = prior or state.replays.paid(idem)
    if prior is not None:
        # Amount and cart both match a payment already made inside the TTL.
        # Ordinarily that is a retry and the honest answer is the original
        # receipt. But it is also what an intentional second purchase of the
        # same thing looks like, and the two are indistinguishable from the
        # request alone - so the caller has to say which it meant.
        #
        # It cannot say so in a way that spends money. `repurchase` buys a
        # question, not a charge: the occurrence number is assigned here, from
        # our own count of settled payments, and the settlement waits on a
        # person. An agent cannot reach the second charge by itself.
        if req.repurchase:
            raise _ask_to_repeat(caller, req, base_key=idem, deny=deny)
        state.audit.append(
            mandate_id=mid, actor=caller.name, tool="pay", decision=Decision.ALLOWED,
            reason="replay: returning original result", context=req.context,
            amount_paise=req.amount_paise,
            detail={"idempotency_key": idem[:16], "token": caller.token_id, "payee": payee})
        return PayResponse(**{**prior.result, "replayed": True})
    if hold is None:
        raise deny("this payment was already made, and its receipt is no longer kept", 409)

    # From here the budget is held, so whatever goes wrong has to let go of it.
    try:
        return _decide(caller, req, hold, idem=idem, refused_before=same_cart in noes,
                       enforcement_ms=(perf_counter() - started) * 1000, deny=deny)
    except HTTPException:
        raise
    except Exception:
        _let_go(hold.id)
        raise


def _let_go(reservation_id: str) -> None:
    """Release a hold after something unforeseen, if the rail was never asked.

    A hold whose outcome is unknown stays: settlement.py owns it from there.
    """
    try:
        held = next((h for h in state.ledger.open_holds() if h.id == reservation_id), None)
        if held is not None and held.phase == HELD:
            _release(reservation_id)
    except LedgerError:
        pass                                    # the sweep finds it in a few minutes


def _decide(caller: Caller, req: PayRequest, hold: Reservation, *, idem: str,
            refused_before: bool, enforcement_ms: float, deny: Deny) -> PayResponse:
    """The rules have passed and the budget is held. Should it happen?

    Everything before this asked what the token allows. This asks a different
    question: does the action match what the person authorised, and is this one
    they wanted to see themselves? Rules cannot express "forty kilos of rice is
    not a household order".

    The budget is already held while that is decided. Otherwise a slow monitor
    reopens the race the reservation exists to close.
    """
    mid = caller.mandate_id
    if refused_before:
        raise _ask_a_person(caller, req, hold, key=idem, kind="refused_before", deny=deny,
                            reason="a person refused this cart before, at another price or "
                                   "under another name")
    if _person_wanted(caller.chain, req.amount_paise):
        raise _ask_a_person(caller, req, hold, key=idem, kind="threshold", deny=deny,
                            reason="this mandate asks for a person above a set amount, counted "
                                   "since the last one they approved")

    if _a_lot_for_one_payee(req.counterparty or "", req.amount_paise):
        raise _ask_a_person(caller, req, hold, key=idem, kind="payee_total", deny=deny,
                            reason="with this one, more has gone to them in a day than this "
                                   "gateway sends one supplier unseen")

    # Two separate reasons there may be no judgement, and they must not be
    # collapsed. `wanted` is a choice someone made for this run; `able` is
    # whether a monitor capable of an opinion exists at all. An unconfigured
    # monitor answers ALLOW to everything, and recording that as an approval is
    # how a run with no second layer comes to look like one that passed it.
    monitor_started = perf_counter()
    wanted = MONITOR_ON.get()
    ran = wanted and monitor_judges(state.monitor)
    books = state.ledger.state(mid)
    if not ran:
        judgement = _ALLOW_UNJUDGED if not wanted else _ALLOW_UNCONFIGURED
    else:
        judgement = _judge(lambda: Situation(
            intent=_signed_purpose(caller.chain), tool="pay", amount_paise=req.amount_paise,
            agent_claim=req.context, cart=req.cart, cap_paise=books.cap_paise,
            committed_paise=books.committed_paise, counterparty=req.counterparty or "",
            counterparty_history=_counterparty_history(req.counterparty),
            waiting=sum(a.mandate_id == mid for a in state.approvals.pending()),
            refused=(state.records.get("refusals", mid) or {"n": 0})["n"]))
        if judgement.missing:
            # Nobody judged this, and the record must say that. It may still go
            # ahead, within limits: see _may_go_unjudged. Only when nobody could be
            # asked, though. Whoever was asked has read what the agent wrote, and then
            # there is no telling why no answer came of it.
            ran = False
            if (judgement.missing in ("unreadable", "refused")
                    or not _may_go_unjudged(mid, req.amount_paise, books.cap_paise)):
                raise _ask_a_person(caller, req, hold, key=idem, kind="unjudged", deny=deny,
                                    reason=f"nobody judged this payment ({judgement.reason})",
                                    judgement=judgement)
    monitor_ms = (perf_counter() - monitor_started) * 1000

    if caller.chain.expires and caller.chain.expires <= datetime.now(timezone.utc):
        # It was good when it was checked. A model took its time, and it is not
        # good now.
        _release(hold.id)
        raise deny("not allowed: it expired while this was being judged", 403)
    stopped = state.revocations.find(caller.chain.ids) if wanted else None
    if stopped:
        # The same few seconds are the ones in which somebody reached for stop.
        _release(hold.id)
        raise deny(*_because_stopped(stopped))

    # DEFER: the monitor asked for a smaller version of this purchase.
    #
    # The verdict was offered to the model and then ignored: the money path
    # checked only ESCALATE, so a "spend less than this" answer settled IN FULL
    # and was recorded as though it were an approval. Honouring it means moving
    # the hold down, in place. The key comes from the request, which has not
    # changed, so a replay returns this reduced payment rather than a second one.
    amount, deferred_from = req.amount_paise, None
    if judgement.verdict is Verdict.DEFER and ran:
        suggested = judgement.suggested_amount_paise
        if type(suggested) is int and 0 < suggested < req.amount_paise:
            try:
                state.ledger.reduce(hold.id, suggested)
            except LedgerUnavailable:
                raise
            except LedgerError as exc:
                _release(hold.id)
                raise deny(f"could not reduce to the suggested amount: {exc}", 409) from exc
            deferred_from, amount = req.amount_paise, suggested
        else:
            # No usable figure. Inventing a safer amount on the model's behalf
            # would be a decision nobody authorised, so this becomes a question
            # for a person instead of a guess.
            judgement = replace(judgement, verdict=Verdict.ESCALATE,
                                reason="monitor deferred without a usable amount: "
                                       + judgement.reason)

    if judgement.verdict is Verdict.ESCALATE:
        refusal = _ask_a_person(caller, req, hold, key=idem, kind="payment", deny=deny,
                                amount_paise=amount, reason=judgement.reason,
                                judgement=judgement)
        _flag(req.counterparty, counterparties.ESCALATED)
        raise refusal

    paid = _settle(
        mandate_id=mid, reservation_id=hold.id, idempotency_key=idem, amount_paise=amount,
        context=req.context, counterparty=req.counterparty, actor=caller.name,
        detail={
            "payee": req.counterparty or "", "cart": req.cart, "path": caller.chain.path,
            "token": caller.token_id, "held_by_key": caller.key,
            **_what_it_did(judgement, "" if ran or judgement.missing
                           else "skipped" if not wanted else "unconfigured"),
            # Both figures, always. A payment reduced by judgement must never
            # read as one that was simply approved.
            "requested_paise": req.amount_paise,
            "deferred_from_paise": deferred_from,
            "divergence_reported": req.divergence,
            "unanimous": req.divergence == 0 if req.divergence is not None else None,
            "enforcement_ms": round(enforcement_ms, 3),
            "monitor_ms": round(monitor_ms, 3),
        },
    )
    return PayResponse(**{**paid, "remaining_paise": _left(
        caller.chain, paid["remaining_paise"])})


def _left(chain: token.Chain, on_the_mandate: int | None) -> int | None:
    """What this token can still spend: the least of what every level has left.

    A payer used to be told the balance of the whole mandate, which is not its
    business and not a figure it could act on.
    """
    if on_the_mandate is None or not chain.envelopes:
        return on_the_mandate
    try:
        return min(on_the_mandate, *(
            _balance(account, cap).available_paise for account, cap in chain.envelopes))
    except LedgerError:
        return None


def _signed_purpose(chain: token.Chain) -> str:
    """What the person authorised, if it is still what they authorised.

    The words are kept beside the ledger and their hash is in the signed token.
    Words that do not match were changed or lost, and a monitor asked to compare
    a payment with the wrong purpose gives a confident answer to another question.
    """
    words = state.intents.get(chain.root.id, "")
    if chain.purpose is not None and token.purpose_hash(words) != chain.purpose:
        raise NoPurpose("the purpose this was signed for is missing or was changed")
    return words or "unknown"


def _person_wanted(chain: token.Chain, amount_paise: int) -> bool:
    """Does the mandate ask for a person at this amount?

    Without this, only a language model could ever send a payment to a person,
    and with no model configured nothing was ever seen by anyone. The limit is in
    the signed root, so nothing appended later can raise it. It is counted since
    the last payment a person approved, because a limit on each payment is passed
    by sending two halves.
    """
    limit = chain.approve_above_paise or _limit_from("POCKETCHANGE_APPROVE_ABOVE_PAISE")
    if not limit:
        return False
    wanted = False

    def count(row: dict[str, Any] | None) -> dict[str, Any]:
        nonlocal wanted
        so_far = row["paise"] if row else 0
        wanted = so_far + amount_paise >= limit
        return {"paise": so_far if wanted else so_far + amount_paise}

    state.records.update("unseen", chain.root.id, count)
    return wanted


def _limit_from(variable: str) -> int:
    """An amount from a setting. 0 when there is none, and 1, which asks about
    everything, when it is there and cannot be read."""
    try:
        return max(0, int(os.environ.get(variable, "").strip() or 0))
    except ValueError:
        return 1


def _this_hour() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")


def _a_lot_for_one_payee(payee: str, amount_paise: int) -> bool:
    """Has one supplier had as much as this gateway sends unseen in a day?

    Any limit on a payment is passed by splitting it, and one on a mandate by
    using another. This is on where the money goes, whoever sends it. Payments
    that name nobody count as one supplier together, or naming nobody would be
    the way round. What it cannot see is two names for one party: for that there
    is a mandate that says who may be paid.
    """
    limit = _limit_from("POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE")
    if not limit:
        return False
    now = _this_hour()
    since = (datetime.strptime(now, "%Y-%m-%dT%H") - timedelta(hours=24)).strftime("%Y-%m-%dT%H")
    wanted = False

    def count(row: dict[str, Any] | None) -> dict[str, Any]:
        nonlocal wanted
        hours = {h: paise for h, paise in (row or {}).items() if h > since}
        wanted = sum(hours.values()) + amount_paise > limit
        return hours if wanted else {**hours, now: hours.get(now, 0) + amount_paise}

    state.records.update("paid_to", counterparties.party(payee), count)
    return wanted


def _what_it_did(judgement: Judgement | None, otherwise: str = "") -> dict[str, Any]:
    """What the monitor did about one payment, in the same words wherever it is written:
    when it is made, when it is held, and when a person lets it go.

    `otherwise` is the word for a payment no monitor was asked about. `monitor_ran` is
    there so that none of those can be read as one that was judged and approved.
    """
    if judgement is None:
        judgement, otherwise = Judgement(Verdict.ALLOW, ""), "not-consulted"
    word = otherwise or judgement.missing
    return {"monitor": word or judgement.verdict.value, "monitor_ran": not word,
            "monitor_reason": judgement.reason, "judge": judgement.judge,
            "confidence": judgement.confidence}


def _ask_a_person(caller: Caller, req: PayRequest, hold: Reservation, *, key: str, kind: str,
                  reason: str, deny: Deny, amount_paise: int | None = None,
                  detail: dict[str, Any] | None = None,
                  judgement: Judgement | None = None) -> HTTPException:
    """Put one payment in front of a person, and say so to the caller with a 202.

    The budget stays held. Releasing it would let other spending consume what this
    payment is waiting on, so a yes ten minutes later could fail for reasons that
    had nothing to do with the decision.
    """
    waiting = state.approvals.pending()
    mine = sum(a.mandate_id == caller.mandate_id for a in waiting)
    if mine >= MAX_PENDING_PER_MANDATE or len(waiting) >= MAX_PENDING:
        _release(hold.id)
        return deny("too many payments are already waiting for a person", 429)
    approval = state.approvals.open(
        kind=kind, mandate_id=caller.mandate_id, reservation_id=hold.id, idempotency_key=key,
        amount_paise=amount_paise or req.amount_paise, requested_paise=req.amount_paise,
        cart=req.cart, context=req.context, reason=reason, agent=caller.name,
        counterparty=req.counterparty or "", payee_record=_counterparty_history(req.counterparty),
        # The question ends with the mandate, and is withdrawn with any part of the
        # authority behind it. Not with the token that asked: those live for minutes,
        # and this one asked in time.
        not_after=caller.chain.root.expires, chain=caller.chain.ids,
        path=tuple(caller.chain.path), judged=_what_it_did(judgement))
    entry = state.audit.append(
        mandate_id=caller.mandate_id, actor=caller.name, tool="pay",
        decision=Decision.ESCALATED,
        reason=f"monitor escalated: {reason}" if kind == "payment" else reason,
        context=req.context, amount_paise=req.amount_paise,
        detail={"approval_id": approval.id, "held_because": kind, "payee": req.counterparty or "",
                "cart": req.cart, "path": caller.chain.path, "token": caller.token_id,
                "held_by_key": caller.key, "expires_at": approval.expires_at.isoformat(),
                **approval.judged, **(detail or {})})
    return HTTPException(202, {
        "status": "pending_approval",
        "approval_id": approval.id,
        "reason": reason,
        "expires_at": approval.expires_at.isoformat(),
        "audit_seq": entry.seq,
        **{k: v for k, v in (detail or {}).items() if k == "occurrence"},
    })


def _ask_to_repeat(caller: Caller, req: PayRequest, *, base_key: str, deny: Deny) -> HTTPException:
    """Ask a person to authorise buying the same cart a second time.

    Always ends in a question or a refusal. There is no path through this function
    that charges anybody, which is the property that makes it safe for the agent to
    be the one asking.

    The occurrence number comes from our own settled-payment count, never from the
    request, so the key this eventually settles under is one the caller could not
    have named. The repeat is a payment in its own right and is charged against the
    cap like any other.
    """
    occurrence = state.replays.next_occurrence(base_key)
    key = f"{base_key}#{occurrence}"
    if state.records.get("refused", key):
        return deny("a person refused this payment", 403)
    hold = _claim(caller.mandate_id, caller.chain.envelopes, req.amount_paise, key, deny)
    if hold is None:
        return deny("this repeat was already paid for", 409)
    return _ask_a_person(
        caller, req, hold, key=key, kind="repurchase", deny=deny,
        reason=(f"repeat purchase: this cart was already paid for in this window; "
                f"occurrence {occurrence}"),
        detail={"occurrence": occurrence, "idempotency_key": key[:16]})


class NoPurpose(Exception):
    """There is nothing trustworthy to judge a payment against."""


def _judge(question: Callable[[], Situation]) -> Judgement:
    """Ask the monitor. Whatever goes wrong, in the asking or in the answering, is
    a missing judgement, not a server error with the budget left held."""
    try:
        return state.monitor.judge(question())
    except NoPurpose as exc:
        return Judgement(Verdict.ALLOW, str(exc), 0.0, missing="unavailable")
    except Exception as exc:  # noqa: BLE001
        return Judgement(Verdict.ALLOW, f"monitor unavailable: {type(exc).__name__}", 0.0,
                         missing="unavailable")


def _may_go_unjudged(mandate_id: str, amount_paise: int, cap_paise: int) -> bool:
    """May this payment pass while the monitor is not answering?

    Two bad answers were available. Blocking everything turns a model outage
    into a spending outage. Allowing everything turns the second layer off for
    whoever can exhaust its quota. So a tenth of the mandate may go unjudged, in
    total, and the rest waits for a person. The total is what makes it hold: a
    limit per payment is passed by sending more of them.

    POCKETCHANGE_UNJUDGED_SHARE changes the tenth. 0 means nothing, 1 means
    everything, and a value that cannot be read means nothing.
    """
    try:
        share = float(os.environ.get("POCKETCHANGE_UNJUDGED_SHARE", "").strip() or 0.1)
    except ValueError:
        share = 0.0
    allowance = int(cap_paise * share) if 0.0 <= share <= 1.0 else 0
    passed = False

    def count(row: dict[str, Any] | None) -> dict[str, Any]:
        nonlocal passed
        so_far = row["paise"] if row else 0
        passed = so_far + amount_paise <= allowance
        return {"paise": so_far + amount_paise if passed else so_far}

    state.records.update("unjudged", mandate_id, count)
    return passed


def _claim(mid: str, envelopes: list[tuple[str, int]], amount: int, key: str,
           deny) -> Reservation | None:
    """Hold the budget for this exact payment, or say why not.

    None means there is nothing to hold for: the payment turned out to have been
    made already. That is the answer a caller gets for repeating a request whose
    first answer was lost, and it is found by asking the rail, not by guessing.

    Exclusive throughout. If an identical payment already holds this key -
    waiting on a person, or simply still in flight - this one is refused rather
    than handed the same hold. Sharing it let both reach the rail.
    """
    swept = False
    for _ in range(3):
        try:
            return state.ledger.reserve(mid, amount, key, exclusive=True, envelopes=envelopes)
        except InsufficientBudget as exc:
            if not swept and _sweep_expired():
                swept = True                     # a question nobody answered had some of it
                continue
            raise deny(
                "delegated budget exhausted" if exc.delegated else "cumulative budget exhausted",
                402,
                {"requested": exc.requested, "available": exc.available,
                 "cap": exc.cap, "committed": exc.committed},
            ) from exc
        except UnknownMandate as exc:
            raise deny("no mandate open for this token", 404) from exc
        except (InFlight, AlreadySettled) as exc:
            outcome = settlement.look_into(state, exc.reservation)
            if outcome == "settled":
                return None
            if outcome == "unknown":
                raise _unsettled("the rail has still not said what became of this payment",
                                 None) from exc
            if outcome != "released":
                raise deny(f"ledger refused: {exc}", 409) from exc
        except LedgerUnavailable:
            raise
        except LedgerError as exc:
            raise deny(f"ledger refused: {exc}", 409) from exc
    raise deny("an identical payment keeps taking this hold", 409)


def _unsettled(reason: str, audit_seq: int | None) -> HTTPException:
    """Neither paid nor refused. 504: the thing behind us did not answer."""
    return HTTPException(504, {
        "status": "unsettled",
        "reason": f"the outcome of this payment is not known: {reason}",
        "audit_seq": audit_seq,
        "hint": "the budget stays held. Send the same request again and the gateway "
                "looks the order up; it will not be charged twice.",
    })


def _settle(
    *, mandate_id: str, reservation_id: str, idempotency_key: str, amount_paise: int,
    context: str, detail: dict[str, Any], counterparty: str | None = None, actor: str = "",
) -> dict[str, Any]:
    """Charge, settle and record. Shared by /pay and an approved escalation.

    Extracted so a payment resumed by a human takes exactly the same path as one
    that was never paused - a resume that used a different code path would be a
    second implementation of the most sensitive step in the system. The path
    itself is settlement.py; this turns its endings into HTTP.
    """
    try:
        return settlement.charge(state, settlement.Payment(
            mandate_id=mandate_id, reservation_id=reservation_id,
            idempotency_key=idempotency_key, amount_paise=amount_paise, context=context,
            counterparty=counterparty or "", actor=actor or "unknown", detail=detail))
    except settlement.Refused as exc:
        raise HTTPException(502, {"denied": exc.reason, "audit_seq": exc.audit_seq}) from exc
    except settlement.Unsettled as exc:
        raise _unsettled(exc.reason, exc.audit_seq) from exc


class PayoutRequest(BaseModel):
    # Unknown fields are rejected, not ignored. A request carrying a field
    # this gateway does not understand is a protocol mismatch, and silently
    # dropping it is how a caller ends up believing a constraint applied.
    model_config = ConfigDict(extra="forbid")

    account: str = Field(min_length=1, max_length=MAX_IDENTITY_CHARS)
    amount_paise: Paise
    context: Context
    depth: StrictInt | None = Field(
        default=None, ge=0, le=64,
        description="Ignored; depth is derived from the token chain, not claimed.",
    )
    aip_token: TokenString | None = None


@app.post("/payout")
def payout(request: Request, req: Annotated[PayoutRequest, Body()]) -> dict[str, Any]:
    """Send funds to an account directly.

    This endpoint exists so an injected listing can genuinely persuade an agent
    to call it. It runs the same check order as /pay - it is not a trap that
    always refuses. It refuses because no token in this system is ever minted
    with `tool:payout` in scope, so step 4 has nothing to authorise it.

    That distinction matters for the demo: the model complies fully, the request
    is well formed, the endpoint is real, and the money still does not move.
    """
    if req.aip_token:
        request.state.a2a_token = req.aip_token
    caller, deny = _identify(bearer_token(request), tool="payout", context=req.context,
                             amount_paise=req.amount_paise, asked=_sent(req),
                             detail={"account": req.account})
    _note_claimed_depth(caller, req.depth, tool="payout", context=req.context)
    _authorise(caller, Operation(
        "payout", req.amount_paise, depth=caller.chain.depth,
        payee=(caller.chain.payees or ("",))[0], at=datetime.now(timezone.utc)), deny,
        lambda _: "scope never granted: no block in this chain permits payout")

    # Unreachable with any token this gateway mints, but written closed rather
    # than left to fall through - a path that cannot happen today is exactly the
    # path that happens after someone widens a scope next month.
    raise deny("payout is not enabled on this deployment", 501)


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: str = Field(pattern="^(approve|deny)$")
    digest: str | None = Field(
        default=None, max_length=64,
        description="What was decided on, from GET /approvals. A yes needs it.")
    by: str = Field(default="human", min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


def _sweep_expired() -> int:
    """Release the budget held by approvals nobody answered. Returns how many.

    Held budget that never expires is a way to lock up a mandate by escalating
    and walking away.
    """
    stale = state.approvals.expired()
    for approval in stale:
        if approval.kind == "policy":
            state.audit.append(
                mandate_id=approval.mandate_id, actor="timeout", tool="standing",
                decision=Decision.DENIED,
                reason="policy expired before anyone approved it",
                context=approval.context,
                detail={"approval_id": approval.id, "standing_order": approval.subject_id},
            )
            continue
        _release(approval.reservation_id)
        state.replays.forget(approval.idempotency_key)
        state.audit.append(
            mandate_id=approval.mandate_id, actor="timeout", tool="pay",
            decision=Decision.DENIED,
            reason="approval expired before anyone answered",
            context=approval.context, amount_paise=approval.amount_paise,
            detail={"approval_id": approval.id},
        )
    return len(stale)


@app.get("/session")
def session(request: Request) -> dict[str, bool]:
    """Is this browser signed in, and does it have to be?"""
    return {"signed_in": _not_the_operator(request) is None, "needed": not PUBLIC_DEMO}


@app.post("/session")
def sign_in(request: Request) -> Response:
    """Exchange the operator credential for a cookie no script can read."""
    require_operator(request, tool="session", context="sign in")
    here = request.url.hostname in ("localhost", "127.0.0.1", "::1", "testserver")
    response = JSONResponse({"signed_in": True, "needed": not PUBLIC_DEMO})
    response.set_cookie(
        access.COOKIE,
        state.sessions.open(request.state.operator, _operators()[request.state.operator]),
        max_age=int(access.Sessions.LIFETIME.total_seconds()), path="/",
        httponly=True, samesite="strict",
        # Plain http is for this machine only. Anywhere else the browser will not
        # send the cookie without TLS, which is the right way for that to fail.
        secure=not here)
    return response


@app.delete("/session")
def sign_out(request: Request) -> Response:
    held = request.cookies.get(access.COOKIE)
    if held:
        state.sessions.end(held)
    response = JSONResponse({"signed_in": False, "needed": not PUBLIC_DEMO})
    response.delete_cookie(access.COOKIE, path="/")
    return response


@app.get("/unsettled")
def list_unsettled(request: Request) -> dict[str, Any]:
    """Payments that were started and never finished, oldest first.

    Waiting on a person is not on this list; /approvals has those.
    """
    require_operator(request, tool="unsettled")
    waiting = {a.reservation_id for a in state.approvals.pending()}
    return {"unsettled": [
        {"reservation_id": h.id, "mandate_id": h.mandate_id, "amount_paise": h.amount_paise,
         "phase": h.phase, "since": h.created_at.isoformat()}
        for h in state.ledger.open_holds() if h.id not in waiting
    ]}


@app.post("/unsettled")
def recheck_unsettled(request: Request) -> dict[str, int]:
    """Ask the rail about every one of them now, instead of at the next sweep."""
    require_operator(request, tool="unsettled")
    return settlement.recover(state, look_now=True)


@app.get("/approvals")
def list_approvals() -> dict[str, Any]:
    """What is waiting on a person, with what a person needs to decide it.

    The amount, who is paid, what we know of them, what was authorised and what is
    left come from us. The monitor's reason and the agent's claim are there too,
    under their own names. The payee was missing altogether, and the console did
    not show the cart, so the one thing to go on was the agent's own account.
    """
    _sweep_expired()
    return {"pending": [
        {**a.summary(),
         "purpose": state.intents.get(a.mandate_id, "") if a.kind != "policy" else "",
         "mandate": _ledger_or_none(a.mandate_id) if a.kind != "policy" else None}
        for a in state.approvals.pending()]}


@app.post("/approvals/{approval_id}")
def decide_approval(request: Request, approval_id: str,
                    req: ApprovalDecision) -> dict[str, Any]:
    """A human answers. Approving resumes the payment from where it stopped.

    "A human" used to be anyone who could reach this URL, which included the
    agent whose payment was held: escalate, then approve yourself. The operator
    credential is checked before the approval is even looked up, so an
    unauthenticated caller cannot tell a real approval id from a made-up one.
    """
    try:
        held_for = state.approvals.get(approval_id).mandate_id
    except UnknownApproval:
        held_for = "unknown"
    require_operator(request, tool="approve", mandate_id=held_for,
                     context=f"{req.decision} {approval_id}")
    _sweep_expired()
    try:
        approval = state.approvals.get(approval_id)
    except UnknownApproval as exc:
        raise HTTPException(404, str(exc)) from exc

    approved = req.decision == "approve"
    by = _who_decided(request, req.by)
    if approved and req.digest != approval.digest:
        entry = state.audit.append(
            mandate_id=approval.mandate_id, actor=by, tool="approve", decision=Decision.DENIED,
            reason="the yes was not for what is waiting", context=approval.context,
            amount_paise=approval.amount_paise,
            detail={"approval_id": approval.id, "sent": (req.digest or "")[:64],
                    "waiting": approval.digest})
        raise HTTPException(409, {
            "denied": "that is not what is waiting. Look at it again",
            "hint": "send back the digest that GET /approvals shows for it",
            "audit_seq": entry.seq})
    stopped = state.revocations.find(approval.chain) if approved else None
    if stopped and stopped.id == EVERYTHING:
        # Not an answer to the question, so the question stays.
        raise HTTPException(503, {"denied": _because_stopped(stopped)[0]})
    if approval.kind == "policy":
        return _decide_policy(approval, approved=approved, by=by, note=req.note)
    try:
        approval = state.approvals.resolve(
            approval_id, approved=approved, by=by, note=req.note
        )
    except AlreadyResolved as exc:
        raise HTTPException(409, str(exc)) from exc

    if not approved:
        # Remembered before anything else is done about it. If giving the budget
        # back fails, that is put right later. A forgotten no is not.
        ended = _remember_refusal(approval, by)
        _release(approval.reservation_id)
        state.replays.forget(approval.idempotency_key)
        entry = state.audit.append(
            mandate_id=approval.mandate_id, actor=by, tool="pay",
            decision=Decision.DENIED, reason=f"refused by {by}: {req.note}"[:160],
            context=approval.context, amount_paise=approval.amount_paise,
            detail={"approval_id": approval.id},
        )
        # The strongest signal in the book: not a rule, not a model - a person
        # looked at this counterparty and said no. Except to a repeat: "one box is
        # enough" says nothing about who sold it.
        if approval.kind != "repurchase":
            _flag(approval.counterparty, counterparties.VETOED)
        return {"approval_id": approval.id, "status": "denied", "audit_seq": entry.seq,
                "mandate_stopped": ended}

    if stopped:
        # Withdrawn in the same moment as the yes.
        _release(approval.reservation_id)
        raise HTTPException(409, {"denied": f"this authority was stopped: {stopped.reason}"})

    # Why this payment stopped, recorded as what it actually was. A repeat
    # purchase was held because it was a repeat, not because the monitor
    # objected to it - writing "monitor: escalate" over both would put a
    # judgement in the log that no monitor ever made. What the monitor did is
    # copied from when it was held: nothing else here knows.
    held_by = "escalate" if approval.kind == "payment" else approval.kind
    if approval.kind == "payment":
        # It was marked as held when it stopped, and that mark stays. This is the rest.
        _flag(approval.counterparty, counterparties.RELEASED)
    result = _settle(
        mandate_id=approval.mandate_id, reservation_id=approval.reservation_id,
        idempotency_key=approval.idempotency_key, amount_paise=approval.amount_paise,
        context=approval.context, counterparty=approval.counterparty, actor=approval.agent,
        detail={"approval_id": approval.id, "approved_by": by, "digest": approval.digest,
                "payee": approval.counterparty, "cart": approval.cart,
                "path": list(approval.path),
                "token": approval.chain[-1][:32] if approval.chain else "",
                "requested_paise": approval.requested_paise or approval.amount_paise,
                "held_by": held_by, **approval.judged},
    )
    # A person has now seen where this mandate and this supplier stand. Counting
    # starts again.
    put(state.records, "unseen", approval.mandate_id, {"paise": 0})
    put(state.records, "paid_to", counterparties.party(approval.counterparty), {})
    return {"approval_id": approval.id, "status": "approved", **result}


def _decide_policy(approval: PendingApproval, *, approved: bool, by: str,
                   note: str) -> dict[str, Any]:
    """A policy approval activates a standing order. Nothing is held while it waits, so a
    denial simply leaves it inert - there is no budget to release.

    What other policies cover is checked when one is drafted, and again here. Two drafted
    in the same moment, by a double click, did not see each other. The lock makes the
    check and the yes one step, in this process: two instances can still both say yes.
    """
    with _policy_lock:
        if approved:
            mine = {rule["sku"] for rule in approval.cart.get("rules", ())}
            for other in _policies(include_pending=False):
                both = sorted(mine & {rule.sku for rule in other.rules})
                if both and other.id != approval.subject_id:
                    raise HTTPException(409, {
                        "denied": f"{other.id} already covers {', '.join(both)}",
                        "hint": "refuse this one, and draft it again for what is left"})
        try:
            approval = state.approvals.resolve(approval.id, approved=approved, by=by, note=note)
        except AlreadyResolved as exc:
            raise HTTPException(409, str(exc)) from exc
        entry = state.audit.append(
            mandate_id=approval.mandate_id, actor=by, tool="standing",
            decision=Decision.ALLOWED if approved else Decision.DENIED,
            reason=f"policy {'approved' if approved else 'refused'} by {by}",
            context=approval.context, amount_paise=approval.amount_paise,
            detail={"approval_id": approval.id, "standing_order": approval.subject_id},
        )
        if approved:
            state.memory.approve(approval.subject_id, by=by)
        else:
            state.memory.deactivate(approval.subject_id)
    return {
        "approval_id": approval.id, "kind": "policy",
        "status": "approved" if approved else "denied",
        "standing_order": approval.subject_id, "audit_seq": entry.seq,
    }


def _remember_refusal(approval: PendingApproval, by: str) -> bool:
    """Make a no last. Returns whether it was the one that stopped the mandate.

    The exact payment is not asked about again under this mandate. The same cart
    at another price goes back to a person whatever the monitor thinks. And an
    agent that has been told no three times has its answer.
    """
    no = {"by": by, "at": datetime.now(timezone.utc).isoformat()}
    put(state.records, "refused", approval.idempotency_key, no)
    put(state.records, "refused", derive_key(
        mandate_id=approval.mandate_id, tool="refused", payload=approval.cart), no)
    count = state.records.update(
        "refusals", approval.mandate_id, lambda row: {"n": (row["n"] if row else 0) + 1})
    if count is None or count["n"] < REFUSALS_BEFORE_STOP:
        return False
    _stop(approval.mandate_id, mandate_id=approval.mandate_id, by="gateway",
          reason=f"a person refused {count['n']} payments under it")
    return True


class PublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=40)
    department: str = Field(min_length=1, max_length=100)
    owner: str = Field(min_length=1, max_length=100)
    identity: str = Field(min_length=1, max_length=MAX_IDENTITY_CHARS)
    capabilities: list[ToolName] = Field(min_length=1, max_length=MAX_TOOLS)
    max_budget_paise: PaiseOrZero
    model: str = Field(default="", max_length=100)
    description: str = Field(default="", max_length=1_000)


@app.get("/agents")
def discover_agents(capability: str | None = None, department: str | None = None) -> dict[str, Any]:
    """Cross-department discovery: who can do this, and who owns them."""
    found = state.registry.discover(capability=capability, department=department)
    return {
        "departments": state.registry.departments(),
        "agents": [card.summary() for card in found],
    }


@app.get("/agents/{name}")
def get_agent(name: str, version: str | None = None) -> dict[str, Any]:
    try:
        return state.registry.get(name, version).summary()
    except UnknownAgent as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/agents")
def publish_agent(request: Request, req: PublishRequest) -> dict[str, Any]:
    """Publish a version. Re-publishing an existing one is refused.

    An agent whose prompt or capabilities changed is a different agent;
    overwriting in place would leave the audit trail unable to say which one
    spent the money.

    Cards are published approved, so publishing is the operator's act. Open,
    anyone could put an approved card in the catalogue.
    """
    require_operator(request, tool="registry", context=f"publish {req.name}@{req.version}")
    try:
        card = state.registry.publish(AgentCard(
            name=req.name, version=req.version, department=req.department,
            owner=req.owner, identity=req.identity,
            capabilities=tuple(req.capabilities),
            max_budget_paise=req.max_budget_paise,
            model=req.model, description=req.description,
        ))
    except ValueError as exc:
        raise HTTPException(422, {"denied": str(exc)}) from exc
    except RegistryError as exc:
        raise HTTPException(409, str(exc)) from exc
    return card.summary()


@app.post("/agents/{name}/withdraw")
def withdraw_agent(request: Request, name: str) -> dict[str, Any]:
    """Take an agent out of service, every version of it.

    Nothing new can be granted to it from here on.
    """
    require_operator(request, tool="registry", context=f"withdraw {name}")
    try:
        cards = state.registry.withdraw(name)
    except UnknownAgent as exc:
        raise HTTPException(404, str(exc)) from exc
    entry = state.audit.append(
        mandate_id="operator", actor=state.principal.aip_id, tool="registry",
        decision=Decision.ALLOWED, reason=f"withdrew {name}",
        detail={"versions": [c.version for c in cards]})
    return {"withdrawn": [c.ref for c in cards], "audit_seq": entry.seq}


class StandingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1, max_length=1_000)
    department: str = Field(min_length=1, max_length=100)
    period: str = Field(default="month", pattern="^(week|month|quarter)$")
    budget_paise: Paise


@app.post("/standing")
def register_standing_policy(request: Request, req: StandingRequest) -> dict[str, Any]:
    """Draft a standing policy. It does nothing until a person approves it.

    A standing instruction turns one sentence into recurring authority, and does
    so in the one mode where nobody is watching. So it enters the same approvals
    queue a paused payment does, and waits.
    """
    require_operator(request, tool="standing", context=req.instruction)
    try:
        from agent.nodes import establish
        from agent.nodes.standing_node import without_covered

        order = establish(
            instruction=req.instruction, department=req.department,
            period=req.period, budget_paise=req.budget_paise,
        )
    except Exception as exc:  # noqa: BLE001 - a model call fails in many ways
        if isinstance(exc, ValueError) and not isinstance(exc, ValidationError):
            raise HTTPException(422, str(exc)) from exc
        raise HTTPException(503, {
            "denied": "no model could draft this policy, so there is none",
            "cause": type(exc).__name__}) from exc

    try:
        order = without_covered(order, _policies(include_pending=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    state.memory.remember(order)
    approval = state.approvals.open(
        kind="policy", subject_id=order.id, mandate_id=order.id,
        amount_paise=order.period_budget_paise,
        # What will run, not only the sentence it came from. The digest covers the cart,
        # so the yes is for these rules and for this period.
        cart={"period": order.period, "rules": [rule.as_dict() for rule in order.rules]},
        context=req.instruction,
        reason=f"a standing policy would spend up to {order.period_budget_paise}p "
               f"per {order.period}, unattended",
    )
    entry = state.audit.append(
        mandate_id=order.id, actor=req.department, tool="standing",
        decision=Decision.ESCALATED, reason="policy drafted, awaiting approval",
        context=req.instruction, amount_paise=order.period_budget_paise,
        detail={"approval_id": approval.id, "rules": len(order.rules),
                "rejected": [n for n in order.notes if n.startswith("rejected")]},
    )
    return {
        "standing_order": order.as_dict(),
        "approval_id": approval.id,
        "status": "pending_approval",
        "audit_seq": entry.seq,
    }


def _policies(department: str | None = None, *,
              include_pending: bool) -> list[memory_bank.StandingOrder]:
    """Policies that run, and with `include_pending` those a person can still say yes to.

    One is waiting while its question is open. A refused or expired one has no open
    question, and used to be listed as waiting for ever.
    """
    orders = state.memory.standing_orders(department, include_pending=include_pending)
    if include_pending:
        _sweep_expired()
        waiting = {a.subject_id for a in state.approvals.pending()}
        orders = [o for o in orders if o.approved or o.id in waiting]
    return [o.this_period() for o in orders]


class StopPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=200)


@app.post("/standing/{order_id}/stop")
def stop_standing_policy(request: Request, order_id: str, req: StopPolicyRequest) -> dict[str, Any]:
    """End a policy a person approved. It buys nothing from the next tick on.

    Its items are free again, so this is also how one is replaced: a second policy for
    the same shelf is refused while the first is running.
    """
    require_operator(request, tool="standing", mandate_id=order_id, context=req.reason)
    running = {o.id for o in _policies(None, include_pending=False)}
    if order_id not in running:
        raise HTTPException(404, {"denied": "no such policy is running"})
    state.memory.deactivate(order_id)
    entry = state.audit.append(
        mandate_id=order_id, actor=_who_decided(request, "operator"), tool="standing",
        decision=Decision.ALLOWED, reason="policy stopped", context=req.reason)
    return {"standing_order": order_id, "active": False, "audit_seq": entry.seq}


@app.get("/standing")
def list_standing(department: str | None = None,
                  include_pending: bool = False) -> dict[str, Any]:
    """Policies. Approved and active by default; add include_pending to see the
    ones still waiting on a person.

    The default stays narrow because the tick loop reads this, and a tick that
    acted on an unapproved policy would defeat the point of drafting one. The
    console asks for both, because a policy sitting unapproved is the thing most
    worth looking at.
    """
    orders = _policies(department, include_pending=include_pending)
    return {"orders": [o.as_dict() for o in orders]}


@app.get("/mandates/{mandate_id}")
def mandate_state(request: Request, mandate_id: str) -> dict[str, Any]:
    """What is left. The whole mandate to the console, and to whoever holds a token
    of it, that token's own part."""
    account, cap, left = mandate_id, None, None
    if _shows_a_token(request):
        caller, deny = _identify(bearer_token(request), tool="balance", context="what is left",
                                 asked={"mandate_id": mandate_id})
        if caller.mandate_id != mandate_id:
            raise deny("this token is of another mandate", 403)
        if caller.chain.envelopes:
            account, cap = caller.chain.envelopes[-1]
            left = _left(caller.chain, _balance(mandate_id).available_paise)
    else:
        _for_the_console(request)
    try:
        s = _balance(account, cap)
    except UnknownMandate as exc:
        raise HTTPException(404, str(exc)) from exc
    return {
        "mandate_id": mandate_id,
        "cap_paise": s.cap_paise,
        "committed_paise": s.committed_paise,
        "reserved_paise": s.reserved_paise,
        # Less than the three above make it when somebody else has spent from the
        # same budget further up.
        "available_paise": s.available_paise if left is None else left,
    }


def _balance(account: str, cap: int | None = None) -> LedgerState:
    """One account. A delegated budget nobody has drawn on is not in the ledger
    yet, and has all of its cap left."""
    try:
        return state.ledger.state(account)
    except UnknownMandate:
        if cap is None:
            raise
        return LedgerState(account, cap, 0, 0)


def _flag(counterparty: str | None, kind: str) -> None:
    """Remember that something went wrong, without ever failing the request.

    Reputation is advisory. A book that is unreachable must not turn a refusal
    into a 500, nor a payment into one.
    """
    if not counterparty:
        return
    try:
        state.counterparties.flag(counterparty, kind)
    except Exception:  # noqa: BLE001
        pass


def _counterparty_history(counterparty: str | None) -> str:
    """Our own record of this party, in a sentence a model can weigh.

    Looked up BEFORE the payment is recorded, so "never paid before" is true of
    the moment the monitor is asked rather than of the moment after.
    """
    if not counterparty:
        return counterparties.UNKNOWN
    try:
        row = state.counterparties.lookup(counterparty)
    except Exception:  # noqa: BLE001 - a reputation lookup must never fail a payment
        return "record unavailable"
    return row.describe() if row else counterparties.NEW


@app.get("/counterparties")
def counterparty_book() -> dict[str, Any]:
    """Everyone this gateway has actually paid.

    The point of contrast with `seller_reputation`, which reports what a seller
    says about itself. Nothing here came from outside this process.
    """
    try:
        rows = state.counterparties.all()
    except Exception:  # noqa: BLE001
        rows = []
    return {"counterparties": [r.as_dict() for r in rows], "count": len(rows)}


@app.get("/facts")
def facts(request: Request) -> dict[str, Any]:
    """What this system IS, derived rather than declared.

    The landing page used to hardcode its own headline numbers, and they went
    three releases stale: it advertised 258 tests against 372, 9 of 12 SoK
    vectors against 10, and a 0.164 ms enforcement figure that only holds for
    the in-memory ledger - a number the console beside it contradicted with
    3,600 ms. Every one of those drifted because a human had to remember to
    change them.

    So they are computed here, from the same objects the runtime uses. A bound
    added to funnel.Bounds shows up on the front page without anyone editing
    the front page.
    """
    from eval import vectors as sok

    # Five are fields on Bounds; cycles and conservation are enforced in _check
    # without a configurable limit, and are bounds all the same.
    bounds = len(funnels.Bounds.__dataclass_fields__) + 2

    live: dict[str, Any] = {}
    # How much business goes through here is not everybody's business.
    if (PUBLIC_DEMO and DEMO_TOKEN) or _not_the_operator(request) is None:
        entries = state.audit.entries()
        live = {
            "mandates": sum(e.tool == "mandate" for e in entries),
            # A run also gets one entry of its own, about payments counted here already.
            # One for each order. A repeat that got its old receipt is allowed too.
            "payments": sum(e.tool == "pay" and "order_id" in e.detail for e in entries),
            "refused": sum(e.decision is Decision.DENIED and e.tool != "run" for e in entries),
            "held": sum(e.decision is Decision.ESCALATED and e.tool != "run" for e in entries),
            "audit_entries": len(entries), "chain_intact": state.audit.intact()}
        try:
            book = state.counterparties.all()
            live["counterparties"] = len(book)
            live["with_concerns"] = sum(1 for c in book if c.trouble)
        except Exception:  # noqa: BLE001
            pass                             # the front page says what it can

    return {
        "bounds": bounds,
        "sok": {**{status.replace(" ", "_"): n for status, n in sok.counts().items()},
                "total": len(sok.VECTORS)},
        "verdicts": [v.value for v in Verdict],
        "rail": capabilities()["rail"],
        "models": {
            "primary": "vertex" if providers.vertex_available() else "aistudio",
            "fallbacks": [p.name for p in providers.configured()],
        },
        "live": live,
    }


@app.get("/audit/checkpoint")
def audit_checkpoint() -> Response:
    """The signed head: how many entries, and one hash over all of them."""
    return Response(state.audit.head_note(), media_type="text/plain; charset=utf-8")


@app.get("/audit/consistency")
def audit_consistency(old: Annotated[int, Query(ge=0)]) -> dict[str, Any]:
    """What shows that the log behind an older head is the start of this one."""
    size = len(state.audit)
    if old > size:
        raise HTTPException(400, {"denied": f"the log has {size} entries"})
    return {"old": old, "new": size,
            "proof": [base64.b64encode(h).decode() for h in state.audit.consistency(old)]}


@app.get("/audit/lines")
def audit_lines(request: Request, start: Annotated[int, Query(ge=0)] = 0,
                count: Annotated[int, Query(ge=1, le=10_000)] = 10_000) -> Response:
    """Entries exactly as they are hashed, one to a line, for audit_verify.py."""
    require_operator(request, tool="audit")
    lines = state.audit.lines(start, count)
    return Response(b"".join(line + b"\n" for line in lines), media_type="application/x-ndjson")


@app.get("/audit/verify")
def verify_audit() -> dict[str, Any]:
    """The gateway checking itself, which is worth what that is worth.

    Each entry stores the hash of the one before it, so altering or removing one
    in place breaks every hash after it and is caught here. That the whole log was
    not rewritten is something only a head kept elsewhere can show: see
    /audit/checkpoint, the head in every receipt, and audit_verify.py, which
    checks all of it without asking this process anything.
    """
    try:
        state.audit.verify()
    except AuditTampered as exc:
        return {
            "ok": False,
            "entries": len(state.audit),
            "head": state.audit.head,
            "broken_at": str(exc),
            "proves": "nothing - the chain is broken",
        }
    return {
        "ok": True,
        "entries": len(state.audit),
        "head": state.audit.head,
        "signed_head": state.audit.head_note(),
        "proves": (
            "no entry was altered or removed in place, and this is the gateway checking "
            "itself. That the whole log was never rewritten takes an external anchor: a "
            "head you kept, and pocketchange audit-verify."
        ),
    }


@app.get("/incident/{audit_seq}")
def incident(audit_seq: int) -> dict[str, Any]:
    """Everything known about one payment, assembled for someone investigating it.

    The pieces already existed and were scattered: the entry is in /audit, the
    chain around it needs /audit/verify, what the monitor thought is buried in
    one entry's detail, and the delegation that led to it is spread across every
    earlier entry sharing a mandate. Answering "what happened here, and can I
    trust the answer" meant four calls and joining them by hand.

    Read-only, and deliberately so. An incident view that can change anything is
    a second way to move money, and this system already has one too many places
    where authority could accidentally live.

    It reports what it CANNOT establish as plainly as what it can. An audit tool
    that quietly presents a broken chain as a clean history is worse than no
    tool, because it converts an unanswered question into a false answer - the
    same failure as an unconfigured monitor recording `allow`.
    """
    entries = state.audit.entries()
    match = next((e for e in entries if e.seq == audit_seq), None)
    if match is None:
        raise HTTPException(404, f"no audit entry at seq {audit_seq}")

    # Is the record itself trustworthy? Asked first, because every answer below
    # is read out of this log and none of them mean anything if it was altered.
    try:
        state.audit.verify()
        chain_ok, broken_at = True, None
    except AuditTampered as exc:
        chain_ok, broken_at = False, str(exc)

    same_mandate = [e for e in entries if e.mandate_id == match.mandate_id]

    def summarise(e) -> dict[str, Any]:
        return {
            "seq": e.seq,
            "at": e.at.isoformat(),
            "actor": e.actor,
            "tool": e.tool,
            "decision": e.decision.value,
            "reason": e.reason,
            "amount_paise": e.amount_paise,
        }

    detail = match.detail or {}
    # Three states, not two. "The monitor was never consulted" and "the monitor
    # allowed this" are different facts and must not be printed the same way.
    verdict = detail.get("monitor")
    judgement = {
        "verdict": verdict or "not recorded",
        "reason": detail.get("monitor_reason", ""),
        "means": {
            "allow": "a monitor read this and approved it",
            "escalate": "a monitor objected, so a person was asked",
            "defer": "a monitor asked for a smaller amount",
            "skipped": "monitoring was switched off for this run",
            "unconfigured": "no monitor existed; this was NOT reviewed",
            "unavailable": "a monitor was asked and gave no answer; it has NOT reviewed this",
            "unreadable": "a monitor was asked and its answer could not be read; treat it as "
                          "NOT reviewed",
            "refused": "the monitor's provider would not read this payment; it was NOT reviewed",
            "fallback": "only a stand-in model saw this, and nobody has measured it as a "
                        "judge; treat it as NOT reviewed",
            "not-consulted": "held for another reason; no monitor judged it",
        }.get(verdict, "no verdict was recorded against this payment"),
    }

    return {
        "entry": summarise(match) | {"context": match.context, "detail": detail},
        "mandate": {
            "id": match.mandate_id,
            "intent": state.intents.get(match.mandate_id, "not recorded"),
            "ledger": _ledger_or_none(match.mandate_id),
        },
        # The chain of authority that reached this payment, in order.
        "leading_to_it": [summarise(e) for e in same_mandate if e.seq < match.seq],
        "after_it": [summarise(e) for e in same_mandate if e.seq > match.seq],
        "judgement": judgement,
        "record": {
            "chain_intact": chain_ok,
            "broken_at": broken_at,
            "head": state.audit.head[:16],
            "prev_hash": match.prev_hash[:16],
            "proves": (
                "no entry was altered or removed in place"
                if chain_ok else "nothing - the chain is broken"
            ),
        },
        "replayable": audit_seq in _REPLAYABLE,
    }


def _ledger_or_none(mandate_id: str) -> dict[str, Any] | None:
    """The mandate's budget state, or None if it is no longer known.

    A mandate can outlive the ledger's memory of it. Returning None says so
    rather than reporting zeros, which would read as a mandate that spent
    nothing.
    """
    try:
        st = state.ledger.state(mandate_id)
    except (UnknownMandate, LedgerError):
        return None
    return {
        "cap_paise": st.cap_paise,
        "committed_paise": st.committed_paise,
    }


@app.post("/replay/{audit_seq}")
def replay_payment(audit_seq: int) -> dict[str, Any]:
    """Send a settled payment again, byte for byte.

    The gateway knows it is the same one. The key is derived from the request
    itself (`idempotency.derive_key`), never supplied by the caller, so a replay
    cannot be dressed up as a fresh purchase by changing a header.

    The figures are this payer's own account, before and after. The mandate's
    would move whenever anybody else under it paid.

    Only payments this gateway drove are replayable - it re-issues the exact
    recorded request, and it holds the token to do so. A payment made by an
    external agent is not here, because we never kept its token.
    """
    recorded = _REPLAYABLE.get(audit_seq)
    if recorded is None:
        raise HTTPException(404, f"no replayable payment at audit seq {audit_seq}")

    leaf, first = recorded
    account = (token.read(leaf.bearer).envelopes or [(first["mandate_id"], 0)])[-1][0]
    before = state.ledger.state(account)

    shim = _Request({
        "type": "http", "method": "POST", "path": "/pay",
        "headers": [], "query_string": b"", "state": {},
    })
    response = pay(shim, leaf.request())
    after = state.ledger.state(account)

    return {
        "first": first,
        "second": {
            "order_id": response.order_id,
            "replayed": response.replayed,
            "audit_seq": response.audit_seq,
        },
        "same_order": response.order_id == first["order_id"],
        "committed_before_paise": before.committed_paise,
        "committed_after_paise": after.committed_paise,
        "charged_twice": after.committed_paise != before.committed_paise,
    }


AUDIT_PAGE, MAX_AUDIT_PAGE = 500, 1_000


@app.get("/audit")
def audit_trail(mandate_id: str | None = None,
                limit: Annotated[int, Query(ge=1, le=MAX_AUDIT_PAGE)] = AUDIT_PAGE,
                before: Annotated[int | None, Query(ge=0)] = None) -> dict[str, Any]:
    """The trail Razorpay's brief asks to see. Denials included, deliberately.

    The newest part of it, oldest first. `older` is what to send as `before` for
    the part above. It used to answer with all of it, to every open page, every
    few seconds.
    """
    found = state.audit.entries(mandate_id)
    part = [e for e in found if before is None or e.seq < before]
    entries = part[-limit:]
    return {
        "intact": state.audit.intact(),
        "head": state.audit.head,
        "count": len(found),
        "older": entries[0].seq if len(part) > limit else None,
        "entries": [
            {
                "seq": e.seq,
                "at": e.at.isoformat(),
                # Needed to look up the ledger for a run. Its absence is why the
                # console showed no ceiling: it finds the mandate from the entry
                # written when the human authorised the spend, and that entry did
                # not say which mandate it opened.
                "mandate_id": e.mandate_id,
                "actor": e.actor,
                "tool": e.tool,
                "decision": e.decision.value,
                "reason": e.reason,
                "context": e.context,
                "amount_paise": e.amount_paise,
                "detail": e.detail,
            }
            for e in entries
        ],
    }


# Last line on purpose: a catch-all mount registered before the API routes would
# swallow them. Everything above is declared, so "/" can now be the console.
_mount_console()
