"""What can be sent to the gateway, and the limits on all of it.

Money is a strict integer here. Lax parsing turned `true` into one paisa and "100" into
a hundred, and a value past i64 reached Biscuit and came back as a 500. Unknown fields
are refused, not ignored: a request carrying one this gateway does not understand is a
mismatch, and dropping it is how a caller comes to believe that a limit applied.
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from .. import intake
from ..idempotency import MAX_MANDATE_LIFETIME, canonical
from ..policy import MAX_PAYEES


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

    @field_validator("task")
    @classmethod
    def _says_something(cls, task: str) -> str:
        if not any(c.isalnum() for c in task):
            raise ValueError("a task has to say what to buy")
        return task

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


class FreezeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=300)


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


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: str = Field(pattern="^(approve|deny)$")
    digest: str | None = Field(
        default=None, max_length=64,
        description="What was decided on, from GET /approvals. A yes needs it.")
    by: str = Field(default="human", min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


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


class StandingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1, max_length=1_000)
    department: str = Field(min_length=1, max_length=100)
    period: str = Field(default="month", pattern="^(week|month|quarter)$")
    budget_paise: Paise


class StopPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=200)
