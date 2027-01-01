"""Spending from Python, for whoever was handed a token.

    purse = Purse("http://localhost:8080", token)
    done = purse.pay(45_000, {"STA-A4-5": 3}, to="Apex Traders", why="three reams for the studio")

A payment can end five ways, and an agent has to do something different about each:

    paid        there is an order. `again` says it was the one from last time
    refused     the same request gets the same answer. Ask for something else, or stop
    not_now     nothing was done, and the same may work later: stopped, too busy, not reachable
    waiting     a person has to look. Sending it again, or some other way, helps nobody
    not_known   it may have been paid. Sending exactly the same again is safe

Nothing here is trusted by the gateway, and nothing here has to be used: it is a few
HTTP requests. See docs/token-format.md for signing them yourself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from biscuit_auth import Algorithm, KeyPair, PrivateKey, PublicKey

from . import holder

PAID, REFUSED, WAITING, NOT_KNOWN, NOT_NOW = (
    "paid", "refused", "waiting", "not_known", "not_now")


def read_key(where: str | Path) -> KeyPair:
    """The file `pocketchange keys new` makes."""
    secret = bytes.fromhex(Path(where).expanduser().read_text().strip())
    return KeyPair.from_private_key(PrivateKey.from_bytes(secret, Algorithm.Ed25519))


@dataclass(frozen=True)
class Outcome:
    status: str
    said: str = ""                      # the gateway's words, for whoever reads the log
    order_id: str = ""
    paid_paise: int | None = None       # less than was asked, when a judge thought so
    left_paise: int | None = None
    again: bool = False                 # the receipt of an earlier, identical payment
    approval_id: str = ""


@dataclass
class Purse:
    """A token, and the gateway it is good at.

    `key` is for a token made out to one. `http` replaces the connection, for tests
    and for anybody who needs a proxy or their own certificates.
    """

    url: str
    token: str = field(repr=False)
    key: KeyPair | None = field(default=None, repr=False)
    http: httpx.Client | None = field(default=None, repr=False)
    _root: PublicKey | None = field(default=None, repr=False)

    def pay(self, amount_paise: int, cart: dict[str, Any], *, to: str, why: str) -> Outcome:
        """Pay once. The gateway decides whether, and this says what it decided."""
        body = {"amount_paise": amount_paise, "cart": cart, "counterparty": to, "context": why}
        try:
            answer = self._send("POST", "/pay", body, tool="pay")
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return Outcome(NOT_NOW, "the gateway could not be reached, so nothing was sent")
        except httpx.HTTPError as exc:
            return Outcome(NOT_KNOWN, f"the gateway did not answer ({type(exc).__name__})")
        return _outcome(answer)

    def left_paise(self) -> int:
        """What this token can still spend."""
        found = holder.mandate_of(self.token, self._gateway_key())
        answer = self._send("GET", f"/mandates/{found}", {"mandate_id": found}, tool="balance")
        answer.raise_for_status()
        return answer.json()["available_paise"]

    def hand_on(self, to: str, amount_paise: int, *, why: str, tools: tuple[str, ...] = ("pay",),
                suppliers: tuple[str, ...] | None = None, holder_key: bytes | None = None) -> str:
        """A narrower token for somebody else. Made here. The gateway is not asked."""
        return holder.delegate(self.token, root=self._gateway_key(), to=to, tools=tools,
                               budget_paise=amount_paise, context=why, my_key=self.key,
                               payees=suppliers, holder=holder_key)

    def _gateway_key(self) -> PublicKey:
        """Needed to take a token apart, which the library does not do without one.
        It decides nothing: what the gateway accepts is the gateway's business."""
        if self._root is None:
            status = self._client().get("/status")
            status.raise_for_status()
            self._root = PublicKey.from_bytes(
                bytes.fromhex(status.json()["root_key"]), Algorithm.Ed25519)
        return self._root

    def _client(self) -> httpx.Client:
        if self.http is None:
            # Longer than a judge is given to think.
            self.http = httpx.Client(base_url=self.url, timeout=60.0)
        return self.http

    def _send(self, method: str, path: str, body: dict[str, Any], *, tool: str) -> httpx.Response:
        raw = self.token
        if self.key is not None:
            raw = holder.signed(raw, self.key, root=self._gateway_key(), tool=tool, body=body)
        return self._client().request(method, path, headers={"X-AIP-Token": raw},
                                      json=body if method == "POST" else None)


def _outcome(answer: httpx.Response) -> Outcome:
    """What an answer means. Anything we cannot read is not a receipt."""
    try:
        said = answer.json()
    except ValueError:
        said = {}
    said = said if isinstance(said, dict) else {}
    if answer.status_code == 200:
        if not isinstance(said.get("order_id"), str) or not said["order_id"]:
            return Outcome(NOT_KNOWN, "the gateway answered with something that is not a receipt")
        return Outcome(PAID, order_id=said["order_id"], paid_paise=said.get("amount_paise"),
                       left_paise=said.get("remaining_paise"),
                       again=said.get("replayed") is True)
    detail = said.get("detail")
    detail = detail if isinstance(detail, dict) else {"denied": str(detail or "no reason given")}
    why = str(detail.get("denied") or detail.get("reason") or "no reason given")
    if answer.status_code == 202 or detail.get("status") == "pending_approval":
        return Outcome(WAITING, why, approval_id=str(detail.get("approval_id", "")))
    if detail.get("status") == "unsettled" or answer.status_code in (500, 502, 503, 504) and not said:
        return Outcome(NOT_KNOWN, why)
    if detail.get("status") == "in_flight":
        return Outcome(NOT_KNOWN, "the same payment is being made right now")
    if answer.status_code in (429, 503):
        return Outcome(NOT_NOW, why)
    return Outcome(REFUSED, why)
