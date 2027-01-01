"""The audit trail: append-only, kept, and signed.

Every decision is recorded - allowed and refused alike, each with its reason.
A log that only records successes cannot demonstrate that an attack was stopped,
and demonstrating exactly that is the whole point.

Entries are hash-linked: each carries the hash of the one before it, so altering
or removing one breaks every hash after it. That is the same technique a split
tally stick used - notches cut across two halves that had to match when rejoined.

A chain has a blind spot, though, and this one had it. Nothing follows the newest
entry, so cutting off the end breaks nothing, and somebody who can write the file
can recompute every hash in it. So the log is also a tree, and its head - how many
entries, and one hash over all of them - is signed with a key of its own after
each one. The head goes out with every receipt. audit_verify.py is the other half:
it checks a log against a head with only the public key.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable

from nacl.signing import SigningKey

from . import audit_verify as av
from .idempotency import canonical
from .marking import mend
from .records import RecordExists, Records, StoreUnavailable, create, put

GENESIS = "0" * 64


class Decision(str, Enum):
    """What the gateway concluded.

    ESCALATED is separate from DENIED on purpose: the monitor asking a human is
    not the same event as a rule refusing, and collapsing them would hide how
    often the second layer actually fires.

    UNSETTLED is separate from both for the same reason. The rail was asked and
    nobody knows what it did, so "allowed" would claim money moved and "denied"
    would claim it did not.
    """

    ALLOWED = "allowed"
    DENIED = "denied"
    ESCALATED = "escalated"
    UNSETTLED = "unsettled"


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    at: datetime
    mandate_id: str
    actor: str
    tool: str
    amount_paise: int
    decision: Decision
    reason: str
    context: str
    prev_hash: str
    detail: dict[str, Any] = field(default_factory=dict)
    entry_hash: str = ""

    def compute_hash(self) -> str:
        """Hash of everything except the hash field itself.

        Order-independent, because canonical() sorts keys - so the digest
        depends on the content and not on how the dict happened to be built.
        """
        body = self.as_dict()
        del body["entry_hash"]
        return hashlib.sha256(canonical(body).encode()).hexdigest()

    def as_dict(self) -> dict[str, Any]:
        """What is hashed and what is stored, so the two cannot drift apart."""
        return {**asdict(self), "decision": self.decision.value, "at": self.at.isoformat()}

    def line(self) -> bytes:
        """The entry as one line of ASCII. These bytes are what the tree is over."""
        return canonical(self.as_dict()).encode()

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> "AuditEntry":
        return cls(**{**row, "decision": Decision(row["decision"]),
                      "at": datetime.fromisoformat(row["at"])})


class AuditUnavailable(Exception):
    """The entry could not be written, or nobody knows whether it was."""


class AuditTampered(Exception):
    """The log does not verify. Something was edited, removed or cut off."""


def _mended(value: Any) -> Any:
    """See marking.mend. Nothing is ever taken out of here, so it has to be right
    going in."""
    if isinstance(value, str):
        return mend(value)
    if isinstance(value, dict):
        return {mend(k): _mended(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mended(v) for v in value]
    return value


class AuditKey:
    """What signs the head. Not the root key: whoever can sign a mandate should
    not be able to sign a history in which it was never used, or the reverse.

    `origin` names the log, and by the format's convention looks like an address
    its owner controls.
    """

    def __init__(self, seed: bytes, origin: str = "") -> None:
        self._signing = SigningKey(seed)
        raw = bytes(self._signing.verify_key)
        self.origin = origin or f"pocketchange.local/audit/{hashlib.sha256(raw).hexdigest()[:8]}"
        self.public = av.public_key_string(self.origin, raw)

    def sign(self, size: int, root: bytes) -> str:
        text = av.Head(self.origin, size, root).text()
        signature = self._signing.sign(text.encode()).signature
        return text + "\n" + av.signature_line(
            self.origin, bytes(self._signing.verify_key), signature)


class AuditLog:
    """An append-only log. Nothing here can update or delete.

    With a record store, every entry is on disk before append() returns, and a
    new process continues the log it finds. It checks it first, against the signed
    head as well as against itself: adding good entries to a broken history would
    only make the break harder to see.
    """

    KIND, HEAD = "audit", "audit_head"

    def __init__(self, records: Records | None = None, key: AuditKey | None = None) -> None:
        self._lock = threading.Lock()
        self._records = records
        self.key = key or AuditKey(os.urandom(32))
        # Told of every entry once it is written. See notify.py.
        self.listener: Callable[[AuditEntry], None] | None = None
        self._entries: list[AuditEntry] = [
            AuditEntry.from_dict(row) for _, row in (records.all(self.KIND) if records else [])]
        self._tree = av.Tree()
        for line in self.lines():
            self._tree.add(av.leaf_hash(line))
        self._note, self._failed = "", False
        self._unsure: dict[str, AuditEntry] = {}                # see _take_back()
        self._looked, self._held = float("-inf"), True          # see intact()
        self.verify()
        if records is not None:
            self._check_against_head(records)

    def _check_against_head(self, records: Records) -> None:
        kept = records.get(self.HEAD, "latest")
        if kept is None:
            if self._entries:
                raise AuditTampered("there are entries, and the signed head over them is gone")
            return
        try:
            av.verify_log(self.lines(), kept["head"], kept["key"])
        except av.Untrustworthy as exc:
            raise AuditTampered(str(exc)) from exc
        if kept["key"] != self.key.public:
            self.append(mandate_id="gateway", actor="gateway", tool="audit",
                        decision=Decision.ALLOWED, reason="this log is signed with a new key",
                        detail={"was": kept["key"], "now": self.key.public})

    def append(
        self,
        *,
        mandate_id: str,
        actor: str,
        tool: str,
        decision: Decision,
        reason: str,
        context: str = "",
        amount_paise: int = 0,
        detail: dict[str, Any] | None = None,
    ) -> AuditEntry:
        """Record one decision and link it to the chain."""
        with self._lock:
            self._take_back()
            entry = self._append(mandate_id, actor, tool, decision, reason, context,
                                 amount_paise, detail)
        if self.listener is not None:
            self.listener(entry)
        return entry

    def _append(self, mandate_id: str, actor: str, tool: str, decision: Decision, reason: str,
                context: str, amount_paise: int, detail: dict[str, Any] | None) -> AuditEntry:
        """With the lock held."""
        prev = self._entries[-1].entry_hash if self._entries else GENESIS
        draft = AuditEntry(
            seq=len(self._entries),
            at=datetime.now(timezone.utc),
            mandate_id=mend(mandate_id),
            actor=mend(actor),
            tool=mend(tool),
            amount_paise=amount_paise,
            decision=decision,
            reason=mend(reason),
            context=mend(context),
            prev_hash=prev,
            # A copy, and only what JSON can hold. The caller's own dictionary
            # could be changed after it was hashed.
            detail=_mended(json.loads(canonical(detail or {}))),
        )
        entry = replace(draft, entry_hash=draft.compute_hash())
        if self._records is not None:
            try:
                create(self._records, self.KIND, f"{entry.seq:012d}", entry.as_dict())
            except RecordExists as exc:
                # Ours after all: the store ran a write again that had been done, or an
                # earlier one of ours came in late. Then this one goes behind it.
                self._unsure[entry.entry_hash] = entry
                if self._take_back():
                    if self._entries[-1] is entry:
                        return entry
                    return self._append(mandate_id, actor, tool, decision, reason, context,
                                        amount_paise, detail)
                self._unsure.pop(entry.entry_hash)
                self._failed = True
                # Two gateways on one store would each keep their own idea of
                # the last entry. The second to write is stopped here.
                raise AuditUnavailable(
                    f"entry {entry.seq} was written by another process") from exc
            except StoreUnavailable as exc:
                self._failed = True
                self._unsure[entry.entry_hash] = entry
                raise AuditUnavailable(str(exc)) from exc
        self._keep(entry)
        return entry

    def _keep(self, entry: AuditEntry) -> None:
        self._failed = False
        self._unsure.clear()
        self._entries.append(entry)
        self._tree.add(av.leaf_hash(entry.line()))
        self._note = ""
        if self._records is not None:
            # After the entry, never before it: a head over something that was not stored
            # would be a false alarm at the next start. And after every entry, also one that
            # was taken back: entries without a head over them stop the next start.
            try:
                put(self._records, self.HEAD, "latest",
                    {"head": self._signed(), "key": self.key.public})
            except StoreUnavailable:
                pass                             # the next one signs over this one too

    def _take_back(self) -> bool:
        """A write that failed may have arrived, and only its answer was lost. Then the entry
        is ours, and taking it for another gateway's stopped everything until a restart.
        It can also come in late, so one look that finds nothing settles nothing."""
        if self._records is None or not self._unsure:
            return False
        try:
            there = self._records.get(self.KIND, f"{len(self._entries):012d}")
        except StoreUnavailable as exc:
            raise AuditUnavailable(str(exc)) from exc
        if there is None or there["entry_hash"] not in self._unsure:
            return False
        self._keep(self._unsure[there["entry_hash"]])
        return True

    def check(self) -> None:
        """Can the next entry be written? Raises AuditUnavailable if not.

        A payment is written down after it is made, when it is too late to say no. So this
        is asked before. Another gateway on the same store has moved the end of the log,
        and everything this one writes from then on is refused.
        """
        if self._records is None:
            return
        with self._lock:
            self._take_back()
        if self._failed:
            self.append(mandate_id="gateway", actor="gateway", tool="audit",
                        decision=Decision.ALLOWED, reason="writing works again")
        try:
            taken = self._records.get(self.KIND, f"{len(self._entries):012d}")
        except StoreUnavailable as exc:
            raise AuditUnavailable(str(exc)) from exc
        if taken is not None and len(self) <= taken["seq"]:
            with self._lock:                     # or somebody else has just taken it back
                if self._take_back() or len(self._entries) > taken["seq"]:
                    return
            raise AuditUnavailable(f"entry {taken['seq']} was written by another process")

    def _signed(self) -> str:
        if not self._note:
            self._note = self.key.sign(self._tree.size, self._tree.root)
        return self._note

    def head_note(self) -> str:
        """The signed head over everything so far. Worth keeping somewhere else."""
        with self._lock:
            return self._signed()

    def lines(self, start: int = 0, count: int | None = None) -> list[bytes]:
        """Entries exactly as they are hashed. What a verifier wants."""
        end = None if count is None else start + count
        return [entry.line() for entry in self._entries[start:end]]

    def consistency(self, old: int) -> list[bytes]:
        """What shows that a log of `old` entries is the start of this one."""
        with self._lock:
            return av.consistency(old, [av.leaf_hash(line) for line in self.lines()])

    def verify(self) -> None:
        """Walk the chain. Raises on the first entry that does not hold.

        Checks both links: that each entry's own hash still matches its content,
        and that it points at its predecessor. The first catches edited entries,
        the second catches removed ones, and the count against the tree catches a
        missing end.
        """
        with self._lock:                         # both, as they were at one moment
            entries, written = list(self._entries), self._tree.size
        expected_prev = GENESIS
        for i, entry in enumerate(entries):
            if entry.seq != i:
                raise AuditTampered(f"entry {i} claims seq {entry.seq}")
            if entry.prev_hash != expected_prev:
                raise AuditTampered(f"entry {i} does not follow its predecessor")
            if entry.entry_hash != entry.compute_hash():
                raise AuditTampered(f"entry {i} content does not match its hash")
            expected_prev = entry.entry_hash
        if len(entries) != written:
            raise AuditTampered(f"{written} entries were written and {len(entries)} are here")

    def intact(self, within: float = 10.0) -> bool:
        """Does it verify? For a page that asks every few seconds: the answer may
        be that many seconds old. verify() is the one that looks now."""
        asked = time.monotonic()
        if asked - self._looked >= within:
            try:
                self.verify()
                self._held = True
            except AuditTampered:
                self._held = False
            self._looked = asked
        return self._held

    def entries(self, mandate_id: str | None = None) -> list[AuditEntry]:
        with self._lock:
            if mandate_id is None:
                return list(self._entries)
            return [e for e in self._entries if e.mandate_id == mandate_id]

    @property
    def head(self) -> str:
        """Hash of the newest entry."""
        with self._lock:
            return self._entries[-1].entry_hash if self._entries else GENESIS

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
