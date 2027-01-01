"""The docs say what the code does. Where that can be checked, it is checked here."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from biscuit_auth import Algorithm, BlockBuilder, KeyPair, PrivateKey

from pocketchange import holder, identity, policy, token

ROOT = Path(__file__).resolve().parent.parent
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")),
         *(p for p in (ROOT / "SECURITY.md", ROOT / "CONTRIBUTING.md") if p.exists())]


def words(page: Path) -> str:
    return page.read_text()


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_test_it_names_exists(page):
    for path, name in re.findall(r"`(tests/[\w/]+\.py)::(\w+)`", words(page)):
        source = ROOT / path
        assert source.exists() and f"def {name}(" in source.read_text(), f"{path}::{name}"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_file_it_links_to_exists(page):
    for target in re.findall(r"\]\((?!https?:|#|mailto:)([^)#]+)", words(page)):
        assert (page.parent / target).exists(), target


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_file_it_names_exists(page):
    for named in re.findall(r"`((?:pocketchange|agent|eval|merchant|scripts|deploy|frontend|docs)"
                            r"/[\w./-]+\.\w+)`", words(page)):
        assert (ROOT / named).exists(), named


def _key(first: int) -> KeyPair:
    raw = bytes((first + n) % 256 for n in range(32))
    return KeyPair.from_private_key(PrivateKey.from_bytes(raw, Algorithm.Ed25519))


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2027, 1, 1, hour, minute, tzinfo=timezone.utc)


def test_the_blocks_it_shows_are_the_ones_we_write():
    page = words(ROOT / "docs" / "token-format.md")
    shown = re.search(r"proven\(2, hex:([0-9a-f]{64})\)", page).group(1)
    mine, root = _key(1), identity.web("pocketchange.dev", "principal", keypair=KeyPair())

    first = token.mint(root, budget_paise=500_000, expires=_at(18), tools=policy.MANDATE_TOOLS,
                       payees=("Apex Traders", "northgate"), purpose="printer paper for March",
                       approve_above_paise=100_000)
    assert first.block_source(0).strip() in page

    branch = token.attenuate(first, to="aip:web:pocketchange.dev/broker", context="one each",
                             grant=policy.Grant(("delegate", "pay"), 200_000,
                                                holder=holder.public(mine)))
    leaf = token.attenuate(
        branch, to="aip:web:pocketchange.dev/payer/apex", context="the part for apex", signer=mine,
        grant=policy.Grant(("pay",), 60_000, payees=("apex traders",), expires=_at(17),
                           holder=bytes.fromhex(shown)))
    assert leaf.block_source(2).strip() in page

    asked = {"amount_paise": 5000, "cart": {"b": 1, "a": [1, "₹"]}, "context": "x", "€": True}
    last = first.append(BlockBuilder(policy.REQUEST, {
        "digest": holder.digest("pay", asked), "signed_at": _at(16, 30), "once": bytes(range(16))}))
    assert last.block_source(1).strip() in page


def test_there_are_no_long_dashes_in_our_own_words():
    """The one in an audit head is part of the format."""
    for page in PAGES[1:]:
        for line in words(page).splitlines():
            assert "\u2014" not in line or line.startswith("\u2014 pocketchange"), (page.name, line)
