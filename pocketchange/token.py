"""Capability tokens: mint, attenuate, read, verify.

The spike (spike/biscuit_chain.py) proved this works. This is the same idea made
reusable, plus the one thing the spike did not need: a stable identifier for the
root authority, so a ledger can track spend across every token descended from it.

Three properties everything else depends on:

  * A token is an append-only stack of blocks, each cryptographically chained.
  * Verification requires every check in every block to pass.
  * Therefore authority can be narrowed by any holder, and widened by none.

And one it took a review to add. The signatures say who wrote a block and that it
was not changed. They say nothing about what it contains, and any holder can
append one. So a token is read, strictly, before it is evaluated: every block
must be exactly what attenuate() writes, or nothing in it is believed or run.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from biscuit_auth import (
    AuthorizationError,
    AuthorizerBuilder,
    Biscuit,
    BiscuitBuilder,
    BiscuitValidationError,
    BlockBuilder,
    KeyPair,
    PrivateKey,
    PublicKey,
)

from . import policy
from .identity import Identity, one_spelling, same
from .policy import Grant, Operation, canonical_name


class TokenError(Exception):
    """Base for everything this module refuses."""


class Forged(TokenError):
    """The token is not authentic - wrong root key, or tampered with.

    Kept distinct from Denied on purpose. A forgery is an attack; a denial is
    the system working. Collapsing them into one error would make the audit log
    unable to tell those apart.
    """


class NoTime(TokenError):
    """Working out the answer took too long. That is not a no."""


class Denied(TokenError):
    """The token is genuine, but does not authorise this operation.

    `why` is for people and is made only of our own words. The library's message
    quotes the block that refused, and the agent wrote that.
    """

    def __init__(self, message: str, why: str = "") -> None:
        super().__init__(message)
        self.why = why or message


_RULES = {
    "budget": "it is over this token's budget",
    "tool": "this token does not cover that",
    "payee": "this token does not allow paying them",
    "depth": "it has been handed on too many times",
    "time": "it has expired",
    "proven": "it is made out to a key, and that key did not sign this",
    "request_sha256": "it was signed for another request",
}
_FAILED_CHECK = re.compile(r"in block n\D{0,2}\d+: check if (\w+)\(", re.ASCII)


def _why(exc: AuthorizationError) -> str:
    failed = dict.fromkeys(_FAILED_CHECK.findall(str(exc)))
    return "; ".join(_RULES[rule] for rule in failed if rule in _RULES) \
        or "its checks could not be passed"


# Working out an answer is bounded. Biscuit's own bound is one millisecond of
# wall clock, which a real token passes easily and a busy machine does not:
# valid payments were being refused at random under load. What bounds a hostile
# token is that only the few check shapes in policy.py are ever evaluated.
MAX_CHECK_TIME = timedelta(milliseconds=250)
# The library says this for any of its limits, and has no type of its own for it.
_OUT_OF_TIME = "Reached Datalog execution limits"


# --- writing -------------------------------------------------------------------


def mint(
    identity: Identity,
    *,
    budget_paise: int,
    max_depth: int = 3,
    expires: datetime,
    key_id: int | None = None,
    tools: tuple[str, ...] | None = None,
    payees: tuple[str, ...] | None = None,
    holder: bytes | None = None,
    purpose: str | None = None,
    approve_above_paise: int | None = None,
) -> Biscuit:
    """Create the root authority - the token the human principal signs.

    The checks written here are the outer limits. Nothing appended later can
    loosen them, so this is the only place a ceiling can be set.

    `key_id` says which root key signed it, so the key can be replaced while this
    lives. `purpose` is kept as a hash: it ties the words the person used to the
    authority they gave, without putting them in every request. From
    `approve_above_paise` on, a person is asked whatever anything else says. Both
    are in this block and read from nowhere else, so a holder cannot restate them.
    """
    if expires.tzinfo is None:
        raise ValueError("expires must be timezone-aware; use timezone.utc")
    if max_depth < 1:
        raise ValueError(f"max_depth must be at least 1, got {max_depth}")
    # Validated the way a delegation is, so the two cannot disagree on a limit.
    terms = Grant(tools or policy.MANDATE_TOOLS, budget_paise, payees=payees, holder=holder)

    params: dict[str, object] = {
        "identity": policy.plain_name(identity.aip_id), "max_depth": max_depth,
        "budget": budget_paise, "expires": expires}
    if tools is not None:
        params["tools"] = list(terms.tools)
    if terms.payees is not None:
        params["payees"] = list(terms.payees)
    if holder is not None:
        params["holder"], params["place"] = holder, 0
    if purpose is not None:
        params["purpose"] = purpose_hash(purpose)
    if approve_above_paise is not None:
        params["approve_above"] = approve_above_paise
    builder = BiscuitBuilder(policy.authority_source(
        tools=tools is not None, payees=payees is not None, holder=holder is not None,
        purpose=purpose is not None, approve_above=approve_above_paise is not None), params)
    if key_id is not None:
        builder.set_root_key_id(key_id)
    return builder.build(identity.private_key)


def purpose_hash(purpose: str) -> bytes:
    return hashlib.sha256(purpose.encode("utf-8", "surrogatepass")).digest()


def attenuate(token: Biscuit, *, to: Identity | str, grant: Grant, context: str,
              signer: KeyPair | None = None) -> Biscuit:
    """Hand narrower authority onward. Returns a new token; the original stands.

    `context` is AIP's mandatory non-empty field - the delegator states *why*.
    It exists for audit integrity, and it later becomes the evidence the
    semantic monitor reads when deciding whether an action matches its stated
    reason. A blank one would make both worthless, so it is refused here rather
    than tolerated and ignored.

    `signer` is the delegator's own key. It is needed when the token being
    narrowed was made out to a holder, because only that holder may hand it on.
    """
    reason = policy.plain_text(context)
    if not reason:
        raise ValueError("AIP requires a non-empty context on every delegation block")

    name = one_spelling(policy.plain_name(to.aip_id if isinstance(to, Identity) else to))
    params: dict[str, object] = {
        "delegate": name,
        "context": reason,
        "tools": list(grant.tools),
        "budget": grant.budget_paise,
    }
    if grant.expires is not None:
        params["expires"] = grant.expires
    if grant.payees is not None:
        params["payees"] = list(grant.payees)
    if grant.holder is not None:
        params["holder"], params["place"] = grant.holder, token.block_count()
    block = BlockBuilder(policy.delegation_source(grant), params)
    if signer is None:
        return token.append(block)
    signed = token.third_party_request().create_block(signer.private_key, block)
    return token.append_third_party(signer.public_key, signed)


# --- reading -------------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    """One block, as written. The first is the person's; each later one is a
    delegation by whoever held the token before it."""

    id: str                              # its revocation id, which nobody can choose
    name: str
    context: str
    tools: tuple[str, ...] | None        # None: the block does not limit them
    budget_paise: int
    payees: tuple[str, ...] | None
    expires: datetime | None
    holder: bytes | None                 # the key this was made out to
    signed_by: bytes | None              # the key that added it, if it was signed


@dataclass(frozen=True)
class Request:
    """The last block of a token that is being used: one request, signed."""

    digest: bytes
    signed_at: datetime
    once: str                            # what "once" is counted by
    signed_by: bytes


@dataclass(frozen=True)
class Chain:
    """A whole token, read."""

    root: Link
    links: tuple[Link, ...]
    purpose: bytes | None = None
    approve_above_paise: int | None = None
    request: Request | None = None

    @property
    def all(self) -> tuple[Link, ...]:
        return (self.root, *self.links)

    @property
    def leaf(self) -> Link:
        return self.all[-1]

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(link.id for link in self.all)

    @property
    def path(self) -> list[str]:
        """Every name it was handed to, in order. The last is the holder's own
        claim. The ones before it were written by whoever handed it on."""
        return [link.name for link in self.links]

    @property
    def depth(self) -> int:
        """How many delegations deep. Counted from signed blocks, never claimed."""
        return len(self.links)

    @property
    def proven(self) -> list[tuple[int, bytes]]:
        """(place, key) for every block whose successor was signed by that key."""
        signers = [link.signed_by for link in self.links]
        if self.request:
            signers.append(self.request.signed_by)
        return [(place, key) for place, key in enumerate(signers) if key]

    @property
    def held_by_key(self) -> bool:
        """Did whoever sent this show the key the token is made out to?"""
        return bool(self.request and self.leaf.holder == self.request.signed_by)

    @property
    def expires(self) -> datetime | None:
        """When it stops working: the earliest of all, not the last one stated."""
        return min((link.expires for link in self.all if link.expires), default=None)

    @property
    def payees(self) -> tuple[str, ...] | None:
        """Who may be paid, after every block has had its say. None: anyone."""
        lists = [link.payees for link in self.all if link.payees is not None]
        if not lists:
            return None
        return tuple(name for name in lists[0] if all(name in other for other in lists[1:]))

    @property
    def envelopes(self) -> list[tuple[str, int]]:
        """(ledger id, cap) for every delegated budget this token spends under.

        Biscuit checks a budget against ONE payment, so a sub-payer capped at a
        seller's Rs 10 subtotal could pay Rs 10, then Rs 10 again with another
        cart, until the whole mandate was gone. Each block is therefore also an
        account in the ledger, under an id nobody can choose, and a payment holds
        against the mandate and every one of these at once.
        """
        return [(f"envelope:{link.id}", link.budget_paise) for link in self.links]

    @property
    def hands_on(self) -> bool:
        """Was this given the right to delegate? Then it may not spend.

        Attenuation is monotonic: whatever a child may do, its parent may too. So
        a token that can hand out `pay` can always exercise it, and the chain has
        no way to say "may grant X without being able to do X". The gateway says
        it instead, from the signed list of tools. It used to go by a name with
        /broker in it, and any other name was enough to get past.

        It is a rule, not cryptography, and it has a limit worth knowing: whoever
        may hand on `pay` can hand it to itself under another name. What it
        cannot do is go past the budget it was given.
        """
        return bool(self.links) and "delegate" in (self.leaf.tools or ())


# An Ed25519 signature, in hex. The other kind the library reads has two valid
# forms, so a block signed with it could be given a second id by anybody, and an
# id is what a budget and a withdrawal are kept under.
ID_HEX = 128


def _time(printed: str, index: int) -> datetime:
    try:
        return datetime.fromisoformat(printed.replace("Z", "+00:00"))
    except ValueError:
        raise Denied(f"block {index} holds a time that is not one") from None


def read(token: Biscuit) -> Chain:
    """Every block, as its exact fields. Refuses a token holding anything else.

    Nothing here evaluates the token. That is the point: it is decided whether
    the blocks are ones we write before any of them is run.

    The library does not print a block's `trusting` clause, so that is the one
    thing that cannot be seen here. It only widens which earlier facts the block's
    own checks may use, and no block can hold a fact our checks ask about.
    """
    ids = token.revocation_ids  # a property, not a method
    if any(len(block_id) != ID_HEX for block_id in ids):
        raise Denied("a block is signed with a kind of key this gateway does not take")
    count, request = token.block_count(), None
    if count > 1:
        last = policy.REQUEST_READ.fullmatch(token.block_source(count - 1) or "")
        key = token.block_external_key(count - 1)
        if last:
            if key is None:
                raise Denied("a request that nobody signed")
            count -= 1
            request = Request(digest=bytes.fromhex(last["digest"]), once=last["once"],
                              signed_at=_time(last["signed_at"], count),
                              signed_by=bytes(key.to_bytes()))
    blocks = []
    for index in range(count):
        pattern = policy.DELEGATION_READ if index else policy.AUTHORITY_READ
        found = pattern.fullmatch(token.block_source(index) or "")
        if found is None:
            raise Denied(f"block {index} is not one this gateway reads")
        part = found.groupdict()
        expires = _time(part["expires"], index) if part["expires"] else None
        if part["holder"] and int(part["place"]) != index:
            raise Denied(f"block {index} names a holder for another place in the chain")
        key = token.block_external_key(index) if index else None
        blocks.append((part, Link(
            id=ids[index], name=part["name"], context=part.get("context") or "",
            tools=policy.read_list(part["tools"]), budget_paise=int(part["budget"]),
            payees=policy.read_list(part["payees"]), expires=expires,
            holder=bytes.fromhex(part["holder"]) if part["holder"] else None,
            signed_by=bytes(key.to_bytes()) if key is not None else None)))

    first = blocks[0][0]
    chain = Chain(
        root=blocks[0][1], links=tuple(link for _, link in blocks[1:]),
        purpose=bytes.fromhex(first["purpose"]) if first["purpose"] else None,
        approve_above_paise=int(first["approve_above"]) if first["approve_above"] else None,
        request=request)
    for place, link in enumerate(chain.links, start=1):
        try:
            one_spelling(link.name)
        except ValueError:
            raise Denied(f"block {place} names an agent in a way no agent is named") from None
        if same(link.name, chain.root.name):
            raise Denied(f"block {place} carries the name of whoever signed the first one")
    for index, link in enumerate(chain.links[:-1], start=1):
        if "delegate" not in (link.tools or ()):
            raise Denied(f"block {index + 1} was added by somebody who may not delegate")
    # What is made out to a key can only be added to by that key. The checks in
    # the blocks say so too. Here it gets said in words.
    signers = dict(chain.proven)
    for place, link in enumerate(chain.all):
        last = place == len(chain.links)
        if link.holder and signers.get(place) != link.holder and not (last and not request):
            raise Denied(f"block {place + 1} was not added by the key block {place} is made out to")
    return chain


def verify(token: Biscuit, op: Operation, *, asked: bytes | None = None) -> None:
    """Check one operation against the whole chain. Returns quietly, or raises.

    No boolean is returned, deliberately. A caller cannot forget to check a
    return value that does not exist, so a denial cannot be silently treated as
    permission - it stops execution instead.

    `asked` is the digest of the request being answered, worked out by us. A token
    that carries a signed request is good for that one and nothing else.
    """
    chain = read(token)
    source, facts = policy.AUTHORIZER, {
        "tool": op.tool, "amount": op.amount_paise, "depth": op.depth,
        "at": op.at or datetime.now(timezone.utc), "payee": canonical_name(op.payee)}
    for place, key in chain.proven:
        source += f"proven({place}, {{key{place}}});\n"
        facts[f"key{place}"] = key
    if asked is not None:
        source += "request_sha256({asked});\n"
        facts["asked"] = asked
    builder = AuthorizerBuilder(source, facts)
    limits = builder.limits()
    limits.max_time = MAX_CHECK_TIME
    builder.set_limits(limits)
    try:
        # Built inside the try: a block whose Datalog cannot even be loaded is a
        # refusal too, and it used to surface as a server error.
        builder.build(token).authorize()
    except AuthorizationError as exc:
        if str(exc) == _OUT_OF_TIME:
            raise NoTime(f"{op.tool} could not be checked in time") from exc
        raise Denied(f"{op.tool} for {op.amount_paise}p at depth {op.depth}: {exc}",
                     _why(exc)) from exc


def serialize(token: Biscuit) -> str:
    """To the base64 string that travels in an HTTP header."""
    return token.to_base64()


def deserialize(raw: str, root: PublicKey | Callable[[int | None], PublicKey]) -> Biscuit:
    """Back from base64, verifying the signature chain against the root key.

    `root` is that key, or a function from the token's key id to the right one.

    This is where forgery is caught. Parsing and signature verification happen
    together - there is no way to get a usable token object without the
    signatures having already checked out.
    """
    try:
        token = Biscuit.from_base64(raw, root)
    except BiscuitValidationError as exc:
        raise Forged(f"token does not verify against this root key: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - malformed input arrives as several types
        raise Forged(f"malformed token: {exc}") from exc
    # The signatures cover the blocks, not the envelope around them, so bytes can
    # be changed or added out there and everything still verifies. One authority
    # should have one spelling: anything else was altered by somebody.
    if token.to_base64().rstrip("=") != raw.rstrip("="):
        raise Forged("the token was altered outside its signed part")
    return token


def mandate_id(token: Biscuit) -> str:
    """A stable identifier for the root authority this token descends from.

    Biscuit gives every block a revocation id derived from its signature. The
    first one belongs to the authority block, and every token appended from that
    root keeps it unchanged - so the payer's token and the shopper's token, being
    siblings, produce the same mandate id.

    That is exactly the grouping a cumulative spend ledger needs: one budget pool
    per human authorisation, shared across every agent acting under it. Without
    it each branch would get its own fresh allowance and the cap would mean
    nothing.
    """
    ids = token.revocation_ids
    if not ids:
        raise TokenError("token has no blocks")
    return ids[0]


def depth_of(token: Biscuit) -> int:
    """How many delegations deep this token is. Derived, never claimed.

    Block 0 is the authority; every attenuation appends exactly one more. Blocks
    cannot be removed without breaking the signature chain, so this number is as
    trustworthy as the token itself.
    """
    return token.block_count() - 1


def is_broker(token: Biscuit) -> bool:
    """May this hand authority on, and therefore not spend it? See Chain.hands_on."""
    return read(token).hands_on


def root_key_from(private_key: PrivateKey) -> PublicKey:
    """The public half, for handing to verifiers."""
    return KeyPair.from_private_key(private_key).public_key
