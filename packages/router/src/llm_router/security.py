"""Password + secret hashing and at-rest encryption primitives (§11).

- Passwords: argon2id via pwdlib (which wraps argon2-cffi, the same backend and hash format).
- High-entropy secrets (client keys, tunnel tokens, admin tokens): SHA-256 only.
- Upstream API keys: Fernet, under the **engine** secret (#247) rather than the session-signing
  secret, with the key's fingerprint recorded next to the ciphertext so a rotation can be finished
  with both keys accepted. The primitives here take a secret; `engine_keys.py` decides which one.
"""
from __future__ import annotations

import base64
import hashlib
import secrets

from cryptography.fernet import Fernet, InvalidToken
from pwdlib import PasswordHash
from pwdlib.exceptions import UnknownHashError
from pwdlib.hashers.argon2 import Argon2Hasher

# Minimum password length (#237). It lives here rather than in the admin web module so every path
# that accepts a password reads the same number: the signup form, the admin's create-user form, the
# profile password change, and the REST schemas' `min_length`. The templates render `minlength`
# from it too, so the browser cannot enforce a rule the server would not.
MIN_PASSWORD_LEN = 8


# argon2id with OWASP-recommended parameters — the same settings the previous argon2-cffi
# PasswordHasher used, so existing $argon2id$ hashes verify unchanged and need no rehash (#41).
# pwdlib[argon2] wraps argon2-cffi, so the C backend and stored-hash format are unchanged.
_hasher = PasswordHash((
    Argon2Hasher(time_cost=3, memory_cost=65_536, parallelism=4, hash_len=32),  # 64 MiB
))


def hash_password(password: str) -> str:
    return _hasher.hash(password)


# A hash that exists only to be verified (#261). argon2 is the cost a sign-in attempt pays, and
# `admin/web.py` used to skip the verify entirely when no user row matched — so `/login` answered an
# absent username 14-15x faster than a present one and became a username oracle. Verifying the
# submitted password against this decoy costs exactly what a real verify costs, which is all the
# timing channel needs to disappear. The password behind it is random, never compared against
# anything, and its value is public: the *cost* is the mechanism, not the secret.
#
# Built at import rather than per attempt: hashing a fresh decoy each time would add the hash cost
# (~2x a verify) to the very path this is meant to even out, and one 40 ms hash at startup is the
# cheaper place to pay it.
_DECOY_HASH = hash_password(secrets.token_urlsafe(32))


def verify_password(password_hash: str, password: str) -> bool:
    # pwdlib.verify takes (password, hash) — the reverse of the argon2-cffi order this helper has
    # always exposed to callers. It returns False on a mismatch and raises UnknownHashError for an
    # unrecognized hash, which we treat as "does not match".
    try:
        return _hasher.verify(password, password_hash)
    except UnknownHashError:
        # A hash this hasher cannot read can never match, so the honest answer is False — but
        # answering it without spending the argon2 work would make a row with a damaged hash
        # answer faster than a row with a real one, which is the same oracle #261 is about (#219's
        # deleted-user path deliberately replaces a hash with one this hasher accepts, so reaching
        # here already means a row was written outside the app).
        _hasher.verify(password, _DECOY_HASH)
        return False


def verify_login_password(password_hash: str | None, password: str) -> bool:
    """The sign-in form's constant-cost credential check (#261).

    A missing row — no username matched — is verified against the decoy hash, so an attempt against a
    name that is not an account costs the same argon2 work as one against an account that is. Callers
    must still refuse on their own terms: True can only happen if the submitted password happens to
    equal the random decoy password, which is not an authentication path.
    """
    return verify_password(password_hash or _DECOY_HASH, password)


def needs_rehash(password_hash: str) -> bool:
    hasher = _hasher.current_hasher
    if not hasher.identify(password_hash):
        return True  # unrecognized format: refresh it on the next successful login
    return hasher.check_needs_rehash(password_hash)


# --- high-entropy secrets -------------------------------------------------
def sha256_hex(value: str) -> str:
    """Hash for high-entropy secrets (keys/tokens). Slow hashing is unnecessary."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_token(prefix: str, nbytes: int = 32) -> str:
    """High-entropy prefixed token, base64url without padding."""
    body = base64.urlsafe_b64encode(secrets.token_bytes(nbytes)).decode("ascii").rstrip("=")
    return f"{prefix}-{body}"


# Unambiguous uppercase alphabet: no I/O/0/1 so a code shared with people is easy to read
# and retype. Invite codes are copy-pasted, so they stay pure alphanumeric (no - or _).
_INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def new_invite_code(nchars: int = 12) -> str:
    """Friendly, unguessable invite code: ``nchars`` uppercase alphanumeric (32-char alphabet,
    ~2**60 combinations at the default length)."""
    return "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(nchars))


# --- Fernet at-rest encryption (upstream API keys) ------------------------
# A stored key records which key encrypted it (#247): `lrk1:<key-id>:<token>`, where the key id
# is a short non-secret fingerprint. Rows written before that format carry no prefix and are
# read with the key derived from the secret passed in, which for the router is the legacy
# derivation from the session secret — so an upgrade needs no data rewrite.
KEY_PREFIX = "lrk1:"
KEY_ID_CHARS = 8  # 32 bits, plenty to distinguish a handful of keys and short enough to read


def fernet_key(secret: str) -> bytes:
    """Derive a stable 32-byte url-safe base64 Fernet key from a secret."""
    return base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())


def key_id(secret: str) -> str:
    """Name a key without revealing it (#247): the first bytes of its SHA-256, in hex.

    Stored next to the ciphertext so decryption can pick the right key out of the current plus
    accepted-previous set, and so an operator can see how many rows are still on an old key.
    """
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:KEY_ID_CHARS]


def wrap_key(key: str, token: str) -> str:
    """Envelope a ciphertext with the id of the key that produced it."""
    return f"{KEY_PREFIX}{key}:{token}"


def unwrap_key(stored: str) -> tuple[str | None, str]:
    """Split a stored value into (key id, ciphertext); id is None for pre-#247 rows."""
    if not stored.startswith(KEY_PREFIX):
        return None, stored
    key, _, token = stored[len(KEY_PREFIX):].partition(":")
    return key, token


def encrypt_secret(secret: str, plaintext: str) -> str:
    """Encrypt under `secret` and record its id, so the row says which key it needs."""
    return wrap_key(key_id(secret), Fernet(fernet_key(secret)).encrypt(plaintext.encode("utf-8")).decode("ascii"))


def decrypt_secret(secret: str, token: str) -> str:
    """Decrypt with `secret`; raises `InvalidToken` when the key does not match the ciphertext.

    A row with no key-id prefix is decrypted with `secret` directly — the pre-#247 path — so old
    data keeps reading. A prefixed row whose id is not `key_id(secret)` is refused rather than
    tried: guessing keys against a ciphertext buys nothing.
    """
    key, ciphertext = unwrap_key(token)
    if key is not None and key != key_id(secret):
        raise InvalidToken(f"stored value was encrypted under key {key}")
    return Fernet(fernet_key(secret)).decrypt(ciphertext.encode("ascii")).decode("utf-8")
