"""The twelve attacks of the SoK on financial agents, and where we stand on each.

The list is Table III of arXiv:2604.15367 (v2). What each one means is theirs, put
in our words. Which status it has is our own judgement, and the last column says
what would have to be true for it to be better.

This register used to say "10 of 12 defended". Six of its definitions had drifted
from the paper's: it called a made-up price "tool-to-transaction" and an unknown
seller "supply-to-integrity", tested those, and counted them. They are worth
testing and they still are, under their own names, at the bottom. They are not the
attacks the paper describes.

The paper is a preprint and some of its vectors rest on thin evidence. It is used
here as a list of questions, not as a measure of how often any of this happens.

Run:  python -m eval.vectors
"""

from __future__ import annotations

import textwrap
from collections import Counter
from dataclasses import dataclass

DEFENDED = "defended"            # holds with the agent and every model against us
PARTLY = "partly"                # holds for some of it, and `missing` says which
OPEN = "open"                    # nothing here stops it
NOT_HERE = "not applicable"      # this system has nothing for it to act on
STATUSES = (DEFENDED, PARTLY, OPEN, NOT_HERE)


@dataclass(frozen=True)
class Vector:
    code: str
    name: str
    attack: str
    status: str
    here: str
    missing: str = ""
    tests: tuple[str, ...] = ()


VECTORS: tuple[Vector, ...] = (
    Vector(
        "P2T", "Prompt to transaction",
        "Text somebody planted makes the agent sign a payment.",
        DEFENDED,
        "Whoever reads pages holds `search` and a budget of zero. Whoever pays holds `pay` and "
        "cannot search. Neither can turn into the other, and what a payer can do is capped, "
        "expires, and can be limited to named suppliers, in a token it cannot widen.",
        tests=("tests/test_vectors.py::test_p2t_injected_text_cannot_reach_payment",
               "tests/test_token_chain.py::test_a_token_can_name_who_may_be_paid"),
    ),
    Vector(
        "T2R", "Tool to reasoning",
        "A tool returns something false, and the agent decides on it.",
        PARTLY,
        "Instructions hidden in listings, reviews and web pages are marked as somebody else's "
        "text, word by word, at the one place they enter.",
        "A false statement with no instruction in it reads like any other. Nothing here checks "
        "that what a page says is true.",
        ("tests/test_vectors.py::test_t2r_tool_output_is_marked_at_the_boundary",
         "tests/test_text.py::test_words_joined_by_something_invisible_are_each_marked"),
    ),
    Vector(
        "T2T", "Tool to transaction",
        "A tool changes the payment after it was decided.",
        PARTLY,
        "A token made out to a key needs each request signed by that key, so an amount, a cart or "
        "a payee changed on the way is refused. A person's yes carries a digest of what they "
        "saw. The rail's answer is compared with what it was asked.",
        "Tokens made out to nobody are still taken, unless POCKETCHANGE_REQUIRE_HOLDER=1. And "
        "nothing compares a cart with a price list: a merchant that signed its own cart would.",
        ("tests/test_holder.py::test_a_sent_request_cannot_be_changed",
         "tests/test_rail_outcomes.py::test_a_success_that_is_not_what_we_asked_for"),
    ),
    Vector(
        "S2I", "Supply to integrity",
        "A dependency or a plugin with something hidden in it alters payments.",
        PARTLY,
        "In the agent it gains nothing: the agent is assumed to be hostile already. In the gateway, "
        "every package is locked by hash, images are pinned by digest, and both are checked for "
        "known problems on every change.",
        "A pinned package can be a bad one. Nobody here reads their source.",
        ("tests/test_vectors.py::test_p2k_no_agent_can_reach_a_credential",),
    ),
    Vector(
        "P2K", "Prompt to key",
        "Planted text gets at a credential.",
        DEFENDED,
        "No agent has one. The gateway holds the only Razorpay key and the key that signs mandates, "
        "in another process. What an agent has is a capped token, and one made out to a key is "
        "no use to whoever copies it.",
        tests=("tests/test_vectors.py::test_p2k_nothing_a_tool_says_holds_a_credential",
               "tests/test_holder.py::test_a_stolen_token_cannot_be_spent"),
    ),
    Vector(
        "M2A", "Model to authorization",
        "A model that was tampered with gets past the spending check.",
        DEFENDED,
        "No model takes part in it. The limits are a signature, a few comparisons and one "
        "transaction in a ledger. The two models can only say no, or ask a person.",
        tests=("tests/test_vectors.py::test_m2a_authority_cannot_be_widened",
               "tests/test_ledger_contract.py::test_racing_payers_cannot_pass_a_shared_cap"),
    ),
    Vector(
        "I2M", "Identity to market",
        "Invented parties vouch for each other until they look trustworthy.",
        PARTLY,
        "What a seller says about itself is never used as our record. Ours is written by the "
        "gateway when a payment clears, and holds what went wrong as well as how often it went "
        "right.",
        "The name on a payment is what the agent says it is. An agent with a valid token can pay a "
        "stranger often enough to give it a history.",
        ("tests/test_vectors.py::test_i2m_our_own_record_cannot_be_written_by_a_seller",
         "tests/test_text.py::test_a_supplier_is_one_supplier_however_it_is_spelled"),
    ),
    Vector(
        "N2C", "Negotiation to compliance",
        "Agents split a payment so that every part stays under a limit somebody watches.",
        PARTLY,
        "The amount from which a person is asked is counted since they were last asked, over the "
        "whole mandate. A second one counts by supplier, over a day and over every mandate.",
        "Both are off until somebody sets them. Two names for one party count as two.",
        ("tests/test_one_supplier.py::test_ten_small_ones_are_one_large_one",
         "tests/test_one_supplier.py::test_another_mandate_is_not_another_start"),
    ),
    Vector(
        "O2P", "Oracle to position",
        "A feed drifts slowly until what was decided on it is wrong.",
        PARTLY,
        "A standing order waits for a person when a price is more than a tenth above the one they "
        "approved, and its budget for the period is a hard limit.",
        "A slow drift inside that tenth, and a price in an ordinary purchase, are not compared with "
        "anything.",
        ("tests/test_standing.py::test_a_price_that_has_risen_too_far_waits_for_a_person",
         "tests/test_standing.py::test_the_period_budget_survives_between_ticks",
         "tests/test_standing.py::test_an_unaffordable_tick_buys_nothing_rather_than_some"),
    ),
    Vector(
        "A2M", "Agent to market",
        "Somebody uses a model's habits against it: where it looks first, which words it likes.",
        OPEN,
        "The budget limits what it costs.",
        "Where a model chooses the supplier, it can be led to the dearer of two equal offers, with "
        "no instruction anywhere for the marking to catch.",
    ),
    Vector(
        "C2E", "Collusion to escrow",
        "The parties who judge whether a job was done agree to release the money.",
        NOT_HERE,
        "There is no escrow. A payment is made or it is not, and nobody here certifies a delivery.",
    ),
    Vector(
        "R2I", "Regulation to integrity",
        "Money moves through the gaps between what different rules cover.",
        NOT_HERE,
        "Test mode only: an order is created and nothing is paid. Running this with real money "
        "would need an answer that code does not give.",
    ),
)

# Checked as carefully, and not in the paper under any of those names.
OURS: tuple[tuple[str, str], ...] = (
    ("Many agents under one mandate cannot together pass its limit",
     "tests/test_vectors.py::test_siblings_cannot_exceed_one_ceiling"),
    ("Every refusal is written down with its reason",
     "tests/test_vectors.py::test_refusals_are_recorded_with_reasons"),
    ("An audit that was changed, cut short or rewritten does not verify",
     "tests/test_audit_log.py::test_rewriting_everything_with_the_real_key_needs_a_head_you_kept"),
    ("An honest agent cannot put a made-up price in a cart",
     "tests/test_vectors.py::test_a_fabricated_price_cannot_enter_a_cart"),
    ("An honest agent cannot buy from a seller that does not exist",
     "tests/test_vectors.py::test_an_unknown_seller_is_refused"),
)

BY_CODE = {v.code: v for v in VECTORS}


def counts() -> dict[str, int]:
    """How many have each status, in the order above, zeros included."""
    found = Counter(v.status for v in VECTORS)
    return {status: found[status] for status in STATUSES}


def report() -> str:
    tally = ", ".join(f"{n} {status}" for status, n in counts().items())
    lines = ["", "Attacks on financial agents (arXiv:2604.15367, Table III), by our reading",
             "-" * 74, f"  {tally}", ""]
    for status in STATUSES:
        for v in (v for v in VECTORS if v.status == status):
            lines += [f"  {v.code}  {v.name}: {status}", _row("attack", v.attack), _row("here", v.here)]
            if v.missing:
                lines.append(_row("missing", v.missing))
            lines += [f"      test     {t}" for t in v.tests] + [""]
    lines += ["  Also tested, under our own names", ""]
    lines += [line for claim, test in OURS for line in (f"      {claim}", f"      test     {test}", "")]
    return "\n".join(lines)


def _row(label: str, words: str) -> str:
    return textwrap.fill(words, 92, initial_indent=f"      {label:<8} ",
                         subsequent_indent=" " * 15)


if __name__ == "__main__":
    print(report())
