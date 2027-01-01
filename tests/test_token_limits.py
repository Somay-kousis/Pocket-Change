"""How long the gateway will think about a token.

A holder can append Datalog of its own, so the thinking needs a bound. The
library's default is one millisecond of wall clock. That bound was being met by
ordinary tokens whenever the machine was busy, and the payment was refused.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest
from biscuit_auth import AuthorizerBuilder, BlockBuilder, KeyPair

from pocketchange import identity, token
from pocketchange.policy import Operation


@pytest.fixture(scope="module")
def root():
    me = identity.web("pocketchange.dev", "principal", keypair=KeyPair())
    return token.mint(me, budget_paise=10_000, max_depth=3,
                      expires=datetime.now(timezone.utc) + timedelta(hours=1))


def test_every_check_is_given_enough_time(root, monkeypatch):
    """Under load, 13 of 24,000 checks of a valid token were refused. Waiting for
    that to happen again would make a slow test that usually passes, so this
    looks at the limit each check is really run with."""
    given = []

    class Watched:
        def __init__(self, *args):
            self.builder = AuthorizerBuilder(*args)

        def limits(self):
            return self.builder.limits()

        def set_limits(self, limits):
            self.builder.set_limits(limits)

        def build(self, tok):
            given.append(self.builder.limits().max_time)
            return self.builder.build(tok)

    monkeypatch.setattr(token, "AuthorizerBuilder", Watched)
    token.verify(root, Operation("pay", 5_000))
    assert given == [token.MAX_CHECK_TIME] and given[0] >= timedelta(milliseconds=100)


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
    assert time.perf_counter() - started < 0.25
