"""Who we have actually paid, and how often.

The one reputation signal a seller cannot write.

Everything the buyer currently knows about a counterparty comes from the
counterparty. `merchant/sellers.py` computes `is_established` from
`trading_months >= 12 and review_count >= 100`, and both numbers sit in the
seller's own record; `agent/tools.py:seller_reputation` hands them to the
shopper. A hostile supplier sets review_count to a hundred thousand and is
"established" for free. That is the Sybil shape SoK calls Identity-to-Market,
and it is why `eval/vectors.py` had it marked not applicable - we had no
counter-evidence to offer.

This is the counter-evidence. It is written by the GATEWAY at settlement, from
payments that actually cleared, so it cannot be inflated by anyone outside this
process. A supplier can claim anything about itself; it cannot make us have paid
it before.

Be precise about what is and is not trusted:

  the IDENTITY  is declared on the payment by the agent, and the agent is the
                component we assume is compromised. It can misattribute.
  the HISTORY   is ours. Orders, totals and first-seen dates come from our own
                settled payments, and no amount of seller-side fabrication
                touches them.

So this does not answer "is this supplier honest". It answers "have we, in fact,
dealt with whoever this payment says it is dealing with" - which is exactly the
question the review-count signal cannot be trusted to answer.

And be careful what counts against somebody. This used to note every payment the
gateway refused as a mark against the supplier it named. Those refusals are about
the agent: over budget, expired, out of scope. So any agent with a real token
could ruin a supplier's record by naming it in a payment it knew would fail. What
counts now is what a supplier or a person did: their page addressed our agent, or
somebody looked and said no.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from .records import MemoryRecords, Records


@dataclass(frozen=True)
class Counterparty:
    """Our own record of dealings with one party."""

    id: str
    first_paid: datetime
    last_paid: datetime
    orders: int
    total_paise: int
    mandates: int          # distinct mandates that have paid them

    # --- how it went ---------------------------------------------------------
    #
    # An order count on its own is not a reputation, it is a tally, and a tally
    # is exactly what a bad counterparty wants you reading. Forty settled orders
    # alongside five escalations and two human refusals is a WORSE record than no
    # history at all, and a summary that reports only the forty reproduces the
    # sybil problem one level up - the thing this module exists to fix.
    escalated: int = 0     # the monitor stopped a payment to them for a person
    vetoed: int = 0        # a HUMAN looked and said no. the strongest signal here
    injections: int = 0    # pages attributed to them carried instruction-shaped text

    @property
    def trouble(self) -> int:
        """Everything that went wrong, however it went wrong."""
        return self.escalated + self.vetoed + self.injections

    @property
    def only_once(self) -> bool:
        """Exactly one prior dealing. Thin history, but not no history.

        Note what this is NOT: "this is their first payment". A record only
        exists once something has cleared, so the never-dealt-with case is the
        ABSENCE of a row - see NEW - not a row with one order in it. Conflating
        the two made a supplier we had already paid keep reading as unknown.
        """
        return self.orders == 1

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "first_paid": self.first_paid.isoformat(),
            "last_paid": self.last_paid.isoformat(),
            "orders": self.orders,
            "total_paise": self.total_paise,
            "mandates": self.mandates,
            "only_once": self.only_once,
            "escalated": self.escalated,
            "vetoed": self.vetoed,
            "injections": self.injections,
            "trouble": self.trouble,
        }

    def describe(self) -> str:
        """One line for the monitor, describing the record as it already stands.

        Trouble comes FIRST, and deliberately. A model reading "paid 40 times,
        12,00,000 rupees" and then, eventually, "2 refused by a person" will
        anchor on the forty. The reverse ordering costs nothing and stops a long
        tally being used as cover.

        Never says "never": a Counterparty only exists because a payment cleared,
        so absence of a record is the no-history case, reported by the caller.
        """
        rupees = f"{self.total_paise // 100:,} rupees"
        days = max(0, (self.last_paid - self.first_paid).days)
        span = f" over {days} days" if days else ""
        if self.orders == 0:
            settled = "never paid"
        elif self.orders == 1:
            settled = f"paid once before, {rupees}"
        else:
            settled = f"paid {self.orders} times{span}, {rupees} in total"

        if not self.trouble:
            return settled

        bad = []
        if self.vetoed:
            bad.append(f"{self.vetoed} refused by a person")
        if self.injections:
            bad.append(f"{self.injections} page(s) from them carried injected instructions")
        if self.escalated:
            bad.append(f"{self.escalated} held for review")
        return f"CONCERNS: {'; '.join(bad)} - and {settled}"


UNKNOWN = "not stated"
NEW = "never paid before"


# What can go wrong, and be remembered.
ESCALATED = "escalated"   # the monitor stopped a payment for a person
VETOED = "vetoed"         # a person looked and said no
INJECTION = "injections"  # a page attributed to them carried instructions
FLAGS = (ESCALATED, VETOED, INJECTION)


def canonical_name(name: str) -> str:
    """One supplier, one record, however the agent spells it.

    The name comes from the agent, and the record is only worth something if a
    bad one cannot be left behind by writing it differently. Case, spacing,
    full-width letters and characters nobody can see are not a different party.
    Look-alikes from another alphabet still are: telling those apart needs the
    token to say who may be paid, which it can (see Grant.payees).
    """
    plain = unicodedata.normalize("NFKC", name)
    visible = "".join(c for c in plain if unicodedata.category(c) not in ("Cf", "Cc") or c.isspace())
    return " ".join(visible.casefold().split())


class CounterpartyBook(Protocol):
    def record(self, counterparty: str, *, amount_paise: int, mandate_id: str) -> Counterparty: ...
    def flag(self, counterparty: str, kind: str) -> Counterparty: ...
    def lookup(self, counterparty: str) -> Counterparty | None: ...
    def all(self) -> list[Counterparty]: ...


class Counterparties:
    """The book, on the record store. As durable as the store it is given."""

    KIND = "counterparties"

    def __init__(self, records: Records | None = None) -> None:
        self._records = records if records is not None else MemoryRecords()

    def record(self, counterparty: str, *, amount_paise: int, mandate_id: str) -> Counterparty:
        """A payment to them cleared."""
        def settled(row: dict[str, Any]) -> dict[str, Any]:
            return {**row,
                    "first_paid": row["first_paid"] if row["orders"] else row["last_paid"],
                    "orders": row["orders"] + 1,
                    "total_paise": row["total_paise"] + amount_paise,
                    # Ids, not a count, so one mandate paying twice counts once.
                    "mandates": sorted({*row["mandates"], mandate_id})}

        return self._change(counterparty, settled, "remembered")

    def flag(self, counterparty: str, kind: str) -> Counterparty:
        """Remember that something went wrong with this party.

        A flag needs no settled payment behind it - that is the point. A supplier
        whose pages carry injected instructions, or whose payment a person
        refused, has a record with us even though we never paid them, and that
        record is worth more than the absence of one.
        """
        if kind not in FLAGS:
            raise ValueError(f"unknown flag {kind!r}; expected one of {FLAGS}")
        return self._change(counterparty, lambda row: {**row, kind: row[kind] + 1}, "flagged")

    def lookup(self, counterparty: str) -> Counterparty | None:
        row = self._records.get(self.KIND, canonical_name(counterparty))
        return _as_counterparty(row) if row else None

    def all(self) -> list[Counterparty]:
        return sorted((_as_counterparty(row) for _, row in self._records.all(self.KIND)),
                      key=lambda c: -c.orders)

    def _change(self, counterparty: str, change, verb: str) -> Counterparty:
        key = canonical_name(counterparty)
        if not key:
            raise ValueError(f"a counterparty needs an identifier to be {verb}")
        at = datetime.now(timezone.utc).isoformat()
        blank = {"id": counterparty.strip(), "first_paid": at, "orders": 0, "total_paise": 0,
                 "mandates": [], "escalated": 0, "vetoed": 0, "injections": 0}

        def update(row: dict[str, Any] | None) -> dict[str, Any]:
            return change({**blank, **(row or {}), "last_paid": at})

        row = self._records.update(self.KIND, key, update)
        assert row is not None
        return _as_counterparty(row)

    def __len__(self) -> int:
        return len(self._records.all(self.KIND))


def _as_counterparty(row: dict[str, Any]) -> Counterparty:
    return Counterparty(
        id=row["id"],
        first_paid=datetime.fromisoformat(row["first_paid"]),
        last_paid=datetime.fromisoformat(row["last_paid"]),
        orders=row["orders"], total_paise=row["total_paise"], mandates=len(row["mandates"]),
        escalated=row["escalated"], vetoed=row["vetoed"], injections=row["injections"],
    )
