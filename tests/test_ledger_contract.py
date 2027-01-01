"""One set of rules for the ledger, run against every backend it has.

The gateway never learns which ledger it was given, so a rule that holds in
memory and not in SQLite or Firestore is a rule nobody has. Each test here runs
three times.
"""

from __future__ import annotations

import threading

import pytest

from pocketchange import ledger as ledger_module, sqlite_store
from pocketchange.ledger import (
    CHARGING, HELD, SETTLED, UNKNOWN, AlreadySettled, FirestoreLedger, InFlight,
    InsufficientBudget, LedgerError, LedgerUnavailable, MemoryLedger, UnknownMandate,
    UnknownReservation, WrongPhase)
from pocketchange.sqlite_store import Database, SqliteLedger
from tests.support import fake_firestore


@pytest.fixture(params=["memory", "sqlite", "firestore"])
def ledger(request, tmp_path):
    if request.param == "memory":
        return MemoryLedger()
    if request.param == "sqlite":
        return SqliteLedger(Database(tmp_path / "gateway.db"))
    return FirestoreLedger(client=fake_firestore.Client(), firestore=fake_firestore)


def figures(ledger, account):
    s = ledger.state(account)
    return s.cap_paise, s.committed_paise, s.reserved_paise


# --- a hold covers every level, or none of them -------------------------------


def test_one_hold_counts_against_the_mandate_and_every_level_above_the_payer(ledger):
    ledger.open("m", 10_000)
    held = ledger.reserve("m", 700, "k1", envelopes=[("branch", 5_000), ("leaf", 1_000)])
    assert held.phase == HELD
    assert figures(ledger, "m") == (10_000, 0, 700)
    assert figures(ledger, "branch") == (5_000, 0, 700)
    assert figures(ledger, "leaf") == (1_000, 0, 700)


def test_committing_moves_every_level_at_once(ledger):
    ledger.open("m", 10_000)
    held = ledger.reserve("m", 700, "k1", envelopes=[("branch", 5_000), ("leaf", 1_000)])
    ledger.commit(held.id, order_id="order_1")
    assert [figures(ledger, a)[1:] for a in ("m", "branch", "leaf")] == [(700, 0)] * 3
    assert ledger.find("k1").order_id == "order_1"


def test_releasing_gives_back_every_level_at_once(ledger):
    ledger.open("m", 10_000)
    held = ledger.reserve("m", 700, "k1", envelopes=[("branch", 5_000), ("leaf", 1_000)])
    ledger.release(held.id)
    assert [figures(ledger, a)[1:] for a in ("m", "branch", "leaf")] == [(0, 0)] * 3
    assert ledger.find("k1") is None


def test_a_level_that_cannot_cover_it_refuses_the_whole_hold(ledger):
    ledger.open("m", 10_000)
    with pytest.raises(InsufficientBudget) as caught:
        ledger.reserve("m", 700, "k1", envelopes=[("branch", 5_000), ("leaf", 699)])
    assert caught.value.account == "leaf" and caught.value.delegated
    assert figures(ledger, "m") == (10_000, 0, 0), "a refused hold must leave nothing behind"


def test_the_refusal_says_when_it_was_the_mandate_itself(ledger):
    ledger.open("m", 500)
    with pytest.raises(InsufficientBudget) as caught:
        ledger.reserve("m", 700, "k1", envelopes=[("branch", 5_000)])
    assert caught.value.account == "m" and not caught.value.delegated


def test_a_delegated_cap_is_a_running_total_not_a_price_limit(ledger):
    ledger.open("m", 100_000)
    for n in range(3):
        ledger.commit(ledger.reserve("m", 300, f"k{n}", envelopes=[("leaf", 1_000)]).id)
    with pytest.raises(InsufficientBudget):
        ledger.reserve("m", 300, "k4", envelopes=[("leaf", 1_000)])


def test_a_level_cannot_be_reopened_at_a_different_cap(ledger):
    ledger.open("m", 10_000)
    ledger.reserve("m", 100, "k1", envelopes=[("leaf", 1_000)])
    with pytest.raises(LedgerError):
        ledger.reserve("m", 100, "k2", envelopes=[("leaf", 9_000)])
    assert figures(ledger, "leaf") == (1_000, 0, 100)
    with pytest.raises(LedgerError):
        ledger.open("m", 20_000)


def test_nothing_is_held_against_a_mandate_nobody_opened(ledger):
    with pytest.raises(UnknownMandate):
        ledger.reserve("never", 1, "k1", envelopes=[("leaf", 1_000)])
    with pytest.raises(UnknownMandate):
        ledger.state("leaf")


# --- one key, one charge ------------------------------------------------------


def test_an_exclusive_hold_is_not_shared(ledger):
    ledger.open("m", 10_000)
    held = ledger.reserve("m", 100, "k1", exclusive=True)
    with pytest.raises(InFlight) as caught:
        ledger.reserve("m", 100, "k1", exclusive=True)
    assert caught.value.reservation.id == held.id
    assert ledger.reserve("m", 100, "k1").id == held.id     # the shared form still works


def test_a_settled_key_is_never_handed_back(ledger):
    ledger.open("m", 10_000)
    ledger.commit(ledger.reserve("m", 100, "k1").id)
    with pytest.raises(AlreadySettled):
        ledger.reserve("m", 100, "k1")


def test_a_released_key_can_be_used_again(ledger):
    ledger.open("m", 10_000)
    ledger.release(ledger.reserve("m", 100, "k1").id)
    assert ledger.reserve("m", 100, "k1").phase == HELD


# --- making a hold smaller ----------------------------------------------------


def test_reducing_a_hold_frees_the_difference_at_every_level(ledger):
    ledger.open("m", 10_000)
    held = ledger.reserve("m", 900, "k1", envelopes=[("leaf", 1_000)])
    assert ledger.reduce(held.id, 200).amount_paise == 200
    assert figures(ledger, "m") == (10_000, 0, 200)
    assert figures(ledger, "leaf") == (1_000, 0, 200)
    ledger.commit(held.id)
    assert figures(ledger, "leaf") == (1_000, 200, 0)


@pytest.mark.parametrize("amount", [0, -5, 900, 5_000])
def test_a_hold_only_ever_gets_smaller(ledger, amount):
    ledger.open("m", 10_000)
    held = ledger.reserve("m", 900, "k1")
    with pytest.raises(ValueError):
        ledger.reduce(held.id, amount)
    assert figures(ledger, "m") == (10_000, 0, 900)


def test_a_hold_cannot_change_once_the_rail_was_asked(ledger):
    ledger.open("m", 10_000)
    held = ledger.reserve("m", 900, "k1")
    ledger.begin_charge(held.id)
    with pytest.raises(WrongPhase):
        ledger.reduce(held.id, 200)


# --- the phases ---------------------------------------------------------------


def test_only_one_caller_can_start_the_charge(ledger):
    ledger.open("m", 10_000)
    held = ledger.reserve("m", 100, "k1")
    assert ledger.begin_charge(held.id).phase == CHARGING
    with pytest.raises(WrongPhase):
        ledger.begin_charge(held.id)


def test_an_unknown_outcome_keeps_the_money_held(ledger):
    ledger.open("m", 1_000)
    held = ledger.reserve("m", 900, "k1")
    ledger.begin_charge(held.id)
    assert ledger.mark_unknown(held.id).phase == UNKNOWN
    assert figures(ledger, "m") == (1_000, 0, 900)
    with pytest.raises(InsufficientBudget):
        ledger.reserve("m", 200, "k2")


def test_open_holds_are_the_ones_nobody_has_finished(ledger):
    ledger.open("m", 1_000)
    ids = [ledger.reserve("m", 100, f"k{n}").id for n in range(5)]
    for i in ids[1:]:
        ledger.begin_charge(i)
    ledger.mark_unknown(ids[2])
    ledger.commit(ids[3])
    ledger.release(ids[4])
    assert [(r.idempotency_key, r.phase) for r in ledger.open_holds()] == [
        ("k0", HELD), ("k1", CHARGING), ("k2", UNKNOWN)]


@pytest.mark.parametrize("phase", [HELD, CHARGING, UNKNOWN])
def test_any_open_hold_can_end_either_way(ledger, phase):
    ledger.open("m", 1_000)
    for key, finish in (("a", ledger.commit), ("b", ledger.release)):
        held = ledger.reserve("m", 100, key)
        if phase != HELD:
            ledger.begin_charge(held.id)
        if phase == UNKNOWN:
            ledger.mark_unknown(held.id)
        finish(held.id)
    assert figures(ledger, "m") == (1_000, 100, 0)


def test_a_settled_hold_is_finished(ledger):
    ledger.open("m", 1_000)
    held = ledger.reserve("m", 100, "k1")
    ledger.commit(held.id)
    for again in (ledger.commit, ledger.release, ledger.begin_charge, ledger.mark_unknown):
        with pytest.raises(LedgerError):
            again(held.id)
    assert figures(ledger, "m") == (1_000, 100, 0)
    assert ledger.find("k1").phase == SETTLED


def test_an_id_nobody_issued(ledger):
    for call in (ledger.commit, ledger.release, ledger.begin_charge, ledger.mark_unknown):
        with pytest.raises(UnknownReservation):
            call("0" * 32)


@pytest.mark.parametrize("amount", [0, -1])
def test_a_hold_is_for_a_positive_amount(ledger, amount):
    ledger.open("m", 1_000)
    with pytest.raises(ValueError):
        ledger.reserve("m", amount, "k1")


# --- at the same moment -------------------------------------------------------


def test_racing_payers_cannot_pass_a_shared_cap(ledger):
    """Forty at once, each a tenth of the cap, all on a brand new sub-budget.

    Brand new matters. The Firestore ledger used to open a sub-budget by looking
    and then writing, so the second opener wiped the first one's hold.
    """
    ledger.open("m", 10_000)
    won, gate = [], threading.Barrier(40)

    def payer(n):
        gate.wait()
        for _ in range(60):                # contention is a retry, not a refusal
            try:
                won.append(ledger.reserve("m", 100, f"k{n}", envelopes=[("leaf", 1_000)]))
                return
            except InsufficientBudget:
                return
            except LedgerUnavailable:
                continue

    threads = [threading.Thread(target=payer, args=(n,)) for n in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(won) == 10
    assert figures(ledger, "leaf") == (1_000, 0, 1_000)
    assert figures(ledger, "m") == (10_000, 0, 1_000)


def test_a_second_payer_cannot_look_while_the_first_is_deciding(ledger, monkeypatch):
    """The race above hopes for an overlap, and without the lock it missed one in
    13 runs of 17. This makes the overlap: the first payer stands between looking
    at the balance and taking from it until the second has looked too."""
    real = ledger_module.check_cover
    first, second = threading.Event(), threading.Event()

    def stands_there(*args, **kwargs):
        real(*args, **kwargs)
        if first.is_set():
            second.set()
        else:
            first.set()
            second.wait(0.4)

    for module in (ledger_module, sqlite_store):
        monkeypatch.setattr(module, "check_cover", stands_there)
    ledger.open("m", 1_000)
    answers = []

    def pay(key):
        try:
            answers.append(ledger.reserve("m", 600, key))
        except LedgerError as exc:
            answers.append(type(exc))

    threads = [threading.Thread(target=pay, args=(k,)) for k in ("a", "b")]
    threads[0].start()
    first.wait(2)
    threads[1].start()
    for t in threads:
        t.join()
    assert answers.count(InsufficientBudget) == 1, answers
    assert ledger.state("m").reserved_paise == 600


def test_racing_copies_of_one_payment_get_one_hold(ledger):
    ledger.open("m", 10_000)
    won, gate = [], threading.Barrier(20)

    def payer():
        gate.wait()
        for _ in range(60):
            try:
                won.append(ledger.reserve("m", 100, "same", exclusive=True))
                return
            except InFlight:
                return
            except LedgerUnavailable:
                continue

    threads = [threading.Thread(target=payer) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(won) == 1
    assert figures(ledger, "m") == (10_000, 0, 100)


# --- what only one backend can get wrong --------------------------------------


def test_a_second_opener_does_not_wipe_the_first_ones_hold():
    """The exact interleaving, not a hopeful race: another payer opens and holds
    on the same sub-budget right after we looked and found nothing there."""
    client = fake_firestore.Client()
    ours = FirestoreLedger(client=client, firestore=fake_firestore)
    theirs = FirestoreLedger(client=client, firestore=fake_firestore)
    ours.open("m", 10_000)
    sneaked = []

    def another_payer(ref):
        if ref.path.endswith("/leaf") and not sneaked:
            sneaked.append(True)
            theirs.reserve("m", 900, "theirs", envelopes=[("leaf", 1_000)])

    client.on_read = another_payer
    with pytest.raises(InsufficientBudget):
        ours.reserve("m", 900, "ours", envelopes=[("leaf", 1_000)])
    assert figures(ours, "leaf") == (1_000, 0, 900)


def test_a_second_opener_of_a_mandate_does_not_reset_it():
    client = fake_firestore.Client()
    ledger = FirestoreLedger(client=client, firestore=fake_firestore)
    ledger.open("m", 1_000)
    ledger.commit(ledger.reserve("m", 800, "k1").id)
    assert ledger.open("m", 1_000).committed_paise == 800


def test_an_outage_is_a_ledger_error_not_a_crash():
    client = fake_firestore.Client()
    ledger = FirestoreLedger(client=client, firestore=fake_firestore)
    ledger.open("m", 1_000)
    held = ledger.reserve("m", 100, "k1")
    client.down = True
    for call in (lambda: ledger.reserve("m", 100, "k2"), lambda: ledger.commit(held.id),
                 lambda: ledger.state("m"), lambda: ledger.open("n", 5)):
        with pytest.raises(LedgerUnavailable):
            call()


def test_contention_that_outlives_the_retries_is_not_a_refusal():
    """The client gives up with a ValueError, which is also how the ledger says
    that it was asked for something wrong. Taken for that, a payment the rail had
    already made ended as a crash with no order id written anywhere."""
    client = fake_firestore.Client()
    ledger = FirestoreLedger(client=client, firestore=fake_firestore)
    ledger.open("m", 1_000)
    held = ledger.reserve("m", 100, "k1")
    client.contended = True
    for call in (lambda: ledger.reserve("m", 100, "k2"), lambda: ledger.begin_charge(held.id),
                 lambda: ledger.commit(held.id), lambda: ledger.release(held.id),
                 lambda: ledger.open("n", 5)):
        with pytest.raises(LedgerUnavailable):
            call()
    with pytest.raises(ValueError, match="cannot be reduced"):
        ledger.reduce(held.id, 500)                              # this one is ours


def test_a_hold_whose_reply_was_lost_is_found_again():
    """The store took it and the answer got lost. The id was ours to begin with,
    so there is no need to guess."""
    client = fake_firestore.Client()
    ledger = FirestoreLedger(client=client, firestore=fake_firestore)
    ledger.open("m", 1_000)
    client.lose_next_reply = True
    held = ledger.reserve("m", 100, "k1")
    assert ledger.find("k1") == held
    assert figures(ledger, "m") == (1_000, 0, 100)


def test_sqlite_keeps_everything_across_a_restart(tmp_path):
    path = tmp_path / "gateway.db"
    before = SqliteLedger(Database(path))
    before.open("m", 10_000)
    before.commit(before.reserve("m", 700, "paid", envelopes=[("leaf", 1_000)]).id, order_id="o1")
    asked = before.reserve("m", 200, "asked", envelopes=[("leaf", 1_000)])
    before.begin_charge(asked.id)

    after = SqliteLedger(Database(path))
    assert figures(after, "m") == (10_000, 700, 200)
    assert figures(after, "leaf") == (1_000, 700, 200)
    assert [r.idempotency_key for r in after.open_holds()] == ["asked"]
    with pytest.raises(AlreadySettled):
        after.reserve("m", 700, "paid")


def test_two_processes_can_share_one_sqlite_file(tmp_path):
    """Two connections, as two worker processes would have."""
    path = tmp_path / "gateway.db"
    one, two = SqliteLedger(Database(path)), SqliteLedger(Database(path))
    one.open("m", 1_000)
    one.reserve("m", 900, "k1")
    with pytest.raises(InsufficientBudget):
        two.reserve("m", 200, "k2")


@pytest.mark.parametrize("amount", [0.5, 1_000.0, True, "1000", None, float("nan"), float("inf")],
                         ids=repr)
def test_money_is_whole_paise_and_nothing_that_looks_like_it(ledger, amount):
    """Not-a-number is not more than any cap, so a hold of it passed every check
    and made every balance after it not a number."""
    ledger.open("m", 1_000)
    with pytest.raises(ValueError):
        ledger.reserve("m", amount, "k")
    with pytest.raises(ValueError):
        ledger.open("other", amount)
    with pytest.raises(ValueError):
        ledger.reserve("m", 10, "k", envelopes=[("e", amount)])
    held = ledger.reserve("m", 100, "k2")
    with pytest.raises(ValueError):
        ledger.reduce(held.id, amount)
    assert ledger.state("m").reserved_paise == 100
