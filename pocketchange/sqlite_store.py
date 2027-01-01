"""The money state in one local file.

Memory forgets and Firestore needs a cloud account. Between them was nothing, so
anyone who ran this gateway on their own machine lost every mandate, hold and
receipt when it restarted. SQLite ships with Python, commits atomically, and
survives the process being killed halfway.

One connection behind one lock, and every change inside BEGIN IMMEDIATE. That
takes the write lock before anything is read, so a second process using the same
file waits its turn instead of deciding on figures that are about to change.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Sequence

from .ledger import (
    CHARGING, HELD, SETTLED, UNKNOWN, Envelope, LedgerError, LedgerState,
    LedgerUnavailable, Reservation, UnknownMandate, UnknownReservation, check_cap,
    check_cover, check_open, check_phase, check_reduction, check_request, new_reservation,
    refuse_repeat)

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id              TEXT PRIMARY KEY,
    cap_paise       INTEGER NOT NULL CHECK (cap_paise >= 0),
    committed_paise INTEGER NOT NULL DEFAULT 0 CHECK (committed_paise >= 0),
    reserved_paise  INTEGER NOT NULL DEFAULT 0 CHECK (reserved_paise >= 0),
    -- The invariant itself, in the one place no code path can go around.
    CHECK (committed_paise + reserved_paise <= cap_paise)
) STRICT;
CREATE TABLE IF NOT EXISTS holds (
    id              TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    mandate_id      TEXT NOT NULL,
    envelopes       TEXT NOT NULL,
    amount_paise    INTEGER NOT NULL CHECK (amount_paise > 0),
    created_at      TEXT NOT NULL,
    phase           TEXT NOT NULL CHECK (phase IN ('held','charging','unknown','settled')),
    order_id        TEXT NOT NULL DEFAULT ''
) STRICT;
CREATE INDEX IF NOT EXISTS holds_by_phase ON holds (phase);
CREATE TABLE IF NOT EXISTS records (
    kind  TEXT NOT NULL,
    key   TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (kind, key)
) STRICT;
"""


class Database:
    """One SQLite file, shared by the ledger and the record store."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Created private. The file names every supplier and amount, and SQLite
        # gives its -wal and -shm companions the same mode as the main file.
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None,
                                     check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        # FULL, not the faster NORMAL: with WAL, NORMAL can lose the last commits
        # in a power cut, and the last commit here is the payment just made.
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.executescript(SCHEMA)

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """All of it, or none of it."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def read(self, sql: str, args: Sequence[object] = ()) -> list[tuple]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_HOLD_COLUMNS = ("id, mandate_id, amount_paise, idempotency_key, created_at, phase, "
                 "envelopes, order_id")


def _reservation(row: tuple) -> Reservation:
    return Reservation(
        id=row[0], mandate_id=row[1], amount_paise=row[2], idempotency_key=row[3],
        created_at=datetime.fromisoformat(row[4]), phase=row[5],
        envelopes=tuple(n for n in row[6].split(",") if n), order_id=row[7])


class SqliteLedger:
    """The ledger protocol on a local file. Same rules, tested by the same suite."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        try:
            with self._db.write() as conn:
                yield conn
        except (LedgerError, ValueError):
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailable(f"ledger file: {type(exc).__name__}: {exc}") from exc

    def _read(self, sql: str, args: Sequence[object] = ()) -> list[tuple]:
        try:
            return self._db.read(sql, args)
        except sqlite3.Error as exc:
            raise LedgerUnavailable(f"ledger file: {type(exc).__name__}: {exc}") from exc

    def open(self, mandate_id: str, cap_paise: int) -> LedgerState:
        if cap_paise < 0:
            raise ValueError(f"negative cap: {cap_paise}")
        with self._write() as conn:
            conn.execute("INSERT OR IGNORE INTO accounts (id, cap_paise) VALUES (?, ?)",
                         (mandate_id, cap_paise))
            state = _state(conn, mandate_id)
            check_cap(mandate_id, state.cap_paise, cap_paise)
            return state

    def reserve(self, mandate_id: str, amount_paise: int, idempotency_key: str, *,
                exclusive: bool = False, envelopes: Sequence[Envelope] = ()) -> Reservation:
        check_request(amount_paise, idempotency_key)
        with self._write() as conn:
            prior = conn.execute(f"SELECT {_HOLD_COLUMNS} FROM holds WHERE idempotency_key = ?",
                                 (idempotency_key,)).fetchone()
            if prior is not None:
                return refuse_repeat(_reservation(prior), exclusive=exclusive)

            _state(conn, mandate_id)                      # refuses an unknown mandate
            for name, cap in envelopes:
                conn.execute("INSERT OR IGNORE INTO accounts (id, cap_paise) VALUES (?, ?)",
                             (name, cap))
                check_cap(name, _state(conn, name).cap_paise, cap)

            held = new_reservation(mandate_id, amount_paise, idempotency_key, envelopes)
            for name in held.accounts:
                s = _state(conn, name)
                check_cover(mandate_id, name, amount_paise, cap=s.cap_paise,
                            committed=s.committed_paise, reserved=s.reserved_paise)
                conn.execute("UPDATE accounts SET reserved_paise = reserved_paise + ? "
                             "WHERE id = ?", (amount_paise, name))
            conn.execute(
                "INSERT INTO holds (id, idempotency_key, mandate_id, envelopes, amount_paise, "
                "created_at, phase) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (held.id, idempotency_key, mandate_id, ",".join(held.envelopes), amount_paise,
                 held.created_at.isoformat(), HELD))
            return held

    def reduce(self, reservation_id: str, amount_paise: int) -> Reservation:
        with self._write() as conn:
            held = _locate(conn, reservation_id)
            freed = check_reduction(held, amount_paise)
            for name in held.accounts:
                conn.execute("UPDATE accounts SET reserved_paise = reserved_paise - ? "
                             "WHERE id = ?", (freed, name))
            conn.execute("UPDATE holds SET amount_paise = ? WHERE id = ?",
                         (amount_paise, reservation_id))
            return _locate(conn, reservation_id)

    def begin_charge(self, reservation_id: str) -> Reservation:
        return self._move(reservation_id, HELD, CHARGING)

    def mark_unknown(self, reservation_id: str) -> Reservation:
        return self._move(reservation_id, CHARGING, UNKNOWN)

    def _move(self, reservation_id: str, wanted: str, phase: str) -> Reservation:
        with self._write() as conn:
            check_phase(_locate(conn, reservation_id), wanted)
            conn.execute("UPDATE holds SET phase = ? WHERE id = ?", (phase, reservation_id))
            return _locate(conn, reservation_id)

    def commit(self, reservation_id: str, *, order_id: str = "") -> LedgerState:
        with self._write() as conn:
            held = _locate(conn, reservation_id)
            # One statement per account, so the CHECK on the row never sees a
            # moment where the amount is counted twice.
            for name in held.accounts:
                conn.execute("UPDATE accounts SET reserved_paise = reserved_paise - ?, "
                             "committed_paise = committed_paise + ? WHERE id = ?",
                             (held.amount_paise, held.amount_paise, name))
            conn.execute("UPDATE holds SET phase = ?, order_id = ? WHERE id = ?",
                         (SETTLED, order_id, reservation_id))
            return _state(conn, held.mandate_id)

    def release(self, reservation_id: str) -> LedgerState:
        with self._write() as conn:
            held = _locate(conn, reservation_id)
            for name in held.accounts:
                conn.execute("UPDATE accounts SET reserved_paise = reserved_paise - ? "
                             "WHERE id = ?", (held.amount_paise, name))
            conn.execute("DELETE FROM holds WHERE id = ?", (reservation_id,))
            return _state(conn, held.mandate_id)

    def state(self, mandate_id: str) -> LedgerState:
        rows = self._read("SELECT cap_paise, committed_paise, reserved_paise "
                          "FROM accounts WHERE id = ?", (mandate_id,))
        if not rows:
            raise UnknownMandate(f"no mandate opened for {mandate_id[:12]}")
        return LedgerState(mandate_id, *rows[0])

    def find(self, idempotency_key: str) -> Reservation | None:
        rows = self._read(f"SELECT {_HOLD_COLUMNS} FROM holds WHERE idempotency_key = ?",
                          (idempotency_key,))
        return _reservation(rows[0]) if rows else None

    def open_holds(self) -> list[Reservation]:
        return [_reservation(r) for r in self._read(
            f"SELECT {_HOLD_COLUMNS} FROM holds WHERE phase != ? ORDER BY created_at",
            (SETTLED,))]


def _state(conn: sqlite3.Connection, name: str) -> LedgerState:
    row = conn.execute("SELECT cap_paise, committed_paise, reserved_paise "
                       "FROM accounts WHERE id = ?", (name,)).fetchone()
    if row is None:
        raise UnknownMandate(f"no mandate opened for {name[:12]}")
    return LedgerState(name, *row)


def _locate(conn: sqlite3.Connection, reservation_id: str) -> Reservation:
    row = conn.execute(f"SELECT {_HOLD_COLUMNS} FROM holds WHERE id = ?",
                       (reservation_id,)).fetchone()
    if row is None:
        raise UnknownReservation(f"no open reservation {reservation_id[:12]}")
    held = _reservation(row)
    check_open(held)
    return held
