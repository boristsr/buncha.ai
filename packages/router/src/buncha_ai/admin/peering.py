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
* **An owner re-points, an administrator pauses.** Changing a peer's base URL, minting its peering
  code, or minting its federation key decides *where this router's traffic and trust go*, so it is
  the owner's act alone — the #822 rule that no surface mints a credential as another account,
  applied to a peering code and to the federation key minted under the peer's tenant. An
  administrator may pause and delete, which narrows, and may not resume, which widens (#141).
  ``active`` is the handshake's state, so a resume is accepted only for a peer that has already
  proved its key: an edit cannot move an unverified row into the state the catalog trusts (§3).

`invite_peer`, `edit_peer`, `revoke_peer`, `live_peer`, `peer_view` and the hint sentences are the
shared half: the console page (#1203) writes through the same functions rather than restating the
rules in a template, so a button cannot offer a write this module's routes would refuse. Refusals are
`HTTPException`s carrying one sentence — a route answers it as a status code, a page prints it as a
flash.
"""
from __future__ import annotations

import secrets
from datetime import timedelta
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_active_account, require_user
from ..auth.keys import evict_user_keys
from ..auth.tokens import generate_client_key, hash_token, key_prefix
from ..config import get_settings
from ..db import session_scope
from ..models import (
    ClientKey,
    KeyPriority,
    Peer,
    PeerState,
    ServerUser,
    ShareScope,
    User,
    utcnow,
)
from ..names import SLUG_HINT, is_slug
from ..peering.catalog import (
    PeerCatalogConflict,
    cut_peer_queue,
    ensure_peer_server,
    peer_server_row,
    remove_peer_server,
    set_peer_server_state,
    sync_peer_server,
)
from ..peering.handshake import HandshakeRefusal, dial_peer, store_remote_code
from ..peering.identity import key_fingerprint, load_identity
from ..proxy.ssrf import validate_engine_url
from ..schemas.admin import KeyCreated
from ..schemas.peering import (
    InstanceIdentityOut,
    PeerCreate,
    PeerCreated,
    PeerOut,
    PeerRemoteCodeIn,
    PeerUpdate,
)
from ..security import hash_password_async, new_token
from .cascade import deactivate_user
from .keys import _to_out
from .name_checks import server_name_taken, username_taken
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
    "'pending' is the handshake's state and cannot be set here. This edit accepts 'paused', 'active', "
    "and 'invited' only to undo a pause on a peer that has never handshook (#1204)"
)
# The undo of a pause, which is the only way out of one for a peer that never proved itself (#1204).
# `active` is refused there because §3 makes it the handshake's state; leaving `invited` unmentionable
# is what created the deadlock, so this names the third target and the two cases it does not apply to.
INVITED_UNDO_HINT = (
    "'invited' undoes a pause on a peer that has not proved its identity yet. This peer is either not "
    "paused or already verified: a verified one moves between 'paused' and 'active', because dropping "
    "it back to 'invited' would leave its catalog row routing under an identity no longer trusted (§4)"
)
# Resuming is the widening that pausing narrows (#141), and it covers both exits from a pause: the
# verified peer's `active`, and the unverified peer's return to `invited`, which lets a handshake land
# again. An administrator may narrow, never widen, whoever the row belongs to.
NOT_OWNER_RESUME = (
    "Only the owner can resume a peer or undo its pause: both decide when this router federates with it "
    "again"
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
# Minting a federation key hands the other router a credential into *this* account's advertised
# models, so it is the widening act #141 reserves for the owner — the same family as re-pointing and
# minting the peering code, and for the same #822 reason: a credential is created by the account's
# own operator, out of band, never by a dial from the other side.
NOT_OWNER_FEDERATION_KEY = (
    "Only the owner can mint a peer's federation key: it hands the other router a credential into "
    "this account's advertised models"
)
# The mint needs somewhere to route: the tenant's grant lands on the pseudo-server, and a peer that
# has not handshook has none (§3's rule that an unverified peer routes nothing).
NOT_ACTIVE_FOR_KEY = (
    "A federation key can only be minted for an active peer: complete the handshake first, because "
    "the key's grant lands on the peer's pseudo-server and an unverified peer has none"
)
# The synthetic tenant's name is pinned by the ruling (`peer_<handle>`, #1199 comment 39489), so a
# live account holding that spelling is a refusal rather than something to route around: the fix is
# to remove the squatter or invite the peer under a different handle.
TENANT_NAME_TAKEN = (
    "A local account already uses the name this peer's tenant needs (peer_<handle>). Remove that "
    "account, or invite the peer under a different handle"
)


def new_peering_code() -> str:
    """A peering code: shown once, stored only as its SHA-256 (#325's precedent for a credential).

    Shared with the console page (#1203), which prints the value on the one response that mints it and
    never again — a second place that could mint one would be a second place that could leak one.
    """
    return new_token("peer", nbytes=24)


def handle_error(handle: str) -> str | None:
    """Why ``handle`` cannot be a namespace prefix, or None when it can.

    The page and the route ask the same question and print the same sentence; the namespace collision
    itself (#207) is checked against the live rows by both, through `server_name_taken`.
    """
    if not is_slug(handle):
        return HANDLE_HINT
    return None


async def address_error(base_url: str) -> str | None:
    """Why ``base_url`` cannot be a peer's address, in one sentence an operator can act on.

    Two refusals in this order because they are different things to fix: the scheme (#1177 is
    HTTPS-only, and #1178's NAT traversal is not attempted), then the SSRF guard's verdict on the
    address itself — the same guard a direct-mode engine URL faces (#284), including #275's rule that
    a URL carries no stored password. The page shows this under the field and again on a rejected
    write, so an operator reads the guard's verdict rather than a page-specific rewording of it.
    """
    if urlparse(base_url).scheme != "https":
        return HTTPS_HINT
    try:
        validate_engine_url(base_url, allow_private=get_settings().allow_private_engine_urls)
    except ValueError as exc:
        return str(exc)
    return None


def peer_view(row: Peer) -> PeerOut:
    """The one shape a peer is answered in: what this side asked for, and what the other proved (§9).

    Both halves are always present, so a page that renders a card cannot invent a third answer for an
    invite that has not handshook yet. Credential fields answer in the negative — presence and expiry,
    never a value — and `remote_key_fingerprint` is derived from the stored key here, on every read.
    """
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


async def live_peer(db: AsyncSession, peer_id: int, user: User) -> Peer:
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


async def invite_peer(
    db: AsyncSession, *, actor: User, handle: str, base_url: str,
    display_name: str | None,
) -> tuple[Peer, str]:
    """Reserve a handle, mint the peering code, and return both — the code once, ever.

    The REST route and the console page (#1203) both come through here. Three checks in the order a
    reader fixes them: the slug spelling, then the namespace (#207 — a live server's name, a live
    account's username and another live peer's handle all outbid a peer, because `eligibility.py`
    resolves a prefix as a server first), then the address (#1177 is HTTPS-only and #284's guard
    judges the host rather than trusting it). Refusals are `HTTPException`s carrying this module's
    sentences: a route answers them as a status code, a page prints the same sentence.

    The returned code is not stored in readable form, so the caller that prints it must be the only
    one ever to.
    """
    problem = handle_error(handle)
    if problem is not None:
        raise HTTPException(400, problem)
    # All three holders of the shared prefix namespace (#207, #1177 §4), through the same guard a
    # server registration asks: eligibility resolves a prefix as a server first, so a peer named
    # `edwards` would sit in front of account `edwards`'s profile ids.
    conflict = await server_name_taken(db, handle)
    if conflict is not None:
        raise HTTPException(409, conflict)
    problem = await address_error(base_url)
    if problem is not None:
        raise HTTPException(400, problem)
    code = new_peering_code()
    row = Peer(
        owner_id=actor.id,
        handle=handle,
        display_name=display_name,
        base_url=base_url.rstrip("/"),
        state=PeerState.invited,
        peering_code_hash=hash_token(code),
        peering_code_expires_at=utcnow() + PEERING_CODE_TTL,
        created_at=utcnow(),
    )
    db.add(row)
    return row, code


async def edit_peer(
    db: AsyncSession, row: Peer, *, actor: User, display_name: str | None,
    base_url: str | None, state: PeerState | None,
) -> tuple[Peer, tuple[int | None, bool] | None, int | None]:
    """Apply an operator's edit, and say what the queue owes after the commit.

    Shared by the REST `PATCH` and the console page (#1203) because these are the three rules a page
    could offer and its own route then refuse: pausing narrows so an administrator may do it, while
    resuming and re-pointing decide where this router's traffic and trust go and are the owner's alone
    (#141, #822); `active` is the handshake's state, so an unverified row cannot be edited into it
    (§3); and a field the caller sends unchanged is not an edit (#243).

    `invited` is accepted as one thing only — the undo of a pause on a peer that has never handshook
    (#1204). Pausing an invite whose other side is down is the lever an operator wants, and before this
    both exits were refused: the handshake answers `409` while paused, and `active` needs a proof the
    pause blocks, so the only way back was to delete the invite. Returning the row to the state it was
    in before the pause widens nothing that had been proved: it re-opens the handshake, it does not
    complete one.

    Returns the row, `(server_id, enabled)` when a pause or resume really flipped the peer's
    pseudo-server — the caller must commit before `cut_peer_queue` runs, which is why this hands the
    target back rather than cutting a queue that a refused write never moved — and the tenant user
    id whose cached principals the caller must drop **after** its commit when a pause darkened the
    peer's federation key (#1199; `None` on every other edit).
    """
    mine = row.owner_id == actor.id
    tenant_evict: int | None = None
    if state is not None and state != row.state:
        if state is PeerState.paused:
            pass
        elif state is PeerState.active:
            if not mine:
                raise HTTPException(403, NOT_OWNER_RESUME)
            if row.remote_instance_id is None or row.verified_at is None:
                raise HTTPException(400, NOT_VERIFIED)
        elif state is PeerState.invited:
            if not mine:
                raise HTTPException(403, NOT_OWNER_RESUME)
            if row.state is not PeerState.paused or row.verified_at is not None:
                raise HTTPException(400, INVITED_UNDO_HINT)
        else:
            raise HTTPException(400, STATE_HINT)
        row.state = state
        # #1199: a paused peer's credential follows the peer's state, the way #406's rule does for
        # the queue. Pausing deactivates the tenant so its federation keys answer `401` at the door
        # instead of aging out of a cache; the eviction is the caller's after its commit, for the
        # window #959 fixed. Resuming reactivates, and needs no eviction: a refused key is never
        # cached, so the next lookup is already honest. A tombstoned tenant (the peer was deleted
        # and the account cascade ran) is left dead — resume reopens the federation, it does not
        # resurrect an erased account.
        if row.tenant_user_id is not None:
            tenant = await db.get(User, row.tenant_user_id)
            if tenant is not None and tenant.deleted_at is None:
                tenant.is_active = state is not PeerState.paused
                db.add(tenant)
                if state is PeerState.paused:
                    tenant_evict = tenant.id
    # A trailing slash is not part of the address — `create_peer` strips one, so the stored value never
    # has it (#1177 §3). Comparing the stripped spelling is what makes an echo an echo (#243): an
    # administrator renaming a foreign peer's label used to be refused `403` for re-sending its URL with
    # a slash on the end, because the raw strings differed while the address did not.
    repointed = base_url.rstrip("/") if base_url is not None else None
    if repointed is not None and repointed != row.base_url:
        if not mine:
            raise HTTPException(403, NOT_OWNER_REPOINT)
        problem = await address_error(repointed)
        if problem is not None:
            raise HTTPException(400, problem)
        row.base_url = repointed
    if display_name is not None:
        row.display_name = display_name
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
    return (
        row,
        (server.id, server.enabled) if server is not None and moved else None,
        tenant_evict,
    )


async def revoke_peer(db: AsyncSession, row: Peer) -> int | None:
    """Tombstone a relationship and destroy both codes and the outstanding nonce.

    The REST `DELETE` and the page's revoke button share this: a tombstoned federation must not still
    be dialable in either direction, and the catalog row goes through the ordinary server tombstone so
    request history keeps its attribution while the federated ids leave the wire.

    The peer's tenant account goes through the one account cascade (#168) with it: #1199's ruling
    says deleting a peer revokes whatever credential that peer holds, and `deactivate_user` is the
    cascade that revokes keys, drops grants and tombstones the account — renaming it, so the tenant
    name frees for a re-invite while the row keeps its request-log attribution. Returns the tenant's
    user id when one existed, so the caller can drop its cached principals **after** its commit
    (#959's ordering); `None` when the peer never minted a key.
    """
    row.deleted_at = utcnow()
    row.peering_code_hash = None
    row.peering_code_expires_at = None
    row.remote_code_enc = None
    row.challenge_nonce = None
    row.challenge_issued_at = None
    db.add(row)
    await remove_peer_server(db, row)
    tenant_id = row.tenant_user_id
    if tenant_id is not None:
        tenant = await db.get(User, tenant_id)
        if tenant is not None and tenant.deleted_at is None:
            await deactivate_user(db, tenant.id)
    return tenant_id


async def rotate_code(db: AsyncSession, *, row: Peer, actor: User) -> tuple[Peer, str]:
    """Replace this peer's invite code and re-open its window, returning the new code once.

    Owner-only for #822's reason — minting a code decides who may prove into this relationship — and
    shared with the console page (#1203), which prints the value on the one response that minted it.
    The old hash is overwritten here, so a paste of a superseded code cannot finish a handshake later.
    """
    if row.owner_id != actor.id:
        raise HTTPException(403, NOT_OWNER_REPOINT)
    code = new_peering_code()
    row.peering_code_hash = hash_token(code)
    row.peering_code_expires_at = utcnow() + PEERING_CODE_TTL
    row.updated_at = utcnow()
    db.add(row)
    return row, code


async def accept_remote_code(db: AsyncSession, *, row: Peer, actor: User, code: str) -> Peer:
    """Store the peering code *their* router minted for us, in #247's envelope.

    Owner-only: this value decides who this router trusts and what identity it shows them, so an
    administrator's authority over the row does not reach it (#141, #822). It is encrypted rather than
    hashed because our own dial puts it on the wire, unlike the code we issued, which is only ever
    compared. A paused peer accepts the paste — storing a secret is not the act that puts a switched-off
    federation back in rotation, and #141's resume rule stays where it lives.
    """
    if row.owner_id != actor.id:
        raise HTTPException(403, NOT_OWNER_HANDSHAKE)
    row.remote_code_enc = store_remote_code(code.strip())
    row.last_error = None
    row.updated_at = utcnow()
    db.add(row)
    return row


async def begin_handshake(db: AsyncSession, *, row: Peer, actor: User) -> Peer:
    """Dial this peer's router, prove this instance, and record what it proved back.

    Owner-only, for the same reason as `accept_remote_code`: starting the exchange spends this router's
    identity and decides who it trusts (#822). The two checks before the dial are the states in which
    dialling would be a lie — a paused relationship the operator switched off, and a router that has
    not minted its own key — and a failed dial leaves the row where it was with `last_error` holding the
    sentence the peer's router used, because the operator reading this cannot see the other machine.
    """
    if row.owner_id != actor.id:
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
    return row


def tenant_username(handle: str) -> str:
    """The synthetic account a peer's traffic arrives under (#1199's ruling, #129 §3).

    Pinned by the ruling rather than chosen per mint, so a peer's keys, grants and ledger rows
    stay recognisable as one tenant across mints, and the name is self-describing on the Users and
    Keys pages: an administrator seeing `peer_box-a` knows which federation it belongs to. The
    handle is already checked slug-legal at invite, and `peer_` + slug is slug-legal too, so the
    name cannot collide with the prefix namespace in a way `eligibility.py` resolves differently.
    """
    return f"peer_{handle}"


async def ensure_tenant_user(db: AsyncSession, row: Peer) -> User:
    """The peer's tenant account, created at the **first mint** and reused after that (#1199).

    Created here rather than at the handshake because the ruling puts the mint on demand and out of
    band (#1199 comment 39489): a peer that has handshook but has never been given a key has no
    credential to attribute, so it has no tenant row. An existing tenant is reused — a second mint
    adds a key under the same account, which is what lets an operator rotate the credential the way
    any key is rotated (mint a new one, revoke the old) without a second identity.

    A tombstoned tenant is *not* reused: deleting the peer tombstones the account through the one
    cascade (#168), which renames it, so the name is free for a re-invite and the old row keeps its
    request-log attribution. A live account squatting on the name is a refusal, not a rename: the
    ruling pins `peer_<handle>`, and #822's rule is that a credential is created by the account's
    own operator — not by whatever spelling happened to be free.
    """
    if row.tenant_user_id is not None:
        existing = await db.get(User, row.tenant_user_id)
        if existing is not None and existing.deleted_at is None:
            return existing
    name = tenant_username(row.handle)
    if await username_taken(db, name):
        raise HTTPException(409, TENANT_NAME_TAKEN)
    tenant = User(
        username=name,
        email=None,
        # A well-formed but unknown hash — the same unusable password a tombstone carries. The
        # account exists to own a federation key, never to sign in: its surface is the proxy door
        # and this mint route, and a password nobody holds keeps both true.
        password_hash=await hash_password_async(secrets.token_urlsafe(24)),
        is_admin=False,
        is_active=True,
    )
    db.add(tenant)
    await db.flush()  # the id is what the grant and the Peer row point at
    row.tenant_user_id = tenant.id
    db.add(row)
    return tenant


async def mint_federation_key(
    db: AsyncSession, *, row: Peer, actor: User,
) -> tuple[ClientKey, str]:
    """Mint the credential a peer's router presents at this router's `/v1`, shown once (#1199).

    The inbound half of federation: stage 1's scope item 5, ruled into this stage on 2026-12-29
    (#1199 comment 39489) — the tenant account is created here under `peer_<handle>`, the key is
    minted under it at `medium` priority (the rung a hand-minted key gets; the `anonymous` rung is
    ruled out for peers), and the value is shown on this one response and stored only as SHA-256,
    exactly like the peering code and every other client key.

    The mechanism is data, not routing code: the tenant reaches the pseudo-server through the
    `share_scope=specific` grant #129 §3 names, and `proxy/eligibility.py` already reads that
    envelope — so this repairs the scope if the row predates the grant (#1199 shipped after some
    pseudo-servers existed, under the default `owner` scope where a grant would be dead) and adds
    the grant, and nothing in the request path changes. The owner keeps routing either way: the
    owner is exempt from the scope checks, so this widens nobody but the tenant.
    """
    if row.owner_id != actor.id:
        raise HTTPException(403, NOT_OWNER_FEDERATION_KEY)
    if row.state is not PeerState.active:
        raise HTTPException(409, NOT_ACTIVE_FOR_KEY)
    server = await peer_server_row(db, row.id or 0)
    if server is None:
        # The repair door `edit_peer` has for the same gap: a peer verified before its row existed.
        try:
            server = await ensure_peer_server(db, row)
        except PeerCatalogConflict as exc:
            raise HTTPException(409, str(exc)) from exc
    if server.share_scope is ShareScope.owner:
        # The repair fires only on the pre-#1199 `owner` default, where a grant is dead weight:
        # the owner check runs first and the tenant's row would never be consulted. An explicit
        # `all` is preserved — narrowing it would cut every account that could already use the
        # peer's federated models — and under `all` the tenant routes through the existing read
        # envelope anyway, so the grant added below is harmless there. `specific` stands as is.
        server.share_scope = ShareScope.specific
        db.add(server)
    tenant = await ensure_tenant_user(db, row)
    granted = (
        await db.exec(
            select(ServerUser).where(
                ServerUser.server_id == server.id, ServerUser.user_id == tenant.id
            )
        )
    ).first()
    if granted is None:
        db.add(ServerUser(server_id=server.id or 0, user_id=tenant.id or 0))
    raw = generate_client_key()
    record = ClientKey(
        user_id=tenant.id or 0,
        name=f"federation:{row.handle}",
        key_hash=hash_token(raw),
        key_prefix=key_prefix(raw),
        priority=KeyPriority.medium,
        privacy_mode=False,  # the tenant's whole point is reaching servers it does not own
    )
    db.add(record)
    return record, raw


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
    return [peer_view(row) for row in rows]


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
    row, code = await invite_peer(db, actor=user, handle=body.handle,
                                  base_url=body.base_url, display_name=body.display_name)
    await db.commit()
    await db.refresh(row)
    return PeerCreated(**peer_view(row).model_dump(), peering_code=code)


@router.get("/{peer_id}", response_model=PeerOut)
async def get_peer(
    peer_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> PeerOut:
    """One peer, with the identity it has proved so far."""
    return peer_view(await live_peer(db, peer_id, user))


@router.patch("/{peer_id}", response_model=PeerOut)
async def update_peer(
    peer_id: RowId,
    body: PeerUpdate,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> PeerOut:
    """Rename the label, re-point the address, or pause and resume.

    An echoed field is not an edit (#243): ``None`` leaves each one alone. ``state`` accepts the two
    states an operator moves a proved peer between, plus ``invited`` as the undo of a pause on a peer
    that has never handshook (#1204) — pausing narrows and may be done by an administrator, both exits
    widen and are the owner's own act (#141). ``active`` additionally requires a peer that has already
    proved its identity: it is the handshake's state (§3), so an unverified row cannot be edited into
    it and comes back as ``invited`` instead. The rules live in `edit_peer`, which the console page
    shares (#1203).
    """
    row = await live_peer(db, peer_id, user)
    row, cut_target, tenant_evict = await edit_peer(
        db, row, actor=user, display_name=body.display_name,
        base_url=body.base_url, state=body.state)
    await db.commit()
    if cut_target is not None:
        cut_peer_queue(cut_target[0] or 0, cut_target[1])
    if tenant_evict is not None:
        # #1199: the pause deactivated the tenant, and its cached principals must go after the
        # commit — the ordering #959 fixed for every deactivation surface.
        evict_user_keys(tenant_evict)
    await db.refresh(row)
    return peer_view(row)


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
    row, code = await rotate_code(db, row=await live_peer(db, peer_id, user), actor=user)
    await db.commit()
    await db.refresh(row)
    return PeerCreated(**peer_view(row).model_dump(), peering_code=code)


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

    The peer's tenant account and the federation key minted under it go with it too (#1199's ruling:
    deleting a peer revokes whatever credential that peer holds) — through the one account cascade, so
    the keys are revoked and the account tombstoned rather than deleted, and the tenant name frees for
    a re-invite.
    """
    row = await live_peer(db, peer_id, user)
    tenant_id = await revoke_peer(db, row)
    await db.commit()
    if tenant_id is not None:
        evict_user_keys(tenant_id)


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
    row = await accept_remote_code(db, row=await live_peer(db, peer_id, user),
                                   actor=user, code=body.code)
    await db.commit()
    await db.refresh(row)
    return peer_view(row)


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
    row = await begin_handshake(db, row=await live_peer(db, peer_id, user), actor=user)
    await db.commit()
    await db.refresh(row)
    return peer_view(row)


@router.post("/{peer_id}/federation-key", response_model=KeyCreated, status_code=201)
async def create_federation_key(
    peer_id: RowId,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> KeyCreated:
    """Mint the credential this peer's router presents at our `/v1` — shown once (#1199).

    The inbound half of federation (#1177 scope item 5, ruled into stage 1 on 2026-12-29): a
    synthetic tenant account `peer_<handle>` owning no servers, and an ordinary client key minted
    under it at `medium` priority. The key is handed over the way the peering code is — this
    response is the only place the value exists — and the peer's router carries it as a bearer at
    the proxy door like any other caller's key.

    Owner-only, and only for an `active` peer: minting hands the other router a credential into
    this account's advertised models, which is the widening #141 reserves for the owner, and the
    key's grant lands on the pseudo-server an unverified peer does not have. Deleting the peer
    revokes the credential with it, and pausing darkens it while the federation is dark (#406's
    rule, applied to the tenant).
    """
    record, raw = await mint_federation_key(
        db, row=await live_peer(db, peer_id, user), actor=user)
    await db.commit()
    await db.refresh(record)
    return KeyCreated(**_to_out(record).model_dump(), key=raw)


# ------------------------------------------------------------------ this router's own identity (#1193)


async def own_identity(db: AsyncSession) -> InstanceIdentityOut | None:
    """What this router is to the peers it talks to, or `None` when the box has no identity row.

    The single operator-facing reader of the identity singleton (#1193). The REST route below and the
    `/peers` card (#1206) both call it, and that sharing is the point: §8's trust-on-first-use step is
    two people reading **one** string on two screens, so the page that shows a peer what this box proved
    about it must derive the string the same way the door does. A second computation in the page would be
    a fingerprint nobody's peer ever received.
    """
    row = await load_identity(db)
    if row is None:
        return None
    return InstanceIdentityOut(
        instance_id=row.instance_id,
        public_key=row.public_key,
        fingerprint=key_fingerprint(row.public_key),
        created_at=row.created_at,
    )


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
    identity = await own_identity(db)
    if identity is None:
        # A database older than the boot pass that mints the row, or a deleted singleton. The remedy is
        # the one `discovery_peer_identity_missing` gives in the log, and it is worth saying here because
        # an operator with no identity has no federation at all, not one broken peer.
        raise HTTPException(404, "This router has no peering identity row. Restart it to mint one.")
    return identity
