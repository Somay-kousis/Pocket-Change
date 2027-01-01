"""Idempotency key derivation and in-TTL replay detection.

AIP's second acknowledged gap. Its threat model lists "real-time replay within
TTL" as not addressed, and defers it to the transport layer - reasonable for a
token spec, useless for a payment system, because a replayed payment inside the
token's lifetime is indistinguishable from a legitimate one at the signature
layer. The token really is valid. It is *supposed* to authorise a payment. It
just already did.

The rail can help with one part of this. Since 2026 Razorpay returns the first
order again when a request carries the same receipt and `unique_receipt: true`,
and razorpay_client.py always sends it. But the receipt has to be the same, and
somebody has to decide which requests are the same payment. That is decided here.

The fingerprint covers the cart, the amount AND who is paid. It once covered only
the cart, so the same basket at a different price hashed identical and the second
call was handed the first receipt - a price change disappearing in silence. Then
it left out the supplier, and two payers buying the same thing at the same price
from two suppliers got one order between them.

What remains after that is narrower and cannot be fixed by hashing harder: an
honest repurchase of the same cart at the same price inside the TTL is, byte for
byte, a retry. Nothing in the request distinguishes them. That is an
authorisation question rather than a fingerprinting one, and it is settled in
the gateway - see `next_occurrence` and PayRequest.repurchase.

Two halves:
  derive_key()  turns "what is being attempted" into a stable fingerprint
  ReplayStore   remembers what a key already returned, so a repeat replays the
                original response instead of doing the work again
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .policy import canonical_name
from .records import MemoryRecords, Records, delete

# The longest any mandate may live. /mandates refuses a longer ttl, and every
# delegated child is bounded by its parent's expiry, so no token outlives this.
MAX_MANDATE_LIFETIME = timedelta(hours=24)

# Must cover the longest-lived token, not a convenient hour. It was one hour
# while mandates lived up to 24, and the gap was a double charge: the same cart
# sent again after the window found no replay record, reached the rail a second
# time, and only then hit the settled reservation in the ledger and returned 500.
# The margin absorbs clock skew between minting and the check.
DEFAULT_TTL = MAX_MANDATE_LIFETIME + timedelta(minutes=5)


def canonical(payload: Any) -> str:
    """Stable JSON: sorted keys, no incidental whitespace.

    Two dicts that mean the same thing must produce the same string, or the
    fingerprint changes when nothing real did and the replay sails through.
    Python preserves insertion order, so {"a":1,"b":2} and {"b":2,"a":1} would
    otherwise serialise differently. sort_keys removes that.
    """
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def derive_key(*, mandate_id: str, tool: str, payload: Any) -> str:
    """Fingerprint one intended action.

    Deliberately derived from the *request*, never from a client-supplied id.
    If the agent chose its own key it could defeat replay protection by simply
    choosing a fresh one - and the agent is the component we assume is
    compromised.

    The mandate is included so two different people buying the identical cart
    do not collide with each other.
    """
    material = canonical({"mandate": mandate_id, "tool": tool, "payload": payload})
    return hashlib.sha256(material.encode()).hexdigest()


ANY_NAME = "*"


def for_payee(key: str, payee: str) -> str:
    """The key of this cart at this price, paid to this party.

    Left out, the key stays as it is. The name is folded the way the supplier book
    folds it, so a capital letter does not buy the same thing twice.
    """
    name = canonical_name(payee)
    return f"{key}@{hashlib.sha256(name.encode()).hexdigest()[:16]}" if name else key


def _with_or_without_a_name(key: str) -> str:
    """Where the receipt would be if this was sent before with the name added, or
    dropped. That is a resend that changed a detail, not another purchase."""
    cart, _, name = key.partition("@")
    return cart if name else f"{cart}@{ANY_NAME}"


@dataclass(frozen=True)
class Replay:
    """A previously completed action, returned instead of repeating it."""

    key: str
    result: Any
    first_seen: datetime

    @property
    def age(self) -> timedelta:
        return datetime.now(timezone.utc) - self.first_seen


class ReplayStore:
    """Remembers completed actions for a window.

    Entries expire because the point is to catch a replay *inside the token's
    lifetime*. Once the token itself has expired the signature layer refuses the
    request anyway, so keeping the record longer buys nothing and grows forever.
    """

    KIND = "receipts"

    def __init__(self, ttl: timedelta = DEFAULT_TTL, records: Records | None = None) -> None:
        self._ttl = ttl
        self._records = records if records is not None else MemoryRecords()

    def get(self, key: str) -> Replay | None:
        """The prior result for this key, or None if this is genuinely new."""
        return self._live(key, self._records.get(self.KIND, key))

    def paid(self, key: str) -> Replay | None:
        """The receipt for this payment, whichever way it was sent first."""
        other = _with_or_without_a_name(key)
        found = self._records.get_all(self.KIND, [key, other])
        return self._live(key, found.get(key)) or self._live(other, found.get(other))

    def next_occurrence(self, base_key: str) -> int:
        """How many times this exact action has already been paid for.

        A deliberate repeat purchase cannot be told apart from a retry by
        looking at the request - the cart and the amount are identical, which is
        the whole difficulty. Something has to number the repeats, and it cannot
        be the caller: an agent that supplied its own occurrence would be
        choosing its own idempotency key, which is exactly what `derive_key`
        exists to refuse.

        So the number is counted here, from payments this gateway actually
        settled. The first repeat is occurrence 1, and its key is
        `<base>#1`. Nothing an agent can send changes the answer.
        """
        number = 1
        while self.get(f"{base_key}#{number}") is not None:
            number += 1
        return number

    def record(self, key: str, result: Any) -> Replay:
        """Remember a completed action.

        First writer wins. If a key is somehow recorded twice the original
        result stands, because that is the answer the first caller already
        received and a replay must be told the same thing.
        """
        fresh = {"result": result, "first_seen": datetime.now(timezone.utc).isoformat()}

        def first(where: str) -> dict[str, Any]:
            return self._records.update(
                self.KIND, where, lambda now: now if self._live(where, now) else fresh) or fresh

        cart, _, name = key.partition("@")
        if name:
            first(f"{cart}@{ANY_NAME}")          # for a resend that leaves the name out
        # Its own one last. Being there means that all of it is written.
        return self._replay(key, first(key))

    def forget(self, key: str) -> None:
        """Drop a key so the action can be attempted again.

        Used when a payment fails. A charge that never happened must stay
        retryable; only success is permanent.
        """
        delete(self._records, self.KIND, key)

    def purge(self) -> int:
        """Drop everything past its window. Returns how many went."""
        stale = [k for k, v in self._records.all(self.KIND) if self._live(k, v) is None]
        for key in stale:
            self.forget(key)
        return len(stale)

    def _replay(self, key: str, value: dict[str, Any]) -> Replay:
        return Replay(key, value["result"], datetime.fromisoformat(value["first_seen"]))

    def _live(self, key: str, value: dict[str, Any] | None) -> Replay | None:
        if value is None:
            return None
        found = self._replay(key, value)
        return found if found.age <= self._ttl else None

    def __len__(self) -> int:
        return sum(self._live(k, v) is not None for k, v in self._records.all(self.KIND))
