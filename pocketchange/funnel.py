"""Recursive delegation: a task becomes a tree of narrower authorities.

The shape you asked for.

    task (any size)
      |
      +-- sub-task  budget/n, its own token, may decompose again
      |     +-- sub-sub-task   narrower still
      |     +-- ...
      +-- sub-task
      +-- ...

Every edge is a Biscuit block appended to the parent's token, so a child holds a
strict subset of its parent's authority and no holder anywhere in the tree can
widen anything. That part is cryptography and needs no trust.

A run goes in three steps, and no money moves before the third:

  plan    the whole tree is worked out as plain data. No token exists yet.
  check   every piece that would pay is held against what the rail accepts. If one
          is too big, nothing in the run is bought.
  pay     depth first. Each token is made when its turn comes, so its short life is
          spent on its own payment and not on waiting for eighty others.

It used to pay while it was still planning. Pens were bought, and then the server
they were for turned out to be above the rail's limit. And tokens were made for a
whole layer at once: with a payment taking 3.6 seconds, 61 of 81 had expired when
their turn came.

What needs care is *termination*. Unbounded recursion attached to a payment rail
is a machine for spending money, so seven bounds sit on it, deliberately
overlapping so that no single bug disables stopping:

  1  depth        cryptographic - the token itself refuses past max_depth
  2  budget floor the real terminator: below it a task is bought, not split
  3  fan-out      at most N children per node
  4  node budget  at most N nodes per run, and exhaustion REFUSES rather than
                  quietly returning a smaller tree
  5  cycles       a sub-task that restates an ancestor is a loop
  6  conservation children may not be allocated more than their parent holds
  7  rail limit   the most that one order may be

1 and 2 are ordinary termination: stop decomposing, do the work. 3-7 are faults
- a decomposer misbehaving or being manipulated, or settings that cannot buy what
was asked - and they refuse loudly. The difference matters, because a system that
treats "finished" and "gave up" the same way reports success for work it never did.

3-6 refuse one node, and the rest of the run goes on without it. 7 stops the run:
it says the settings are wrong, and whoever corrects them and starts again would
otherwise buy everything else a second time.

One piece is not a division. It is how a model says "this is one item", so it is
bought, and a chain of nodes with one child each cannot be made.

Sourcing from the open web (`best`) looks and writes down what it found. It does
not choose: nothing here reads the results, and a piece is bought from whoever it
would have been bought from without them.

Note what is NOT here: no model call. Splitting, allocating, attenuating and
bounding are arithmetic. The model is asked one question per branch node - what
are the sub-tasks? - and everything else in this file is free. That inversion is
what makes a hundred-node tree affordable.
"""

from __future__ import annotations

import unicodedata
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any, Callable, Iterator

from biscuit_auth import Biscuit, KeyPair

from . import events, holder, policy, token as tokens
from .marking import visible
from .policy import Grant, Operation

# --- sourcing: how a task finds what it is buying ---------------------------
#
# Orthogonal to scope (errand/target/standing). A task is a pair.

CATALOGUE = "catalogue"   # our own SKUs
SPECIFIC = "specific"     # a named supplier; no search
BEST = "best"             # look on the open web first, and write down what was found
SOURCINGS = frozenset({CATALOGUE, SPECIFIC, BEST})

# How much seller-controlled text each sourcing exposes the tree to, ordered.
# Our own catalogue is no external text at all; one named supplier is some; the
# open web is arbitrary text written by anyone who wants to be found.
EXPOSURE = {CATALOGUE: 0, SPECIFIC: 1, BEST: 2}


def narrowed(parent: str, child: str | None) -> str:
    """The child's sourcing, which may narrow the parent's but never widen it.

    The same rule the tokens follow, applied to the other axis of authority.
    A token cannot grant more than it holds; a sub-task cannot reach further
    for its goods than the task it came from.

    Both directions were broken, in opposite ways:

      * A decomposing model that answers "catalogue" for every child - which is
        what a schema defaulting to catalogue invites - silently dropped a
        person's "find the best price" one layer below the root. The instruction
        was recorded at the top of the tree and obeyed nowhere, so the
        zero-budget looker never ran on a model-driven run at all.

      * In the other direction, a model could move a branch from catalogue to
        best and put the tree in front of open-web text nobody authorised. That
        is a widening of exposure decided mid-run by the untrusted component.

    So None means inherit, a narrower value is honoured, and a wider one is
    clamped back to the parent's rather than obeyed.

    A named supplier is the exception: nothing narrows it. "Our own catalogue" is
    less exposure than "only from Meridian", and it is also not what was asked for.
    """
    if child is None or parent == SPECIFIC:
        return parent
    if EXPOSURE.get(child, 0) > EXPOSURE.get(parent, 0):
        return parent
    return child


def sourced(parent: "TaskNode", piece: "SubTask") -> tuple[str, str | None]:
    """Where a piece is bought, and from whom if that was said.

    A supplier the person named stays, whatever the decomposer answers. Only under
    `best` may a piece name one of its own, because only there did the person leave
    it open.
    """
    if parent.sourcing == SPECIFIC:
        return SPECIFIC, parent.supplier
    sourcing = narrowed(parent.sourcing, piece.sourcing)
    return sourcing, piece.supplier if sourcing == SPECIFIC else None


PENDING, DECOMPOSED, EXECUTED, REFUSED, ESCALATED = (
    "pending", "decomposed", "executed", "refused", "escalated")

# The shortest life a token is given, and the least its parent must have left when it
# is made, because a child cannot outlive its parent. The second is what one payment
# may take: a monitor has 25 seconds to answer, and the books take a few more.
SHORTEST_LIFE = 60
ENOUGH_LEFT = timedelta(seconds=45)

# Longer than any real purchase, and short enough for the gateway to take it as the
# reason for a payment. Found out here, and not when it is time to pay.
MAX_DESCRIPTION_CHARS = 1_000

SMALLEST_ORDER_PAISE = 100         # Razorpay takes nothing under a rupee
NODE_BUDGET = "node budget"
RAIL_LIMIT = "above the rail's per-order limit"


@dataclass(frozen=True)
class Bounds:
    """The limits. Defaults are the ones we settled on, not magic numbers.

    max_depth 8 - the token grows ~324 base64 chars per delegation, so a depth-8
    chain is ~3KB and still fits an HTTP header with room to spare.

    decompose_floor ₹5,000 - below this a task is done being split. This is the
    bound that actually ends the recursion: three agents deliberating over five
    thousand rupees costs more in model calls than the decision is worth.
    """

    max_depth: int = 8
    max_fanout: int = 6
    max_nodes: int = 256                  # lookers included
    decompose_floor_paise: int = 500_000  # ₹5,000
    # The payment rail refuses orders above its own limit. Razorpay rejected a
    # Rs 6,00,000 leaf outright: "Amount exceeds maximum amount allowed."
    #
    # This bound is the mirror image of the floor, and the pair is the whole
    # sizing story: the FLOOR stops splitting when a piece is small enough to
    # buy, and the CAP forces splitting while a piece is too big to pay for.
    # Without it a tree decomposes happily, pays some leaves, and fails partway
    # through - a half-executed run that only announces itself after money has
    # already moved.
    max_leaf_paise: int = 50_000_000  # ₹5,00,000

    def __post_init__(self) -> None:
        if not 1 <= self.max_depth <= 8:
            raise ValueError("max_depth must be 1..8; the gateway will not mint outside it")
        if self.max_fanout < 1 or self.max_nodes < 1:
            raise ValueError("fan-out and node budget must be positive")
        if self.max_leaf_paise <= self.decompose_floor_paise:
            raise ValueError(
                f"the rail cap ({self.max_leaf_paise}p) must exceed the decomposition "
                f"floor ({self.decompose_floor_paise}p), or no amount is payable"
            )


class FunnelError(Exception):
    """Base for the faults below."""


class BoundExceeded(FunnelError):
    """A plan broke one of bounds 3-6, or the critic refused it. The node is refused,
    not trimmed."""

    def __init__(self, bound: str, detail: dict[str, Any]) -> None:
        super().__init__(f"{bound}: {detail}")
        self.bound = bound
        self.detail = detail


class Escalated(FunnelError):
    """The payment is suspended awaiting a human, not refused.

    Worth its own type. The gateway answers an escalation with 202 and HOLDS the
    reservation, so the budget is neither spent nor returned - and a run that
    reports a held payment as a refusal tells the operator the money is back when
    it is not. Same distinction the bounds make between ordinary termination and
    a fault: collapsing the two is how a report becomes misleading while every
    individual number in it stays true.

    `approval_id` is the question a person has to answer. There is none when it is
    the rail that has not said what happened.
    """

    def __init__(self, reason: str, *, approval_id: str | None = None) -> None:
        super().__init__(reason)
        self.approval_id = approval_id


@dataclass(frozen=True)
class CriticVerdict:
    """What a critic thought of one proposed decomposition.

    It approves or it refuses, and there is nothing in between. `approve=False`
    refuses the node the way any fault bound does; a critic that raises, times out,
    or is absent leaves the run exactly as it would have been. Judgement is a second
    layer here, never a prerequisite - if it became one, a model outage would stop
    all spending, which is the dependency this architecture exists to avoid.
    """

    approve: bool
    reason: str = ""
    confidence: float = 0.0


@dataclass(frozen=True)
class SubTask:
    """What a decomposer proposes. Plain data - it has not been granted anything.

    `sourcing=None` means inherit. A sub-task of "buy from the best available
    supplier" is itself sourced that way unless it says otherwise, and a
    sub-task of "buy from Meridian" is bought from Meridian. Defaulting to
    `catalogue` instead would silently drop the parent's instruction one layer
    down, which is how a tree ends up sourcing from somewhere nobody chose.
    """

    description: str
    budget_paise: int
    sourcing: str | None = None
    supplier: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.description, str) or not policy.plain_text(self.description):
            raise ValueError("a sub-task with no description cannot be audited")
        if len(self.description) > MAX_DESCRIPTION_CHARS:
            raise ValueError(f"a description of {len(self.description)} characters")
        self.description.encode()                # half a character cannot be signed
        # Not a number is not less than nought, and it is not more than the budget
        # either, so it used to pass every check there is.
        if type(self.budget_paise) is not int:
            raise ValueError(f"a budget is whole paise, not {self.budget_paise!r}")
        if self.budget_paise < 0:
            raise ValueError(f"negative budget: {self.budget_paise}")
        if self.sourcing is not None and self.sourcing not in SOURCINGS:
            raise ValueError(f"unknown sourcing {self.sourcing!r}")
        if self.sourcing == SPECIFIC and not self.supplier:
            raise ValueError("sourcing 'specific' must name a supplier")
        if self.supplier is not None:
            policy.payee_list((self.supplier,))


@dataclass
class TaskNode:
    """One task, and the authority granted to carry it out.

    It is planned first and has no token then. Most are given one when it is their
    turn to pay, or to hand something on.
    """

    id: str
    parent_id: str | None
    depth: int
    description: str
    budget_paise: int
    token: Biscuit | None = None
    sourcing: str = CATALOGUE
    supplier: str | None = None
    # The key this node's token is made out to. Made for this node, used to sign
    # its one payment or its children's blocks, and gone with the run. The root
    # has none: it is the person's mandate, and it never pays.
    key: KeyPair | None = None
    children: list["TaskNode"] = field(default_factory=list)
    # A zero-budget looker attached to a node that sources from the open web.
    # Kept apart from `children` deliberately: a helper is not a sub-task, and
    # folding it in would make a paying leaf stop counting as a leaf.
    helpers: list["TaskNode"] = field(default_factory=list)
    state: str = PENDING
    # True for a zero-budget looker. It is a node - it spawns, it is granted, it
    # appears in the stream - but it is not a piece of the work, so it is not
    # counted as a leaf.
    is_helper: bool = False
    refusal: str | None = None
    result: Any = None
    # What the payment came to, when whoever paid says so. It can be less than the budget.
    paid_paise: int | None = None
    # A branch hands authority on, and a leaf uses it. Settled when it is planned.
    hands_on: bool = False
    context: str = ""
    expires: datetime | None = None      # of this token, or of one above it if that is sooner

    def signed(self, tool: str, body: dict[str, Any]) -> str:
        """Its token, made good for exactly this request, to send along with it."""
        if self.key is None:
            return tokens.serialize(self.token)
        return tokens.serialize(self.token.append_third_party(
            self.key.public_key, holder.request_block(self.token, self.key, tool=tool, body=body)))

    def may(self, op: Operation) -> None:
        """Ask this node's token about one operation, as its own agent would.

        Raises what the gateway would raise. Without the signature everything is
        refused, and a check that a leaf cannot delegate would pass for the wrong
        reason.
        """
        if self.key is None:
            tokens.verify(self.token, op)
            return
        block = holder.request_block(self.token, self.key, tool=op.tool, body={})
        tokens.verify(self.token.append_third_party(self.key.public_key, block), op,
                      asked=holder.digest(op.tool, {}))

    @property
    def is_leaf(self) -> bool:
        return not self.children

    def walk(self) -> Iterator["TaskNode"]:
        yield self
        for helper in self.helpers:
            yield from helper.walk()
        for child in self.children:
            yield from child.walk()

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "parent_id": self.parent_id, "depth": self.depth,
            "description": self.description, "budget_paise": self.budget_paise,
            "sourcing": self.sourcing, "supplier": self.supplier,
            "state": self.state, "refusal": self.refusal,
            "helpers": [h.as_dict() for h in self.helpers],
            "children": [c.as_dict() for c in self.children],
        }


def _token_facts(tok: Biscuit) -> dict[str, Any]:
    """What a token IS, without handing anyone the token.

    The Datalog source of each block is a statement of constraints - it says what
    this holder may do, and showing it is the clearest possible evidence that the
    narrowing is real rather than bookkeeping. The signed base64 is a different
    thing entirely: a bearer credential. A `pay` token in a browser is spendable
    by anyone who opens devtools or watches a screen recording, so it never
    leaves this process.

    Size is included because it is the honest cost of the design: roughly 324
    base64 characters per delegation.
    """
    return {
        "blocks": [
            (tok.block_source(i) or "").strip()
            for i in range(tok.block_count())
        ],
        "token_bytes": len(tokens.serialize(tok)),
    }


def _normalise(text: str) -> str:
    """For cycle detection. Case, punctuation and spacing are not the point.

    Letters, marks and digits of any script are. Only a to z used to count, so every
    phrase in Hindi or Tamil became the same empty string and was refused as a loop.
    """
    plain = visible(unicodedata.normalize("NFKC", text), "").casefold()
    kept = (c if unicodedata.category(c)[0] in "LMN" else " " for c in plain)
    return " ".join("".join(kept).split())


class Funnel:
    """Plans the tree, holds the bounds, pays for it, narrates as it goes."""

    def __init__(
        self,
        root_token: Biscuit | None,
        *,
        description: str,
        budget_paise: int,
        bounds: Bounds | None = None,
        bus: events.EventBus | None = None,
        sourcing: str = CATALOGUE,
        supplier: str | None = None,
        ttl_seconds: int = 1800,
        run_id: str | None = None,
        search: Callable[[TaskNode], Any] | None = None,
        critic: Callable[[TaskNode, list[SubTask]], CriticVerdict] | None = None,
    ) -> None:
        self.bounds = bounds or Bounds()
        # Optional: a node sourcing from the open web gets a zero-budget looker
        # first. Left unset, `best` behaves like `catalogue` rather than
        # pretending to have searched. What a looker finds is kept on its node, and
        # nothing chooses from it.
        self.search = search
        # Optional judgement on a decomposition, before any authority is minted
        # from it. A callable, like `decompose` and `search`, so this layer never
        # learns whether a model produced the answer - which is what keeps
        # eval/funnel.py able to drive 121 nodes with no model at all.
        self.critic = critic
        self.critiques: list[tuple[str, str]] = []
        # Plans that went ahead because the critic did not answer.
        self.unreviewed = 0
        self.reviewed = 0
        # Which bound stopped what. Not in `refusals` alone: a looker that there was
        # no room for is not a refusal, and it did not happen all the same.
        self.stopped: dict[str, list[str]] = {}
        self.bus = bus if bus is not None else events.bus
        # Stamped on every event this run emits. Node ids are tree-local, so
        # without it two concurrent runs on one gateway draw as one tree.
        self.run_id = run_id
        self.ttl_seconds = ttl_seconds
        self.refusals: list[tuple[str, str]] = []
        self.escalations: list[tuple[str, str]] = []
        self.approvals: list[str] = []
        self._nodes = 1
        if sourcing == SPECIFIC and not (supplier or "").strip():
            raise ValueError("sourcing 'specific' must name a supplier")
        self.root = TaskNode(
            id="root", parent_id=None, depth=0, description=description,
            budget_paise=budget_paise, token=root_token, sourcing=sourcing,
            supplier=(supplier or "").strip() or None, hands_on=True,
        )
        self._by_id = {self.root.id: self.root}
        self._looks_for: dict[str, TaskNode] = {}      # a leaf's id, and its looker
        self._emit(self.root, events.SPAWNED, budget_paise=budget_paise,
                   description=description, sourcing=sourcing,
                   supplier=self.root.supplier)

    # --- narration ---------------------------------------------------------

    def _emit(self, node: TaskNode, kind: str, **detail: Any) -> None:
        self.heard_at = perf_counter()        # so that slow can be told from stopped
        self.bus.emit(node.id, kind, parent_id=node.parent_id,
                      depth=node.depth, run_id=self.run_id, **detail)

    # --- bounds ------------------------------------------------------------

    @property
    def node_count(self) -> int:
        return self._nodes

    def can_split(self, node: TaskNode) -> tuple[bool, str]:
        """Should this node decompose, or is it already as small as it should get?

        Both answers are success. This is bounds 1 and 2 - the ordinary end of
        the recursion, not a fault.
        """
        if node.depth >= self.bounds.max_depth:
            return False, "at max_depth; this node acts, it does not delegate"
        if node.budget_paise < self.bounds.decompose_floor_paise:
            return False, "below the decomposition floor; too small to be worth splitting"
        return True, ""

    def _above(self, node: TaskNode) -> TaskNode | None:
        return self._by_id.get(node.parent_id) if node.parent_id else None

    def _ancestors(self, node: TaskNode) -> list[str]:
        out: list[str] = []
        current: TaskNode | None = node
        while current is not None:
            out.append(_normalise(current.description))
            current = self._above(current)
        return out

    def _check(self, node: TaskNode, subtasks: list[SubTask]) -> None:
        b = self.bounds
        if len(subtasks) > b.max_fanout:
            raise BoundExceeded("fan-out", {"asked": len(subtasks), "limit": b.max_fanout})
        self._check_room(len(subtasks))
        total = sum(s.budget_paise for s in subtasks)
        if total > node.budget_paise:
            # Cryptographically this cannot overspend - the chain caps each child
            # and the shared ledger caps the tree. But it means the decomposer
            # believes it has more than it does, and acting on that belief is how
            # a plan half-executes and stops.
            raise BoundExceeded("conservation", {
                "allocated": total, "available": node.budget_paise})
        if len(subtasks) == 1 and node.budget_paise - total < policy.RUPEE:
            # One item, and of course it is called what the task is called. Within a
            # rupee, because a model is shown whole rupees and can only answer in them.
            return
        seen = set(self._ancestors(node))
        for s in subtasks:
            key = _normalise(s.description)
            if key in seen:
                raise BoundExceeded("cycle", {"description": s.description})
            seen.add(key)

    def _check_room(self, wanted: int) -> None:
        if self._nodes + wanted > self.bounds.max_nodes:
            raise BoundExceeded(NODE_BUDGET, {
                "used": self._nodes, "asked": wanted, "limit": self.bounds.max_nodes})

    # --- the plan: plain data, no authority --------------------------------

    def plan(self, decompose: Callable[[TaskNode], list[SubTask]]) -> None:
        """Work out the whole tree, and refuse what cannot be paid for.

        Breadth-first on purpose: it makes the live view legible (a layer appears at
        a time rather than one deep spike), and it means the node budget is spent on
        breadth near the root rather than exhausted inside the first branch it
        wanders into.
        """
        queued: deque[TaskNode] = deque([self.root])
        while queued:
            node = queued.popleft()
            try:
                queued.extend(self._plan_one(node, decompose))
            except BoundExceeded as exc:
                if exc.bound != "critic":
                    self.stopped.setdefault(exc.bound, []).append(node.id)
                self._refuse(node, exc.bound, **exc.detail)
        if self._check_the_rail():
            self._plan_lookers()

    def _plan_one(self, node: TaskNode,
                  decompose: Callable[[TaskNode], list[SubTask]]) -> list[TaskNode]:
        """Divide one node, or settle that it is one purchase. Returns what may still divide."""
        splittable, why = self.can_split(node)
        if not splittable:
            self._emit(node, events.BOUND_HIT, reason=why, fault=False)
            if node is self.root:
                self._plan_payer(node)
            return []
        try:
            subtasks = decompose(node)
            if not isinstance(subtasks, (list, tuple)) \
                    or not all(isinstance(s, SubTask) for s in subtasks):
                raise ValueError("the answer is not a list of sub-tasks")
            if any(s.budget_paise == 0 for s in subtasks):
                raise ValueError("a sub-task with no budget cannot buy anything")
        except Exception as exc:  # noqa: BLE001 - a decomposer is untrusted
            self._refuse(node, f"decomposition failed: {exc}")
            return []

        if not subtasks:
            # Nothing to split into is a legitimate answer: the task is
            # already atomic. Do it.
            self._check_room(1)
            self._emit(node, events.BOUND_HIT, fault=False,
                       reason="decomposer returned no sub-tasks; task is atomic")
            self._plan_payer(node)
            return []
        if len(subtasks) > 1:
            return self._plan_children(node, list(subtasks))
        self._approve(node, list(subtasks))
        self._emit(node, events.BOUND_HIT, reason="it did not divide: one piece", fault=False)
        self._plan_payer(node, subtasks[0])
        return []

    def _approve(self, node: TaskNode, subtasks: list[SubTask]) -> None:
        self._check(node, subtasks)
        self._criticise(node, subtasks)

    def _plan_children(self, node: TaskNode, subtasks: list[SubTask]) -> list[TaskNode]:
        self._approve(node, subtasks)
        children = []
        for i, sub in enumerate(subtasks, start=1):
            sourcing, supplier = sourced(node, sub)
            child = TaskNode(
                f"{node.id}.{i}", node.id, node.depth + 1, sub.description, sub.budget_paise,
                sourcing=sourcing, supplier=supplier,
                context=f"sub-task of {node.id}: {sub.description}")
            child.hands_on, _ = self.can_split(child)
            children.append(child)
        self._divided(node, children)
        return children

    def _plan_payer(self, node: TaskNode, piece: SubTask | None = None) -> None:
        """One narrowed child to carry out a task that did not divide.

        The mandate must never be the thing that pays. It is the human's own
        authority: unattenuated, holding every capability, capped only by the
        ceiling. Letting it settle a payment directly is precisely "hand the
        agent your wallet", and it happened the first time a live model answered
        that a task was atomic - the root paid the entire budget in one
        transaction with nothing narrowed and no leaf bound in sight.

        A branch further down is no different. It holds `delegate`, so the gateway
        refuses its payments, and three laptops that did not divide could not be
        bought at all.

        So a node that will act and is not a leaf gets exactly one child, granted
        ("pay",). Deliberately a leaf whatever the floor says: we have already
        decided this work is not being split.
        """
        sourcing, supplier = sourced(node, piece) if piece else (node.sourcing, node.supplier)
        description = piece.description if piece else node.description
        self._divided(node, [TaskNode(
            f"{node.id}.1", node.id, node.depth + 1, description,
            piece.budget_paise if piece else node.budget_paise,
            sourcing=sourcing, supplier=supplier,
            context=f"sole payer for {node.id}, which did not divide: {description}")])

    def _divided(self, node: TaskNode, children: list[TaskNode]) -> None:
        for child in children:
            self._add(child, sourcing=child.sourcing, supplier=child.supplier)
        node.children = children
        node.state = DECOMPOSED
        self._say_divided(node)

    def _add(self, node: TaskNode, **detail: Any) -> None:
        self._nodes += 1
        self._by_id[node.id] = node
        self._emit(node, events.SPAWNED, description=node.description,
                   budget_paise=node.budget_paise, **detail)

    def _say_divided(self, node: TaskNode) -> None:
        self._emit(node, events.DECOMPOSED, children=len(node.children),
                   allocated=sum(c.budget_paise for c in node.children))

    def _check_the_rail(self) -> bool:
        """True when the rail would take every order in this plan.

        The floor and the depth cap both stop the recursion, and neither knows
        what a payment processor will take: Razorpay refused a Rs 6,00,000 leaf
        outright. Since the floor always sits below this cap, an oversized node
        keeps splitting on its own - so it gets here by running out of depth, or by
        being one item, and there is nothing left to try.

        Then nothing is bought. The rail would refuse that one anyway, after its
        siblings had been paid for, and what it takes to correct it is another run.
        """
        waiting = [n for n in self.root.walk() if n.state == PENDING]
        too_big = [n for n in waiting if n.budget_paise > self.bounds.max_leaf_paise
                   or n.budget_paise < SMALLEST_ORDER_PAISE]
        for node in too_big:
            small = node.budget_paise < SMALLEST_ORDER_PAISE
            self.stopped.setdefault("rail limit", []).append(node.id)
            self._refuse(
                node, RAIL_LIMIT,
                amount_paise=node.budget_paise, limit_paise=self.bounds.max_leaf_paise,
                hint=("an order is at least one rupee" if small else
                      "raise max_depth or widen fan-out so the leaves come out smaller"),
            )
        if not too_big:
            return True
        why = (f"not bought: {too_big[0].id} is outside what the rail takes in one order, "
               "so nothing in this run was paid for")
        for node in waiting:
            if node.state == PENDING:
                node.state, node.refusal = REFUSED, why
                self._emit(node, events.DENIED, reason=why)
        return False

    def _plan_lookers(self) -> None:
        """A looker for each piece that is sourced from the open web, while there is room.

        Last, so that looking never takes the place of something to buy. They used not
        to be counted at all: a run held to 128 nodes had 202. Without one the piece is
        bought just the same, since nothing chooses from what a looker finds.
        """
        if self.search is None:
            return
        for node in [n for n in self.root.walk() if n.state == PENDING and n.sourcing == BEST]:
            if self._nodes < self.bounds.max_nodes:
                self._plan_looker(node)
            else:
                self.stopped.setdefault(NODE_BUDGET, []).append(f"{node.id}~search")
                self._emit(node, events.BOUND_HIT, fault=False, limit=self.bounds.max_nodes,
                           reason="the run is full: this is bought without looking first")

    def _plan_looker(self, node: TaskNode) -> TaskNode:
        branch = self._above(node) or node
        looker = TaskNode(
            f"{node.id}~search", branch.id, node.depth,
            f"look for a source for: {node.description}", 0,
            sourcing=node.sourcing, is_helper=True,
            context=f"sourcing for {node.id}: may look, may not spend")
        branch.helpers.append(looker)
        self._looks_for[node.id] = looker
        # Flagged explicitly rather than left to be inferred from the id. A
        # consumer matching on "ends with .search" broke silently the moment the
        # looker became a sibling and its id gained a ~ instead of a dot.
        self._add(looker, sourcing=node.sourcing, helper=True, sources_for=node.id)
        return looker

    def _criticise(self, node: TaskNode, subtasks: list[SubTask]) -> None:
        """Judge a decomposition before it becomes part of the plan.

        Placed after `_check` on purpose. The bounds are arithmetic, cheap and
        certain; a decomposition that breaks conservation is refused without
        spending a model call on it. Only a plan that is structurally sound gets
        the expensive question asked of it.

        What the bounds cannot see: whether the sub-tasks have anything to do
        with what the human authorised. A decomposer that drifts, or is steered,
        into plausible-but-wrong work passes fan-out, node budget, conservation
        and cycles without touching any of them.
        """
        if self.critic is None:
            return
        try:
            verdict = self.critic(node, subtasks)
        except Exception as exc:  # noqa: BLE001
            # The trust boundary. A critic that is unreachable, slow or broken
            # must leave the run identical to one with no critic configured.
            self.unreviewed += 1
            self._emit(node, events.BOUND_HIT, fault=False,
                       reason=f"critic unavailable, proceeding: {type(exc).__name__}")
            return

        self.reviewed += 1
        if not isinstance(verdict, CriticVerdict) or type(verdict.approve) is not bool:
            # It answered, and there is no telling what. That is not a yes.
            verdict = CriticVerdict(False, "the critic's answer could not be read")
        if verdict.approve:
            return

        self.critiques.append((node.id, verdict.reason))
        raise BoundExceeded("critic", {
            # Not "reason": _refuse(node, reason, **detail) already takes that
            # name, and the collision is a TypeError at the worst moment.
            "critique": verdict.reason,
            "confidence": verdict.confidence,
            "subtasks": [s.description for s in subtasks],
        })

    def _refuse(self, node: TaskNode, reason: str, **detail: Any) -> None:
        node.state = REFUSED
        node.refusal = reason
        self.refusals.append((node.id, reason))
        self._emit(node, events.BOUND_HIT, reason=reason, fault=True, **detail)

    # --- authority: one token at a time ------------------------------------

    def split(self, node: TaskNode, subtasks: list[SubTask]) -> list[TaskNode]:
        """Divide one node and give each child its token at once. A run does not do
        this: it plans everything first."""
        if not subtasks:
            raise BoundExceeded("empty decomposition", {"node": node.id})
        for child in self._plan_children(node, subtasks):
            self._grant(child)
        return node.children

    def search_child(self, node: TaskNode) -> TaskNode:
        """A looker with no money, SIBLING to the node it sources for.

        Granted ("search",) and a budget of zero, so the agent that reads the
        most hostile text in the system is, by construction, the one that cannot
        spend. Datamarking the results is defence in depth; this is the defence.

        Sibling, not child, and that word is the whole design. Attenuation is
        monotonic: a child holds a subset of its parent. Hanging the looker off
        the paying node therefore requires the PAYER to hold `search` before its
        child can inherit it - which is the shopper/payer chain this project
        already proved unsafe once, rebuilt by accident. Attenuating from the
        parent branch instead keeps read and pay in two tokens that never meet.
        """
        looker = self._plan_looker(node)
        self._grant(looker)
        return looker

    def _grant(self, node: TaskNode) -> None:
        """Attenuate the parent's token for this node, now that it is needed.

        A BRANCH holds what its subtree may need to be granted; a LEAF is narrowed
        to exactly one capability. This is forced by monotonic attenuation, and
        getting it wrong is subtle: a parent without `pay` cannot grant `pay`, so a
        branch necessarily carries pay and search together. That combination is
        exactly what must never execute. The gateway refuses whatever holds
        `delegate`, which is policy rather than cryptography, and a branch is named
        as a broker so that a person can see it.

        A leaf does not get `delegate`. It is cryptographically unable to grow the
        tree, which means a compromised leaf cannot manufacture accomplices - it can
        only misspend the small budget it was handed.

        A branch whose token is about to run out gets another one from its own
        parent. Each block is an account of its own in the ledger, so a second block
        with the same budget would be the same money twice. It carries only what has
        not been handed on yet: the two together allow what was planned and no more,
        except in the seconds that the first still has, and then the branch above is
        the limit. The other way out was tokens that live longer, and a stolen one
        is worth as much as the time it has. What this costs: withdrawing a branch's
        first block does not withdraw its second. Nobody outside this process is
        given a branch's token, and stopping the mandate stops all of them.
        """
        above = self._above(node) or self.root
        self._ready_to_hand_on(above)
        again = node.token is not None
        tools = (("search",) if node.is_helper else
                 ("delegate", "pay", "search") if node.hands_on else ("pay",))
        budget = self._still_to_hand_on(node)
        level = node.depth + 1 if node.is_helper else node.depth
        expires = datetime.now(timezone.utc) + timedelta(
            seconds=max(SHORTEST_LIFE, self.ttl_seconds // 2 ** level))
        key = KeyPair()
        node.token = tokens.attenuate(
            above.token,
            to=f"agent://pocketchange/{'broker/' if node.hands_on else ''}{node.id}",
            # Whatever is for one supplier can pay that one and no other.
            grant=Grant(tools=tools, budget_paise=budget, expires=expires,
                        payees=(node.supplier,) if node.supplier else None,
                        holder=holder.public(key)),
            context=node.context, signer=above.key)
        node.key = key
        node.expires = min(expires, above.expires or expires)
        self._emit(node, events.GRANTED, budget_paise=budget, tools=list(tools),
                   expires=node.expires.isoformat(), token_depth=tokens.depth_of(node.token),
                   # A branch holds `pay` and `search` in order to CONFER them, and
                   # the gateway refuses it either. Without this flag a reader sees
                   # the same chips on a broker and on an agent that does both.
                   broker=node.hands_on,
                   **({"note": "its token was running out; this is for what is left"}
                      if again else {}),
                   **_token_facts(node.token))
        if node.children:
            # Said again, because "granted" is the last thing anybody heard of it, and
            # a console that goes by that shows a branch that never finishes.
            self._say_divided(node)

    def _ready_to_hand_on(self, node: TaskNode) -> None:
        """A parent's token must outlast what its child is about to do."""
        if node is self.root:
            return                      # the person's own. Nothing here can renew it.
        if node.expires is None or node.expires - datetime.now(timezone.utc) < ENOUGH_LEFT:
            self._grant(node)

    def _still_to_hand_on(self, node: TaskNode) -> int:
        """What a node's next token has to cover: all of it, or what is not given out yet."""
        if node.state == REFUSED:
            return 0
        if node.token is None:
            return node.budget_paise
        return sum(self._still_to_hand_on(child) for child in node.children)

    # --- running -----------------------------------------------------------

    def run(
        self,
        decompose: Callable[[TaskNode], list[SubTask]],
        execute: Callable[[TaskNode], Any],
    ) -> "FunnelResult":
        """Plan, check, then pay, depth first: a branch is finished before the next
        one is opened, so its token is needed for as short a time as possible."""
        self.plan(decompose)
        for node in [n for n in self.root.walk() if n.state == PENDING and not n.is_helper]:
            self._buy(node, execute)
        return FunnelResult(root=self.root, refusals=list(self.refusals),
                            escalations=list(self.escalations),
                            critiques=list(self.critiques), unreviewed=self.unreviewed,
                            reviewed=self.reviewed, stopped=dict(self.stopped),
                            approvals=list(self.approvals),
                            nodes=self._nodes, bounds=self.bounds)

    def _look(self, looker: TaskNode) -> None:
        """What it finds is kept and not used. A search that failed says that it failed:
        "0 results" would say that somebody looked."""
        try:
            self._grant(looker)
            self._emit(looker, events.SEARCHING, query=looker.description)
            looker.result = self.search(looker)
            found = len(looker.result or [])
        except Exception as exc:  # noqa: BLE001 - the web is not ours
            looker.state = REFUSED
            looker.refusal = f"the search failed: {exc}"
            self._emit(looker, events.DENIED, reason=looker.refusal)
            return
        looker.state = EXECUTED
        self._emit(looker, events.SETTLED, result=f"{found} results")

    def _buy(self, node: TaskNode, execute: Callable[[TaskNode], Any]) -> None:
        if node.id in self._looks_for:
            self._look(self._looks_for[node.id])      # before its token, whose time is short
        try:
            self._grant(node)
            self._emit(node, events.PAYING, amount_paise=node.budget_paise,
                       sourcing=node.sourcing, supplier=node.supplier)
            node.result = execute(node)
        except Escalated as exc:
            node.state = ESCALATED
            node.refusal = str(exc)
            self.escalations.append((node.id, str(exc)))
            if exc.approval_id:
                self.approvals.append(exc.approval_id)
            self._emit(node, events.ESCALATED, reason=str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - the rail and the gateway both refuse
            node.state = REFUSED
            node.refusal = str(exc)
            self.refusals.append((node.id, str(exc)))
            self._emit(node, events.DENIED, reason=str(exc))
            return
        node.state = EXECUTED
        self._emit(node, events.SETTLED, result=node.result)


@dataclass(frozen=True)
class FunnelResult:
    """What the run produced, including what it refused to do.

    `refusals` is not an afterthought. A tree that hit its node budget looks
    exactly like a smaller tree unless the run says so, and "covered everything"
    is the most expensive wrong belief this system could produce.
    """

    root: TaskNode
    refusals: list[tuple[str, str]]
    nodes: int
    bounds: Bounds
    escalations: list[tuple[str, str]] = field(default_factory=list)
    # Plans a critic refused, kept apart from `refusals` because the reason is a
    # judgement rather than a bound being exceeded.
    critiques: list[tuple[str, str]] = field(default_factory=list)
    # How many plans the critic never answered about. Not a fault, and not a
    # review either.
    unreviewed: int = 0
    reviewed: int = 0                    # and how many it did, the refused ones included
    # Each bound that stopped something, and the nodes it stopped.
    stopped: dict[str, list[str]] = field(default_factory=dict)
    # The questions a person has to answer before the rest of this is paid.
    approvals: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Neither refused nor still waiting on a person.

        An escalation is not a refusal, but it is not done either - the money is
        held, not returned - so a run with one outstanding is incomplete.
        """
        return not self.refusals and not self.escalations

    @property
    def leaves(self) -> list[TaskNode]:
        """Task nodes that did the work. Lookers are not part of the work."""
        return [n for n in self.root.walk() if n.is_leaf and not n.is_helper]

    @property
    def executed(self) -> list[TaskNode]:
        return [n for n in self.root.walk()
                if n.state == EXECUTED and not n.is_helper]

    @property
    def not_bought(self) -> list[TaskNode]:
        """Every piece that was planned and not paid for. `refusal` says why.

        A branch that was refused is one piece here: what it would have been split
        into was never worked out.
        """
        return [n for n in self.leaves if n.state != EXECUTED]

    def orders(self) -> str:
        """How many payments were made, and on how many mandates.

        A count alone reads as a history. Thirty-four orders from one mandate are one
        person's decision, not thirty-four.
        """
        made = self.executed
        if len(made) < 2:
            return f"{len(made)} order{'' if made else 's'}"
        mandates = len({tokens.mandate_id(n.token) for n in made})
        return f"{len(made)} orders from {mandates} mandate{'' if mandates == 1 else 's'}"

    def committed_paise(self) -> int:
        """What was paid. The budget stands in where nobody said, as with a scripted payer."""
        return sum(n.budget_paise if n.paid_paise is None else n.paid_paise
                   for n in self.executed)

    def summary(self) -> dict[str, Any]:
        depths = [n.depth for n in self.root.walk()]
        return {
            "nodes": self.nodes,
            "max_depth_reached": max(depths) if depths else 0,
            "leaves": len(self.leaves),
            "executed": len(self.executed),
            "refused": len(self.refusals),
            "escalated": len(self.escalations),
            "complete": self.complete,
            "committed_paise": self.committed_paise(),
        }
