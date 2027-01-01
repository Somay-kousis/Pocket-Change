"""What a token can say: tool, budget, payee, depth, time. And how it is read back.

AIP calls this set the "Simple profile" - a few check shapes covering every
constraint we need, kept deliberately narrow so verification stays fast and no
token can smuggle in arbitrary logic.

That last part has to be enforced, not assumed. Anyone holding a token can append
a block to it, and the library accepts any Datalog that parses. So each line here
is kept next to the pattern that reads it, and token.py refuses a block that is
not made of exactly these lines before any of it is evaluated.

Policies live apart from token.py because they are the part that changes most
while tuning behaviour. The token machinery underneath should stay still.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime

from .marking import visible

RUPEE = 100  # paise

# Money is integer paise everywhere. Floats round, and rounding money is how you
# lose it: 0.1 + 0.2 is 0.30000000000000004, and a running total built on that
# eventually lands on the wrong side of a budget comparison.

# What a mandate is good for unless it says otherwise. Payout is not in here, so
# no token this gateway signs can ever reach it.
MANDATE_TOOLS = ("cart", "delegate", "pay", "search")
MAX_PAYEES = 50


_BETWEEN_WORDS = re.compile(r"[\s_\u2212\u2010-\u2015\u2e3a\u2e3b\ufe58\ufe63\uff0d-]+")


def canonical_name(name: str) -> str:
    """One supplier, one name, however the agent spells it.

    The name comes from the agent. Case, spaces or dashes between the words,
    full-width letters, a full stop on the end and characters nobody can see do
    not make a different party, and used to be enough to leave a bad record
    behind. Look-alikes from another alphabet still are different: what stops
    those is a token that says who may be paid.
    """
    plain = visible(unicodedata.normalize("NFKC", visible(name, "")), "").casefold()
    return "-".join(_BETWEEN_WORDS.sub(" ", plain).split()).strip(".")


def _is_plain(text: str) -> bool:
    """Nothing in it that could end a string early or start a new line.

    The library prints strings without escaping them, and the printed block is
    what we read.
    """
    return not any(c in '"\\' or ord(c) < 32 or ord(c) == 127 for c in text)


def plain_text(text: str) -> str:
    """Free text made safe to keep in a block. Readable, and one line."""
    swapped = text.replace('"', "\u201d").replace("\\", "/")
    return " ".join("".join(c if ord(c) >= 32 and ord(c) != 127 else " " for c in swapped).split())


def plain_name(name: str) -> str:
    """A name is refused, not repaired: changing it would name somebody else."""
    if not name.strip() or not _is_plain(name):
        raise ValueError(f"not a usable name: {name[:60]!r}")
    return name


_TOOL = re.compile(r"[a-z][a-z0-9._-]{0,31}")


@dataclass(frozen=True)
class Grant:
    """What one delegation hands to one recipient.

    Frozen because a grant is a statement about authority, not a workspace. If
    something wants different terms it makes a new Grant.

    `payees` limits who may be paid. None means nobody said. `holder` is the
    public key of whoever the token is for; with it set, holding the token is not
    enough to use it (see holder.py).
    """

    tools: tuple[str, ...]
    budget_paise: int
    expires: datetime | None = None
    payees: tuple[str, ...] | None = None
    holder: bytes | None = None

    def __post_init__(self) -> None:
        if not self.tools:
            raise ValueError("a grant with no tools cannot authorise anything")
        for tool in self.tools:
            if not _TOOL.fullmatch(tool):
                raise ValueError(f"not a tool name: {tool[:40]!r}")
        if self.budget_paise < 0:
            raise ValueError(f"negative budget: {self.budget_paise}")
        if self.expires is not None and self.expires.tzinfo is None:
            raise ValueError("expires must be timezone-aware; use timezone.utc")
        if self.payees is not None:
            object.__setattr__(self, "payees", payee_list(self.payees))
        if self.holder is not None and len(self.holder) != 32:
            raise ValueError("a holder is named by a 32 byte Ed25519 public key")


def payee_list(names: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Payees as they are written in a token and compared at payment."""
    found = tuple(dict.fromkeys(canonical_name(n) for n in names))
    if not found or len(found) > MAX_PAYEES:
        raise ValueError(f"between 1 and {MAX_PAYEES} payees, got {len(found)}")
    for name in found:
        plain_name(name)
    return found


@dataclass(frozen=True)
class Operation:
    """One concrete thing an agent is trying to do, right now.

    Checks describe conditions but never say what is happening. This is the
    other half: the facts an authorizer supplies so those checks have something
    real to evaluate against.
    """

    tool: str
    amount_paise: int = 0
    depth: int = 0
    at: datetime | None = None
    # Who is being paid. "" when nobody was named, which a token that limits its
    # payees does not accept.
    payee: str = ""

    def __post_init__(self) -> None:
        if self.amount_paise < 0:
            raise ValueError(f"negative amount: {self.amount_paise}")
        if self.at is not None and self.at.tzinfo is None:
            raise ValueError("at must be timezone-aware; use timezone.utc")


# --- the lines a token is made of --------------------------------------------
#
# These are templates with {named} placeholders, never f-strings. Biscuit fills
# the placeholders as typed terms, so a value containing ";" or a counterfeit
# check cannot break out of its slot and become executable policy. Same reasoning
# as parameterised SQL: the boundary between data and code has to be structural.

_TEXT = r'"([^"\\\x00-\x1f\x7f]*)"'
_TEXTS = r'((?:"[^"\\\x00-\x1f\x7f]*"(?:, )?)+)'

BUDGET = "check if budget($b), $b <= {budget};"
TIME = "check if time($t), $t <= {expires};"
TOOLS = "check if tool($t), {tools}.contains($t);"
PAYEES = "check if payee($p), {payees}.contains($p);"
# Made out to a key. Written as a check, so a verifier that has never heard of it
# has nothing to satisfy it with and refuses the token, instead of taking it for
# one that anybody may use. The number is the block's own place in the chain: a
# signature given by the same key at another place does not count for this one.
HOLDER = "check if proven({place}, {holder});"
# The last block of a token that is being used: exactly one request.
REQUEST = """request({digest}, {signed_at}, {once});
check if request_sha256({digest});"""

_BUDGET_READ = r"check if budget\(\$b\), \$b <= (?P<budget>\d{1,19});\n"
_TIME_READ = r"check if time\(\$t\), \$t <= (?P<expires>[0-9TZ:.+-]{20,35});\n"
_TOOLS_READ = rf"check if tool\(\$t\), \[(?P<tools>{_TEXTS})\]\.contains\(\$t\);\n"
_PAYEES_READ = rf"check if payee\(\$p\), \[(?P<payees>{_TEXTS})\]\.contains\(\$p\);\n"
_HOLDER_READ = r"check if proven\((?P<place>\d{1,2}), hex:(?P<holder>[0-9a-f]{64})\);\n"


def authority_source(*, tools: bool, payees: bool, holder: bool, purpose: bool,
                     approve_above: bool) -> str:
    """The first block, which only the gateway signs."""
    return "\n".join(line for line, wanted in (
        ("identity({identity});", True),
        ("max_depth({max_depth});", True),
        ("purpose({purpose});", purpose),
        ("approve_above({approve_above});", approve_above),
        (BUDGET, True),
        ("check if depth($d), $d <= {max_depth};", True),
        (TIME, True),
        (TOOLS, tools),
        (PAYEES, payees),
        (HOLDER, holder),
    ) if wanted)


AUTHORITY_READ = re.compile(
    rf"identity\({_TEXT.replace('(', '(?P<name>', 1)}\);\n"
    r"max_depth\((?P<max_depth>\d+)\);\n"
    r"(?:purpose\(hex:(?P<purpose>[0-9a-f]{64})\);\n)?"
    r"(?:approve_above\((?P<approve_above>\d{1,19})\);\n)?"
    rf"{_BUDGET_READ}"
    r"check if depth\(\$d\), \$d <= \d+;\n"
    rf"{_TIME_READ}"
    rf"(?:{_TOOLS_READ})?"
    rf"(?:{_PAYEES_READ})?"
    rf"(?:{_HOLDER_READ})?")


def delegation_source(grant: Grant) -> str:
    """Every later block, whoever appends it."""
    return "\n".join(line for line, wanted in (
        ("delegate({delegate});", True),
        ("context({context});", True),
        (TOOLS, True),
        (BUDGET, True),
        (PAYEES, grant.payees is not None),
        (TIME, grant.expires is not None),
        (HOLDER, grant.holder is not None),
    ) if wanted)


DELEGATION_READ = re.compile(
    rf"delegate\({_TEXT.replace('(', '(?P<name>', 1)}\);\n"
    rf"context\({_TEXT.replace('(', '(?P<context>', 1)}\);\n"
    rf"{_TOOLS_READ}"
    rf"{_BUDGET_READ}"
    rf"(?:{_PAYEES_READ})?"
    rf"(?:{_TIME_READ})?"
    rf"(?:{_HOLDER_READ})?")

REQUEST_READ = re.compile(
    r"request\(hex:(?P<digest>[0-9a-f]{64}), (?P<signed_at>[0-9TZ:.+-]{20,35}), "
    r"hex:(?P<once>[0-9a-f]{32})\);\n"
    r"check if request_sha256\(hex:(?P=digest)\);\n")


def read_list(printed: str | None) -> tuple[str, ...] | None:
    return tuple(re.findall(r'"([^"]*)"', printed)) if printed is not None else None


# `allow if true` reads as "if every check in every block passed, permit it".
# A Biscuit with no matching allow policy is refused, which is what makes the
# system fail-closed: denial is the resting state, permission must be
# positively established.
AUTHORIZER = """
    tool({tool});
    budget({amount});
    depth({depth});
    time({at});
    payee({payee});
    allow if true;
"""
