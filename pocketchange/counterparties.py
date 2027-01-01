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

Mandates and pages are told apart by the last 200 short ids of each, because keeping
every id made the record of a busy supplier grow for ever. The price is that the two
counts can be too high: a mandate or a page that comes back after 200 others is
counted again. Orders and totals are exact.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from merchant import sellers

from .policy import canonical_name
from .records import MemoryRecords, Records


@dataclass(frozen=True)
class Counterparty:
    """Our own record of dealings with one party."""

    id: str
    first_paid: datetime
    last_paid: datetime
    orders: int
    total_paise: int
    mandates: int          # distinct mandates that have paid them, see KEPT_IDS

    # --- how it went ---------------------------------------------------------
    #
    # An order count on its own is not a reputation, it is a tally, and a tally
    # is exactly what a bad counterparty wants you reading. Forty settled orders
    # alongside five escalations and two human refusals is a WORSE record than no
    # history at all, and a summary that reports only the forty reproduces the
    # sybil problem one level up - the thing this module exists to fix.
    escalated: int = 0     # the monitor stopped a payment to them for a person
    released: int = 0      # how many of those a person then approved. not trouble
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
            "released": self.released,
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
            # Thirty-four orders from one mandate are one agent's doing.
            settled = (f"paid {self.orders} times{span}, {rupees} in total, "
                       f"under {self.mandates} mandate{'' if self.mandates == 1 else 's'}")

        if not self.trouble:
            return settled

        bad = []
        if self.vetoed:
            bad.append(f"{self.vetoed} refused by a person")
        if self.injections:
            bad.append(f"{self.injections} page(s) from them carried injected instructions")
        if self.escalated:
            bad.append(f"{self.escalated} held for review" + (
                f" ({self.released} of those then approved by a person)" if self.released else ""))
        return f"CONCERNS: {'; '.join(bad)} - and {settled}"


UNKNOWN = "not stated"
NEW = "never paid before"


# What can be remembered, apart from a payment.
ESCALATED = "escalated"   # the monitor stopped a payment for a person
VETOED = "vetoed"         # a person looked and said no
INJECTION = "injections"  # a page attributed to them carried instructions
RELEASED = "released"     # a person approved a payment that was stopped that way
FLAGS = (ESCALATED, VETOED, INJECTION, RELEASED)

KEPT_IDS = 200


def _note_id(ids: list[str], name: str) -> tuple[list[str], bool]:
    """The ids with this one added last, and whether it was new."""
    short = hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return [*(i for i in ids if i != short), short][-KEPT_IDS:], short not in ids


_ONLY_A_HOST = re.compile(r"(?:https?://)?(?:www\.)?([^/?#@:\\]+)/?")


def _party(name: str) -> str:
    """One key for one party. A supplier of ours named by its host is that supplier.

    By its host and nothing more. The agent writes this name, so "evil@apex.example"
    and "apex.example/pay/evil" are somebody else. Read as a page they are apex's, and
    that lent a stranger the good record of a supplier, or his bad one to them.
    """
    key = canonical_name(name)
    host = _ONLY_A_HOST.fullmatch(key)
    seller = sellers.BY_HOST.get(host[1]) if host else None
    return seller.id if seller else key


class CounterpartyBook(Protocol):
    def record(self, counterparty: str, *, amount_paise: int, mandate_id: str) -> Counterparty: ...
    def flag(self, counterparty: str, kind: str, *, page: str = "") -> Counterparty: ...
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
            mandates, new = _note_id(row["mandates"], mandate_id)
            return {**row,
                    "first_paid": row["first_paid"] if row["orders"] else row["last_paid"],
                    "orders": row["orders"] + 1,
                    "total_paise": row["total_paise"] + amount_paise,
                    "mandates": mandates, "mandate_count": row["mandate_count"] + new}

        return self._change(counterparty, settled, "remembered")

    def flag(self, counterparty: str, kind: str, *, page: str = "") -> Counterparty:
        """Remember that something went wrong with this party.

        With `page`, the same page again is not another mark. Ten lookers that find one
        page used to read as ten pages.

        A flag needs no settled payment behind it - that is the point. A supplier
        whose pages carry injected instructions, or whose payment a person
        refused, has a record with us even though we never paid them, and that
        record is worth more than the absence of one.
        """
        if kind not in FLAGS:
            raise ValueError(f"unknown flag {kind!r}; expected one of {FLAGS}")

        def flagged(row: dict[str, Any]) -> dict[str, Any]:
            if not page:
                return {**row, kind: row[kind] + 1}
            pages, new = _note_id(row["pages"], page.partition("#")[0])
            return {**row, "pages": pages, kind: row[kind] + new}

        return self._change(counterparty, flagged, "flagged")

    def lookup(self, counterparty: str) -> Counterparty | None:
        row = self._records.get(self.KIND, _party(counterparty))
        return _as_counterparty(row) if row else None

    def all(self) -> list[Counterparty]:
        return sorted((_as_counterparty(row) for _, row in self._records.all(self.KIND)),
                      key=lambda c: -c.orders)

    def _change(self, counterparty: str, change, verb: str) -> Counterparty:
        key = _party(counterparty)
        if not key:
            raise ValueError(f"a counterparty needs an identifier to be {verb}")
        at = datetime.now(timezone.utc).isoformat()
        blank = {"id": counterparty.strip() if key == canonical_name(counterparty) else key,
                 "first_paid": at, "orders": 0, "total_paise": 0,
                 "mandates": [], "mandate_count": 0, "pages": [],
                 "escalated": 0, "released": 0, "vetoed": 0, "injections": 0}

        def update(row: dict[str, Any] | None) -> dict[str, Any]:
            return change({**blank, **_as_written_now(row or {}), "last_paid": at})

        row = self._records.update(self.KIND, key, update)
        assert row is not None
        return _as_counterparty(row)

    def __len__(self) -> int:
        return len(self._records.all(self.KIND))


def _as_written_now(row: dict[str, Any]) -> dict[str, Any]:
    """A record from when it held every mandate id in full, and no count."""
    if not row or "mandate_count" in row:
        return row
    short: list[str] = []
    for mandate_id in row["mandates"]:
        short, _ = _note_id(short, mandate_id)
    return {**row, "mandates": short, "mandate_count": len(row["mandates"])}


def _as_counterparty(row: dict[str, Any]) -> Counterparty:
    row = _as_written_now(row)
    return Counterparty(
        id=row["id"],
        first_paid=datetime.fromisoformat(row["first_paid"]),
        last_paid=datetime.fromisoformat(row["last_paid"]),
        orders=row["orders"], total_paise=row["total_paise"], mandates=row["mandate_count"],
        escalated=row["escalated"], vetoed=row["vetoed"], injections=row["injections"],
        released=row.get("released", 0),
    )
