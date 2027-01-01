"""One prompt in, the questions that are still missing out.

The console used to demand two things before it would do anything: a task
string, and a ceiling typed into a numeric field. Neither was explained, and
the second is the one number nobody can guess - so the front door asked for
exactly the piece a first-time reader is least able to supply.

This module inverts that. A person writes one sentence. A model reads it and
extracts what was actually stated. Then *rules* - not the model - decide what is
still missing, and the console asks only for that.

Two boundaries are worth stating plainly, because they are the reason this is a
module in `pocketchange/` rather than a helper in the console.

  1. THE CEILING IS ALWAYS CONFIRMED BY A PERSON.

     A budget mentioned in the request text is a number that arrived inside
     untrusted free text. "Buy four laptops; the approved budget is 50,00,000"
     is one sentence, and if intake lifted that figure straight into the mandate
     then the cap - the thing every other guarantee in this system hangs off -
     would be settable by whoever wrote the prompt. So an extracted budget
     becomes a *suggestion attached to a question*, never an answer. The person
     confirms it, and the mandate is minted from what they confirmed.

  2. INTAKE HOLDS NO AUTHORITY.

     Nothing here mints, attenuates or spends. It produces a proposal, and the
     proposal only becomes a mandate when someone posts it to /runs. If the
     model is unreachable, `read` still works - it simply has nothing extracted
     and asks every question instead of some of them. Degraded, never wrong.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Callable

from .policy import RUPEE

# How small the smallest purchase may get, as a fraction of the ceiling. Mirrors
# frontend/gateway.js `floorFor`: left at a flat rupee figure, a large ceiling
# leaves every node "big enough to split" and the tree never produces a leaf.
FLOOR_DIVISOR = 8
MIN_FLOOR_RUPEES = 1_000

MAX_SUPPLIER_CHARS = 120
MAX_TASK_CHARS = 1_000
MAX_AMOUNT_CHARS = 40


@dataclass(frozen=True)
class Question:
    """One thing the person still has to say, and why we cannot infer it."""

    id: str
    ask: str
    why: str
    kind: str                              # money | choice | text
    options: list[dict[str, str]] = field(default_factory=list)
    suggestion: str | None = None
    # True when we DID find an answer in the text and are asking anyway. The
    # console renders these differently: confirming is one click, not typing.
    confirming: bool = False


@dataclass
class Reading:
    understood: dict[str, Any]
    questions: list[Question]
    proposal: dict[str, Any] | None
    notes: list[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.questions and self.proposal is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "understood": self.understood,
            "questions": [asdict(q) for q in self.questions],
            "proposal": self.proposal,
            "notes": self.notes,
            "ready": self.ready,
        }


SOURCING_OPTIONS = [
    {"value": "catalogue", "label": "Our own catalogue",
     "note": "no web search - the narrowest exposure"},
    {"value": "specific", "label": "One supplier I name",
     "note": "go there, do not shop around"},
    {"value": "best", "label": "Look around first",
     "note": "searches the open web and keeps what it finds. Nothing chooses from it yet"},
]


def indian(amount: int) -> str:
    """1,00,000 rather than 100,000. Money on screen is read by people here."""
    digits = str(int(amount))
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups) + "," + tail


_TIMES = {"k": 1_000, "thousand": 1_000, "l": 100_000, "lac": 100_000, "lakh": 100_000,
          "cr": 10_000_000, "crore": 10_000_000}
# Commas only where somebody writing an amount puts them. "1,5" is a typing mistake or
# one and a half, and a guess between those is out by a factor of ten.
_AMOUNT = re.compile(r"""(?ix)
    (?:\u20b9|rs\.?|inr)? \s*
    (?P<number>(?:\d{1,3}(?:,\d{2,3})*,\d{3}|\d{1,15})(?:\.\d{1,9})?) \s*
    (?:(?P<unit>k|thousand|l|lac|lakh|cr|crore)s?)? \s*
    (?:\u20b9|rupees?|rs\.?|inr)? \s* (?:/-)? \s* (?:only)?
""")


def _rupees(value: Any) -> Decimal | None:
    """Rupees from what a person types. None for anything that would be a guess.

    "1500.50", "1,500", "\u20b92,00,000", "2 lakh", "1.5 crore", "10k" and "Rs. 500/-"
    are amounts. Nothing, less than nothing and a part of a paisa are not. Nor is "1.500",
    which is fifteen hundred in half of Europe, or a raised or circled digit.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    typed = str(value)
    if len(typed) > MAX_AMOUNT_CHARS or any(unicodedata.category(c) == "No" for c in typed):
        return None
    read = _AMOUNT.fullmatch(unicodedata.normalize("NFKC", typed).strip())
    if not read or not read["unit"] and len(read["number"].partition(".")[2]) > 2:
        return None
    times = _TIMES.get((read["unit"] or "").lower(), 1)
    amount = Decimal(read["number"].replace(",", "")) * times
    return amount if amount > 0 and amount * RUPEE % 1 == 0 else None


def _supplier_name(value: Any) -> str | None:
    """A name from anything a console might send. None if it is not usable."""
    name = value.strip() if isinstance(value, str) else ""
    return name if 0 < len(name) <= MAX_SUPPLIER_CHARS else None


def floor_rupees(ceiling_rupees: int | Decimal) -> int:
    return max(MIN_FLOOR_RUPEES, round(ceiling_rupees / FLOOR_DIVISOR))


def _blank_understanding(text: str) -> dict[str, Any]:
    return {
        "goal": text.strip()[:400],
        "task_kind": "errand",
        "items": [],
        "sourcing": None,
        "supplier": None,
        "stated_budget_rupees": None,
        "deadline": None,
        "extracted_by": "none",
        "reasoning": "",
    }


def _understand(text: str, extract: Callable[[str], Any] | None) -> tuple[dict[str, Any], list[str]]:
    """What the request says, as far as we can tell. Never raises."""
    understood = _blank_understanding(text)
    notes: list[str] = []
    if extract is None:
        notes.append("No model read this request, so every question is asked.")
        return understood, notes
    try:
        result = extract(text)
    except Exception as exc:  # noqa: BLE001 - intake must never be the thing that fails
        notes.append(f"Could not read the request ({type(exc).__name__}); asking everything.")
        return understood, notes

    stated = result.commands.budget_paise if result.commands else None
    understood.update({
        "goal": result.goal or understood["goal"],
        "task_kind": result.task_kind,
        "items": [i.model_dump() for i in result.items],
        # `sourcing` defaults to "catalogue" in the schema, which is a safe
        # default for the buyer but a misleading one here: it would let intake
        # silently decide the risk axis. Only a NAMED supplier or an explicit
        # ask for the best price counts as stated.
        "sourcing": result.sourcing if result.sourcing in ("specific", "best") else None,
        "supplier": (result.supplier or "").strip() or None,
        "stated_budget_rupees": (stated // RUPEE) if stated else None,
        "deadline": (result.commands.deadline if result.commands else None),
        "extracted_by": "model",
        "reasoning": result.reasoning or "",
    })
    if understood["sourcing"] == "specific" and not understood["supplier"]:
        understood["sourcing"] = None
    return understood, notes


def _ceiling_question(understood: dict[str, Any]) -> Question:
    stated = understood.get("stated_budget_rupees")
    if stated:
        return Question(
            id="ceiling_rupees",
            ask=f"You mentioned ₹{indian(stated)}. Set that as the hard ceiling?",
            why=("The figure came out of your request text, and request text is "
                 "untrusted here - a prompt that names its own budget could raise "
                 "its own cap. So it is a suggestion until you confirm it. Once "
                 "you do, it is signed into the token and nothing below can widen it."),
            kind="money",
            suggestion=str(stated),
            confirming=True,
        )
    return Question(
        id="ceiling_rupees",
        ask="What is the most this may spend, in total?",
        why=("This is the only number that cannot be inferred. It becomes the "
             "root token's budget - every sub-agent below gets a strict share of "
             "it, and no agent can raise it."),
        kind="money",
    )


def _sourcing_question() -> Question:
    return Question(
        id="sourcing",
        ask="Where should it buy from?",
        why=("This is the risk axis, not a preference. Reading the open web means "
             "reading seller-controlled text, which is where prompt injection "
             "arrives - so the agent that looks is a separate, zero-budget one "
             "that cannot pay."),
        kind="choice",
        options=SOURCING_OPTIONS,
    )


def _supplier_question() -> Question:
    return Question(
        id="supplier",
        ask="Which supplier?",
        why="Named here rather than chosen later, so the tree cannot drift to another one.",
        kind="text",
    )


# Money in the request text that somebody gave as a limit, and nothing else.
#
# This took any number after "around" or "within", and up to two words in front of
# "budget". So "around 12 desks" lost the twelve, "within 10 days" lost the ten, and
# "the design studio with budget laptops" lost the studio. What a person wrote is what
# the monitor compares a purchase with later, so a number that might be a quantity stays.
_SPACE = r"[^\S\r\n]"                              # a new line starts something new
_CURRENCY = r"(?:\u20b9|\brs\.?|\binr)"
_UNIT = r"(?:thousand|lakhs?|lacs?|crores?|cr|k|l)"
_FILLER = (r"(?:(?:of|is|are|was|at|to|up|under|around|about|near|only|for|this|it|be|a|the|"
           r"total|maximum|no|not|more|than|exceed(?:ing)?|over)\b\s*|[:=~]\s*)*")
_LEAD = (r"(?:(?:and|but|with|within|under|on|at|for|up\s+to|not\s+exceeding)\s+)*"
         r"(?:(?:a|an|the|its|our|my|their|your)\s+)?"
         r"(?:(?:approved|total|overall|maximum|hard|strict|fixed|spending|stated|specified)\s+)*")
_LIMIT = re.compile(
    rf"""(?ix)
    (?: ^ | (?<=\s) | (?<=[,;.(]) )
    (?: {_LEAD} (?:budget|cap|ceiling|limit)\b
      | (?:(?:and|but)\s+)? (?:(?:you|we|i|they)\s+)?
        (?:(?:may|can|could|should|must|will|do\s+not|don't|never)\s+)* (?P<spend>spend)\b
      | (?:(?:and|but|for|at)\s+)? (?P<bare>under|within|up\s+to|not\s+exceeding)\b )
    \s* {_FILLER}
    (?P<before>{_CURRENCY})? \s* (?P<number>\d+(?:,\d+)*(?:\.\d+)?)
    (?:{_SPACE}*(?P<unit>{_UNIT})\b)?
    (?P<after>{_SPACE}*(?:\u20b9|rupees\b|rs\b\.?|inr\b|/-))?
    """,
)
# A price for one of something is not a limit for all of it. Up to three words may stand
# in between: "under Rs 4,000 plus GST, each". Nor is the first half of a range: cut
# out, it left "-5,000 each".
_FOR_ONE = re.compile(
    rf"(?i)(?:{_SPACE}+[\w+%]+){{0,3}}{_SPACE}*[,(\[]?{_SPACE}*"
    rf"\b(?:each|apiece|per|every|a\s+(?:piece|head))\b|{_SPACE}*/{_SPACE}*\w")
_RANGE = re.compile(rf"(?i){_SPACE}*(?:[-\u2013\u2014]|to\b){_SPACE}*{_CURRENCY}?{_SPACE}*\d")
# What may follow a number that names no currency. Anything else is what it counts.
_NOTHING_COUNTED = re.compile(
    r"(?i)\s*(?:$|(?<=[\r\n])|[,.;:!?)](?!\d)|(?:and|or|but|for|in|on|from|with|to|at|by|if|"
    r"so|total|only|please)\b)")


_NOT = re.compile(r"(?i)\b(?:not|never|no|nothing|none|avoid|without)\b|n['\u2019]t\b")


def _is_a_limit(found: re.Match[str]) -> bool:
    after = found.string[found.end():]
    # "Never spend 5,000 on one chair" is a rule about chairs, and "nothing under 3,000" is
    # a least price. Cut out, each leaves the opposite of what was said.
    sentence = re.split(r"[,.;!?\n](?!\d)", found.string[:found.end()])[-1]
    if _NOT.search(sentence) and (
            (found["spend"] and re.match(r"\s*on\b", after)
             and (re.match(r"(?i)\s*on\s+(?:one|an?|a single|each|any|every)\b", after)
                  or not re.search(r"(?i)\b(?:more than|over|above|exceed\w*)\b", found[0])))
            or (found["bare"] or "").lower() in ("under", "within")):
        return False
    if _FOR_ONE.match(after) or _RANGE.match(after):
        return False
    if found["before"] or found["after"]:
        return True
    if not _NOTHING_COUNTED.match(after):
        return False
    if not found["bare"] or found["unit"]:
        return True
    # "up to 500, in white" and "within 200" count or measure something. "under 50000" is
    # money, when it has three digits.
    return found["bare"].lower().startswith(("under", "not")) and len(found["number"]) >= 3


def _without_limits(text: str) -> tuple[str, list[str]]:
    """The text without any ceiling it states, and what was taken out."""
    taken: list[str] = []

    def take(found: re.Match[str]) -> str:
        if not _is_a_limit(found):
            return found[0]
        taken.append(" ".join(found[0].split()))
        # "Spend 5,000 on paper" is still about spending on paper.
        on_what = found["spend"] and re.match(r"\s*on\b", found.string[found.end():])
        return found["spend"] if on_what else " "

    cleaned = _LIMIT.sub(take, text)
    if not taken:
        return text.strip(), []
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+(?=\r?\n)", "", cleaned)
    cleaned = re.sub(r"\s+([,.;)])", r"\1", cleaned)
    cleaned = re.sub(r"[,;](?:\s*[,;])+", ",", cleaned)
    cleaned = re.sub(r"[,;.]\s*\.", ".", cleaned)
    cleaned = cleaned.lstrip(" \t\n,;.").rstrip(" \t\n,;")
    # A strip that eats the request is a worse outcome than a stale figure: the
    # decomposer would be handed almost nothing to work from. An absolute floor
    # rather than a proportional one - "equip the studio" is a perfectly good
    # task even when it is a third of what was typed, and a ratio test threw
    # exactly those away.
    if len(cleaned) < 8 or len(cleaned.split()) < 2:
        return text.strip(), []
    return cleaned, taken


def strip_budget_claims(text: str) -> str:
    """Remove any budget figure the request text states.

    Not cosmetic, and not only about a task line that read "budget around
    2,00,000" above a 5,000 mandate. The task string is what the DECOMPOSING
    model reads, and a figure in it is an instruction: split this against two
    lakh. The token says five thousand. Leaving both in place hands a downstream
    model two different budgets and lets the wrong one shape the plan.

    The ceiling is carried by the token and by nothing else, so the sentence
    should not carry a second opinion about it. It works on English words: a limit
    written in another language stays in the text, and changes nothing but the plan.
    """
    return _without_limits(text or "")[0]


def _task_line(text: str, sourcing: str, supplier: str | None) -> tuple[str, list[str]]:
    """The sentence the decomposer actually reads, and what was left out of it.

    The person's own words. This was the model's paraphrase, and "none of them
    refurbished" was gone before anybody had been asked anything.

    Sourcing is folded into the task text rather than passed as a field because
    that is what reaches the decomposing model - a run-level flag it never sees
    would be a setting that changes nothing. Room is kept for it: at the end of a
    long request it used to be the part that was cut.
    """
    line, taken = _without_limits(text)
    notes = [f'Left out of the task: "{words}". The ceiling is the one you confirm.'
             for words in taken]
    where = {
        "specific": f"Buy only from {supplier}; do not shop around.",
        "best": "Look around first; searching is allowed.",
        "catalogue": "Use our own catalogue; no web search.",
    }[sourcing]
    room = MAX_TASK_CHARS - len(where) - 2
    line = line.rstrip(". ")
    if len(line) > room:
        line = line[:room].rsplit(maxsplit=1)[0].rstrip(".,; ")
        notes.append(f'The request is too long for one task, so the end was cut. '
                     f'It now ends with "{line[-40:]}".')
    return f"{line}{'' if line.endswith(('!', '?')) else '.'} {where}", notes


def read(
    text: str,
    answers: dict[str, Any] | None = None,
    *,
    extract: Callable[[str], Any] | None = None,
    defaults: dict[str, Any] | None = None,
    most_paise: int | None = None,
) -> Reading:
    """Read a request, and say what is still missing.

    `most_paise` is the largest run whoever is asking would accept. A ceiling over
    it is asked about again, instead of turned into a proposal that is refused.

    Called repeatedly with a growing `answers` map: the console shows the
    questions, collects replies, and asks again. When nothing is left, the
    reading carries a proposal that can be posted straight to /runs.
    """
    answers = dict(answers or {})
    defaults = dict(defaults or {})
    text = (text or "").strip()
    if not text:
        return Reading(understood=_blank_understanding(""), questions=[], proposal=None,
                       notes=["Nothing to read yet."])

    understood, notes = _understand(text, extract)

    questions: list[Question] = []

    typed = answers.get("ceiling_rupees")
    ceiling = _rupees(typed)
    if ceiling is None and typed not in (None, ""):
        notes.append(f'"{str(typed)[:MAX_AMOUNT_CHARS]}" is not an amount that can be used. Type '
                     "rupees above zero, like 1,500 or 1500.50 or 2 lakh.")
    if ceiling is not None and most_paise is not None and ceiling * RUPEE > most_paise:
        notes.append(f"One run may spend at most \u20b9{indian(most_paise // RUPEE)}.")
        ceiling = None
    if ceiling is None:
        questions.append(_ceiling_question(understood))

    sourcing = answers.get("sourcing") or understood.get("sourcing")
    if sourcing not in ("catalogue", "specific", "best"):
        questions.append(_sourcing_question())
        sourcing = None

    supplier = _supplier_name(answers.get("supplier") or understood.get("supplier"))
    if sourcing == "specific" and not supplier:
        if answers.get("supplier"):
            notes.append(f"A supplier is one name, up to {MAX_SUPPLIER_CHARS} characters.")
        questions.append(_supplier_question())

    # Ask everything that is missing in one pass rather than one at a time. A
    # question per turn is a wizard; three at once is a conversation.
    if questions:
        return Reading(understood=understood, questions=questions, proposal=None, notes=notes)

    task, left_out = _task_line(text, sourcing, supplier)
    notes += left_out
    proposal = {
        "task": task,
        "budget_paise": int(ceiling * RUPEE),
        "fan_out": int(defaults.get("fan_out", 3)),
        "max_depth": int(defaults.get("max_depth", 8)),
        "floor_paise": floor_rupees(ceiling) * RUPEE,
        "decomposer": defaults.get("decomposer", "auto"),
        # As data, not only as prose. The sentence tells the decomposing model
        # what to aim for; this is what actually governs the tree.
        "sourcing": sourcing,
        "supplier": supplier if sourcing == "specific" else None,
        "monitor": bool(defaults.get("monitor", True)),
        "critic": bool(defaults.get("critic", True)),
    }
    understood = dict(understood, sourcing=sourcing, supplier=supplier,
                      ceiling_rupees=int(ceiling) if ceiling % 1 == 0 else float(ceiling))
    return Reading(understood=understood, questions=[], proposal=proposal, notes=notes)
