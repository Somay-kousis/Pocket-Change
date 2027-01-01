"""Razorpay test-mode client. Reachable only from the gateway.

Deliberately thin. This module is the one place in the system that holds a
payment credential, and the agent must never be able to import it - if it can
call this directly, every check upstream is decoration.

On idempotency: Razorpay offers X-Payout-Idempotency, X-Transfer-Idempotency and
X-Refund-Idempotency, but publishes no idempotency header for Orders creation,
which is the endpoint a checkout uses. So a repeated create is a second order,
and two things follow. The ledger has to be what stops a repeat. And when a
create is asked for and the answer is lost, nothing may be concluded until the
order has been looked up by the receipt we sent with it.

Every call therefore ends one of three ways:

    an Order          it exists, and it is what we asked for
    PaymentError      it said no, or was never reached. Nothing was charged
    PaymentUnknown    it was asked, and we cannot tell
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

API_ROOT = "https://api.razorpay.com/v1"
RECEIPT_CHARS = 40          # Razorpay's limit


class PaymentError(Exception):
    """The rail refused, or was never reached. Nothing was charged."""


class PaymentUnknown(Exception):
    """The rail was asked, and its answer is missing or is not about what we asked.

    Not a PaymentError, on purpose. Code that catches a refusal gives the budget
    back, and giving it back here is how one cart gets charged twice.
    """


@dataclass(frozen=True)
class Order:
    id: str
    amount_paise: int
    currency: str
    receipt: str
    status: str
    raw: dict[str, Any]


class PaymentRail(Protocol):
    """What the gateway needs. Implemented for real and for tests."""

    def create_order(self, *, amount_paise: int, receipt: str, notes: dict[str, str]) -> Order: ...
    def find_order(self, receipt: str) -> Order | None:
        """The order carrying this receipt, or None if there certainly is none.
        Raises PaymentUnknown when the question itself got no answer."""


def receipt_for(idempotency_key: str) -> str:
    """The name one payment goes by at the rail.

    Hashed rather than cut short. A repeat purchase has the original's key with
    its number on the end, so cutting at 40 characters gave both the same
    receipt, and a lookup for the second would have found the first.
    """
    return hashlib.sha256(idempotency_key.encode()).hexdigest()[:RECEIPT_CHARS]


# A request that failed here never left this machine.
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
               httpx.UnsupportedProtocol)

# Client errors that do not say whether the work was done: a timeout on their
# side, a conflict with a request still running, a request that came too early.
_AMBIGUOUS_4XX = frozenset({408, 409, 425})


class RazorpayClient:
    """Talks to Razorpay over HTTP Basic auth."""

    is_simulated = False

    def __init__(self, key_id: str, key_secret: str, *, timeout: float = 10.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not key_id or not key_secret:
            raise ValueError("Razorpay credentials are required")
        self._key_id = key_id
        self._auth = (key_id, key_secret)
        self._timeout = timeout
        self._transport = transport

    @property
    def is_test_mode(self) -> bool:
        return self._key_id.startswith("rzp_test_")

    def _call(self, method: str, **kwargs: Any) -> httpx.Response:
        # A connection per call. A kept-alive one can be closed by the other end
        # just as we write to it, which is a lost answer we caused ourselves.
        with httpx.Client(auth=self._auth, timeout=self._timeout,
                          transport=self._transport) as http:
            return http.request(method, f"{API_ROOT}/orders", **kwargs)

    def create_order(self, *, amount_paise: int, receipt: str, notes: dict[str, str]) -> Order:
        """Create an order. Amount is paise, as Razorpay expects."""
        asked = {"amount": amount_paise, "currency": "INR", "receipt": receipt, "notes": notes}
        try:
            response = self._call("POST", json=asked)
        except _NEVER_SENT as exc:
            raise PaymentError(f"could not reach Razorpay: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise PaymentUnknown(
                f"Razorpay was asked and the answer was lost: {type(exc).__name__}") from exc

        status = response.status_code
        if 400 <= status < 500 and status not in _AMBIGUOUS_4XX:
            raise PaymentError(f"Razorpay rejected the order ({status}): {_description(response)}")
        if not 200 <= status < 300:
            raise PaymentUnknown(f"Razorpay answered {status}, which does not say "
                                 "whether the order was created")

        order = _read_order(response)
        # Checked against what we sent. A reply is evidence about our request
        # only if it is a reply to our request.
        if order is None or order.amount_paise != amount_paise or order.currency != "INR" \
                or order.receipt != receipt:
            raise PaymentUnknown("Razorpay answered with something other than the order we asked for")
        return order

    def find_order(self, receipt: str) -> Order | None:
        try:
            response = self._call("GET", params={"receipt": receipt, "count": 10})
            items = response.json()["items"] if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise PaymentUnknown(f"could not look the order up: {type(exc).__name__}") from exc
        if not isinstance(items, list):
            raise PaymentUnknown(f"could not look the order up: Razorpay answered "
                                 f"{response.status_code}")
        # Compared again here. If the filter were ignored, the newest order of
        # any payment would come back as ours.
        orders = [o for o in map(_as_order, items) if o is not None and o.receipt == receipt]
        return orders[0] if orders else None


def _description(response: httpx.Response) -> str:
    """Razorpay's own words. Their error shapes vary, so fall back to the body."""
    try:
        return str(response.json()["error"]["description"])[:300]
    except (ValueError, KeyError, TypeError):
        return response.text[:300]


def _read_order(response: httpx.Response) -> Order | None:
    try:
        return _as_order(response.json())
    except ValueError:
        return None


def _as_order(body: Any) -> Order | None:
    """An order, or None if this is not recognisably one."""
    if not isinstance(body, dict):
        return None
    order_id, amount = body.get("id"), body.get("amount")
    if not isinstance(order_id, str) or not order_id or type(amount) is not int:
        return None
    return Order(id=order_id, amount_paise=amount, currency=str(body.get("currency", "")),
                 receipt=str(body.get("receipt") or ""), status=str(body.get("status", "")),
                 raw=body)


class FakeRail:
    """A stand-in that never touches the network.

    Tests must be able to exercise the full check order without creating real
    orders, and without credentials being present at all.
    """

    is_simulated = True

    def __init__(self) -> None:
        self.orders: list[Order] = []

    @property
    def is_test_mode(self) -> bool:
        return True

    def create_order(self, *, amount_paise: int, receipt: str, notes: dict[str, str]) -> Order:
        order = Order(
            id=f"order_fake_{len(self.orders):04d}",
            amount_paise=amount_paise,
            currency="INR",
            receipt=receipt[:RECEIPT_CHARS],
            status="created",
            raw={"fake": True, "notes": notes},
        )
        self.orders.append(order)
        return order

    def find_order(self, receipt: str) -> Order | None:
        return next((o for o in self.orders if o.receipt == receipt), None)


def from_env() -> PaymentRail:
    """Real client if credentials are set, otherwise the fake.

    Accepts test keys and nothing else. It used to refuse keys that start with
    rzp_live_, which lets through anything it has not heard of. Nothing in this
    project should ever move real money, so the rule is what is allowed.
    """
    key_id = os.getenv("RAZORPAY_KEY_ID", "").strip()
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    if not key_id or not key_secret:
        return FakeRail()
    if not key_id.startswith("rzp_test_"):
        kind = "a live key" if key_id.startswith("rzp_live_") else "not a test key"
        raise ValueError(
            f"RAZORPAY_KEY_ID is {kind}. Pocket Change is test-mode only; "
            "generate test credentials instead."
        )
    return RazorpayClient(key_id, key_secret)
