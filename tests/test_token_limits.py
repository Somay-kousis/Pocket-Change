"""How long the gateway will think about a token.

A holder can append Datalog of its own, so the thinking needs a bound. The
library's default is one millisecond of wall clock. That bound was being met by
ordinary tokens whenever the machine was busy, and the payment was refused.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from biscuit_auth import BlockBuilder, KeyPair

from pocketchange import identity, token
from pocketchange.policy import Operation


@pytest.fixture(scope="module")
def root():
    me = identity.web("pocketchange.dev", "principal", keypair=KeyPair())
    return token.mint(me, budget_paise=10_000, max_depth=3,
                      expires=datetime.now(timezone.utc) + timedelta(hours=1))


def test_a_busy_machine_does_not_refuse_a_valid_payment(root):
    """Sixteen threads checking while others hog the processor. About one check
    in two thousand failed here before."""
    refused, busy = [], threading.Event()

    def hog():
        while not busy.is_set():
            sum(i * i for i in range(2_000))

    def check():
        for _ in range(250):
            try:
                token.verify(root, Operation("pay", 5_000))
            except token.Denied as exc:
                refused.append(str(exc))

    hogs = [threading.Thread(target=hog, daemon=True) for _ in range(3)]
    checkers = [threading.Thread(target=check) for _ in range(16)]
    for t in hogs + checkers:
        t.start()
    for t in checkers:
        t.join()
    busy.set()
    assert refused == []


def test_the_bound_is_ours_and_not_the_library_default():
    assert token.MAX_CHECK_TIME >= timedelta(milliseconds=100)


def test_a_token_built_to_be_expensive_is_refused_quickly(root):
    """Ten facts joined six ways is a million combinations. It must end in a
    refusal, and soon."""
    facts = "\n".join(f"n({i});" for i in range(10))
    rule = ("big($a, $b, $c, $d, $e, $f) <- n($a), n($b), n($c), n($d), n($e), n($f);\n"
            "check if big($a, $b, $c, $d, $e, $f), $a + $b + $c + $d + $e + $f > 999;")
    hostile = root.append(BlockBuilder(f"{facts}\n{rule}"))
    started = time.perf_counter()
    with pytest.raises(token.Denied):
        token.verify(hostile, Operation("pay", 100))
    assert time.perf_counter() - started < 5
