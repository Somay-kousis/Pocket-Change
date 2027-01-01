"""How much goes to one supplier in a day before a person looks.

A limit on a payment is passed by sending two halves, and a limit on a mandate by
using two mandates. Our own tree of agents splits everything by design, so nothing
that looks at one payment, or at one mandate, can see ten of them going to the
same place. This one looks at the place.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from merchant import sellers
from pocketchange.routes import judging
from pocketchange import gateway
from pocketchange.monitor import Verdict
from tests._operator import approve
from tests.attacks.conftest import Gateway


@pytest.fixture
def gw(monkeypatch):
    monkeypatch.setenv("POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE", "10000")
    return Gateway()


def pay(gw, amount, to="apex", raw=None, n=[0]):
    n[0] += 1                                             # a different cart each time
    extra = {"counterparty": to} if to else {}
    return gw.pay(raw or gw.mandate()["token"], amount, {"n": n[0]}, **extra)


def test_ten_small_ones_are_one_large_one(gw):
    raw = gw.mandate()["token"]
    assert [pay(gw, 2_000, raw=raw).status_code for _ in range(5)] == [200] * 5
    held = pay(gw, 2_000, raw=raw)
    assert held.status_code == 202
    waiting = gw.operator.get("/approvals").json()["pending"][0]
    assert waiting["kind"] == "payee_total" and "supplier" in waiting["because"]


def test_another_mandate_is_not_another_start(gw):
    assert [pay(gw, 6_000).status_code for _ in range(2)] == [200, 202]


def test_another_spelling_is_not_either(gw):
    assert pay(gw, 6_000, "Apex Traders").status_code == 200
    assert pay(gw, 6_000, "apex-traders.").status_code == 202


def test_leaving_the_name_out_is_a_name_of_its_own(gw):
    """Or the way round it would be to say nothing."""
    assert [pay(gw, 6_000, to=None).status_code for _ in range(2)] == [200, 202]


def test_other_suppliers_are_counted_by_themselves(gw):
    assert [pay(gw, 8_000, to).status_code for to in ("apex", "northgate")] == [200, 200]


def test_one_payment_over_it_is_seen_too(gw):
    assert pay(gw, 10_001).status_code == 202
    assert pay(gw, 10_000).status_code == 200


def test_after_a_person_has_looked_the_count_starts_again(gw):
    pay(gw, 9_000)
    held = pay(gw, 9_000).json()["detail"]["approval_id"]
    assert approve(gw.operator, held).json()["status"] == "approved"
    assert pay(gw, 9_000).status_code == 200
    assert pay(gw, 9_000).status_code == 202


def test_yesterday_does_not_count(gw, monkeypatch):
    pay(gw, 9_000)
    assert pay(gw, 9_000).status_code == 202
    tomorrow = datetime.now(timezone.utc) + timedelta(hours=25)
    monkeypatch.setattr(judging, "_this_hour", lambda: tomorrow.strftime("%Y-%m-%dT%H"))
    assert pay(gw, 9_000).status_code == 200


@pytest.mark.parametrize("setting,status", [("", 200), ("0", 200), ("plenty", 202)])
def test_unset_it_does_nothing_and_unreadable_it_always_asks(gw, monkeypatch, setting, status):
    monkeypatch.setenv("POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE", setting)
    assert pay(gw, 90_000).status_code == status


def test_a_supplier_and_its_host_are_one_party_here_too(monkeypatch):
    """The book knows them as one. Counted apart, two spellings were two allowances."""
    monkeypatch.setenv("POCKETCHANGE_APPROVE_ABOVE_PER_PAYEE_PAISE", "10000")
    gw = Gateway()
    gw.monitor(Verdict.ALLOW)
    host, seller = next(iter(sellers.BY_HOST.items()))
    token = gw.mandate()["token"]
    assert gw.pay(token, 6_000, {"n": 1}, counterparty=seller.id).status_code == 200
    second = gw.pay(token, 6_000, {"n": 2}, counterparty=f"https://{host}")
    assert second.status_code == 202
    approve(gw.operator, second.json()["detail"]["approval_id"])
    assert gw.pay(token, 6_000, {"n": 3}, counterparty=seller.id).status_code == 200
