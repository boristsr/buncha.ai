"""Peer administration: the local half of a federation (#1177 stage 1).

A peer is another router, invited by handle, that this one takes models from. This module opens the
relationship, mints the peering code the other side dials in with, and keeps the two rows that hold it
in step: the `Peer` row is the relationship, and the pseudo-server its catalog lives in
(`peering/catalog.py`) follows this row's state, address and label. The handshake is what creates that
server row, so an unverified peer has none and routes nothing; pausing a peer takes its row out of
rotation, and deleting one tombstones it.

Three rules the routes hold:

* **The handle is a claim on the shared prefix namespace.** A federated model id is
  ``<handle>/<model>``, so the same check a server registration passes decides whether a handle is
  free — an active server's name or a live account's username both outbid it (#207), because
  `proxy/eligibility.py` resolves a prefix as a server first and a profile owner second. A peer named
  ``ed`` would otherwise sit in front of account ``ed``'s profile ids.
* **HTTPS only.** #1177 is direct peering; NAT traversal is its own ticket (#1178), so a peer must be
  reachable at a plain address, and the address is judged by the same SSRF guard a direct-mode engine
  URL is (#284) rather than by a looser rule for a friendlier object.
* **An owner re-points, an administrator pauses.** Changing a peer's base URL or minting its peering
  code decides *where this router's traffic and trust go*, so it is the owner's act alone — the
  #822 rule that no surface mints a credential as another account, applied to a peering code. An
  administrator may pause and delete, which narrows, and may not resume, which widens (#141).
  ``active`` is the handshake's state, so a resume is accepted only for a peer that has already
  proved its key: an edit cannot move an unverified row into the state the catalog trusts (§3).
"""
from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_active_account, require_user
from ..auth.tokens import hash_token
from ..config import get_settings
from ..db import session_scope
from ..models import Peer, PeerState, User, utcnow
from ..names import SLUG_HINT, is_slug
from ..peering.catalog import (
    PeerCatalogConflict,
    cut_peer_queue,
    ensure_peer_server,
    remove_peer_server,
    set_peer_server_state,
    sync_peer_server,
)
from ..peering.handshake import HandshakeRefusal, dial_peer, store_remote_code
from ..peering.identity import key_fingerprint, load_identity
from ..proxy.ssrf import validate_engine_url
from ..schemas.peering import (
    InstanceIdentityOut,
    PeerCreate,
    PeerCreated,
    PeerOut,
    PeerRemoteCodeIn,
    PeerUpdate,
)
from ..security import new_token
from .name_checks import server_name_taken
from .row_id import RowId

router = APIRouter(prefix="/admin/api/v1/peers", tags=["peering"])

# Router-wide peering facts, kept apart from `/peers`: this row is not a peer, and a path under
# `/peers/…` would collide with `GET /peers/{peer_id}`'s id parsing (#1193).
identity_router = APIRouter(prefix="/admin/api/v1/peering", tags=["peering"])

# How long an invite stays open. Two operators on two machines are the slow path here — one of them
# usually pastes the code the day the other sent it — and a code that never expires is a credential
# sitting in a drawer. Rotating mints a fresh window.
PEERING_CODE_TTL = timedelta(days=7)

# The handle rules one sentence, so the REST route, its schema and a page cannot state three.
HANDLE_HINT = f"A peer handle is a namespace prefix, so {SLUG_HINT}"
HTTPS_HINT = (
    "A peer's base URL must be https:// — stage 1 peers over direct HTTPS, and NAT traversal is not "
    "attempted (#1178)"
)
# #141's narrowing rule stated for the two writes it forbids on a foreign peer.
NOT_OWNER_REPOINT = (
    "Only the owner can re-point a peer or mint its peering code: both decide where this router's "
    "traffic and trust go"
)
STATE_HINT = (
    "Only 'paused' and 'active' can be set here; 'invited' and 'pending' belong to the handshake"
)
# §3's invariant stated as a refusal. `active` means "identity verified", and only the handshake can
# produce that proof, so an edit cannot put an unverified peer there — which would otherwise let a
# paused invite be resumed into a peer whose catalog is trusted with no key behind it.
NOT_VERIFIED = (
    "This peer has not verified its identity yet, so it cannot be made active: start the handshake, "
    "which is what proves the other router's key"
)
# The two handshake writes, both owner-only for #141's widening rule and #822's: storing the other
# router's code and dialing it out with this router's identity decide *who this router trusts*, so an
# administrator's authority over the row does not reach them.
NOT_OWNER_HANDSHAKE = (
    "Only the owner can store a peer's peering code or start a handshake: both decide who this router "
    "trusts and what identity it shows them"
)


def _new_code() -> str:
    """A peering code: shown once, stored only as its SHA-256 (#325's precedent for a credential)."""
    return new_token("peer", nbytes=24)


def _handle_error(handle: str) -> str | None:
    """Why ``handle`` cannot be a namespace prefix, or None when it can."""
    if not is_slug(handle):
        return HANDLE_HINT
    return None


async def _address_error(base_url: str) -> str | None:
    """Why ``base_url`` cannot be a peer's address, in one sentence an operator can act on.

    Two refusals in this order because they are different things to fix: the scheme (#1177 is
    HTTPS-only, and #1178's NAT traversal is not attempted), then the SSRF guard's verdict on the
    address itself — the same guard a direct-mode engine URL faces (#284), including #275's rule that
    a URL carries no stored password.
    """
    if urlparse(base_url).scheme != "https":
        return HTTPS_HINT
    try:
        validate_engine_url(base_url, allow_private=get_settings().allow_private_engine_urls)
    except ValueError as exc:
        return str(exc)
    return None


def _peer_out(row: Peer) -> PeerOut:
    return PeerOut(
        id=row.id,
        handle=row.handle,
        display_name=row.display_name,
        base_url=row.base_url,
        state=row.state,
        created_at=row.created_at,
        updated_at=row.updated_at,
        deleted=row.deleted_at is not None,
        peering_code_present=row.peering_code_hash is not None,
        peering_code_expires_at=row.peering_code_expires_at,
        remote_code_present=row.remote_code_enc is not None,
        remote_instance_id=row.remote_instance_id,
        remote_public_key=row.remote_public_key,
        remote_key_fingerprint=key_fingerprint(row.remote_public_key)
        if row.remote_public_key else None,
        verified_at=row.verified_at,
        challenge_pending=row.challenge_nonce is not None,
        last_error=row.last_error,
    )


async def _live_peer(db: AsyncSession, peer_id: int, user: User) -> Peer:
    """The peer this caller may act on.

    A foreign row and a missing row answer the same 404 (#141): an id walk must not learn which peers
    exist on another account.
    """
    row = await db.get(Peer, peer_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(404, "Peer not found")
    if row.owner_id != user.id and not admin_authority_holds(user):
        raise HTTPException(404, "Peer not found")
    return row


@router.get("", response_model=list[PeerOut])
async def list_peers(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[PeerOut]:
    """The caller's own peers, oldest first; an administrator sees every account's."""
    stmt = select(Peer).where(Peer.deleted_at.is_(None))
    if not admin_authority_holds(user):
        stmt = stmt.where(Peer.owner_id == user.id)
    rows = (await db.exec(stmt.order_by(Peer.id))).all()
    return [_peer_out(row) for row in rows]


@router.post("", response_model=PeerCreated, status_code=201)
async def create_peer(
    body: PeerCreate,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> PeerCreated:
    """Invite a peer: reserve its handle and mint the peering code, shown once.

    The handle is checked against every holder of the shared prefix namespace — a live server's name, a
    live account's username, and another live peer's handle (#207, #1177 §4) — and the base URL against
    the SSRF guard a direct engine URL faces (#284). The code is not stored in readable form, so this
    response is the only place it exists.
    """
    problem = _handle_error(body.handle)
    if problem is not None:
        raise HTTPException(400, problem)
    # All three holders of the shared prefix namespace (#207, #1177 §4), through the same guard a
    # server registration asks: eligibility resolves a prefix as a server first, so a peer named
    # `edwards` would sit in front of account `edwards`'s profile ids.
    conflict = await server_name_taken(db, body.handle)
    if conflict is not None:
        raise HTTPException(409, conflict)
    problem = await _address_error(body.base_url)
    if problem is not None:
        raise HTTPException(400, problem)
    code = _new_code()
    row = Peer(
        owner_id=user.id,
        handle=body.handle,
        display_name=body.display_name,
        base_url=body.base_url.rstrip("/"),
        state=PeerState.invited,
        peering_code_hash=hash_token(code),
        peering_code_expires_at=utcnow() + PEERING_CODE_TTL,
        created_at=utcnow(),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return PeerCreated(**_peer_out(row).model_dump(), peering_code=code)


@router.get("/{peer_id}", response_model=PeerOut)
async def get_peer(
    peer_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> PeerOut:
    """One peer, with the identity it has proved so far."""
    return _peer_out(await _live_peer(db, peer_id, user))


@router.patch("/{peer_id}", response_model=PeerOut)
async def update_peer(
    peer_id: RowId,
    body: PeerUpdate,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> PeerOut:
    """Rename the label, re-point the address, or pause and resume.

    An echoed field is not an edit (#243): ``None`` leaves each one alone. ``state`` accepts only the
    two states an operator can choose — pausing narrows and may be done by an administrator, resuming
    widens and is the owner's own act (#141). Resuming additionally requires a peer that has already
    proved its identity: ``active`` is the handshake's state (§3), so an unverified row cannot be
    edited into it and stays ``paused`` until the operator runs the handshake.
    """
    row = await _live_peer(db, peer_id, user)
    mine = row.owner_id == user.id
    if body.state is not None and body.state != row.state:
        if body.state is PeerState.paused:
            pass
        elif body.state is PeerState.active:
            if not mine:
                raise HTTPException(403, NOT_OWNER_REPOINT)
            if row.remote_instance_id is None or row.verified_at is None:
                raise HTTPException(400, NOT_VERIFIED)
        else:
            raise HTTPException(400, STATE_HINT)
        row.state = body.state
    # A trailing slash is not part of the address — `create_peer` strips one, so the stored value never
    # has it (#1177 §3). Comparing the stripped spelling is what makes an echo an echo (#243): an
    # administrator renaming a foreign peer's label used to be refused `403` for re-sending its URL with
    # a slash on the end, because the raw strings differed while the address did not.
    repointed = body.base_url.rstrip("/") if body.base_url is not None else None
    if repointed is not None and repointed != row.base_url:
        if not mine:
            raise HTTPException(403, NOT_OWNER_REPOINT)
        problem = await _address_error(repointed)
        if problem is not None:
            raise HTTPException(400, problem)
        row.base_url = repointed
    if body.display_name is not None:
        row.display_name = body.display_name
    row.updated_at = utcnow()
    db.add(row)
    # The pseudo-server follows the peer: a pause takes it out of rotation, a resume puts it back, and
    # a re-point or a renamed label is copied onto it. `moved` says the switch actually flipped, so an
    # echoed `state` (#243) does not cut a queue that was never waiting on anything.
    server, moved = await set_peer_server_state(db, row)
    if server is None and row.state is PeerState.active:
        # Repair, the half `set_peer_server_state` cannot do because it follows a row that exists: a
        # peer verified before part 3 shipped, paused, and resumed here has a proved identity and no
        # row of its own. A running router does not re-run the boot sweep, so this is the other door
        # to the invariant "an `active` peer always has somewhere to route". The row is created
        # switched on, because this write is what resumed it, so no queue cut is owed.
        try:
            server = await ensure_peer_server(db, row)
        except PeerCatalogConflict as exc:
            raise HTTPException(409, str(exc)) from exc
    elif server is not None:
        await sync_peer_server(db, row, server)
    # Read before the commit: the commit expires the object, and an async session cannot lazy-load it
    # here. The cut is the queue's side of the switch, so it happens once the write has landed.
    cut_target = (server.id, server.enabled) if server is not None and moved else None
    await db.commit()
    if cut_target is not None:
        cut_peer_queue(cut_target[0] or 0, cut_target[1])
    await db.refresh(row)
    return _peer_out(row)


@router.post("/{peer_id}/rotate-code", response_model=PeerCreated)
async def rotate_peering_code(
    peer_id: RowId,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> PeerCreated:
    """Replace the peering code and re-open its window; the new code is shown once.

    The old code stops working immediately: its hash is overwritten, so a paste of a superseded code
    cannot complete a handshake later. Owner-only, for #822's reason.
    """
    row = await _live_peer(db, peer_id, user)
    if row.owner_id != user.id:
        raise HTTPException(403, NOT_OWNER_REPOINT)
    code = _new_code()
    row.peering_code_hash = hash_token(code)
    row.peering_code_expires_at = utcnow() + PEERING_CODE_TTL
    row.updated_at = utcnow()
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return PeerCreated(**_peer_out(row).model_dump(), peering_code=code)


@router.delete("/{peer_id}", status_code=204)
async def delete_peer(
    peer_id: RowId,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> None:
    """Tombstone the peer: the handle becomes reusable and the row stays for attribution (§16.8).

    Both peering codes are destroyed rather than left stored, because a tombstoned relationship must not
    still be dialable in either direction: ours must not answer a stranger's challenge, and theirs must
    not be carried out to an address we no longer federate with. The outstanding nonce goes too — an
    answer waiting on a dead row is a half-handshake nobody intends to finish. The pseudo-server goes
    with it through the ordinary server tombstone (§16.8), so the federated model rows, the share grants
    and the dial credential are dropped while the request history keeps its attribution: a dead
    federation must not still be routable under a handle that has just been released for reuse.
    """
    row = await _live_peer(db, peer_id, user)
    row.deleted_at = utcnow()
    row.peering_code_hash = None
    row.peering_code_expires_at = None
    row.remote_code_enc = None
    row.challenge_nonce = None
    row.challenge_issued_at = None
    db.add(row)
    await remove_peer_server(db, row)
    await db.commit()


@router.post("/{peer_id}/remote-code", response_model=PeerOut)
async def store_remote_peering_code(
    peer_id: RowId,
    body: PeerRemoteCodeIn,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> PeerOut:
    """Paste the peering code *their* router minted for us, so our own dial has something to carry.

    Stored in #247's envelope rather than hashed: unlike our own code, which is only ever compared, this
    one has to be put on the wire, which is the same reason a server's engine key is encrypted. The value
    is not echoed back — the response says only that one is present (`remote_code_present`).
    """
    row = await _live_peer(db, peer_id, user)
    if row.owner_id != user.id:
        raise HTTPException(403, NOT_OWNER_HANDSHAKE)
    row.remote_code_enc = store_remote_code(body.code.strip())
    row.last_error = None
    row.updated_at = utcnow()
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _peer_out(row)


@router.post("/{peer_id}/handshake", response_model=PeerOut)
async def start_handshake(
    peer_id: RowId,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> PeerOut:
    """Dial the peer's router, prove this instance, and record what it proved back.

    One call does both directions: the peer's answer is verified before anything is written, and our own
    proof for the same nonce travels in the same round trip. A refusal leaves the row in the state it was
    in with `last_error` holding the sentence the peer's router used, because the operator reading this
    page cannot see the other machine.
    """
    row = await _live_peer(db, peer_id, user)
    if row.owner_id != user.id:
        raise HTTPException(403, NOT_OWNER_HANDSHAKE)
    if row.state is PeerState.paused:
        raise HTTPException(409, "This peer is paused. Resume it to handshake.")
    identity = await load_identity(db)
    if identity is None:
        raise HTTPException(503, "This router has not minted its peering identity yet.")
    try:
        row = await dial_peer(db, row, identity)
    except HandshakeRefusal as exc:
        raise HTTPException(exc.status, exc.message) from exc
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _peer_out(row)


# ------------------------------------------------------------------ this router's own identity (#1193)

@identity_router.get("/identity", response_model=InstanceIdentityOut)
async def read_instance_identity(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> InstanceIdentityOut:
    """What this router is to the peers it talks to: instance id, public key, fingerprint.

    `docs/peering.md` §8's trust-on-first-use step is two operators comparing fingerprints on two
    screens. Before this route only one of those screens existed: the same three values leave this
    machine in a challenge or handshake reply, but no surface here reported them to the operator who
    minted them. Reading them grants nothing new — any router that completes a handshake with us already
    receives them — so the gate is the same `require_user` the peer list uses rather than
    administrator-only.

    Router-wide rather than per account, because there is one identity per box (§2). A second account
    reading it sees the same key its own peers see.
    """
    row = await load_identity(db)
    if row is None:
        # A database older than the boot pass that mints the row, or a deleted singleton. The remedy is
        # the one `discovery_peer_identity_missing` gives in the log, and it is worth saying here because
        # an operator with no identity has no federation at all, not one broken peer.
        raise HTTPException(404, "This router has no peering identity row. Restart it to mint one.")
    return InstanceIdentityOut(
        instance_id=row.instance_id,
        public_key=row.public_key,
        fingerprint=key_fingerprint(row.public_key),
        created_at=row.created_at,
    )
