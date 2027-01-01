"""The ledger against a model, for sequences nobody thought to write down.

Hypothesis plays arbitrary orders of hold, charge, lose the answer, settle and
give back over a small tree of budgets, and after every step compares the ledger
with a few lines of plain arithmetic. What must never break: no account passes
its cap, and every level agrees on what was spent beneath it.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from hypothesis import settings, strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, consumes, invariant, rule

from pocketchange.ledger import (
    AlreadySettled, InFlight, InsufficientBudget, MemoryLedger, WrongPhase)
from pocketchange.sqlite_store import Database, SqliteLedger

CAPS = {"m": 1_000, "left": 600, "right": 600, "left.a": 250, "left.b": 400}
PATHS = [(), ("left",), ("right",), ("left", "left.a"), ("left", "left.b")]


class LedgerMachine(RuleBasedStateMachine):
    holds = Bundle("holds")

    def build(self):
        return MemoryLedger()

    def __init__(self) -> None:
        super().__init__()
        self.ledger = self.build()
        self.ledger.open("m", CAPS["m"])
        # key -> [amount, accounts, phase]
        self.model: dict[str, list] = {}

    def used(self, account: str, *phases: str) -> int:
        return sum(amount for amount, accounts, phase in self.model.values()
                   if account in accounts and phase in phases)

    @rule(target=holds, key=st.sampled_from([f"k{n}" for n in range(12)]),
          amount=st.integers(1, 700), path=st.sampled_from(PATHS))
    def reserve(self, key, amount, path):
        accounts = ("m", *path)
        room = all(amount <= CAPS[a] - self.used(a, "open", "charging", "unknown", "settled")
                   for a in accounts)
        prior = self.model.get(key)
        try:
            held = self.ledger.reserve("m", amount, key, exclusive=True,
                                       envelopes=[(p, CAPS[p]) for p in path])
        except AlreadySettled:
            assert prior and prior[2] == "settled"
        except InFlight:
            assert prior and prior[2] != "settled"
        except InsufficientBudget:
            assert prior is None and not room
        else:
            assert prior is None and room
            self.model[key] = [amount, accounts, "open"]
            return held
        return None

    @rule(held=holds)
    def charge(self, held):
        row = held and self.live(held)
        if row:
            try:
                self.ledger.begin_charge(held.id)
            except WrongPhase:
                assert row[2] != "open"
            else:
                assert row[2] == "open"
                row[2] = "charging"

    @rule(held=holds)
    def lose_the_answer(self, held):
        row = held and self.live(held)
        if row:
            try:
                self.ledger.mark_unknown(held.id)
            except WrongPhase:
                assert row[2] != "charging"
            else:
                assert row[2] == "charging"
                row[2] = "unknown"

    @rule(held=consumes(holds))
    def settle(self, held):
        row = held and self.live(held)
        if row:
            self.ledger.commit(held.id, order_id="o")
            row[2] = "settled"

    @rule(held=consumes(holds))
    def give_back(self, held):
        if held and self.live(held):
            self.ledger.release(held.id)
            del self.model[held.idempotency_key]

    def live(self, held):
        """The model's row, if this exact hold is still the one behind its key."""
        now = self.ledger.find(held.idempotency_key)
        return self.model[held.idempotency_key] if now and now.id == held.id \
            and not now.settled else None

    @invariant()
    def every_account_matches_and_none_is_over(self):
        for account, cap in CAPS.items():
            if account != "m" and not any(account in row[1] for row in self.model.values()):
                continue                                    # perhaps never opened
            s = self.ledger.state(account)
            assert s.committed_paise == self.used(account, "settled")
            assert s.reserved_paise == self.used(account, "open", "charging", "unknown")
            assert s.committed_paise + s.reserved_paise <= cap

    @invariant()
    def open_holds_are_exactly_the_unfinished_ones(self):
        assert {r.idempotency_key: r.phase.replace("held", "open")
                for r in self.ledger.open_holds()} == {
            k: row[2] for k, row in self.model.items() if row[2] != "settled"}


class SqliteMachine(LedgerMachine):
    def build(self):
        self.folder = Path(tempfile.mkdtemp())
        self.db = Database(self.folder / "gateway.db")
        return SqliteLedger(self.db)

    @rule()
    def restart(self):
        """Close the file and open it again. Nothing may be different after."""
        self.db.close()
        self.db = Database(self.folder / "gateway.db")
        self.ledger = SqliteLedger(self.db)

    def teardown(self):
        self.db.close()
        shutil.rmtree(self.folder)


TestMemoryLedger = LedgerMachine.TestCase
TestMemoryLedger.settings = settings(max_examples=120, stateful_step_count=40, deadline=None)
TestSqliteLedger = SqliteMachine.TestCase
TestSqliteLedger.settings = settings(max_examples=25, stateful_step_count=30, deadline=None)
