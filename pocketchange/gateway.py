"""The policy enforcement point. Holds the only real payment credential.

Everything the agent wants to do passes through here, and the order the checks
run in *is* the specification. Cheap cryptography first, expensive state last, so
a forged token never reaches the database and a denied payment never reaches
Razorpay.

  1  who        the token, its signatures, whether it was stopped, and the key that holds it
  2  may it     expiry, depth, scope, payee and the budget in the token
  3  again?     the same payment gets its first receipt, and a refused one its refusal
  4  the hold   the mandate and every delegated budget at once, under one lock
  5  should it  a person's own limits, then the monitor
  6  the rail   the only place a credential is used
  7  write down the ledger, the receipt and the audit, whichever way it went

This file puts the parts together. The routes are in routes/, by what they are for, and
the steps above are in routes/paying.py.

Every path is fail-closed: an exception anywhere denies, and every denial is
written to the audit trail with its reason. A log that only records successes
cannot show that an attack was stopped.
"""

from __future__ import annotations

import json
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from anyio import to_thread
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import access, running, settlement
from .audit import AuditUnavailable
from .ledger import LedgerUnavailable
from .records import StoreUnavailable
from .routes.books import sweep_expired
from .routes.who import for_the_console, forget_old_signatures
from .routes import authority, paying, people, reading, runs

log = logging.getLogger("pocketchange")

# How often the gateway goes through its own unfinished business.
SWEEP_SECONDS = 30.0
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
                sweep_expired()
                settlement.recover(running.state)
                running.state.replays.purge()
                running.state.sessions.purge()
                running.state.revocations.purge()
                running.state.approvals.purge()
                forget_old_signatures()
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
    for_the_console(request)


app = FastAPI(
    title="Pocket Change",
    description="Bounded, revocable spending authority for AI agents.",
    version="1.0.0",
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
app.add_middleware(access.DemoGate, token=lambda: running.DEMO_TOKEN)
app.add_middleware(access.BodyLimit, max_bytes=MAX_BODY_BYTES)
app.add_middleware(access.OwnHosts)
app.add_middleware(access.SafeHeaders)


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


for part in (authority, paying, people, reading, runs):
    app.include_router(part.router)
# Last on purpose: a catch-all mount in front of the routes would swallow them.
_mount_console()
