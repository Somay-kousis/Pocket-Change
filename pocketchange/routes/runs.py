"""Runs started from the console: one sentence in, a tree of agents out.

What a run spends goes through the same steps as any payment from outside. A console that
spent money by a quieter route would be testing something other than the system.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from time import perf_counter
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from starlette.requests import Request as _Request

from .. import counterparties, events, funnel as funnels, holder, intake, running, token
from ..audit import Decision
from ..monitor import judges as monitor_judges
from ..policy import payee_list
from ..running import capabilities, have_model
from .authority import open_mandate
from .judging import MONITOR_ON, limit_from
from .paying import pay
from .shapes import MAX_RUN_PAISE, EventIn, IntakeRequest, PayRequest, RunRequest
from .who import bearer_token, because_stopped, identify, require_operator, sent, shows_a_token

router = APIRouter()


# How long a run may go without finishing before the console is told it has
# stalled. Generous: a wide tree with a live model and a live rail legitimately
# takes a while. This is a liveness signal, not a timeout on the work.
RUN_DEADLINE_SECONDS = 180.0

# audit seq -> (the leaf that paid, what it produced). Server-side only: these
# hold live tokens and keys, which is precisely why they never travel to a browser.
REPLAYABLE: dict[int, tuple["_Leaf", dict[str, Any]]] = {}
MAX_REPLAYABLE = 256

# A sliding window, per process. Cloud Run may run several instances, so this is
# a brake rather than a guarantee - and a brake is what the free tier needs.
RUN_WINDOW_SECONDS = 600
RUN_LIMIT = 8
_recent_runs: list[float] = []

# A run asks a model a few times and a question once, so there can be more of them.
INTAKE_LIMIT = 40
_recent_questions: list[float] = []
_runs_lock = threading.Lock()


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
    if not running.DEMO_TOKEN:
        return 0
    now = perf_counter()
    with _runs_lock:
        recent[:] = [t for t in recent if t > now - RUN_WINDOW_SECONDS]
        if len(recent) >= limit:
            return max(1, int(RUN_WINDOW_SECONDS - (now - recent[0])))
        recent.append(now)
    return 0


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
            + (leaves if req.monitor and monitor_judges(running.state.monitor) else 0))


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


@router.post("/intake")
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


@router.post("/runs")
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
    frozen = running.state.revocations.find()
    if frozen:
        reason, status, _ = because_stopped(frozen)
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
    root, mid = open_mandate(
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
            result = run.run(decompose, execute)
            try:
                _write_down_run(mid, req.task, result)
            except Exception as exc:  # noqa: BLE001
                events.bus.emit("root", events.BOUND_HIT, depth=0, fault=True, run_id=mid,
                                reason=f"{result.orders()} made, and the run's own entry could "
                                       f"not be written: {type(exc).__name__}")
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
        "monitor": ("gemini" if (req.monitor and monitor_judges(running.state.monitor))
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
                or limit_from("POCKETCHANGE_APPROVE_ABOVE_PAISE")
                or limit_from("POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE"))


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
    running.state.audit.append(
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
            running.state.counterparties.flag(websearch.attributable(supplier, url),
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
            asked = sent(PayRequest(**self.fields))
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
        "cart": {"node": node.id, "for": node.description[:500]},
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
    for old in list(REPLAYABLE)[:-MAX_REPLAYABLE]:
        REPLAYABLE.pop(old, None)
    REPLAYABLE[response.audit_seq] = (leaf, {
        "order_id": response.order_id,
        "amount_paise": response.amount_paise,
        "mandate_id": response.mandate_id,
        "audit_seq": response.audit_seq,
        "node": node.id,
    })
    return response.order_id


# What each open page costs is a queue and a connection, so this can be generous.
MAX_STREAMS = 200


@router.get("/stream")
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


@router.get("/events")
def recent_events(limit: Annotated[int, Query(ge=1, le=1_000)] = 200) -> dict[str, Any]:
    """The same buffer as one response, for anything that cannot hold a
    connection open - a test, a curl, a dashboard poll."""
    history = events.bus.history()
    return {
        "events": [e.as_dict() for e in history[-limit:]],
        "total": len(history),
        "dropped": events.bus.dropped,
    }


@router.post("/events")
def publish_event(request: Request, req: EventIn) -> dict[str, Any]:
    run_id = req.run_id
    if shows_a_token(request):
        caller, _ = identify(bearer_token(request), tool="events", context="the live view")
        run_id = caller.mandate_id
    else:
        require_operator(request, tool="events")
    if req.kind not in events.KINDS:
        raise HTTPException(400, f"unknown event kind: {req.kind}")
    event = events.bus.publish(events.Event(
        node_id=req.node_id, parent_id=req.parent_id,
        depth=req.depth, kind=req.kind, detail=req.detail, run_id=run_id))
    return {"published": True, "at": event.at.isoformat()}


@router.post("/replay/{audit_seq}")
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
    recorded = REPLAYABLE.get(audit_seq)
    if recorded is None:
        raise HTTPException(404, f"no replayable payment at audit seq {audit_seq}")

    leaf, first = recorded
    account = (token.read(leaf.bearer).envelopes or [(first["mandate_id"], 0)])[-1][0]
    before = running.state.ledger.state(account)

    shim = _Request({
        "type": "http", "method": "POST", "path": "/pay",
        "headers": [], "query_string": b"", "state": {},
    })
    response = pay(shim, leaf.request())
    after = running.state.ledger.state(account)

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
