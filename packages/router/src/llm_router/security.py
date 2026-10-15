"""Password + secret hashing and at-rest encryption primitives (§11).

- Passwords: argon2id (argon2-cffi's default type).
- High-entropy secrets (client keys, tunnel tokens, admin tokens): SHA-256 only.
- Upstream API keys: Fernet, key derived from the app secret.
"""
from __future__ import annotations

import base64
import hashlib
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from cryptography.fernet import Fernet

# argon2id with OWASP-recommended parameters (argon2-cffi defaults to Type.ID = argon2id).
_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65_536,  # 64 MiB
    parallelism=4,
    hash_len=32,
)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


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
