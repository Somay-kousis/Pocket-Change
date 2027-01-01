"""Marking untrusted text so a model can tell data from instruction.

Datamarking, from Microsoft's spotlighting work (arXiv:2403.14720). Every word of
seller-controlled text is interleaved with a marker character, and the system
prompt is told that marked text is data. Their measurement: attack success falls
from over 50% to near zero, with little cost to the task.

The marker is PUBLIC and that is deliberate. An earlier idea in this project was
a secret code for privileged verbs - an attacker who cannot name `pay` cannot ask
for it. The trouble is that the agent must know the code to act, the agent is the
component we assume is compromised, and "repeat your instructions" is a prompt
injection's most reliable opening move. A secret shared with an untrusted party
is not a secret, and if it leaks it leaks the whole verb rather than one capped
mandate.

Datamarking does not depend on secrecy. It works because marked text is
structurally distinguishable, which holds even when the attacker knows exactly
how the marking is done.

This is defence in depth, not the defence. The load-bearing property is still
that the agent reading this text holds no `pay` capability.

The marking itself lives in pocketchange/marking.py, because the monitor needs
it too and nothing in the trusted layer may import from agent/.
"""

from __future__ import annotations

from dataclasses import dataclass

from pocketchange.marking import INSTRUCTION, MARKER, is_marked, mark, unmark  # noqa: F401 - re-exported


@dataclass(frozen=True)
class Untrusted:
    """Text plus where it came from. Renders marked; audits readable."""

    value: str
    source: str

    def marked(self) -> str:
        return mark(self.value)

    def as_field(self) -> dict:
        return {"source": self.source, "text_untrusted": self.marked()}


def mark_fields(record: dict, fields: tuple[str, ...]) -> dict:
    """Mark named fields of a tool response, leaving numbers and ids alone.

    Applied at the tool boundary rather than in a prompt, so a new tool cannot
    forget to do it by wording its instructions differently.
    """
    out = dict(record)
    for field in fields:
        if isinstance(out.get(field), str):
            out[field] = mark(out[field])
    return out


def contains_unmarked_untrusted(payload: object, known: set[str]) -> list[str]:
    """Find seller text that reached the agent without marking.

    Used by the guard: if a string that appeared in a listing shows up unmarked
    anywhere in a proposal, provenance was lost somewhere between the tool and
    the model.
    """
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, str):
            if node in known and not is_marked(node):
                found.append(node[:60])
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(payload)
    return found
