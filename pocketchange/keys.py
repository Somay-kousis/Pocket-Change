"""Where the root signing key lives, and how it is replaced.

Every mandate is signed by this key, so the two ways of losing it quietly are
the two things this module is careful about.

  A restart. A key made at startup cancels every outstanding mandate when the
  process does. It is kept on disk, or handed in from a secret store.

  A damaged file. It used to be treated as a missing one: a new key was written
  over it, and every mandate anyone had signed stopped verifying with no event
  anywhere saying why. Now it stops the gateway and is left where it is.

The key is stored unencrypted, and that is a compromise stated plainly rather
than hidden: in a real deployment it belongs in a KMS or an HSM, and the
principal would sign with hardware-backed keys.

Rotation works the way AIP §3.7 describes, with overlapping validity. The new
key signs, and the old one keeps verifying until the last token it signed has
expired. Tokens carry the id of their key, so which one to check is never a
guess. When the key has leaked the overlap is the wrong thing to want, and
`rotate(drop_old=True)` ends the old key at once.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from biscuit_auth import Algorithm, KeyPair, PrivateKey, PublicKey

from .idempotency import MAX_MANDATE_LIFETIME

ROOT_KEY_FILE = "root.key"
RETIRED_FILE = "root.retired.json"
AUDIT_KEY_FILE = "audit.key"
KEY_BYTES = 32


class DamagedKey(Exception):
    """There is a key here and it cannot be read. Nothing was changed."""


@dataclass(frozen=True)
class KeyRing:
    """The key that signs, and the one before it while its tokens live."""

    signing: KeyPair
    # key id -> (public key, when it stops being accepted). Only the public half
    # is kept: a retired key has nothing left to sign.
    retired: dict[int, tuple[PublicKey, datetime]] = field(default_factory=dict)
    kept: bool = True               # False: it dies with the process, and so does every mandate

    @property
    def key_id(self) -> int:
        return key_id_of(self.signing.public_key)

    def verify_with(self, key_id: int | None) -> PublicKey:
        """Which public key a token should be checked against.

        Handed to Biscuit as the root. The id is a hint that sits outside the
        signature, so it is only ever used to pick, and an id that names no key
        of ours raises. Falling back to the current key there would accept a
        token somebody had altered. None is what tokens from before key ids say.
        """
        if key_id is None or key_id == self.key_id:
            return self.signing.public_key
        public, until = self.retired[key_id]
        if datetime.now(timezone.utc) >= until:
            raise KeyError(key_id)
        return public


def key_id_of(public: PublicKey) -> int:
    """Read from the key itself, so there is no counter to keep or to lose."""
    return int.from_bytes(hashlib.sha256(bytes(public.to_bytes())).digest()[:4], "big")


def _folder(directory: Path | None) -> Path:
    """Where keys are kept. Not where the command happened to be typed: started
    from another folder, the gateway used to make itself a new root key there."""
    named = os.getenv("POCKETCHANGE_KEY_DIR", "").strip()
    if directory or named:
        return directory or Path(named).expanduser()
    checkout = Path(__file__).resolve().parent.parent
    if (checkout / "pyproject.toml").exists():
        return checkout / ".keys"
    return Path.home() / ".pocketchange"


def _checked(raw: bytes, where: str) -> bytes:
    if len(raw) != KEY_BYTES or len(set(raw)) < 8:
        what = (f"holds {len(raw)} bytes and a key is {KEY_BYTES}" if len(raw) != KEY_BYTES
                else "is not random, so anyone could guess it")
        raise DamagedKey(
            f"{where} {what}. It was not touched. Restore it from a backup. Or move it "
            "away to start with a new key, which cancels every mandate signed so far.")
    return raw


def _from_hex(text: str, where: str) -> bytes:
    try:
        return bytes.fromhex(text)
    except ValueError:
        raise DamagedKey(f"{where} is not hexadecimal") from None


def _pair(raw: bytes) -> KeyPair:
    # `PrivateKey.from_bytes` needs the algorithm named explicitly - the raw 32
    # bytes do not say which curve they belong to.
    return KeyPair.from_private_key(PrivateKey.from_bytes(raw, Algorithm.Ed25519))


def _write_private(path: Path, content: bytes, *, replace: bool) -> None:
    """Put a file in place whole, readable by its owner only.

    Created with its final permissions: written first and tightened afterwards,
    it was readable by anyone in between. Without `replace`, an existing file
    wins, so two gateways starting together end up with the same key.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}")
    handle = os.open(draft, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        try:
            os.write(handle, content)
            os.fsync(handle)
        finally:
            os.close(handle)
        if replace:
            os.replace(draft, path)
        else:
            os.link(draft, path)
    finally:
        draft.unlink(missing_ok=True)


def _kept_seed(path: Path) -> bytes:
    """The 32 secret bytes in this file, made on first use and checked every time."""
    if not path.exists():
        try:
            _write_private(path, os.urandom(KEY_BYTES), replace=False)
        except FileExistsError:
            pass                                 # another gateway was first; use theirs
    raw = path.read_bytes()
    if path.stat().st_mode & 0o077:
        raise DamagedKey(f"{path} can be read by other users of this machine. If nobody "
                         f"has, run: chmod 600 {path}. If a secret store put it there, hand "
                         "it over in POCKETCHANGE_ROOT_KEY or POCKETCHANGE_AUDIT_KEY instead")
    return _checked(raw, str(path))


def load_or_create(directory: Path | None = None) -> KeyRing:
    """The root key, created on first use and reused thereafter."""
    path = _folder(directory) / ROOT_KEY_FILE
    return KeyRing(_pair(_kept_seed(path)), _read_retired(path.parent))


def audit_seed() -> bytes:
    """The secret that signs the audit head. Kept beside the root key, never the
    same one. POCKETCHANGE_AUDIT_KEY takes it from a secret store."""
    handed_in = os.getenv("POCKETCHANGE_AUDIT_KEY", "").strip()
    if handed_in:
        return _checked(_from_hex(handed_in, "POCKETCHANGE_AUDIT_KEY"), "POCKETCHANGE_AUDIT_KEY")
    if os.getenv("POCKETCHANGE_EPHEMERAL_KEYS") == "1":
        return os.urandom(KEY_BYTES)
    return _kept_seed(_folder(None) / AUDIT_KEY_FILE)


def _read_retired(folder: Path) -> dict[int, tuple[PublicKey, datetime]]:
    path = folder / RETIRED_FILE
    if not path.exists():
        return {}
    try:
        row = json.loads(path.read_text())
        public = PublicKey.from_bytes(bytes.fromhex(row["public"]), Algorithm.Ed25519)
        until = datetime.fromisoformat(row["until"])
    except (ValueError, KeyError, TypeError) as exc:
        raise DamagedKey(f"{path} cannot be read: {type(exc).__name__}") from exc
    return {key_id_of(public): (public, until)} if datetime.now(timezone.utc) < until else {}


def rotate(directory: Path | None = None, *, drop_old: bool = False) -> KeyRing:
    """Start signing with a new key.

    Tokens signed by the old one keep verifying until the longest-lived of them
    has expired. That is what makes rotation something you can do on a Tuesday.
    `drop_old` ends them immediately, which is what you want on the day the key
    leaks: whoever has it can sign mandates, and an overlap would honour them.
    """
    folder = _folder(directory)
    old = load_or_create(folder)
    retired = folder / RETIRED_FILE
    if drop_old:
        retired.unlink(missing_ok=True)
    else:
        # The old key is written down as retired before the new one is in place.
        # Interrupted between the two, the old key is still the one that signs.
        until = datetime.now(timezone.utc) + MAX_MANDATE_LIFETIME
        _write_private(retired, json.dumps({
            "public": bytes(old.signing.public_key.to_bytes()).hex(),
            "until": until.isoformat()}).encode(), replace=True)
    _write_private(folder / ROOT_KEY_FILE, bytes(KeyPair().private_key.to_bytes()), replace=True)
    return load_or_create(folder)


def from_env() -> KeyRing:
    """The ring this gateway runs on.

        POCKETCHANGE_ROOT_KEY         64 hex characters, from a secret store
        POCKETCHANGE_EPHEMERAL_KEYS   1 for a key that dies with the process
        POCKETCHANGE_KEY_DIR          where to keep it otherwise (.keys)
    """
    handed_in = os.getenv("POCKETCHANGE_ROOT_KEY", "").strip()
    if handed_in:
        where = "POCKETCHANGE_ROOT_KEY"
        return KeyRing(_pair(_checked(_from_hex(handed_in, where), where)))
    if os.getenv("POCKETCHANGE_EPHEMERAL_KEYS") == "1":
        return KeyRing(KeyPair(), kept=False)
    return load_or_create()
