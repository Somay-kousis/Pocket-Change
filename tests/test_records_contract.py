"""The record store: one set of rules, three backends.

Approvals, receipts, revocations, the audit and the supplier record all sit on
this, so whatever it promises here is what they can promise.
"""

from __future__ import annotations

import threading

import pytest

from pocketchange.records import (
    FirestoreRecords, MemoryRecords, RecordExists, SqliteRecords, StoreUnavailable, create, put)
from pocketchange.sqlite_store import Database
from tests.support import fake_firestore


@pytest.fixture(params=["memory", "sqlite", "firestore"])
def records(request, tmp_path):
    if request.param == "memory":
        return MemoryRecords()
    if request.param == "sqlite":
        return SqliteRecords(Database(tmp_path / "gateway.db"))
    return FirestoreRecords(client=fake_firestore.Client(), firestore=fake_firestore)


def test_what_was_written_is_what_is_read(records):
    put(records, "approvals", "a1", {"amount": 5, "cart": {"sku": ["x", 2]}, "note": "₹ ok"})
    assert records.get("approvals", "a1") == {"amount": 5, "cart": {"sku": ["x", 2]}, "note": "₹ ok"}
    assert records.get("approvals", "a2") is None


def test_kinds_do_not_see_each_other(records):
    put(records, "approvals", "x", {"n": 1})
    put(records, "receipts", "x", {"n": 2})
    assert records.get("approvals", "x") == {"n": 1}
    assert records.all("receipts") == [("x", {"n": 2})]
    assert records.all("nothing") == []


def test_all_comes_back_in_key_order(records):
    for key in ("000003", "000001", "000002"):
        put(records, "audit", key, {"k": key})
    assert [k for k, _ in records.all("audit")] == ["000001", "000002", "000003"]


def test_several_at_once_returns_those_that_exist(records):
    for key in ("a", "b/c"):
        put(records, "revoked", key, {"k": key})
    put(records, "other", "d", {"k": "d"})
    assert records.get_all("revoked", ["a", "b/c", "d", "e"]) == {"a": {"k": "a"}, "b/c": {"k": "b/c"}}
    assert records.get_all("revoked", []) == {}


def test_update_sees_the_current_value_and_returning_none_deletes(records):
    assert records.update("n", "k", lambda v: {"n": (v or {"n": 0})["n"] + 1}) == {"n": 1}
    assert records.update("n", "k", lambda v: {"n": v["n"] + 1}) == {"n": 2}
    assert records.update("n", "k", lambda v: None) is None
    assert records.get("n", "k") is None


def test_create_refuses_to_overwrite(records):
    create(records, "audit", "1", {"n": 1})
    with pytest.raises(RecordExists):
        create(records, "audit", "1", {"n": 2})
    assert records.get("audit", "1") == {"n": 1}


def test_an_update_that_raises_changes_nothing(records):
    put(records, "n", "k", {"n": 1})

    def refuse(value):
        value["n"] = 99
        raise ValueError("no")

    with pytest.raises(ValueError):
        records.update("n", "k", refuse)
    assert records.get("n", "k") == {"n": 1}


def test_a_value_handed_out_is_a_copy(records):
    put(records, "n", "k", {"list": [1]})
    records.get("n", "k")["list"].append(2)
    records.all("n")[0][1]["list"].append(3)
    assert records.get("n", "k") == {"list": [1]}


def test_concurrent_updates_all_count(records):
    gate = threading.Barrier(12)

    def bump():
        gate.wait()
        for _ in range(80):
            try:
                records.update("n", "k", lambda v: {"n": (v or {"n": 0})["n"] + 1})
                return
            except StoreUnavailable:
                continue

    threads = [threading.Thread(target=bump) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert records.get("n", "k") == {"n": 12}


@pytest.mark.parametrize("key", ["a/b", "..", "", "x" * 2_000, "__name__", "ünï cödé / 中"])
def test_any_string_is_a_usable_key(records, key):
    """Supplier names are keys, and an agent supplies them. Firestore refuses
    slashes, dots and very long ids, which used to be a 500."""
    put(records, "suppliers", key, {"key": key})
    assert records.get("suppliers", key) == {"key": key}
    assert records.all("suppliers") == [(key, {"key": key})]


def test_sqlite_survives_a_restart(tmp_path):
    put(SqliteRecords(Database(tmp_path / "g.db")), "n", "k", {"n": 1})
    assert SqliteRecords(Database(tmp_path / "g.db")).get("n", "k") == {"n": 1}


def test_an_outage_is_named_as_one():
    client = fake_firestore.Client()
    records = FirestoreRecords(client=client, firestore=fake_firestore)
    client.down = True
    for call in (lambda: records.get("n", "k"), lambda: records.all("n"),
                 lambda: put(records, "n", "k", {})):
        with pytest.raises(StoreUnavailable):
            call()


def test_the_store_says_whether_it_remembers(tmp_path):
    assert not MemoryRecords().durable
    assert SqliteRecords(Database(tmp_path / "g.db")).durable
