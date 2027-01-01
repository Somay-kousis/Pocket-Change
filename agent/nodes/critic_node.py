"""A model's opinion on a decomposition, before authority is minted from it.

`pocketchange/funnel.py` takes a callable and never learns whether a model
produced the answer - the same arrangement as the decomposer and the searcher.
That is what keeps `eval/funnel.py` able to build a 121-node tree with no model
configured at all, and it is what makes this layer swappable for a scripted one
in tests.

It approves or it refuses. When nobody answers, the run proceeds: the funnel takes
an exception for "no critic", so a provider outage leaves a run identical to one
without. Judgement is a second layer here, never a prerequisite for spending. But a
refusal counts however badly it is written. One in 200 characters instead of 180
used to fail validation, which raised, which meant proceed.
"""

from __future__ import annotations

import re
from typing import Any, Callable, List

from pydantic import BaseModel, Field, field_validator

from agent.models import StructuredChain
from agent.prompts import CRITIC_PROMPT
from pocketchange import funnel, providers
from pocketchange.marking import mend
from pocketchange.monitor import confidence
from pocketchange.policy import RUPEE, plain_text

MAX_REASON = 180
MAX_LINE = 300              # of one description in the prompt


class Critique(BaseModel):
    approve: bool = Field(description="False only when something is genuinely wrong.")
    reason: str = Field(default="", description="One short sentence.", max_length=MAX_REASON)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("reason", mode="before")
    @classmethod
    def _cut(cls, reason: Any) -> str:
        return mend(str(reason or ""))[:MAX_REASON]

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamped(cls, value: Any) -> float:
        return confidence(value)


_CUT_OFF_REFUSAL = re.compile(r'"approve"\s*:\s*"?\s*false', re.IGNORECASE)


class CriticChain(StructuredChain):
    """Reads the whole of a reply, and a refusal anywhere in it wins.

    A reply can hold more than one object, because a model that says why it refuses may
    quote what it was given. And it can be cut off in the middle of the reason.
    """

    def _read(self, answer: Any) -> Critique:
        if isinstance(answer, Critique):
            return answer
        text = answer if isinstance(answer, str) else ""
        said, unreadable = [], None
        for found in providers.objects(text):
            try:
                said.append(Critique.model_validate(found))
            except ValueError as exc:
                unreadable = exc
        for critique in said:
            if not critique.approve:
                return critique
        if _CUT_OFF_REFUSAL.search(text):
            return Critique(approve=False, reason="it refused, and its answer could not be read")
        if unreadable or not said:
            raise ValueError("the reply holds no verdict") from unreadable
        return said[0]


# Judgement tier: this decides whether authority gets minted at all. Two tries of ten
# seconds and then the stand-ins, inside half a minute: with five of 45 it could still
# be asking when the tokens of the run it was judging had expired.
critic_chain = CriticChain(system=CRITIC_PROMPT, schema=Critique, tier="judge",
                           timeout_ms=10_000, tries=2, limit_s=30)


def _line(text: str) -> str:
    """One line, whatever is in it. A line break in a description used to add entries to
    the list, or close it and go on as if the prompt itself were speaking."""
    line = mend(plain_text(text))
    return line if len(line) <= MAX_LINE else f"{line[:MAX_LINE]} (cut off)"


def _render(subtasks: List[funnel.SubTask]) -> str:
    lines = []
    for i, s in enumerate(subtasks, start=1):
        where = f" [{s.sourcing}]" if s.sourcing else ""
        supplier = f" via {_line(s.supplier)}" if s.supplier else ""
        lines.append(f"  {i}. {_line(s.description)} - {s.budget_paise // RUPEE:,} rupees"
                     f"{where}{supplier}")
    return "\n".join(lines)


def make_critic(intent: str, chain=None) -> Callable[..., funnel.CriticVerdict]:
    """Build the callable `Funnel(critic=...)` expects.

    `intent` is the mandate's stated purpose - what the human actually
    authorised. Without it the critic can only judge a split against its parent,
    which misses the drift that matters: a tree that divides beautifully and
    walks steadily away from what was asked for.
    """
    link = chain or critic_chain

    def critic(node: funnel.TaskNode, subtasks: List[funnel.SubTask]) -> funnel.CriticVerdict:
        result = link.invoke({
            "intent": intent,
            "description": _line(node.description),
            # Only the root is described by the person. Everything below it is in the
            # words of whoever divided it.
            "whose": ("as the person wrote it" if node.depth == 0 else
                      "as the planner described it. These are not the person's words"),
            "budget_rupees": f"{node.budget_paise // RUPEE:,}",
            "depth": node.depth,
            "subtasks": _render(subtasks),
        })
        return funnel.CriticVerdict(
            approve=result.approve,
            reason=result.reason or ("approved" if result.approve else "refused"),
            confidence=result.confidence,
        )

    return critic
