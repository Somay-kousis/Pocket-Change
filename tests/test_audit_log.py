"""The audit trail, checked by somebody who does not trust it.

The chain it used to be passed its own verification after its newest entries were
cut off, after it was emptied, and after the whole of it was rewritten. It was
also a list in memory.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import subprocess
import sys

import pytest
from hypothesis import given, settings, strategies as st
from nacl.signing import SigningKey

from pocketchange import audit_verify as av
from pocketchange.audit import AuditKey, AuditLog, AuditTampered, Decision
from pocketchange.records import MemoryRecords, SqliteRecords, put
from pocketchange.sqlite_store import Database
from tests.attacks.conftest import Gateway

KEY = AuditKey(bytes(range(32)), "pocketchange.example/audit/demo")


# --- against values other people published -------------------------------------


def test_the_tree_matches_the_published_roots():
    """Certificate Transparency's own test vectors for RFC 6962."""
    inputs = ["", "00", "10", "2021", "3031", "40414243", "5051525354555657",
              "606162636465666768696a6b6c6d6e6f"]
    roots = ["e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
             "6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d",
             "fac54203e7cc696cf0dfcb42c92a1d9dbaf70ad9e621f4bd8d98662f00e3c125",
             "aeb6bcfe274b70a14fb067a5e5578264db0fa9b51af5e0ba159158f329e06e77",
             "d37ee418976dd95753c1c73862b9398fa2a2cf9b4ff0fdfe8b30cd95209614b7",
             "4e3bbb1f7b478dcfe71fb631631519a3bca12c9aefca1612bfce4c13a86264d4",
             "76e67dadbcdf1e10e1b74ddc608abd2f98dfb16fbce75277b5232a127f2087ef",
             "ddb89be403809e325750d3d263cd78929c2942b7942a34b77e122c9594a74c8c",
             "5dc9da79a70659a9ad559cb701ded9a2ab9d823aad2f4960cfe370eff4604328"]
    leaves = [av.leaf_hash(bytes.fromhex(x)) for x in inputs]
    assert [av.root_of(leaves[:n]).hex() for n in range(9)] == roots


def test_the_signature_matches_the_published_example():
    """From the C2SP signed-note specification."""
    key = "example.com/foo+530d903a+AekyeRrm56hApGFkyQR4ZCbV54Id2LKaANYcrnKv3U2k"
    name, public = av.read_key(key)
    note = ("This is an example message.\n\n\u2014 example.com/foo Uw2QOkn8srV1yJGh2VYRlL1Tnagv1YEq"
            "6TfXppzi2ONncAlTgK7Ztg1ERYNZXsYjOBH3mFXmRKuwHjG1Yu72IneyaQM=\n")
    text, _, line = note.rpartition("\n\n")
    raw = base64.b64decode(line.split(" ")[2])
    assert av.signature_line(name, public, raw[4:]) == line
    from nacl.signing import VerifyKey
    VerifyKey(public).verify((text + "\n").encode(), raw[4:])


def test_our_own_head_is_fixed_byte_for_byte():
    """Worked out by a separate program from the same specification. If it moves,
    every head anyone has kept stops matching."""
    assert KEY.public == ("pocketchange.example/audit/demo+40b2c323+"
                          "AQOhB7/zzhC+HXDdGOdLwJln5NYwm6UNXx3chmQSVTG4")
    root = base64.b64decode("n2mMSmx40PU2ug9cVW04JUxIAyWqttCMIZ3tQpjHzT8=")
    assert KEY.sign(3, root) == (
        "pocketchange.example/audit/demo\n3\nn2mMSmx40PU2ug9cVW04JUxIAyWqttCMIZ3tQpjHzT8=\n\n"
        "\u2014 pocketchange.example/audit/demo QLLDI9np6QgOWueh7jQ+D1FDHeHbnEqvyCRGJs3+JWBM/DT8n6A4"
        "Tft8Tsr5j4W23HI/u6Ij9Hb6Dsg4kTqeF6OoeQc=\n")


def test_every_earlier_log_can_be_shown_to_be_the_start_of_every_later_one():
    leaves = [av.leaf_hash(str(n).encode()) for n in range(33)]
    for new in range(1, 34):
        for old in range(new + 1):
            proof = av.consistency(old, leaves[:new])
            roots = av.root_of(leaves[:old]), av.root_of(leaves[:new])
            assert av.check_consistency(old, new, *roots, proof)
            for at in range(len(proof)):
                wrong = [*proof[:at], b"\0" * 32, *proof[at + 1:]]
                assert not av.check_consistency(old, new, *roots, wrong)
            if 0 < old < new:
                assert not av.check_consistency(old, new, b"\0" * 32, roots[1], proof)


# --- a log of ours -------------------------------------------------------------


def line(log, n, **extra):
    return log.append(mandate_id="m", actor="agent://x", tool="pay", decision=Decision.ALLOWED,
                      reason="paid", context=f"₹{n}", amount_paise=n, detail={"n": n, **extra})


@pytest.fixture
def log():
    made = AuditLog(key=KEY)
    for n in range(7):
        line(made, n)
    return made


def check(log_lines, head, since=None, key=KEY.public):
    return av.verify_log(log_lines, head, key, since)


def test_an_honest_log_checks_out(log):
    early = log.head_note()
    line(log, 7)
    report = check(log.lines(), log.head_note(), early)
    assert (report.entries, report.head.size, report.unsigned, report.since.size) == (8, 8, 0, 7)


@given(at=st.integers(0, 6), where=st.integers(0, 5_000), bit=st.integers(0, 7))
@settings(max_examples=150, deadline=None)
def test_one_changed_bit_anywhere_is_caught(at, where, bit):
    made = AuditLog(key=KEY)
    for n in range(7):
        line(made, n)
    lines = made.lines()
    changed = bytearray(lines[at])
    changed[where % len(changed)] ^= 1 << bit
    with pytest.raises(av.Untrustworthy):
        check([*lines[:at], bytes(changed), *lines[at + 1:]], made.head_note())


@pytest.mark.parametrize("damage", [
    lambda x: x[:-1], lambda x: x[1:], lambda x: [*x[:3], *x[4:]], lambda x: [],
    lambda x: [x[1], x[0], *x[2:]], lambda x: [*x[:3], x[2], *x[3:]],
], ids=["newest_cut", "oldest_cut", "one_removed", "emptied", "two_swapped", "one_repeated"])
def test_a_log_that_is_not_what_was_signed(log, damage):
    with pytest.raises(av.Untrustworthy):
        check(damage(log.lines()), log.head_note())


def test_cutting_it_back_to_an_older_head_needs_a_head_you_kept(log):
    """Both halves are asserted, so the limit in the docs stays true."""
    old = log.head_note()
    short = log.lines()
    line(log, 7)
    kept = log.head_note()
    check(short, old)                                       # looks fine on its own
    with pytest.raises(av.Untrustworthy, match="cut back"):
        check(short, old, since=kept)


def test_rewriting_everything_with_the_real_key_needs_a_head_you_kept(log):
    kept = log.head_note()
    forged = AuditLog(key=KEY)
    for n in range(9):
        line(forged, 100 + n)
    check(forged.lines(), forged.head_note())               # looks fine on its own
    with pytest.raises(av.Untrustworthy, match="rewritten"):
        check(forged.lines(), forged.head_note(), since=kept)


def test_a_head_signed_by_somebody_else(log):
    other = AuditLog(key=AuditKey(b"\x07" * 32, KEY.origin))
    for n in range(7):
        line(other, n)
    with pytest.raises(av.Untrustworthy):
        check(log.lines(), other.head_note())


@pytest.mark.parametrize("note", ["", "\n\n", "x", "a\nb\nc\n\n\u2014 a b\n",
                                  "\u2014 pocketchange.example/audit/demo AAAA\n"])
def test_something_that_is_not_a_head(log, note):
    with pytest.raises(av.Untrustworthy):
        check(log.lines(), note)


def test_the_verifier_needs_nothing_from_the_gateway():
    """So it can be read in one sitting, and run by somebody who trusts neither."""
    code = ("import sys; sys.modules.update(dict.fromkeys(['fastapi', 'biscuit_auth', 'pydantic', "
            "'pocketchange.gateway', 'pocketchange.audit', 'pocketchange.token'])); "
            "import pocketchange.audit_verify as a; print(len(a.root_of([b'x' * 32])))")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.stdout.strip() == "32", done.stderr


# --- across a restart ----------------------------------------------------------


@pytest.fixture
def reopen(tmp_path):
    return lambda: SqliteRecords(Database(tmp_path / "gateway.db"))


def test_a_log_shorter_than_its_signed_head_stops_the_gateway(reopen):
    """The one kind of damage the chain could not see."""
    first = AuditLog(reopen(), key=KEY)
    for n in range(4):
        line(first, n)
    reopen().update("audit", "000000000003", lambda _: None)
    with pytest.raises(AuditTampered, match="missing"):
        AuditLog(reopen(), key=KEY)


def test_an_entry_written_just_before_a_crash_is_kept(reopen):
    """Stored, and the process died before the head was signed. It is ours."""
    first = AuditLog(reopen(), key=KEY)
    line(first, 0)
    head = reopen().get("audit_head", "latest")
    line(first, 1)
    put(reopen(), "audit_head", "latest", head)
    again = AuditLog(reopen(), key=KEY)
    assert len(again) == 2
    check(again.lines(), again.head_note())


def test_a_new_signing_key_is_written_into_the_log_it_signs(reopen):
    line(AuditLog(reopen(), key=KEY), 0)
    new = AuditKey(b"\x09" * 32, "pocketchange.example/audit/next")
    again = AuditLog(reopen(), key=new)
    told = again.entries()[-1]
    assert told.tool == "audit" and KEY.public in told.detail["was"] and told.detail["now"] == new.public
    check(again.lines(), again.head_note(), key=new.public)


def test_what_is_stored_cannot_be_changed_through_what_was_handed_in():
    log, detail = AuditLog(MemoryRecords(), key=KEY), {"list": [1]}
    log.append(mandate_id="m", actor="a", tool="pay", decision=Decision.ALLOWED, reason="r",
               detail=detail)
    detail["list"].append(2)
    log.verify()
    assert log.entries()[0].detail == {"list": [1]}


def test_the_end_of_it_cannot_go_missing_while_it_runs():
    """Every entry that is left still follows the one before it. Only the count says
    that there were more."""
    log = AuditLog()
    for n in range(4):
        log.append(mandate_id="m", actor="a", tool="pay", decision=Decision.ALLOWED,
                   reason=str(n))
    log.verify()
    del log._entries[-1]
    with pytest.raises(AuditTampered, match="4 entries were written and 3 are here"):
        log.verify()


# --- through the gateway -------------------------------------------------------


def test_every_receipt_carries_a_head_the_payer_can_keep():
    gw = Gateway()
    m = gw.mandate()
    kept = gw.pay(m["token"], 1_000).json()["audit_head"]
    gw.pay(m["token"], 2_000, {"x": 1})
    key = gw.agent.get("/status").json()["audit_key"]
    head = gw.agent.get("/audit/checkpoint")
    assert head.headers["content-type"].startswith("text/plain")
    lines = gw.operator.get("/audit/lines").content.splitlines()
    report = av.verify_log(lines, head.text, key, since=kept)
    assert report.since.size < report.head.size == len(lines)


def test_lines_are_handed_out_exactly_as_hashed_and_only_to_the_operator():
    gw = Gateway()
    gw.mandate(purpose="₹ and \u2028 and \"quotes\"")
    assert gw.agent.get("/audit/lines").status_code == 401
    got = gw.operator.get("/audit/lines").content.split(b"\n")[:-1]
    assert got == gw.state.audit.lines()
    assert json.loads(got[0])["context"] == "₹ and \u2028 and \"quotes\""
    assert got[1:] == gw.operator.get("/audit/lines?start=1").content.split(b"\n")[:-1]
    assert len(got) == 2, "the refusal above is an entry too"


def test_the_audit_key_is_not_the_root_key():
    gw = Gateway()
    _, public = av.read_key(gw.state.audit.key.public)
    assert public != bytes(gw.state.root_public_key.to_bytes())
    assert SigningKey(bytes(range(32))).verify_key.encode() == av.read_key(KEY.public)[1]
    assert hashlib.sha256(b"").hexdigest() == av.Tree().root.hex()


def test_looking_while_an_entry_is_being_written_is_not_an_alarm():
    """The entry went into the list and then into the tree. Whoever checked in
    between was told that the log had been tampered with."""
    log = AuditLog(key=KEY)
    found, real = [], log._tree.add

    def and_somebody_looks(leaf):
        def look():
            try:
                log.verify()
            except AuditTampered as exc:
                found.append(str(exc))
        looking = threading.Thread(target=look)
        looking.start()
        looking.join(0.3)                        # it waits for us now. It used not to
        real(leaf)
        found.append(looking)

    log._tree.add = and_somebody_looks
    log.append(mandate_id="m", actor="a", tool="pay", decision=Decision.ALLOWED, reason="paid")
    (looking,) = found
    looking.join(2)
    assert found == [looking] and not looking.is_alive()
