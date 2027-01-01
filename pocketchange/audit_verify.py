"""Check an audit log without trusting whoever wrote it.

    pocketchange audit-verify log.jsonl head.txt --key "<public key>"

Needs the log, a signed head and the public key. Nothing in this file comes from
the gateway, and the only thing it imports outside the standard library is the
signature check. The formats are public ones, so it is not the only program that
can do this: an RFC 6962 tree over the exact stored lines, and a head signed as a
C2SP checkpoint (c2sp.org/tlog-checkpoint).

What it can tell you, and what it cannot:

    a line was changed, added, moved or removed        caught
    the newest lines were cut off, newest head shown   caught
    the newest lines were cut off, older head shown    caught with --since
    everything was rewritten and signed again          caught with --since

The last two need a head you kept yourself. Whoever holds the signing key can
write any history they like. They cannot make it agree with a head you already
have, which is why every receipt the gateway gives out carries one.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Sequence

EM_DASH = "\u2014"            # part of the signature format, not punctuation
ED25519 = b"\x01"


class Untrustworthy(Exception):
    """The log, the head and the key do not agree."""


# --- the tree (RFC 6962) -------------------------------------------------------


def leaf_hash(line: bytes) -> bytes:
    """Of the line exactly as stored. A verifier never writes JSON, so it cannot
    disagree with the writer about how to."""
    return hashlib.sha256(b"\x00" + line).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


class Tree:
    """The root so far, in a handful of hashes. Adding a line is cheap for ever."""

    def __init__(self) -> None:
        self.size = 0
        self._peaks: list[tuple[int, bytes]] = []        # (height, hash), tallest first

    def add(self, leaf: bytes) -> None:
        height = 0
        while self._peaks and self._peaks[-1][0] == height:
            leaf = node_hash(self._peaks.pop()[1], leaf)
            height += 1
        self._peaks.append((height, leaf))
        self.size += 1

    @property
    def root(self) -> bytes:
        if not self._peaks:
            return hashlib.sha256(b"").digest()
        root = self._peaks[-1][1]
        for _, peak in reversed(self._peaks[:-1]):
            root = node_hash(peak, root)
        return root


def root_of(leaves: Sequence[bytes]) -> bytes:
    tree = Tree()
    for leaf in leaves:
        tree.add(leaf)
    return tree.root


def _split(n: int) -> int:
    """The largest power of two below n."""
    return 1 << ((n - 1).bit_length() - 1)


def consistency(old: int, leaves: Sequence[bytes]) -> list[bytes]:
    """The hashes that show a log of `old` lines is the start of this one."""
    def walk(m: int, part: Sequence[bytes], whole: bool) -> list[bytes]:
        if m == len(part):
            return [] if whole else [root_of(part)]
        k = _split(len(part))
        if m <= k:
            return walk(m, part[:k], whole) + [root_of(part[k:])]
        return walk(m - k, part[k:], False) + [root_of(part[:k])]

    return [] if old in (0, len(leaves)) else walk(old, leaves, True)


def check_consistency(old: int, new: int, old_root: bytes, new_root: bytes,
                      proof: Sequence[bytes]) -> bool:
    """RFC 9162, section 2.1.4.2. True if the newer log only added to the older."""
    if old > new:
        return False
    if old == new:
        return not proof and old_root == new_root
    if old == 0:
        return not proof
    path = list(proof)
    if old & (old - 1) == 0:
        path.insert(0, old_root)
    if not path:
        return False
    fn, sn = old - 1, new - 1
    while fn & 1:
        fn, sn = fn >> 1, sn >> 1
    first = second = path[0]
    for step in path[1:]:
        if sn == 0:
            return False
        if fn & 1 or fn == sn:
            first, second = node_hash(step, first), node_hash(step, second)
            while fn and not fn & 1:
                fn, sn = fn >> 1, sn >> 1
        else:
            second = node_hash(second, step)
        fn, sn = fn >> 1, sn >> 1
    return sn == 0 and first == old_root and second == new_root


# --- the signed head (C2SP checkpoint) -----------------------------------------


@dataclass(frozen=True)
class Head:
    """How long a log is and what is in it, in one line of hash."""

    origin: str
    size: int
    root: bytes

    def text(self) -> str:
        return f"{self.origin}\n{self.size}\n{base64.b64encode(self.root).decode()}\n"


def key_id(name: str, public: bytes) -> bytes:
    return hashlib.sha256(name.encode() + b"\n" + ED25519 + public).digest()[:4]


def public_key_string(name: str, public: bytes) -> str:
    return f"{name}+{key_id(name, public).hex()}+{base64.b64encode(ED25519 + public).decode()}"


def read_key(text: str) -> tuple[str, bytes]:
    """(name, 32 bytes), from the form above."""
    try:
        name, stated_id, encoded = text.strip().split("+", 2)
        raw = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise Untrustworthy("that is not a public key in the form name+id+key") from exc
    if raw[:1] != ED25519 or len(raw) != 33 or key_id(name, raw[1:]).hex() != stated_id:
        raise Untrustworthy("that public key does not match its own id")
    return name, raw[1:]


def signature_line(name: str, public: bytes, signature: bytes) -> str:
    return f"{EM_DASH} {name} {base64.b64encode(key_id(name, public) + signature).decode()}\n"


def read_head(note: str, key: str) -> Head:
    """The head in a signed note, if this key signed it."""
    from nacl.exceptions import BadSignatureError
    from nacl.signing import VerifyKey

    name, public = read_key(key)
    text, gap, signatures = note.rpartition("\n\n")
    if not gap:
        raise Untrustworthy("that is not a signed head")
    text += "\n"
    for line in signatures.splitlines():
        part = line.split(" ")
        if len(part) != 3 or part[0] != EM_DASH or part[1] != name:
            continue                                   # a witness, or another key
        try:
            raw = base64.b64decode(part[2], validate=True)
        except ValueError:
            continue
        if raw[:4] != key_id(name, public):
            continue
        try:
            VerifyKey(public).verify(text.encode(), raw[4:])
        except (BadSignatureError, ValueError) as exc:
            raise Untrustworthy("the head was not signed by that key") from exc
        return _head(text)
    raise Untrustworthy("the head is not signed by that key")


def _head(text: str) -> Head:
    try:
        origin, size, root = text.split("\n")[:3]
        head = Head(origin, int(size), base64.b64decode(root, validate=True))
    except ValueError as exc:
        raise Untrustworthy("the head cannot be read") from exc
    if len(head.root) != 32 or str(head.size) != size or head.size < 0:
        raise Untrustworthy("the head cannot be read")
    return head


# --- the whole question --------------------------------------------------------


@dataclass(frozen=True)
class Report:
    entries: int
    head: Head
    unsigned: int                 # lines after the head, which nothing vouches for
    since: Head | None            # an earlier head this was shown to extend


def verify_log(lines: Sequence[bytes], note: str, key: str, since: str | None = None) -> Report:
    """Raises Untrustworthy, or says what was established."""
    head = read_head(note, key)
    if len(lines) < head.size:
        raise Untrustworthy(
            f"the head was signed over {head.size} entries and the log has {len(lines)}: "
            f"{head.size - len(lines)} are missing")
    leaves = [leaf_hash(line) for line in lines]
    if root_of(leaves[:head.size]) != head.root:
        raise Untrustworthy("the log is not the one this head was signed over")
    for number, line in enumerate(lines):
        # Not needed for the tree. It turns "something differs" into a line number
        # for anyone who reads the file.
        try:
            stated = json.loads(line)["seq"]
        except (ValueError, KeyError, TypeError) as exc:
            raise Untrustworthy(f"line {number} is not an entry") from exc
        if stated != number:
            raise Untrustworthy(f"line {number} says it is entry {stated}")

    earlier = None
    if since is not None:
        earlier = read_head(since, key)
        if earlier.size > head.size:
            raise Untrustworthy(
                f"you have a head over {earlier.size} entries, and this one covers only "
                f"{head.size}: the log was cut back")
        if root_of(leaves[:earlier.size]) != earlier.root:
            raise Untrustworthy(
                f"the first {earlier.size} entries are not the ones in the head you kept: "
                "the history was rewritten")
    return Report(len(lines), head, len(lines) - head.size, earlier)
