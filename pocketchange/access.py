"""Who may call what, and what every answer carries.

A route is closed unless the table below says otherwise. It used to be the other
way round: each handler had to remember to ask for a credential, and the ones
that did not were the audit trail, the approvals queue and POST /runs, which
signs a mandate and spends it. tests/test_access.py fails when a route is added
without a line here, and a route that slips past that is still closed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .records import MemoryRecords, Records, delete, put

OPEN = "open"            # anyone. Nothing here names an amount, a party or a mandate
HOLDER = "holder"        # the caller proves itself with an AIP token, in the handler
OPERATOR = "operator"    # a person's decision. Never anyone else's, not even on a demo
CONSOLE = "console"      # what the console shows and starts: the operator's, or
                         # everyone's on a deployment that says it is a public demo

ACCESS: dict[tuple[str, str], str] = {
    ("GET", "/status"): OPEN,
    ("GET", "/healthz"): OPEN,
    ("GET", "/facts"): OPEN,
    ("GET", "/session"): OPEN,
    ("POST", "/session"): OPEN,          # checks the credential it is given
    ("DELETE", "/session"): OPEN,
    # A count and a hash, for people to keep. The more of them outside, the better.
    ("GET", "/audit/checkpoint"): OPEN,
    ("GET", "/audit/consistency"): OPEN,

    ("POST", "/pay"): HOLDER,
    ("POST", "/payout"): HOLDER,
    ("POST", "/delegate"): HOLDER,
    ("POST", "/revoke"): HOLDER,         # or the operator
    ("GET", "/mandates/{mandate_id}"): HOLDER,      # or the console
    ("POST", "/events"): HOLDER,         # a run, for its own tree. Or the operator

    ("POST", "/freeze"): OPERATOR,
    ("DELETE", "/freeze"): OPERATOR,
    ("POST", "/mandates"): OPERATOR,
    ("POST", "/approvals/{approval_id}"): OPERATOR,
    ("POST", "/agents"): OPERATOR,
    ("POST", "/agents/{name}/withdraw"): OPERATOR,
    ("GET", "/unsettled"): OPERATOR,
    ("POST", "/unsettled"): OPERATOR,
    # Not the console's, even on a demo. Anyone could queue a policy, and the
    # approval card then called it "your instruction".
    ("POST", "/standing"): OPERATOR,
    ("POST", "/standing/{order_id}/stop"): OPERATOR,
    ("GET", "/audit/lines"): OPERATOR,

    ("GET", "/audit"): CONSOLE,
    ("GET", "/audit/verify"): CONSOLE,
    ("GET", "/incident/{audit_seq}"): CONSOLE,
    ("GET", "/approvals"): CONSOLE,
    ("GET", "/counterparties"): CONSOLE,
    ("GET", "/agents"): CONSOLE,
    ("GET", "/agents/{name}"): CONSOLE,
    ("GET", "/standing"): CONSOLE,
    ("GET", "/events"): CONSOLE,
    ("GET", "/stream"): CONSOLE,
    ("POST", "/intake"): CONSOLE,
    ("POST", "/runs"): CONSOLE,
    ("POST", "/replay/{audit_seq}"): CONSOLE,
}

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


# --- signing in ----------------------------------------------------------------


COOKIE = "pc_session"
# A shared secret somebody typed is the likeliest thing to be guessed here.
MIN_CREDENTIAL_CHARS = 16


SHARED_OPERATOR = "operator"


def operators(shared_token: str, named: str) -> dict[str, str]:
    """Name -> SHA-256 of that person's token.

    `named` is POCKETCHANGE_OPERATORS: "asha:<64 hex>, ravi:<64 hex>". Only hashes
    are configured, so reading the configuration does not make anyone an operator.
    `shared_token` is the single POCKETCHANGE_OPERATOR_TOKEN, which still works and
    still cannot say who used it.
    """
    found = {}
    if len(shared_token) >= MIN_CREDENTIAL_CHARS:
        found[SHARED_OPERATOR] = hash_credential(shared_token)
    for entry in named.split(","):
        name, _, digest = entry.strip().partition(":")
        digest = digest.strip().lower()
        if name and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            found[name.strip()] = digest
    return found


def hash_credential(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def whose(token: str, known: dict[str, str]) -> str | None:
    """Compared against every entry, so the time taken does not say which matched."""
    offered, match = hash_credential(token), None
    for name, digest in known.items():
        if hmac.compare_digest(offered, digest):
            match = name
    return match


class Sessions:
    """A signed-in console, without the console holding the credential.

    The page used to keep the operator token in localStorage, where any script
    that ever ran on it could read it. Now it holds a cookie no script can see.

    The store keeps a hash of the session id, and a value that can only be
    recomputed by somebody who has both the id and the current credential. So a
    copy of the store signs nobody in, and changing the credential ends every
    session at once.
    """

    KIND = "sessions"
    LIFETIME = timedelta(hours=8)

    def __init__(self, records: Records | None = None) -> None:
        self._records = records if records is not None else MemoryRecords()

    def open(self, operator: str, secret: str) -> str:
        session = secrets.token_urlsafe(32)
        until = datetime.now(timezone.utc) + self.LIFETIME
        put(self._records, self.KIND, _name(session), {
            "operator": operator, "until": until.isoformat(), "proof": _proof(session, secret)})
        return session

    def holds(self, session: str, operators: dict[str, str]) -> str | None:
        """Whose session this is, if they are still an operator with that secret."""
        row = self._records.get(self.KIND, _name(session))
        if row is None or datetime.fromisoformat(row["until"]) <= datetime.now(timezone.utc):
            return None
        secret = operators.get(row["operator"])
        if secret is None or not hmac.compare_digest(row["proof"], _proof(session, secret)):
            return None
        return row["operator"]

    def end(self, session: str) -> None:
        delete(self._records, self.KIND, _name(session))

    def purge(self) -> None:
        now = datetime.now(timezone.utc)
        for key, row in self._records.all(self.KIND):
            if datetime.fromisoformat(row["until"]) <= now:
                delete(self._records, self.KIND, key)


def _name(session: str) -> str:
    return hashlib.sha256(session.encode()).hexdigest()


def _proof(session: str, credential: str) -> str:
    return hmac.new(session.encode(), credential.encode(), hashlib.sha256).hexdigest()


# --- callers nobody knows ------------------------------------------------------


STRANGERS_PER_MINUTE = 60


def clock() -> float:
    return time.monotonic()


class Strangers:
    """How many refusals of unknown callers get their own line in the audit.

    Every attempt with a made-up token became an entry with two thousand
    characters of the sender's choosing, so anyone who could reach the port could
    bury the record, or fill the disk it is on. The first sixty a minute are
    written down in full. The rest are refused just the same, and counted.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._since = clock()
        self._seen = self._missed = 0

    def note(self) -> tuple[bool, int]:
        """(write this one down?, how many earlier ones were not)"""
        with self._lock:
            missed = 0
            if clock() - self._since >= 60:
                missed, self._missed, self._seen = self._missed, 0, 0
                self._since = clock()
            self._seen += 1
            if self._seen > STRANGERS_PER_MINUTE:
                self._missed += 1
                return False, missed
            return True, missed


# --- every request, every answer -----------------------------------------------


class BodyLimit:
    """Refuse a body past the limit, whether or not it says how long it is.

    Checking Content-Length is not enough. A body sent in chunks has none, and it
    was read into memory to the end.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        detail = {"denied": f"request body over {self.max_bytes} bytes"}
        declared = Headers(scope=scope).get("content-length")
        if declared is not None and not (declared.isascii() and declared.isdigit()
                                         and int(declared) <= self.max_bytes):
            await JSONResponse({"detail": detail}, 413)(scope, receive, send)
            return
        seen = 0

        async def counted() -> Message:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.max_bytes:
                    raise HTTPException(413, detail)
            return message

        await self.app(scope, counted, send)


class DemoGate:
    """On a deployment with a demo token, every write has to carry it.

    Around the whole application rather than on each route, and that is the
    point: gating routes one at a time left POST /approvals open on the first
    pass. A rule that has to be remembered at each new route is a rule that will
    be forgotten at one of them.
    """

    def __init__(self, app: ASGIApp, token: Callable[[], str]) -> None:
        self.app, self.token = app, token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        wanted = self.token() if scope["type"] == "http" else ""
        if wanted and scope["method"] not in SAFE_METHODS:
            offered = (Headers(scope=scope).get("x-demo-token") or "").strip()
            # Bytes, not str: compare_digest raises TypeError on a non-ASCII str,
            # so one accented character in the header was a 500 instead of a 401.
            if not hmac.compare_digest(offered.encode(), wanted.encode()):
                await JSONResponse({"detail": {
                    "denied": "this deployment gates writes behind a demo token",
                    "hint": "send X-Demo-Token"}}, 401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class OwnHosts:
    """Answer only to our own names, when POCKETCHANGE_HOSTS lists them.

    A page on another site can have its name point at 127.0.0.1. To the browser
    that page and this gateway are then the same origin, and everything that
    relies on them being different stops working. The name it was reached by is
    still in the request.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        names = {n.strip().lower() for n in os.environ.get("POCKETCHANGE_HOSTS", "").split(",")}
        names.discard("")
        if scope["type"] == "http" and names:
            asked = (Headers(scope=scope).get("host") or "").strip().lower()
            name = asked if asked.endswith("]") else asked.rsplit(":", 1)[0]
            if name not in names:
                await JSONResponse({"detail": {"denied": "this gateway has another name"}},
                                   421)(scope, receive, send)
                return
        await self.app(scope, receive, send)


# Everything the console needs comes from this origin, so nothing else is
# allowed: no other site's script, style, font or image, and no framing. A string
# an agent managed to get onto the page unescaped has nowhere to load code from
# and nowhere to send what it finds.
CONTENT_POLICY = "; ".join((
    "default-src 'none'", "script-src 'self'", "style-src 'self'", "font-src 'self'",
    "img-src 'self'", "connect-src 'self'", "base-uri 'none'", "form-action 'none'",
    "frame-ancestors 'none'",
))

HEADERS = {
    "Content-Security-Policy": CONTENT_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=(), payment=()",
}


class SafeHeaders:
    """Put the headers above on every answer, errors included."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in HEADERS.items():
                    headers.setdefault(name, value)
                if "json" in headers.get("content-type", ""):
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, with_headers)
