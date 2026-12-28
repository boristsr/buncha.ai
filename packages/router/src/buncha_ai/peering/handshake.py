"""The handshake: how two routers prove each other, and what lands in the peer row (#1177 stage 1).

Part 1 minted the identity and opened the registry. This is the exchange that makes a registry row mean
something: a peer becomes `active` only when its router has answered a challenge with the private half of
the key it published, and #129 §2.1's rule — a bare instance UUID is a claim, not an identity — is what
that answer exists to convert.

**Two roles, one row.** Each router holds its own row about the relationship. A router that invited the
other holds the code the other dials in with (`peering_code_hash`, checked here); a router that was
invited holds the code the other minted for it (`remote_code_enc`, used outbound). Either side may start
the exchange, and both do the same three things: present a code, get a nonce, sign it.

**The exchange.** `POST /peering/v1/challenge` with a peering code returns this router's nonce, its
instance id and its public key, and moves the peer to `pending`. `POST /peering/v1/handshake` then
carries the peer's instance id, its public key, that nonce and a signature over
`buncha-ai/peer-challenge/1|<their instance id>|<our nonce>`. Verifying it against the key *they*
published records what they proved; the response carries our own signature over the same nonce, so they
verify us in the same round trip. Each side trusts on first use and an operator confirms the
fingerprints on the two screens — which is why the fingerprint is on both halves of the answer.

**Why the nonce lives in the row.** #1176's point is that a request may be answered by any worker. A
nonce kept in one worker's memory is a refusal for a peer whose challenge was issued by another worker, so
the anchor is stored and spent, not remembered.

**No throttle here, and why.** The code is 24 random bytes and the nonce 32, so guessing one is not a
budget a caller can spend; and the work a request costs is a hash comparison and one ed25519 verify, both
microseconds, with no key derivation and no engine call. The surfaces that do need a guard (#244, #290) are
the ones where a wrong answer is cheap to try and the work behind it is argon2.

Neither half routes inference, and neither used to hold a catalog: verification is now what opens the
pseudo-server the peer's models land in (`peering/catalog.py`), so an `active` peer has a namespace and
a row to route through. Nothing reaches it until its operator pastes a client key that peer's router
accepts, and a request has to name the peer's prefix (#1177 §4, #1186's ruling).
"""
from __future__ import annotations

from datetime import timedelta

import httpx
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.tokens import hash_token
from ..config import get_settings
from ..engine_keys import CredentialUnreadable, decrypt_credential, encrypt_credential
from ..logging_config import get_logger
from ..models import InstanceIdentity, Peer, PeerState, utcnow
from ..proxy.ssrf import validate_engine_url
from ..security import new_token
from .catalog import PeerCatalogConflict, ensure_peer_server
from .identity import (
    PeerIdentityError,
    challenge_message,
    key_fingerprint,
    load_identity,
    sign_challenge,
    verify_challenge,
)

log = get_logger("peering")

# The public door a peer's router dials. Not under `/admin/api/v1`: this is machine-to-machine, the
# credential is the peering code rather than a bearer token, and putting it on the admin surface would
# mean an agent's token could complete a handshake as whoever holds it (#822's objection in another form).
PEERING_PREFIX = "/peering/v1"

# How long a challenge stays answerable. Long enough for two operators on two machines to finish a paste,
# short enough that a nonce is not a standing invitation for whoever finds it in a log line.
CHALLENGE_TTL = timedelta(minutes=15)

# The dial's patience. A handshake is not inference traffic: an unreachable peer is an answer the
# operator wants in seconds, not a request sitting in someone's queue.
DIAL_TIMEOUT_S = 15.0

# Naming the credential so a dropped engine secret produces #247's sentence about *this* value rather
# than a message about a server that has no engine key.
REMOTE_CODE_SUBJECT = "a peer's peering code"


class HandshakeRefusal(Exception):
    """A handshake step cannot continue, with the status it should answer and a stable reason code.

    Three fields because the three readers want three things: the route needs a status, the log line needs
    a name to count on, and the operator on either side needs a sentence they can act on. `reason` is
    machine-readable and stable; `message` is allowed to be reworded.
    """

    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


def new_nonce() -> str:
    """A fresh challenge anchor: 32 random bytes in the router's token form.

    A nonce is not a credential — it proves nothing on its own — but it is the thing a signature has to
    cover, so it is generated the same way every other random value here is rather than from a timestamp.
    """
    return new_token("nonce", nbytes=32)


async def _peer_for_code(db: AsyncSession, code: str) -> Peer:
    """The live peer this peering code belongs to.

    A code that is unknown, expired or belongs to a tombstoned relationship answers the same sentence:
    an outside caller must not learn which codes were ever issued, only that this one is not usable now.
    A *paused* peer answers differently, because the party holding the code is the peer itself and needs
    to be told its operator stopped federating.
    """
    row = (
        await db.exec(select(Peer).where(Peer.peering_code_hash == hash_token(code)))
    ).first()
    if row is None or row.deleted_at is not None:
        raise HandshakeRefusal(401, "code_unknown", "That peering code is not one this router issues.")
    if row.peering_code_expires_at is None or row.peering_code_expires_at < utcnow():
        raise HandshakeRefusal(401, "code_expired", "That peering code has expired. Rotate it.")
    if row.state is PeerState.paused:
        raise HandshakeRefusal(409, "peer_paused",
                               "This router's operator has paused the peer. Resume it to handshake.")
    return row


async def issue_challenge(db: AsyncSession, code: str) -> tuple[Peer, str, InstanceIdentity]:
    """Answer a peer's challenge request: a nonce, our identity, and the peer moved to `pending`.

    The nonce replaces any earlier one rather than accumulating: one outstanding challenge per peer is
    what the handshake step has to match, and two live nonces would mean an old answer could still pass.
    """
    row = await _peer_for_code(db, code)
    identity = await load_identity(db)
    if identity is None:
        raise HandshakeRefusal(503, "identity_unavailable",
                               "This router has not minted its peering identity yet.")
    row.challenge_nonce = new_nonce()
    row.challenge_issued_at = utcnow()
    if row.state is PeerState.invited:
        row.state = PeerState.pending
    row.last_error = None
    row.updated_at = utcnow()
    db.add(row)
    await db.commit()
    log.info("peer_challenge_issued", peer_id=row.id, handle=row.handle)
    return row, row.challenge_nonce, identity


async def _claim_instance(db: AsyncSession, row: Peer, instance_id: str) -> None:
    """Refuse a verified instance two live peers both claim (#129 §2.1's "one box is one peer").

    The partial unique index is the backstop under a concurrent handshake; this is the answer that reaches
    the operator as a refusal naming the other handle, rather than an `IntegrityError` from a route.
    """
    other = (
        await db.exec(
            select(Peer.handle).where(
                Peer.remote_instance_id == instance_id,
                Peer.deleted_at.is_(None),
                Peer.id != row.id,
            )
        )
    ).first()
    if other is not None:
        raise HandshakeRefusal(409, "instance_taken",
                               f"This router already peers with that instance as {other!r}.")


async def accept_handshake(
    db: AsyncSession,
    code: str,
    *,
    instance_id: str,
    public_key: str,
    nonce: str,
    signature: str,
) -> tuple[Peer, InstanceIdentity]:
    """Verify a peer's answer, record what it proved, and hand back our own proof for the same nonce.

    Everything is checked before anything is written. A peer whose signature does not match its published
    key leaves the row exactly as it was and `last_error` says so, because the next thing the operator does
    is look at that row, not at a log.
    """
    row = await _peer_for_code(db, code)
    if not row.challenge_nonce or row.challenge_nonce != nonce:
        raise await _remember_failure(
            db, row, "challenge_unknown",
            "That nonce is not the challenge this router asked for. Request a new one.",
        )
    if row.challenge_issued_at is None or row.challenge_issued_at + CHALLENGE_TTL < utcnow():
        raise await _remember_failure(db, row, "challenge_expired",
                                      "That challenge expired. Request a new one.")
    if not instance_id or not public_key:
        raise await _remember_failure(db, row, "proof_incomplete",
                                      "A handshake needs an instance id and a public key.")
    try:
        verify_challenge(public_key, challenge_message(instance_id, nonce), signature)
    except PeerIdentityError as exc:
        raise await _remember_failure(db, row, "signature_invalid", str(exc)) from exc

    await _claim_instance(db, row, instance_id)
    identity = await load_identity(db)
    if identity is None:
        raise HandshakeRefusal(503, "identity_unavailable",
                               "This router has not minted its peering identity yet.")

    # The namespace is claimed **before** the proof is written. A peer that reached `active` with no
    # pseudo-server would be a relationship with no ids under it and nothing to unwind it with, so the
    # row is created first and the same commit carries both facts. A collision is this router's own
    # naming problem, not the peer's fault, so it is remembered on the row and answered 409: delete or
    # rename the machine holding the name, then handshake again.
    try:
        await ensure_peer_server(db, row, enabled=True)
    except PeerCatalogConflict as exc:
        raise await _remember_failure(db, row, "catalog_name_taken", str(exc), status=409) from exc

    row.remote_instance_id = instance_id
    row.remote_public_key = public_key
    row.verified_at = utcnow()
    row.state = PeerState.active
    # Spent, not kept: a re-handshake after an identity rotation has to start from a fresh nonce, and a
    # stale one sitting in the row would answer for a challenge nobody intends.
    row.challenge_nonce = None
    row.challenge_issued_at = None
    row.last_error = None
    row.updated_at = utcnow()
    db.add(row)
    await db.commit()
    log.info("peer_verified", peer_id=row.id, handle=row.handle,
             remote_instance_id=instance_id, fingerprint=key_fingerprint(public_key))
    return row, identity


async def _remember_failure(db: AsyncSession, row: Peer, reason: str,
                          message: str, *, status: int = 403) -> HandshakeRefusal:
    """Say why the handshake stopped, and leave that reason on the row for the operator to read.

    Written before the exception because the row is what the operator looks at; the exception is what the
    peer's router reads, and neither side should have to guess afterwards. `status` is 403 for the refusals
    a caller's proof causes, and 409 for the one that is this router's own state — a handle whose name a
    server already holds is nothing the caller can fix by presenting something better.
    """
    row.last_error = message
    row.updated_at = utcnow()
    db.add(row)
    # Committed here rather than left to the request teardown: a refusal raises out of the route, and
    # `session_scope` rolls a session back when the route raised. The reason is the only thing an operator
    # can read afterwards, so it has to be on disk before the exception travels.
    await db.commit()
    return HandshakeRefusal(status, reason, message)


def store_remote_code(code: str) -> str:
    """The peer's peering code as it is kept: #247's envelope, because our dial has to put it on the wire."""
    return encrypt_credential(code)


def read_remote_code(row: Peer) -> str:
    """The code to dial with, or a refusal naming the credential when the secret is gone (#247)."""
    if row.remote_code_enc is None:
        raise HandshakeRefusal(400, "remote_code_missing",
                               "This peer has no peering code from its router. Paste one first.")
    try:
        return decrypt_credential(row.remote_code_enc, subject=REMOTE_CODE_SUBJECT)
    except CredentialUnreadable as exc:
        raise HandshakeRefusal(409, "remote_code_unreadable", str(exc)) from exc


async def dial_peer(db: AsyncSession, peer: Peer, identity: InstanceIdentity) -> Peer:
    """Start the exchange with a peer's router and record what it proved.

    The address is judged again here rather than trusted from the create (#284): a peer's DNS can answer
    something else between the invite and the dial, and a guard that only runs on the write is a form
    field, not a policy.
    """
    code = read_remote_code(peer)
    try:
        validate_engine_url(peer.base_url, allow_private=get_settings().allow_private_engine_urls)
    except ValueError as exc:
        # 400 rather than 502: the address is ours to fix, not their router failing to answer.
        raise await _refuse_dial(db, peer, "address_refused", str(exc), 400) from exc
    try:
        async with httpx.AsyncClient(timeout=DIAL_TIMEOUT_S) as client:
            challenge = await client.post(f"{peer.base_url}{PEERING_PREFIX}/challenge",
                                          json={"code": code})
            if challenge.status_code != 200:
                raise await _refuse_dial(db, peer, "challenge_refused",
                                         _their_words(challenge, "its router refused the challenge"))
            their = _their_json(challenge)
            their_instance, their_key, their_nonce = (
                their.get("instance_id"), their.get("public_key"), their.get("nonce"))
            if not (their_instance and their_key and their_nonce):
                # Covers the body that was not JSON at all: an HTML error page from a proxy in front of
                # their router is not an identity, and the operator needs that said plainly.
                raise await _refuse_dial(db, peer, "challenge_malformed",
                                         "Its router answered the challenge without an identity and a nonce.")
            try:
                signature = sign_challenge(identity,
                                           challenge_message(identity.instance_id, their_nonce))
            except (CredentialUnreadable, ValueError) as exc:
                # 409, not 502: the unreadable half is *ours*, and the remedy is ours (#247's sentence).
                raise await _refuse_dial(db, peer, "identity_unreadable", str(exc), 409) from exc
            answer = await client.post(
                f"{peer.base_url}{PEERING_PREFIX}/handshake",
                json={
                    "code": code,
                    "instance_id": identity.instance_id,
                    "public_key": identity.public_key,
                    "nonce": their_nonce,
                    "signature": signature,
                },
            )
            if answer.status_code != 200:
                raise await _refuse_dial(db, peer, "handshake_refused",
                                         _their_words(answer, "its router refused our proof"))
            reply = _their_json(answer)
            if not reply.get("signature"):
                raise await _refuse_dial(db, peer, "handshake_malformed",
                                         "Its router answered our proof without signing anything back.")
    except httpx.HTTPError as exc:
        raise await _refuse_dial(db, peer, "peer_unreachable",
                                 f"Its router did not answer: {exc.__class__.__name__}") from exc

    try:
        verify_challenge(their_key, challenge_message(their_instance, their_nonce),
                         reply.get("signature") or "")
    except PeerIdentityError as exc:
        raise await _refuse_dial(db, peer, "their_signature_invalid", str(exc)) from exc

    # The same order as `accept_handshake`: the namespace is claimed before the proof is recorded, so the
    # commit the caller makes writes a peer that has somewhere to publish its models, never a peer that
    # is `active` with no row under its handle.
    try:
        await ensure_peer_server(db, peer, enabled=True)
    except PeerCatalogConflict as exc:
        raise await _refuse_dial(db, peer, "catalog_name_taken", str(exc), 409) from exc

    peer.remote_instance_id = their_instance
    peer.remote_public_key = their_key
    peer.verified_at = utcnow()
    peer.state = PeerState.active
    peer.last_error = None
    peer.updated_at = utcnow()
    log.info("peer_dial_verified", peer_id=peer.id, handle=peer.handle,
             remote_instance_id=their_instance, fingerprint=key_fingerprint(their_key))
    return peer


async def _refuse_dial(db: AsyncSession, peer: Peer, reason: str, message: str,
                       status: int = 502) -> HandshakeRefusal:
    """Record a failed dial on the row and raise it as the refusal the caller answers with.

    A failed dial is not a state change — an unreachable peer is still `invited` or `pending` — but it is
    information the operator cannot get from the other machine's screen, so it lands in `last_error`.
    """
    peer.last_error = message
    peer.updated_at = utcnow()
    log.warning("peer_dial_failed", peer_id=peer.id, handle=peer.handle, reason=reason)
    # Same reason as above: the refusal raises, so this write cannot ride the teardown.
    await db.commit()
    return HandshakeRefusal(status, reason, message)


def _their_json(response: httpx.Response) -> dict:
    """Their router's answer as a mapping, or an empty one when the body was not a JSON object.

    Empty rather than raised, because every caller already has a refusal for a missing field, and the
    sentence it gives ("no identity and a nonce", "nothing signed back") is more useful to an operator
    than "the response was not JSON".
    """
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _their_words(response: httpx.Response, fallback: str) -> str:
    """What their router said, or the plain sentence when it said nothing readable."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return f"{fallback}: {detail}" if detail else f"{fallback} (HTTP {response.status_code})"
