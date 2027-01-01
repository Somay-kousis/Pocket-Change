"""Authority withdrawn before it ran out.

Waiting for expiry was the only way to stop a mandate, and a mandate can live a
day. Every block in a token has an id that nobody can choose, and every token made
from it carries that id. So withdrawing one id stops that token and everything
ever narrowed from it, including what was handed on offline and never came past
this gateway.

An id only has to be remembered for as long as the longest token could have lived.

And there is one switch for all of it. When something is wrong and nobody knows yet
which mandate it is, finding out should not come first.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Sequence

from .idempotency import MAX_MANDATE_LIFETIME
from .records import MemoryRecords, Records, delete, put


@dataclass(frozen=True)
class Withdrawal:
    id: str
    reason: str
    by: str
    at: datetime


EVERYTHING = "*"                 # no block id looks like this


class Revocations:
    KIND = "revoked"

    def __init__(self, records: Records | None = None) -> None:
        self._records = records if records is not None else MemoryRecords()

    def withdraw(self, block_id: str, *, reason: str, by: str) -> Withdrawal:
        now = datetime.now(timezone.utc)
        until = now + MAX_MANDATE_LIFETIME + timedelta(minutes=5)
        fresh = {"reason": reason, "by": by, "at": now.isoformat(), "until": until.isoformat()}
        # The first one stands. An agent may stop again what the operator has stopped, and
        # that must not put its own name and words in the place of theirs.
        row = self._records.update(
            self.KIND, block_id, lambda there: {**(there or fresh), "until": fresh["until"]}) or fresh
        return Withdrawal(block_id, row["reason"], row["by"], datetime.fromisoformat(row["at"]))

    def freeze(self, *, reason: str, by: str) -> Withdrawal:
        """Stop everything, until somebody says otherwise."""
        now = datetime.now(timezone.utc)
        put(self._records, self.KIND, EVERYTHING, {
            "reason": reason, "by": by, "at": now.isoformat(), "until": None})
        return Withdrawal(EVERYTHING, reason, by, now)

    def thaw(self) -> bool:
        """Start again. Returns whether anything was stopped."""
        frozen = self._records.get(self.KIND, EVERYTHING) is not None
        delete(self._records, self.KIND, EVERYTHING)
        return frozen

    def find(self, ids: Sequence[str] = (), *, everything: bool = True) -> Withdrawal | None:
        """What stops this chain: everything being stopped, or the first withdrawn
        block in it, counted from the person down.

        Asked of the store on every payment and never cached. A stop that takes
        effect at the next restart is not a stop.
        """
        ids = [EVERYTHING, *ids] if everything else list(ids)
        rows = self._records.get_all(self.KIND, ids)
        for block_id in ids:
            if block_id in rows:
                row = rows[block_id]
                return Withdrawal(block_id, row["reason"], row["by"],
                                  datetime.fromisoformat(row["at"]))
        return None

    def purge(self) -> None:
        now = datetime.now(timezone.utc)
        for key, row in self._records.all(self.KIND):
            if row["until"] and datetime.fromisoformat(row["until"]) <= now:
                delete(self._records, self.KIND, key)
