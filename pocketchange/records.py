"""Everything the gateway has to remember that is not a balance.

Held approvals, receipts, revocations, the audit, the supplier record, standing
orders, agent cards. Each of these had its own dictionary, and a restart emptied
all of them: a payment waiting on a person was forgotten with its budget still
held, and the audit trail began again from nothing.

They need very little from storage, so the interface is three calls. `update` is
the one that matters. It reads, lets the caller decide, and writes, as a single
step that nobody else can land in the middle of. "Approve this if it is still
pending" is an update; so is "count one more order".

Nothing here caches. What is in the store is the truth, so a revocation written
by one process is seen by the next request in another.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol, Sequence

if TYPE_CHECKING:
    from .ledger import Ledger
    from .sqlite_store import Database

Value = dict[str, Any]
Change = Callable[[Value | None], Value | None]


class StoreUnavailable(Exception):
    """The store did not answer. A write may have arrived all the same."""


class RecordExists(Exception):
    """create() found something already there."""


class Records(Protocol):
    name: str
    durable: bool

    def get(self, kind: str, key: str) -> Value | None: ...
    def get_all(self, kind: str, keys: Sequence[str]) -> dict[str, Value]:
        """Those of these keys that exist, in one trip to the store."""
    def update(self, kind: str, key: str, change: Change) -> Value | None:
        """Atomically replace a record with change(current). None deletes it."""
    def all(self, kind: str) -> list[tuple[str, Value]]:
        """Every record of a kind, ordered by key."""


def put(records: Records, kind: str, key: str, value: Value) -> None:
    records.update(kind, key, lambda _: value)


def create(records: Records, kind: str, key: str, value: Value) -> None:
    """Write only if nothing is there. Two writers cannot both succeed."""
    def only_if_new(current: Value | None) -> Value:
        if current is not None:
            raise RecordExists(f"{kind} {key[:40]}")
        return value

    records.update(kind, key, only_if_new)


def delete(records: Records, kind: str, key: str) -> None:
    records.update(kind, key, lambda _: None)


class MemoryRecords:
    """Correct, and gone when the process is. For tests and trying things out."""

    name, durable = "memory", False

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # Held as text, so a caller cannot change a record by changing what it
        # was handed, and so a value JSON cannot hold fails here as it would in
        # the backends that keep it.
        self._rows: dict[str, dict[str, str]] = {}

    def get(self, kind: str, key: str) -> Value | None:
        with self._lock:
            raw = self._rows.get(kind, {}).get(key)
        return json.loads(raw) if raw is not None else None

    def get_all(self, kind: str, keys: Sequence[str]) -> dict[str, Value]:
        with self._lock:
            rows = self._rows.get(kind, {})
            return {key: json.loads(rows[key]) for key in keys if key in rows}

    def update(self, kind: str, key: str, change: Change) -> Value | None:
        with self._lock:
            value = change(self.get(kind, key))
            rows = self._rows.setdefault(kind, {})
            if value is None:
                rows.pop(key, None)
            else:
                rows[key] = json.dumps(value)
            return value

    def all(self, kind: str) -> list[tuple[str, Value]]:
        with self._lock:
            rows = sorted(self._rows.get(kind, {}).items())
        return [(key, json.loads(raw)) for key, raw in rows]


class SqliteRecords:
    """The same local file the ledger uses."""

    name, durable = "sqlite", True

    def __init__(self, db: "Database") -> None:
        self._db = db

    def get(self, kind: str, key: str) -> Value | None:
        try:
            rows = self._db.read("SELECT value FROM records WHERE kind = ? AND key = ?",
                                 (kind, key))
        except sqlite3.Error as exc:
            raise StoreUnavailable(str(exc)) from exc
        return json.loads(rows[0][0]) if rows else None

    def get_all(self, kind: str, keys: Sequence[str]) -> dict[str, Value]:
        marks = ", ".join("?" * len(keys))
        try:
            rows = self._db.read(
                f"SELECT key, value FROM records WHERE kind = ? AND key IN ({marks})",
                (kind, *keys))
        except sqlite3.Error as exc:
            raise StoreUnavailable(str(exc)) from exc
        return {key: json.loads(raw) for key, raw in rows}

    def update(self, kind: str, key: str, change: Change) -> Value | None:
        try:
            with self._db.write() as conn:
                row = conn.execute("SELECT value FROM records WHERE kind = ? AND key = ?",
                                   (kind, key)).fetchone()
                value = change(json.loads(row[0]) if row else None)
                if value is None:
                    conn.execute("DELETE FROM records WHERE kind = ? AND key = ?", (kind, key))
                else:
                    conn.execute("INSERT INTO records (kind, key, value) VALUES (?, ?, ?) "
                                 "ON CONFLICT (kind, key) DO UPDATE SET value = excluded.value",
                                 (kind, key, json.dumps(value)))
                return value
        except sqlite3.Error as exc:
            raise StoreUnavailable(str(exc)) from exc

    def all(self, kind: str) -> list[tuple[str, Value]]:
        try:
            rows = self._db.read("SELECT key, value FROM records WHERE kind = ? ORDER BY key",
                                 (kind,))
        except sqlite3.Error as exc:
            raise StoreUnavailable(str(exc)) from exc
        return [(key, json.loads(raw)) for key, raw in rows]


class FirestoreRecords:
    """One collection per kind, for a gateway that runs in Google Cloud.

    Document ids are hashes. Firestore refuses ids with slashes, ids of "." or
    "..", and ids past 1,500 bytes, and some keys here are supplier names that
    an agent chose. The readable key is kept inside the document.
    """

    name, durable = "firestore", True

    def __init__(self, project: str | None = None, prefix: str = "pocketchange_", *,
                 client: Any = None, firestore: Any = None) -> None:
        if firestore is None:
            from google.cloud import firestore as real

            firestore = real
        self._firestore = firestore
        self._db = client if client is not None else firestore.Client(project=project)
        self._prefix = prefix

    def _ref(self, kind: str, key: str) -> Any:
        return self._db.collection(self._prefix + kind).document(
            hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest())

    def get(self, kind: str, key: str) -> Value | None:
        try:
            row = self._ref(kind, key).get().to_dict()
        except Exception as exc:  # noqa: BLE001 - the client raises many types
            raise StoreUnavailable(type(exc).__name__) from exc
        return json.loads(row["value"]) if row else None

    def get_all(self, kind: str, keys: Sequence[str]) -> dict[str, Value]:
        try:
            found = [d.to_dict() for d in self._db.get_all([self._ref(kind, k) for k in keys])]
        except Exception as exc:  # noqa: BLE001
            raise StoreUnavailable(type(exc).__name__) from exc
        return {row["key"]: json.loads(row["value"]) for row in found if row}

    def update(self, kind: str, key: str, change: Change) -> Value | None:
        ref = self._ref(kind, key)
        ours: list[BaseException] = []

        def txn(transaction: Any) -> Value | None:
            row = ref.get(transaction=transaction).to_dict()
            try:
                value = change(json.loads(row["value"]) if row else None)
            except BaseException as exc:
                ours.append(exc)           # the caller's refusal, not the store's
                raise
            if value is None:
                transaction.delete(ref)
            else:
                transaction.set(ref, {"key": key, "value": json.dumps(value)})
            return value

        try:
            return self._firestore.transactional(txn)(self._db.transaction())
        except Exception as exc:  # noqa: BLE001
            if ours and exc is ours[-1]:
                raise
            raise StoreUnavailable(type(exc).__name__) from exc

    def all(self, kind: str) -> list[tuple[str, Value]]:
        try:
            rows = [d.to_dict() for d in self._db.collection(self._prefix + kind).stream()]
        except Exception as exc:  # noqa: BLE001
            raise StoreUnavailable(type(exc).__name__) from exc
        return sorted((r["key"], json.loads(r["value"])) for r in rows)


# --- choosing one --------------------------------------------------------------


@dataclass(frozen=True)
class Stores:
    """The ledger and the record store, always on the same backend."""

    ledger: "Ledger"
    records: Records

    @property
    def durable(self) -> bool:
        return self.records.durable


def from_env() -> Stores:
    """What POCKETCHANGE_STORE names, and never something else instead.

        memory           nothing survives a restart
        sqlite:PATH      one local file
        firestore        the project in GOOGLE_CLOUD_PROJECT

    Unset, a configured Google Cloud project means Firestore and anything else
    means memory. An unreachable Firestore used to fall back to memory without a
    word, so a gateway could run for days on books it was going to lose. It stops
    now, and says what to set.
    """
    from .ledger import FirestoreLedger, MemoryLedger

    project = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
    choice = os.getenv("POCKETCHANGE_STORE", "").strip() or ("firestore" if project else "memory")

    if choice == "memory":
        return Stores(MemoryLedger(), MemoryRecords())
    if choice.startswith("sqlite:") and choice != "sqlite:":
        from .sqlite_store import Database, SqliteLedger

        db = Database(Path(choice.removeprefix("sqlite:")).expanduser())
        return Stores(SqliteLedger(db), SqliteRecords(db))
    if choice == "firestore":
        try:
            ledger = FirestoreLedger(project=project or None)
            records = FirestoreRecords(project=project or None)
            records.get("startup", "probe")
            return Stores(ledger, records)
        except Exception as exc:
            raise StoreUnavailable(
                f"Firestore is configured and did not answer ({type(exc).__name__}: {exc}). "
                "Fix the credentials, or set POCKETCHANGE_STORE=memory or "
                "POCKETCHANGE_STORE=sqlite:PATH to run without it.") from exc
    raise ValueError(
        f"POCKETCHANGE_STORE={choice!r} is not memory, sqlite:PATH or firestore")
