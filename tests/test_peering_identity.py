"""#1177 stage 1: the identity this router signs with, and what a peer's key proves.

#129 §2.1's ruling is that an instance UUID is not an identity — anyone can claim to be instance `X` —
so what this router mints is an ed25519 keypair and the UUID is whatever that key signs. These tests
hold the three consequences of that choice: the identity is minted once and survives a restart (a new
keypair would make every peer that already verified this instance look at a stranger), the private half
is at rest in #247's envelope, and it therefore appears in the key-rotation census — the same reason
#325 put the Gotify token there, namely that an operator who drops a secret the census says nobody is
reading has just broken something silently.
"""
from __future__ import annotations

import asyncio
import contextlib
from base64 import b64decode

import pytest

from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.engine_key_migration import key_usage, pending_count, reencrypt_stored_keys
from buncha_ai.engine_keys import decrypt_credential, stored_key_id
from buncha_ai.models import InstanceIdentity
from buncha_ai.peering.identity import (
    IDENTITY_SUBJECT,
    SINGLETON_ID,
    PeerIdentityError,
    challenge_message,
    ensure_instance_identity,
    generate_identity,
    key_fingerprint,
    sign_challenge,
    verify_challenge,
)
from buncha_ai.settings_runtime import is_credential


@contextlib.contextmanager
def _settings(**values):
    """Temporarily set Settings fields, restoring them after the block (the #325 precedent)."""
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


def _row() -> InstanceIdentity | None:
    async def _go() -> InstanceIdentity | None:
        async with get_session_factory()() as session:
            return await session.get(InstanceIdentity, SINGLETON_ID)

    return asyncio.run(_go())


# --------------------------------------------------------------------------- minting
def test_boot_mints_one_identity_and_a_restart_keeps_the_same_one():
    first = asyncio.run(ensure_instance_identity())
    assert first is not None
    assert len(first.instance_id) == 36, "the id is a UUID, and a peer shows it to its operator"
    again = asyncio.run(ensure_instance_identity())
    assert again is not None
    assert again.instance_id == first.instance_id
    assert again.public_key == first.public_key, (
        "a second mint would make this instance a stranger to every peer that already verified it"
    )
    assert _row() is not None and _row().id == SINGLETON_ID


def test_the_private_half_is_at_rest_in_the_engine_key_envelope():
    """Not raw bytes in a column: #247's envelope, so rotation and unreadability behave as elsewhere."""
    asyncio.run(ensure_instance_identity())
    row = _row()
    assert row is not None
    assert is_credential(row.private_key_enc), "the stored half must name the key it is encrypted under"
    seed = b64decode(decrypt_credential(row.private_key_enc, subject=IDENTITY_SUBJECT))
    assert len(seed) == 32, "an ed25519 private key is 32 raw bytes"


# --------------------------------------------------------------------------- proving
def test_a_signature_covers_the_instance_id_and_not_only_the_nonce():
    asyncio.run(ensure_instance_identity())
    row = _row()
    assert row is not None
    message = challenge_message(row.instance_id, "nonce-a")
    signature = sign_challenge(row, message)
    verify_challenge(row.public_key, message, signature)

    for other in (challenge_message(row.instance_id, "nonce-b"),
                  challenge_message("0f7a1c22-0000-0000-0000-000000000000", "nonce-a")):
        with pytest.raises(PeerIdentityError):
            verify_challenge(row.public_key, other, signature)


def test_a_key_that_does_not_parse_is_named_as_a_key_not_as_a_signature():
    """The two failures send an operator different ways, so they must not read the same."""
    with pytest.raises(PeerIdentityError, match="not an ed25519 public key"):
        verify_challenge("not-a-key", "message", "nope")


def test_the_fingerprint_is_a_short_label_derived_from_the_key():
    _, public, _ = generate_identity()
    fingerprint = key_fingerprint(public)
    assert len(fingerprint) == 23 and fingerprint.count(":") == 7
    assert key_fingerprint("not-a-key") == "unreadable"


# --------------------------------------------------------------------------- the rotation census
def test_the_identity_key_joins_the_rotation_census_and_the_drain():
    """Retiring an engine secret has to move the identity row too, or "no rows left" is a lie.

    The public half must not move: a peer that verified this instance keeps its record of that key, and
    only an *identity* rotation changes what a peer holds.
    """
    asyncio.run(ensure_instance_identity())
    original = get_settings().engine_secret
    moved = "the-new-engine-secret"
    before = _row()
    assert before is not None

    with _settings(engine_secret=moved, engine_secret_previous=[original]):
        usage = asyncio.run(key_usage())
        on_retired = [row for row in usage if not row["active"] and row["accepted"]]
        assert on_retired and on_retired[0]["rows"] == 1, (
            "the identity row has to appear on the retired key, or dropping that secret stops handshakes"
        )
        assert asyncio.run(pending_count()) == 1

        report = asyncio.run(reencrypt_stored_keys())
        assert report["rewritten"] == 1 and report["remaining"] == 0

        after = _row()
        assert after is not None
        assert after.private_key_enc != before.private_key_enc
        assert stored_key_id(after.private_key_enc) != stored_key_id(before.private_key_enc)
        assert after.public_key == before.public_key
        message = challenge_message(after.instance_id, "nonce-c")
        verify_challenge(before.public_key, message, sign_challenge(after, message))

    # Put every row back on the key the session keeps accepting. The test database outlives the module,
    # so a credential left on a key nobody restores is #247's "unreadable" sentence to whichever module
    # next signs with it — and the dial path is the first reader of the identity outside its own file.
    with _settings(engine_secret=original, engine_secret_previous=[moved]):
        asyncio.run(reencrypt_stored_keys())

