"""Password + secret hashing and at-rest encryption primitives (§11).

- Passwords: argon2id via pwdlib (which wraps argon2-cffi, the same backend and hash format).
- High-entropy secrets (client keys, tunnel tokens, admin tokens): SHA-256 only.
- Upstream API keys: Fernet, key derived from the app secret.
"""
from __future__ import annotations

import base64
import hashlib
import secrets

from cryptography.fernet import Fernet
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


def verify_password(password_hash: str, password: str) -> bool:
    # pwdlib.verify takes (password, hash) — the reverse of the argon2-cffi order this helper has
    # always exposed to callers. It returns False on a mismatch and raises UnknownHashError for an
    # unrecognized hash, which we treat as "does not match".
    try:
        return _hasher.verify(password, password_hash)
    except UnknownHashError:
        return False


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
def _fernet_key(secret: str) -> bytes:
    # Derive a stable 32-byte url-safe base64 key from the app secret.
    return base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())


def encrypt_secret(secret: str, plaintext: str) -> str:
    return Fernet(_fernet_key(secret)).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(secret: str, token: str) -> str:
    return Fernet(_fernet_key(secret)).decrypt(token.encode("ascii")).decode("utf-8")
