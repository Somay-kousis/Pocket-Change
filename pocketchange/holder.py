"""The agent's side: hold a key, hand authority on, sign what you ask for.

A token made out to a key is no use to anyone without it. Three things follow for
whoever holds the key, and this module is all of them:

    delegate()   hand a narrower token to somebody else's key
    signed()     turn a token into one good for exactly one request
    digest()     what that request is, in bytes anyone can compute

Nothing here talks to the gateway, and the key never leaves the process that made
it. What goes over the wire is an ordinary token with one more block on the end,
so the MCP header, the Authorization header and the A2A field all carry it as
they are.

What this does not do is help an agent that is itself compromised. It holds the
key. What it stops is everybody else: a log, a proxy, a prompt that talked the
agent into printing its token.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone
from typing import Any, Callable

from biscuit_auth import Biscuit, BlockBuilder, KeyPair, PublicKey

from . import policy, token
from .policy import Grant

VERSION = b"pocketchange/request/v1\n"
SAFE_INTEGER = 2**53 - 1

Root = PublicKey | Callable[[int | None], PublicKey]


def public(key: KeyPair) -> bytes:
    """The 32 bytes a token is made out to."""
    return bytes(key.public_key.to_bytes())


def canonical_json(value: Any) -> bytes:
    """RFC 8785, for the values a request can hold.

    Two programs must get the same bytes for the same request or the signature is
    worthless. The one thing languages disagree on is how to write a fraction, so
    a signed request has none: money is whole paise, and a cart can say 1500 grams.
    """
    if value is None or isinstance(value, bool):
        return {None: b"null", True: b"true", False: b"false"}[value]
    if isinstance(value, int):
        if abs(value) > SAFE_INTEGER:
            raise ValueError("a signed request cannot hold a number this large")
        return str(value).encode()
    if isinstance(value, str):
        return _quoted(value)
    if isinstance(value, (list, tuple)):
        return b"[" + b",".join(canonical_json(v) for v in value) + b"]"
    if isinstance(value, dict):
        # By UTF-16 code unit, which is what the standard says and what
        # JavaScript does without being asked.
        keys = sorted(value, key=lambda k: k.encode("utf-16-be", "surrogatepass"))
        return b"{" + b",".join(_quoted(k) + b":" + canonical_json(value[k]) for k in keys) + b"}"
    raise ValueError(f"a signed request holds whole numbers and text, not {type(value).__name__}")


_SHORT = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _quoted(text: str) -> bytes:
    out = "".join(_SHORT.get(c) or (f"\\u{ord(c):04x}" if c < " " else c) for c in text)
    try:
        return f'"{out}"'.encode()
    except UnicodeEncodeError as exc:
        raise ValueError("a signed request has to be valid text") from exc


def digest(tool: str, body: dict[str, Any]) -> bytes:
    """What is being asked for. `body` is the request as sent, without aip_token."""
    return hashlib.sha256(VERSION + canonical_json({"tool": tool, "body": body})).digest()


def request_block(bound: Biscuit, my_key: KeyPair, *, tool: str, body: dict[str, Any],
                  at: datetime | None = None) -> Any:
    """The last block: this request, now, once.

    The number in it is what "once" is counted by. The block's own id would not do:
    somebody with the bare token and a request that was sent could attach the same
    signed content again, and the library would give it a new id.
    """
    asked = digest(tool, body)
    block = BlockBuilder(policy.REQUEST, {
        "digest": asked, "signed_at": at or datetime.now(timezone.utc),
        "once": secrets.token_bytes(16)})
    return bound.third_party_request().create_block(my_key.private_key, block)


def signed(raw: str, my_key: KeyPair, *, root: Root, tool: str, body: dict[str, Any],
           at: datetime | None = None) -> str:
    """A token good for exactly this request, for about two minutes, once."""
    bound = token.deserialize(raw, root)
    return token.serialize(bound.append_third_party(
        my_key.public_key, request_block(bound, my_key, tool=tool, body=body, at=at)))


def mandate_of(raw: str, root: Root) -> str:
    """Which mandate a token is of. The same for everything ever made from it."""
    return token.mandate_id(token.deserialize(raw, root))


def delegate(raw: str, *, root: Root, to: str, tools: tuple[str, ...], budget_paise: int,
             context: str, my_key: KeyPair | None = None, holder: bytes | None = None,
             payees: tuple[str, ...] | None = None, expires: datetime | None = None) -> str:
    """Hand on part of what you hold. No gateway involved.

    `holder` is the public key of whoever this is for. They make the key pair and
    send you that half. `my_key` is yours, needed when your own token is made out
    to you.
    """
    return token.serialize(token.attenuate(
        token.deserialize(raw, root), to=to, context=context, signer=my_key,
        grant=Grant(tools, budget_paise, expires=expires, payees=payees, holder=holder)))
