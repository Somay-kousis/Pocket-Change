"""Pocket change for an agent that speaks MCP.

    pocketchange mcp

Two tools: what is left, and pay. The token stays in this process. The model never sees
it, so it cannot repeat it, lose it or be talked into sending it somewhere. What the model
can do is what the token can do, and that is decided by the gateway, not here.

    POCKETCHANGE_URL             the gateway (http://localhost:8080)
    POCKETCHANGE_TOKEN           the token, or
    POCKETCHANGE_TOKEN_FILE      a file with it
    POCKETCHANGE_TOKEN_KEY_FILE  the private key it is made out to, if it is

An MCP client may ask its user before a tool is used. That is a second chance to say no and
nothing is built on it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import NOT_KNOWN, NOT_NOW, PAID, REFUSED, Purse, read_key
from .intake import indian

INSTRUCTIONS = """\
You have been given a small amount of money and somebody decides what it is for. Every payment
is checked against that, and some are shown to a person first. When a payment is refused, the
same request will be refused again: do not repeat it and do not look for a way round it. When
one is waiting for a person, tell your user and leave it alone."""


def _rupees(paise: int | None) -> str:
    return "an unknown amount" if paise is None else f"₹{indian(paise // 100)}.{paise % 100:02d}"


def purse_from_env() -> Purse:
    """Whatever this process was started with. It says what is missing, and never
    what was there."""
    raw = os.environ.get("POCKETCHANGE_TOKEN", "").strip()
    where = os.environ.get("POCKETCHANGE_TOKEN_FILE", "").strip()
    if not raw and where:
        raw = Path(where).expanduser().read_text().strip()
    if not raw:
        raise SystemExit("set POCKETCHANGE_TOKEN or POCKETCHANGE_TOKEN_FILE to a token from "
                         "`pocketchange sign`")
    kept = os.environ.get("POCKETCHANGE_TOKEN_KEY_FILE", "").strip()
    return Purse(os.environ.get("POCKETCHANGE_URL", "").strip() or "http://localhost:8080", raw,
                 read_key(kept) if kept else None)


def build(purse: Purse) -> MCPServer:
    server = MCPServer("pocket-change", instructions=INSTRUCTIONS)

    @server.tool(title="What is left", annotations=ToolAnnotations(
        read_only_hint=True, open_world_hint=False))
    def what_is_left() -> str:
        """How much can still be spent."""
        try:
            return f"{_rupees(purse.left_paise())} is left."
        except Exception as exc:
            raise ToolError("the gateway did not say. It may be stopped, or the money "
                            "may have been taken back") from exc

    @server.tool(title="Pay", annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True))
    def pay(
        amount_rupees: Annotated[str, Field(
            pattern=r"^\d{1,9}(\.\d{1,2})?$", description="What to pay, like 450 or 450.50")],
        to: Annotated[str, Field(min_length=1, max_length=200, description="The supplier's name")],
        items: Annotated[dict[str, int], Field(
            min_length=1, description='What is bought and how many, like {"A4 paper, ream": 3}')],
        why: Annotated[str, Field(
            min_length=1, max_length=2_000, description="How this fits what the money is for")],
    ) -> str:
        """Pay a supplier once. Sending exactly the same payment again does not pay twice."""
        whole, _, part = amount_rupees.partition(".")
        asked = int(whole) * 100 + int(part.ljust(2, "0") or 0)
        done = purse.pay(asked, items, to=to, why=why)
        if done.status == PAID:
            less = ("" if done.paid_paise in (None, asked) else
                    f"Only {_rupees(done.paid_paise)} of the {_rupees(asked)} you asked for. ")
            return (f"{'This was already paid' if done.again else 'Paid'}. {less}"
                    f"Order {done.order_id}. "
                    f"{_rupees(done.left_paise)} is left.")
        if done.status == REFUSED:
            raise ToolError(f"Refused: {done.said}. Asking again gets the same answer.")
        if done.status == NOT_NOW:
            raise ToolError(f"Not now: {done.said}. Nothing was paid. Exactly the same payment may "
                            "work later.")
        if done.status == NOT_KNOWN:
            return (f"Nobody knows yet whether this was paid: {done.said}. Sending exactly the same "
                    "payment again is safe. Sending a different one is not.")
        return (f"Not paid. It is waiting for a person to decide, because: {done.said}. Tell your "
                "user. Do not send it again and do not pay some other way.")

    return server


def main() -> None:
    build(purse_from_env()).run()
