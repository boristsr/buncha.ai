"""Client keys and admin API tokens: generation + hashing (§11).

Client key format: ``sk-lr-<43 base64url chars>``.
Admin API token format: ``lr-admin-<43 base64url chars>``.
Both are high-entropy, shown once, and stored only as SHA-256 hashes.
"""
from __future__ import annotations

from ..security import new_token, sha256_hex


def generate_client_key() -> str:
    return new_token("sk-lr", nbytes=32)  # sk-lr-<43 chars>


def generate_admin_token() -> str:
    return new_token("lr-admin", nbytes=32)


def generate_tunnel_token() -> str:
    return new_token("tun", nbytes=32)


def hash_token(raw: str) -> str:
    return sha256_hex(raw)


def key_prefix(raw: str) -> str:
    """Display prefix: scheme + first 8 body chars (never the full secret)."""
    scheme, _, body = raw.partition("-")
    # For sk-lr-... / lr-admin-... / tun-... keep the scheme and a short head.
    if scheme in ("sk", "lr", "tun") and body:
        inner = body.split("-", 1)
        head = (inner[1] if len(inner) == 2 else inner[0])[:8]
        prefix_body = f"{inner[0]}-{head}" if len(inner) == 2 else head
        return f"{scheme}-{prefix_body}"
    return raw[:12]
