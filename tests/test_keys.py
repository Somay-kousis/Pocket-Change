"""The root key: where it lives, and what happens when it changes or breaks.

Every live mandate hangs off this key, so losing it quietly is the same as
cancelling all of them quietly.
"""

from __future__ import annotations

import os
import stat
from datetime import datetime, timedelta, timezone

import pytest
from biscuit_auth import KeyPair
from fastapi.testclient import TestClient

from pocketchange import running
from pocketchange import gateway, identity, keys, token
from tests._operator import OPERATOR_HEADERS

LATER = datetime.now(timezone.utc) + timedelta(hours=1)


def raw(pair: KeyPair) -> bytes:
    return bytes(pair.private_key.to_bytes())


def minted_by(ring: keys.KeyRing) -> str:
    me = identity.web("pocketchange.dev", "principal", keypair=ring.signing)
    return token.serialize(token.mint(me, budget_paise=1_000, expires=LATER, key_id=ring.key_id))


# --- on disk -------------------------------------------------------------------


def test_the_key_is_kept(tmp_path):
    first, second = keys.load_or_create(tmp_path), keys.load_or_create(tmp_path)
    assert raw(first.signing) == raw(second.signing) and first.key_id == second.key_id


def test_the_file_is_private_from_the_first_byte(tmp_path, monkeypatch):
    """It was written with default permissions and then tightened. In between,
    anyone on the machine could read it."""
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)      # nothing may rely on a second step
    old = os.umask(0)
    try:
        keys.load_or_create(tmp_path)
        keys.rotate(tmp_path)
    finally:
        os.umask(old)
    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in tmp_path.iterdir()}
    assert modes and all(mode == 0o600 for mode in modes.values()), modes


@pytest.mark.parametrize("content", [b"", b"short", b"x" * 31, b"x" * 64],
                         ids=["empty", "cut_short", "one_byte_missing", "too_long"])
def test_a_damaged_key_stops_the_gateway_and_is_left_alone(tmp_path, content):
    """A damaged file used to count as a missing one. A new key took its place and
    every mandate anyone had signed stopped verifying, with nothing to say why."""
    path = tmp_path / keys.ROOT_KEY_FILE
    path.write_bytes(content)
    with pytest.raises(keys.DamagedKey) as caught:
        keys.load_or_create(tmp_path)
    assert str(path) in str(caught.value)
    assert path.read_bytes() == content


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o660], ids=oct)
def test_a_key_other_people_on_the_machine_can_read_is_not_used(tmp_path, mode):
    """Whoever has read it can sign mandates. Restored from a backup or copied by hand,
    a file gets the permissions of everything else."""
    keys.load_or_create(tmp_path)
    path = tmp_path / keys.ROOT_KEY_FILE
    path.chmod(mode)
    with pytest.raises(keys.DamagedKey, match="chmod 600"):
        keys.load_or_create(tmp_path)
    path.chmod(0o600)
    assert keys.load_or_create(tmp_path)


def test_two_gateways_starting_together_agree_on_one_key(tmp_path):
    import threading

    gate, found = threading.Barrier(8), []

    def start():
        gate.wait()
        found.append(raw(keys.load_or_create(tmp_path).signing))

    threads = [threading.Thread(target=start) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(found)) == 1 and len(found) == 8


def test_an_interrupted_write_leaves_no_half_key(tmp_path, monkeypatch):
    def fails(*_):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", fails)
    with pytest.raises(OSError):
        keys.load_or_create(tmp_path)
    assert list(tmp_path.iterdir()) == []


# --- rotation ------------------------------------------------------------------


def test_tokens_signed_before_a_rotation_still_work_after_it(tmp_path):
    """keys.py said so from the start. The gateway only ever loaded the newest
    key, so rotating was an outage."""
    old = minted_by(keys.load_or_create(tmp_path))
    ring = keys.rotate(tmp_path)
    new = minted_by(ring)
    for raw_token in (old, new):
        assert token.deserialize(raw_token, ring.verify_with)
    assert keys.load_or_create(tmp_path).key_id == ring.key_id


def test_a_second_rotation_ends_the_first_key(tmp_path):
    first = minted_by(keys.load_or_create(tmp_path))
    keys.rotate(tmp_path)
    ring = keys.rotate(tmp_path)
    with pytest.raises(token.Forged):
        token.deserialize(first, ring.verify_with)


def test_a_disclosed_key_can_be_dropped_at_once(tmp_path):
    """Overlap is for planned rotations. When the key has leaked, the old one
    must stop working now, along with everything signed by whoever has it."""
    stolen = minted_by(keys.load_or_create(tmp_path))
    ring = keys.rotate(tmp_path, drop_old=True)
    with pytest.raises(token.Forged):
        token.deserialize(stolen, ring.verify_with)
    assert keys.load_or_create(tmp_path).retired == {}


def test_a_key_id_nobody_has_is_a_forgery_not_a_crash(tmp_path):
    ring = keys.load_or_create(tmp_path)
    stranger = minted_by(keys.KeyRing(KeyPair()))
    with pytest.raises(token.Forged):
        token.deserialize(stranger, ring.verify_with)


def test_naming_our_key_id_does_not_make_a_token_ours(tmp_path):
    ring = keys.load_or_create(tmp_path)
    me = identity.web("pocketchange.dev", "principal", keypair=KeyPair())
    forged = token.mint(me, budget_paise=1_000, expires=LATER, key_id=ring.key_id)
    with pytest.raises(token.Forged):
        token.deserialize(token.serialize(forged), ring.verify_with)


def test_a_token_without_a_key_id_is_checked_against_the_current_key(tmp_path):
    """What the gateway minted before keys had ids."""
    ring = keys.load_or_create(tmp_path)
    me = identity.web("pocketchange.dev", "principal", keypair=ring.signing)
    plain = token.serialize(token.mint(me, budget_paise=1_000, expires=LATER))
    assert token.deserialize(plain, ring.verify_with)


def test_rotation_through_the_gateway(tmp_path, monkeypatch):
    monkeypatch.delenv("POCKETCHANGE_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setenv("POCKETCHANGE_KEY_DIR", str(tmp_path / "keys"))
    monkeypatch.setenv("POCKETCHANGE_STORE", f"sqlite:{tmp_path / 'gateway.db'}")
    running.state = running.State()
    client = TestClient(gateway.app, headers=OPERATOR_HEADERS)
    m = client.post("/mandates", json={"budget_paise": 10_000, "purpose": "paper"}).json()

    keys.rotate(tmp_path / "keys")
    running.state = running.State()                       # the restart after a rotation
    r = client.post("/pay", headers={"X-AIP-Token": m["token"]},
                    json={"amount_paise": 1_000, "cart": {"a": 1}, "context": "paper"})
    assert r.status_code == 200, r.text


# --- a key that is not on this disk --------------------------------------------


def test_a_key_from_the_environment(monkeypatch, tmp_path):
    """For a container: the disk is new every time, and a new key on every start
    cancels every mandate on every start."""
    pair = KeyPair()
    monkeypatch.setenv("POCKETCHANGE_ROOT_KEY", raw(pair).hex())
    monkeypatch.delenv("POCKETCHANGE_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setenv("POCKETCHANGE_KEY_DIR", str(tmp_path))
    assert raw(keys.from_env().signing) == raw(pair)
    assert list(tmp_path.iterdir()) == [], "a key that was handed in is never written down"


@pytest.mark.parametrize("value", ["zz", "abcd", "00" * 31])
def test_a_key_that_cannot_be_read_from_the_environment(monkeypatch, value):
    monkeypatch.setenv("POCKETCHANGE_ROOT_KEY", value)
    with pytest.raises(keys.DamagedKey) as caught:
        keys.from_env()
    assert value not in str(caught.value), "it may be most of a real key"


def test_a_retired_key_is_not_accepted_for_ever(tmp_path, monkeypatch):
    """The overlap covers tokens that already exist. Left open, a key retired
    last year could still sign a mandate today."""
    old = keys.load_or_create(tmp_path)
    ring = keys.rotate(tmp_path)
    (public, until), = ring.retired.values()
    assert until <= datetime.now(timezone.utc) + keys.MAX_MANDATE_LIFETIME
    over = keys.KeyRing(ring.signing, {old.key_id: (public, datetime.now(timezone.utc))})
    with pytest.raises(token.Forged):
        token.deserialize(minted_by(old), over.verify_with)


def test_a_retired_private_key_is_not_kept(tmp_path):
    old = raw(keys.load_or_create(tmp_path).signing)
    keys.rotate(tmp_path)
    for path in tmp_path.iterdir():
        assert old not in path.read_bytes() and old.hex().encode() not in path.read_bytes()


def test_the_key_id_is_a_hint_and_not_a_way_in(tmp_path):
    """It sits outside the signature. Changing it must not leave a second
    spelling of the same token that still works."""
    import base64

    ring = keys.load_or_create(tmp_path)
    good = minted_by(ring)
    blob = base64.urlsafe_b64decode(good + "=" * (-len(good) % 4))
    accepted = []
    for at in range(12):                                    # the envelope, where the id is
        for bit in range(8):
            changed = bytearray(blob)
            changed[at] ^= 1 << bit
            text = base64.urlsafe_b64encode(bytes(changed)).decode()
            try:
                token.deserialize(text, ring.verify_with)
                accepted.append((at, bit))
            except token.Forged:
                pass
    assert accepted == []
