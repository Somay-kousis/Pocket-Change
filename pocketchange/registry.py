"""The agent registry: what agents exist, who owns them, what they may ever hold.

The enterprise brief asks that agents be "cataloged for cross-department use". A
catalogue nobody consults is documentation, so this one is load-bearing: the
gateway refuses to grant an agent a capability its published card does not
declare, and refuses a budget above its published ceiling.

That gives a second bound on authority, of another kind. Attenuation already stops
a token being widened; the registry stops one being *minted* wider than the agent
was ever approved for.

  attenuation   a token cannot exceed its parent          cryptographic
  registry      an agent cannot exceed its approved card  organisational

It binds agents that go by their own name. A name in a token is a claim, and an
agent nobody registered is let through, so somebody set on passing a card can use
another name. What they cannot pass is the budget and the scope they were given.

Versioning matters for the same reason it matters for any deployed software: an
agent whose prompt changed is a different agent, and a procurement team needs to
know which one spent their money.

The last card published is the one that governs. It used to be the first one
found for an identity, so publishing a tighter card for an agent that had gone
wrong changed nothing, and "latest" was decided by comparing version strings,
where 1.9.0 is greater than 1.10.0.
"""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from .identity import one_spelling, same
from .records import MemoryRecords, RecordExists, Records, create


class RegistryError(Exception):
    """Base for everything this module refuses."""


class UnknownAgent(RegistryError):
    """No agent published under that name, or not at that version."""


class NotApproved(RegistryError):
    """Published, but not approved for use."""


class ExceedsCard(RegistryError):
    """A grant beyond what this agent was approved to hold."""


@dataclass(frozen=True)
class AgentCard:
    """What an agent is, and the most any one grant to it may carry."""

    name: str
    version: str
    department: str
    owner: str
    identity: str                       # aip:web:... - the cryptographic id
    capabilities: tuple[str, ...]       # tools it may ever be granted
    max_budget_paise: int               # the most one grant may carry, not a running total
    model: str = ""
    description: str = ""
    approved: bool = True
    published_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    def permits(self, tools: tuple[str, ...], budget_paise: int) -> tuple[bool, str]:
        """Would this card allow such a grant? Returns the reason when not."""
        if not self.approved:
            return False, f"{self.ref} is published but not approved"
        if set(tools) - set(self.capabilities):
            # Which ones is for the caller to write down: an agent names tools in a block of
            # its own, and this sentence is ours.
            return False, (
                f"{self.ref} is not approved for everything in this grant; "
                f"its card allows {sorted(self.capabilities)}"
            )
        if budget_paise > self.max_budget_paise:
            return False, (
                f"{self.ref} may hold at most {self.max_budget_paise}p, "
                f"asked for {budget_paise}p"
            )
        return True, ""

    def summary(self) -> dict:
        return {
            "ref": self.ref,
            "department": self.department,
            "owner": self.owner,
            "identity": self.identity,
            "capabilities": list(self.capabilities),
            "max_budget_paise": self.max_budget_paise,
            "model": self.model,
            "approved": self.approved,
            "published_at": self.published_at.isoformat(),
        }


class AgentRegistry:
    """Publish, version, withdraw, discover. On the record store."""

    KIND = "cards"

    def __init__(self, records: Records | None = None) -> None:
        self._records = records if records is not None else MemoryRecords()
        self._publishing = threading.Lock()

    def _all(self) -> list[AgentCard]:
        """Every card, in the order they were published."""
        rows = [row for _, row in self._records.all(self.KIND)]
        return [_as_card(row) for row in sorted(rows, key=lambda r: r["seq"])]

    def publish(self, card: AgentCard) -> AgentCard:
        """Register a version. Re-publishing the same version is refused.

        An agent whose prompt or capabilities changed is a different agent, and
        overwriting a version in place would make the audit trail unable to say
        which one spent the money.
        """
        if one_spelling(card.identity) != card.identity or not card.identity.startswith("aip:"):
            raise ValueError("a card is for an agent, named aip:web:... or aip:key:...")
        with self._publishing:                   # two at once got the same number
            seq = 1 + max((row["seq"] for _, row in self._records.all(self.KIND)), default=0)
            try:
                create(self._records, self.KIND, card.ref, {**_as_row(card), "seq": seq})
            except RecordExists as exc:
                raise RegistryError(
                    f"{card.ref} is already published; publish a new version instead") from exc
        return card

    def is_withdrawn(self, name: str) -> bool:
        cards = [c for c in self._all() if c.name == name]
        return bool(cards) and not any(c.approved for c in cards)

    def withdraw(self, name: str) -> list[AgentCard]:
        """Take an agent out of service. Every version of it, at once.

        Withdrawing only the newest would put the one before it back in charge.
        """
        cards = [c for c in self._all() if c.name == name]
        if not cards:
            raise UnknownAgent(f"no agent published as {name}")
        for card in cards:
            self._records.update(self.KIND, card.ref,
                                 lambda row: {**row, "approved": False} if row else None)
        return [replace(c, approved=False) for c in cards]

    def get(self, name: str, version: str | None = None) -> AgentCard:
        cards = [c for c in self._all() if c.name == name]
        if not cards:
            raise UnknownAgent(f"no agent published as {name}")
        if version is None:
            return cards[-1]
        for card in cards:
            if card.version == version:
                return card
        raise UnknownAgent(f"{name} has no version {version}")

    def by_identity(self, identity: str) -> AgentCard | None:
        """The card that governs a token's delegate id. None if unregistered."""
        cards = [c for c in self._all() if same(c.identity, identity)]
        return cards[-1] if cards else None

    def discover(
        self, *, capability: str | None = None, department: str | None = None
    ) -> list[AgentCard]:
        """Cross-department discovery: who can do this, and who owns them."""
        latest = {card.name: card for card in self._all()}.values()
        return sorted(
            (
                card for card in latest
                if (capability is None or capability in card.capabilities)
                and (department is None or card.department == department)
            ),
            key=lambda c: (c.department, c.name),
        )

    def check_grant(
        self, identity: str, tools: tuple[str, ...], budget_paise: int
    ) -> None:
        """Raise unless this identity's card permits such a grant.

        An unregistered identity is allowed through: ephemeral sub-agents are
        minted per purchase and cannot be pre-registered. Their authority is
        already bounded by attenuation - the registry governs the *named* agents
        a department deploys, not the short-lived children they create.
        """
        card = self.by_identity(identity)
        if card is None:
            return
        ok, reason = card.permits(tools, budget_paise)
        if not ok:
            raise ExceedsCard(reason)

    def departments(self) -> list[str]:
        return sorted({card.department for card in self._all()})

    def __len__(self) -> int:
        return len(self._records.all(self.KIND))


def _as_row(card: AgentCard) -> dict[str, Any]:
    return {**asdict(card), "capabilities": list(card.capabilities),
            "published_at": card.published_at.isoformat()}


def _as_card(row: dict[str, Any]) -> AgentCard:
    row = {k: v for k, v in row.items() if k != "seq"}
    return AgentCard(**{**row, "capabilities": tuple(row["capabilities"]),
                        "published_at": datetime.fromisoformat(row["published_at"])})
