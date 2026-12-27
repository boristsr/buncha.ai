"""The door a peer's router dials: `/peering/v1` (#1177 stage 1).

This is the only public peering surface, and it is public in the narrow sense: no admin bearer, no session
cookie, no client key. The credential is the peering code the inviting router minted and showed once, so
the two operators exchange a value out of band and their routers do the proving. Nothing on this door
reads or writes anything beyond the one peer row that code belongs to, and it routes no inference — the
catalog that would make a peer's models reachable is the next commit.

The two routes are thin on purpose. `handshake.py` holds the rules (which code is usable, what a nonce is
worth, what has to be true before a row says `active`); a refusal raised there becomes an HTTP status here
and nothing else decides policy. That split is what lets the same rules be driven from a test without a
network, and later from the tunnel path (#1178) without a second handshake implementation.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel.ext.asyncio.session import AsyncSession

from ..db import session_scope
from ..schemas.peering import ChallengeIn, ChallengeOut, HandshakeIn, HandshakeReply
from .handshake import CHALLENGE_TTL, HandshakeRefusal, accept_handshake, issue_challenge
from .identity import challenge_message, key_fingerprint, sign_challenge

router = APIRouter(prefix="/peering/v1", tags=["peering"])


def _refuse(exc: HandshakeRefusal) -> HTTPException:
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
