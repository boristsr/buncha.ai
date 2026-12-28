"""The door a peer's router dials: `/peering/v1` (#1177 stage 1).

This is the only public peering surface, and it is public in the narrow sense: no admin bearer, no
session cookie, no client key. The handshake routes carry the peering code the inviting router minted
and showed once, so the two operators exchange a value out of band and their routers do the proving;
the catalog read carries the caller's **instance identity** instead, because a read happens on every
health cycle and the peering code is a handshake credential that expires (#1190). Nothing here reads
or writes beyond the one peer row the credential belongs to, and it routes no inference.

The routes are thin on purpose. `handshake.py` holds the exchange rules (which code is usable, what a
nonce is worth, what has to be true before a row says `active`) and `catalog.py` holds the read's rules
(who is answered, and which models are this router's own); a refusal raised in either becomes an HTTP
status here and nothing else decides policy. That split is what lets the same rules be driven from a
test without a network, and later from the tunnel path (#1178) without a second implementation.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlmodel.ext.asyncio.session import AsyncSession

from ..db import session_scope
from ..schemas.peering import ChallengeIn, ChallengeOut, HandshakeIn, HandshakeReply
from .catalog import (
    CATALOG_INSTANCE_HEADER,
    CATALOG_SIGNATURE_HEADER,
    CATALOG_TIMESTAMP_HEADER,
    PeerCatalogRefusal,
    hosted_catalog,
)
from .handshake import CHALLENGE_TTL, HandshakeRefusal, accept_handshake, issue_challenge
from .identity import challenge_message, key_fingerprint, sign_challenge

router = APIRouter(prefix="/peering/v1", tags=["peering"])


def _refuse(exc: HandshakeRefusal | PeerCatalogRefusal) -> HTTPException:
    """The refusal a caller answers with, and the reason the log counts on.

    The reason code goes to the log rather than the body: a peer's router needs the sentence to show its
    operator, and an outside caller learning which reason codes exist is a small map of this router's
    peer table for no gain.
    """
    return HTTPException(exc.status, exc.message)


@router.post("/challenge", response_model=ChallengeOut)
async def peer_challenge(
    body: ChallengeIn,
    db: AsyncSession = Depends(session_scope),
) -> ChallengeOut:
    """Issue a nonce to a peer that holds a live peering code, and say who is answering.

    The identity in the answer is the peer's first sight of this router, so it carries the fingerprint as
    well: the two operators read the same string on two screens before either trusts it.
    """
    try:
        row, nonce, identity = await issue_challenge(db, body.code)
    except HandshakeRefusal as exc:
        raise _refuse(exc) from exc
    assert row.challenge_issued_at is not None  # stamped by issue_challenge
    return ChallengeOut(
        nonce=nonce,
        instance_id=identity.instance_id,
        public_key=identity.public_key,
        fingerprint=key_fingerprint(identity.public_key),
        expires_at=row.challenge_issued_at + CHALLENGE_TTL,
    )


@router.post("/handshake", response_model=HandshakeReply)
async def peer_handshake(
    body: HandshakeIn,
    db: AsyncSession = Depends(session_scope),
) -> HandshakeReply:
    """Verify a peer's answer, then prove this router for the same nonce.

    Verification happens before any write, so a peer with a bad signature leaves the row in the state it
    was in and only `last_error` says why. The reply is our signature over the same nonce: the round trip
    verifies both directions, and neither side has to make a second call to be trusted by the other.
    """
    try:
        row, identity = await accept_handshake(
            db,
            body.code,
            instance_id=body.instance_id,
            public_key=body.public_key,
            nonce=body.nonce,
            signature=body.signature,
        )
    except HandshakeRefusal as exc:
        raise _refuse(exc) from exc
    signature = sign_challenge(identity, challenge_message(identity.instance_id, body.nonce))
    return HandshakeReply(
        instance_id=identity.instance_id,
        public_key=identity.public_key,
        fingerprint=key_fingerprint(identity.public_key),
        signature=signature,
        verified=row.state.value == "active",
    )


@router.get("/catalog")
async def peer_catalog(
    request: Request,
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Answer a verified peer with the models this router **hosts**, and nothing it relays (#1190).

    Read with the caller's instance identity in three headers, not with the peering code: the code is
    spent on the handshake and expires, while a peer reads its catalog on every health cycle for as long
    as the relationship lasts. `catalog.py::hosted_catalog` decides who is answered and what is in the
    answer; the door's cost is one hash comparison and one ed25519 verify, the same budget §8 states for
    the other routes here — no key derivation and no engine call.
    """
    try:
        return await hosted_catalog(
            db,
            request.headers.get(CATALOG_INSTANCE_HEADER, ""),
            request.headers.get(CATALOG_TIMESTAMP_HEADER, ""),
            request.headers.get(CATALOG_SIGNATURE_HEADER, ""),
        )
    except PeerCatalogRefusal as exc:
        raise _refuse(exc) from exc
