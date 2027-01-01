"""Enough of the Firestore client to run the ledger and the record store offline.

Until this existed the Firestore code had one manual smoke script and no test, so
the backend a deployment uses was the one nobody checked.

It models the two properties the code relies on and a dict would hide:

  * A transaction reads a snapshot, and commits only if nothing it read has
    changed since. If something did, the whole function runs again.
  * Every read in a transaction comes before every write.

`on_read` lets a test slip another writer in at an exact moment, and
`lose_next_reply` makes a commit that happens look like one that did not.

Contention that outlives the retries is a bare ValueError, because that is what the
real client raises. This used to have an exception of its own for it, and so hid
that the ledger took the real one for a refusal.
"""

from __future__ import annotations

import copy
import itertools
import threading
from typing import Any, Callable

MAX_ATTEMPTS = 5


class AlreadyExists(Exception):
    """create() on a document that is there."""


class Increment:
    def __init__(self, value: int) -> None:
        self.value = value


class Snapshot:
    def __init__(self, ref: "Ref", data: dict | None, version: int) -> None:
        self.reference, self.id = ref, ref.id
        self._data, self.version = copy.deepcopy(data), version

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict | None:
        return copy.deepcopy(self._data)


class Ref:
    def __init__(self, client: "Client", path: str) -> None:
        self._client, self.path, self.id = client, path, path.rsplit("/", 1)[-1]

    def collection(self, name: str) -> "Collection":
        return Collection(self._client, f"{self.path}/{name}")

    def get(self, transaction: "Transaction | None" = None) -> Snapshot:
        if transaction is not None:
            return transaction._read(self)
        return self._client._snapshot(self)

    def set(self, data: dict) -> None:
        self._client._apply([("set", self, data)])

    def create(self, data: dict) -> None:
        self._client._apply([("create", self, data)])

    def update(self, data: dict) -> None:
        self._client._apply([("update", self, data)])

    def delete(self) -> None:
        self._client._apply([("delete", self, {})])


class Collection:
    def __init__(self, client: "Client", path: str) -> None:
        self._client, self.path = client, path

    def document(self, doc_id: str) -> Ref:
        assert doc_id and "/" not in doc_id, f"not a document id: {doc_id!r}"
        return Ref(self._client, f"{self.path}/{doc_id}")

    def stream(self):
        if self._client.down:
            raise ConnectionError("firestore unreachable")
        with self._client._lock:
            paths = [p for p in self._client._docs
                     if p.startswith(self.path + "/") and "/" not in p[len(self.path) + 1:]]
        for path in paths:
            snap = Ref(self._client, path).get()
            if snap.exists:
                yield snap


class Transaction:
    def __init__(self, client: "Client") -> None:
        self._client = client
        self._begin()

    def _begin(self) -> None:
        self._reads: dict[str, int] = {}
        self._writes: list[tuple[str, Ref, dict]] = []

    def _read(self, ref: Ref) -> Snapshot:
        assert not self._writes, "Firestore refuses a read after a write in one transaction"
        snap = self._client._snapshot(ref)
        self._reads[ref.path] = snap.version
        if self._client.on_read:
            self._client.on_read(ref)
        return snap

    def set(self, ref: Ref, data: dict) -> None:
        self._writes.append(("set", ref, data))

    def create(self, ref: Ref, data: dict) -> None:
        self._writes.append(("create", ref, data))

    def update(self, ref: Ref, data: dict) -> None:
        self._writes.append(("update", ref, data))

    def delete(self, ref: Ref) -> None:
        self._writes.append(("delete", ref, {}))


class Client:
    def __init__(self, project: str | None = None) -> None:
        self.project = project
        self._lock = threading.RLock()
        self._docs: dict[str, tuple[dict | None, int]] = {}
        self._clock = itertools.count(1)
        self.on_read: Callable[[Ref], None] | None = None
        self.down = False           # every call fails, as an outage would
        self.contended = False      # every commit finds that something changed
        self.lose_next_reply = False

    def collection(self, name: str) -> Collection:
        return Collection(self, name)

    def get_all(self, refs):
        return [ref.get() for ref in refs]

    def transaction(self) -> Transaction:
        return Transaction(self)

    def _snapshot(self, ref: Ref) -> Snapshot:
        if self.down:
            raise ConnectionError("firestore unreachable")
        with self._lock:
            data, version = self._docs.get(ref.path, (None, 0))
            return Snapshot(ref, data, version)

    def _apply(self, writes: list[tuple[str, Ref, dict]],
               reads: dict[str, int] | None = None) -> bool:
        if self.down:
            raise ConnectionError("firestore unreachable")
        with self._lock:
            for path, version in (reads or {}).items():
                if self._docs.get(path, (None, 0))[1] != version:
                    return False
            for kind, ref, _ in writes:
                there = self._docs.get(ref.path, (None, 0))[0] is not None
                if kind == "create" and there:
                    raise AlreadyExists(ref.path)
                assert kind != "update" or there, f"update of a missing document {ref.path}"
            for kind, ref, data in writes:
                current = copy.deepcopy(self._docs.get(ref.path, (None, 0))[0]) or {}
                if kind == "delete":
                    fresh: dict[str, Any] | None = None
                elif kind == "update":
                    fresh = current
                    for name, value in data.items():
                        fresh[name] = (fresh.get(name, 0) + value.value
                                       if isinstance(value, Increment) else copy.deepcopy(value))
                else:
                    fresh = copy.deepcopy(data)
                self._docs[ref.path] = (fresh, next(self._clock))
            return True


def transactional(fn):
    def run(transaction: Transaction, *args, **kwargs):
        for _ in range(MAX_ATTEMPTS):
            transaction._begin()
            result = fn(transaction, *args, **kwargs)
            client = transaction._client
            if not client.contended and client._apply(transaction._writes, transaction._reads):
                if client.lose_next_reply:
                    client.lose_next_reply = False
                    raise ConnectionError("no reply from firestore")
                return result
        raise ValueError(f"Failed to commit transaction in {MAX_ATTEMPTS} attempts.")
    return run
