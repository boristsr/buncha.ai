"""This router's own identity, and how another router's gets proved (#1177 stage 1).

#129 §2.1's ruling is that an instance **UUID is not an identity**: anything can claim to be instance
`X`, so a claim that is never proved makes "one physical box is one peer" unenforceable and lets a
second handle shadow the first. Identity here is therefore an ed25519 keypair whose private half only
this instance holds, and the UUID is whatever that key signed — a peer is the key, and the UUID is a
label the key vouches for.

The keypair is minted once at boot and kept in `instanceidentity`, one row, always, beside the other
singleton rows this database carries. The private half is stored in #247's envelope
(`engine_keys.encrypt_credential`), which is the same encryption every other stored credential uses:
that is not decoration, it is what makes the rotation census in `engine_key_migration.py` a true
statement about *all* the secrets this router holds rather than a census with one row quietly left out
(#325's argument, applied to a new kind of credential).

Revoking an identity means rotating the key. The peer's side keeps the public key it verified, so a
rotation only becomes visible when that peer handshakes again — which is why the rotate action is a
peering action rather than a settings toggle, and why nothing here deletes a key on its own.

Two functions do the cryptographic work, and neither decides policy: :func:`sign_challenge` proves this
instance is what its row says, and :func:`verify_challenge` decides whether a peer's answer matches the
key that peer published. A mismatch is a `PeerIdentityError` naming which half failed, because "the
signature is wrong" and "that is not a public key" need different things from the operator.
"""
from __future__ import annotations

from base64 import b64decode, b64encode
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from sqlmodel.ext.asyncio.session import AsyncSession

from ..db import get_session_factory
from ..engine_keys import decrypt_credential, encrypt_credential
from ..logging_config import get_logger
from ..models import InstanceIdentity, utcnow

log = get_logger("peering")

# The row's primary key: this table has exactly one row, always (`SessionEpoch` is the precedent).
SINGLETON_ID = 1

# What a signature covers, spelled out. The version is inside the message rather than in a header so
# a peer that speaks an older shape cannot be read as having proved something under the newer one.
CHALLENGE_PREFIX = "buncha-ai/peer-challenge/1"

# The same key proves a *read*, not only a handshake (#1190): a peer pulls its catalog every health
# cycle, and the credential for that has to outlive the peering code, which expires after a week.
# The path is inside the message so one signature cannot be replayed against a different door.
CATALOG_PREFIX = "buncha-ai/peer-catalog/1"

# How far a catalog request's timestamp may be from this router's clock. It is a replay bound, not a
# clock-accuracy requirement: the door answers a model list, so the most a captured request buys an
# outsider is this window of a list the verified peer was entitled to see anyway.
CATALOG_SKEW = timedelta(seconds=120)

# Naming the credential, so a dropped engine secret produces #247's sentence about *this* value rather
# than a message about a server that has no engine key.
IDENTITY_SUBJECT = "this router's peering identity key"


class PeerIdentityError(Exception):
    """A peer's identity could not be verified, naming which half failed.

    Carried as a distinct condition because the two causes send an operator in different directions:
    a key that does not parse means the peer published something this router cannot read (a version
    skew, or a hand-edited row), while a signature mismatch means the peer does not hold the private
    half it claims — a failed handshake, not a broken install.
    """


def generate_identity() -> tuple[str, str, str]:
    """A fresh identity: ``(instance UUID, public key base64, private key in #247's envelope)``.

    Raw key bytes rather than PEM: ed25519 raw halves are 32 bytes each, so the stored private half is
    one short base64 string, and a peer needs no ASN.1 parser to read the public one.
    """
    private = Ed25519PrivateKey.generate()
    public = b64encode(private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")
    seed = b64encode(private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())).decode("ascii")
    return str(uuid4()), public, encrypt_credential(seed)


def challenge_message(instance_id: str, nonce: str) -> str:
    """The exact string a challenge response must sign.

    The instance id is inside the signed bytes, not beside them: a signature over a bare nonce proves
    possession of a key but not which instance that key belongs to, and a peer could replay an
    answer it watched another give.
    """
    return f"{CHALLENGE_PREFIX}|{instance_id}|{nonce}"


def catalog_request_message(instance_id: str, timestamp: str) -> str:
    """The exact string a peer signs to ask for this router's local catalog (#1190).

    A timestamp rather than a nonce, because this is a **poll**: the health cycle asks every
    `health_check_interval_s` and there is no round trip to hand a nonce out in. What the window costs
    an attacker is stated at :data:`CATALOG_SKEW` — a captured request reads a model list the peer it
    came from was already entitled to read. The instance id is inside the message for the same reason
    it is in the challenge's: a signature must say *which box* it speaks for.
    """
    return f"{CATALOG_PREFIX}|{instance_id}|{timestamp}"


def sign_challenge(identity: InstanceIdentity, message: str) -> str:
    """Sign ``message`` with this instance's private key; base64.

    Raises ``CredentialUnreadable`` when the stored half names an engine key this process no longer
    accepts — #247's named condition, whose remedy sentence is already about re-entering or restoring
    a secret, which is the whole answer here.
    """
    seed = b64decode(decrypt_credential(identity.private_key_enc, subject=IDENTITY_SUBJECT))
    return b64encode(Ed25519PrivateKey.from_private_bytes(seed).sign(message.encode("utf-8"))).decode("ascii")


def decode_public_key(public_key_b64: str) -> Ed25519PublicKey:
    """The peer's published key, or ``PeerIdentityError`` naming that it is not one."""
    try:
        return Ed25519PublicKey.from_public_bytes(b64decode(public_key_b64, validate=True))
    except (ValueError, InvalidSignature) as exc:
        raise PeerIdentityError(
            "that peer's published key is not an ed25519 public key this router can read"
        ) from exc


def verify_challenge(public_key_b64: str, message: str, signature_b64: str) -> None:
    """Raise unless ``signature_b64`` is that key's signature over ``message``.

    Returns ``None`` rather than a bool: every caller's next act is the refusal, and a boolean would
    make each of them invent its own sentence for the two different failures this can see.
    """
    public = decode_public_key(public_key_b64)
    try:
        public.verify(b64decode(signature_b64, validate=True), message.encode("utf-8"))
    except (InvalidSignature, ValueError) as exc:
        raise PeerIdentityError(
            "the signature does not match the key this peer published, so its instance id is a claim "
            "rather than a proof"
        ) from exc


def key_fingerprint(public_key_b64: str) -> str:
    """A short, public label for a key: the first eight bytes of its SHA-256, colon-separated.

    Operators compare fingerprints on two screens to confirm both sides stored the same peer. It is
    derived, not stored, so it cannot drift from the key it describes.
    """
    try:
        raw = b64decode(public_key_b64, validate=True)
    except ValueError:
        return "unreadable"
    digest = sha256(raw).digest()[:8]
    return ":".join(f"{byte:02x}" for byte in digest)


async def ensure_instance_identity() -> InstanceIdentity | None:
    """Mint the identity row on first boot and return it; idempotent.

    Boot rather than first use: a peer invite needs this instance's identity in its answer, and
    minting lazily inside a handshake would mean the first peering of a fresh install carries an
    identity created mid-request, with nothing in the log saying when the box became itself.

    Returns ``None`` only when the row cannot be read back, which is a database failure rather than a
    peering one and is logged rather than raised: a router that cannot mint one row still serves
    inference, and the invite route reports the missing identity in words.
    """
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(InstanceIdentity, SINGLETON_ID)
        if row is not None:
            return row
        instance_id, public_key, private_key_enc = generate_identity()
        row = InstanceIdentity(
            id=SINGLETON_ID,
            instance_id=instance_id,
            public_key=public_key,
            private_key_enc=private_key_enc,
            created_at=utcnow(),
        )
        session.add(row)
        await session.commit()
        log.info("instance_identity_minted", instance_id=instance_id,
                 fingerprint=key_fingerprint(public_key))
        return row


async def load_identity(db: AsyncSession) -> InstanceIdentity | None:
    """The identity row on the caller's session, or ``None`` before anything has minted one.

    Reads without creating: a request must not mint an identity as a side effect of looking, and the
    boot pass above is the only writer of the first row.
    """
    return await db.get(InstanceIdentity, SINGLETON_ID)
