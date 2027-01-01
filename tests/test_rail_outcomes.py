"""Every way a call to the payment provider can end, and what we may conclude.

There are three answers, not two. It charged. It did not charge. We do not know.
The third used to be filed under the second: a timeout released the budget and
forgot the payment, so sending the same cart again created a second order for
something Razorpay had already accepted.
"""

from __future__ import annotations

import json

import httpx
import pytest

from pocketchange.razorpay_client import (
    FakeRail, PaymentError, PaymentUnknown, RazorpayClient, receipt_for)

ORDER = {"id": "order_A", "amount": 5_000, "currency": "INR", "receipt": "r1", "status": "created"}


def client(handler) -> RazorpayClient:
    return RazorpayClient("rzp_test_x", "secret", transport=httpx.MockTransport(handler))


def ask(handler, amount=5_000, receipt="r1"):
    return client(handler).create_order(amount_paise=amount, receipt=receipt, notes={})


def raising(exc):
    def handler(request):
        raise exc
    return handler


def test_an_accepted_order():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content), auth=request.headers["authorization"])
        return httpx.Response(200, json=ORDER)

    order = ask(handler)
    assert (order.id, order.amount_paise, order.receipt) == ("order_A", 5_000, "r1")
    assert seen["amount"] == 5_000 and seen["currency"] == "INR" and seen["receipt"] == "r1"
    # With this, a receipt already used returns the order it was used for.
    assert seen["unique_receipt"] is True
    assert seen["auth"].startswith("Basic ")


# --- it said no, or was never reached: nothing was charged ---------------------


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 429])
def test_a_refusal_is_a_refusal(status):
    with pytest.raises(PaymentError) as caught:
        ask(lambda r: httpx.Response(status, json={"error": {"description": "no thanks"}}))
    assert "no thanks" in str(caught.value)


@pytest.mark.parametrize("said", [
    "Another request in progress for the same process.", "Order receipt should be unique.",
])
def test_a_rejection_that_means_the_order_may_exist(said):
    """Two documented 400s are not refusals. One says the first attempt is still
    running, the other that the receipt already has an order."""
    body = {"error": {"code": "BAD_REQUEST_ERROR", "description": said,
                      "metadata": {"order_id": "order_A"}}}
    with pytest.raises(PaymentUnknown):
        ask(lambda r: httpx.Response(400, json=body))


@pytest.mark.parametrize("status", [400, 409, 500])
def test_a_rejection_that_names_an_order_is_not_a_refusal(status):
    """Razorpay's own guide: the sign of a duplicate is the order id in the error,
    and the wording is not to be relied on."""
    body = {"error": {"code": "BAD_REQUEST_ERROR", "description": "worded some other way",
                      "metadata": {"order_id": "order_A"}}}
    with pytest.raises(PaymentUnknown):
        ask(lambda r: httpx.Response(status, json=body))


@pytest.mark.parametrize("metadata", [None, {}, {"payment_id": "pay_A"}, "order_A", []])
def test_a_rejection_that_names_no_order_still_is_one(metadata):
    body = {"error": {"code": "BAD_REQUEST_ERROR", "description": "amount too small",
                      "metadata": metadata}}
    with pytest.raises(PaymentError):
        ask(lambda r: httpx.Response(400, json=body))


@pytest.mark.parametrize("error", [
    {"code": "SERVER_ERROR", "description": "We are facing some trouble"},
    {"code": "GATEWAY_ERROR", "description": "Payment failed"},
    {"code": "BAD_REQUEST_ERROR", "source": "internal", "description": "try again"},
])
def test_their_own_trouble_is_not_a_refusal_whatever_the_status(error):
    with pytest.raises(PaymentUnknown):
        ask(lambda r: httpx.Response(400, json={"error": error}))


@pytest.mark.parametrize("exc", [
    httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), httpx.PoolTimeout("busy"),
], ids=lambda e: type(e).__name__)
def test_a_request_that_never_left_charged_nothing(exc):
    with pytest.raises(PaymentError):
        ask(raising(exc))


# --- it was asked, and we cannot tell ------------------------------------------


@pytest.mark.parametrize("exc", [
    httpx.ReadTimeout("slow"), httpx.WriteTimeout("slow"), httpx.ReadError("reset"),
    httpx.WriteError("reset"), httpx.RemoteProtocolError("server disconnected"),
    httpx.CloseError("bye"),
], ids=lambda e: type(e).__name__)
def test_a_lost_answer_is_not_a_refusal(exc):
    with pytest.raises(PaymentUnknown):
        ask(raising(exc))


@pytest.mark.parametrize("status", [302, 408, 409, 425, 500, 502, 503, 504])
def test_a_status_that_does_not_say_what_happened(status):
    with pytest.raises(PaymentUnknown):
        ask(lambda r: httpx.Response(status, text="<html>gateway timeout</html>"))


@pytest.mark.parametrize("body", [
    b"", b"not json", b"[]", b'{"id": "order_A"}', b'{"amount": 5000, "currency": "INR"}',
    json.dumps({**ORDER, "amount": 50_000}).encode(),
    json.dumps({**ORDER, "amount": "5000"}).encode(),
    json.dumps({**ORDER, "currency": "USD"}).encode(),
    json.dumps({**ORDER, "receipt": "somebody-else"}).encode(),
    json.dumps({**ORDER, "id": ""}).encode(),
], ids=["empty", "not_json", "a_list", "no_amount", "no_id", "ten_times_the_amount",
        "amount_as_text", "another_currency", "another_receipt", "blank_id"])
def test_a_success_that_is_not_what_we_asked_for(body):
    """The reply used to be taken at its word: an order for ten times the amount
    was recorded as the payment we made."""
    with pytest.raises(PaymentUnknown):
        ask(lambda r: httpx.Response(200, content=body))


def test_the_two_failures_cannot_be_caught_as_each_other():
    """Code that handles a refusal by giving the budget back must not do so for
    an unknown because one type happens to be a kind of the other."""
    assert not issubclass(PaymentUnknown, PaymentError)
    assert not issubclass(PaymentError, PaymentUnknown)


def test_no_failure_repeats_the_credentials():
    for handler in (raising(httpx.ReadTimeout("slow")), lambda r: httpx.Response(401, text="bad")):
        with pytest.raises((PaymentError, PaymentUnknown)) as caught:
            ask(handler)
        assert "secret" not in str(caught.value)


# --- finding out ---------------------------------------------------------------


def find(handler, receipt="r1"):
    return client(handler).find_order(receipt)


def test_looking_an_order_up_by_our_receipt():
    def handler(request):
        assert request.method == "GET" and request.url.params["receipt"] == "r1"
        return httpx.Response(200, json={"count": 1, "items": [ORDER]})

    assert find(handler).id == "order_A"


def test_no_such_order():
    assert find(lambda r: httpx.Response(200, json={"count": 0, "items": []})) is None


def test_an_order_with_another_receipt_is_not_ours():
    """If the filter were ever ignored, the newest order of anybody would come back."""
    other = {**ORDER, "receipt": "somebody-else"}
    assert find(lambda r: httpx.Response(200, json={"items": [other]})) is None


@pytest.mark.parametrize("handler", [
    raising(httpx.ConnectError("down")), raising(httpx.ReadTimeout("slow")),
    lambda r: httpx.Response(500), lambda r: httpx.Response(401), lambda r: httpx.Response(429),
    lambda r: httpx.Response(200, text="not json"), lambda r: httpx.Response(200, json={}),
])
def test_a_failed_lookup_is_never_read_as_no_order(handler):
    with pytest.raises(PaymentUnknown):
        find(handler)


# --- receipts ------------------------------------------------------------------


def test_receipts_fit_and_do_not_collide():
    """Razorpay allows 40 characters. Cutting the key to 40 gave a repeat
    purchase the receipt of the payment it repeats, because the part that told
    them apart was at the end."""
    key = "a" * 64
    receipts = {receipt_for(k) for k in (key, f"{key}#1", f"{key}#2", "b" * 64)}
    assert len(receipts) == 4
    assert all(len(r) <= 40 and r.isascii() for r in receipts)
    assert receipt_for(key) == receipt_for(key)


def test_the_stand_in_rail_can_be_asked_too():
    rail = FakeRail()
    order = rail.create_order(amount_paise=5, receipt="r1", notes={})
    assert rail.find_order("r1") == order
    assert rail.find_order("r2") is None


# --- which keys are accepted at all --------------------------------------------


@pytest.mark.parametrize("key", ["rzp_live_abc", "rzp_prod_abc", "RZP_LIVE_abc", "anything"])
def test_only_test_keys_are_accepted(monkeypatch, key):
    from pocketchange.razorpay_client import from_env

    monkeypatch.setenv("RAZORPAY_KEY_ID", key)
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "shh")
    with pytest.raises(ValueError) as caught:
        from_env()
    assert "shh" not in str(caught.value)


def test_a_test_key_gives_the_real_client_and_none_gives_the_stand_in(monkeypatch):
    from pocketchange.razorpay_client import from_env

    assert isinstance(from_env(), FakeRail)
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_abc")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "shh")
    assert isinstance(from_env(), RazorpayClient) and from_env().is_test_mode


def test_the_client_itself_refuses_a_live_key():
    """from_env is not the only way to build one."""
    with pytest.raises(ValueError):
        RazorpayClient("rzp_live_x", "secret")
