"""The pseudo-server a verified peer's catalog lives in (#1177 stage 1, part 3).

Routing speaks in server rows: eligibility resolves candidates from ``Server`` and ``ServerModel``,
the scheduler admits against a ``Server``, and the ledger attributes to one. A peer is a
*relationship*, so the bridge between the two is one row per verified peer: a plain ``direct``
server named after the peer's handle and marked with ``Server.peer_id`` as the one row kind that is
not a machine.

**What that row is, and why each field is what it is.**

* ``name`` is the peer's handle and never editable. It is the namespace root of every federated id
  (``<handle>/<model>``), so two spellings of it would resolve differently on the wire — the mirror
  is one-directional: ``Peer.handle`` is the owner of the name, ``Server.name`` is a copy.
* ``connect_mode`` is ``direct`` at ``Peer.base_url``, which means the ordinary paths do the catalog
  work. The health cycle probes through the same transport as any engine, and ``proxy.discovery``
  writes the ``ServerModel`` rows from that answer. It asks the **local catalog door** (§4.3) rather
  than ``/v1/models``, because that door answers what a router *hosts* while ``/v1/models`` answers
  what its callers may request — including what it federates from elsewhere. A peer's models
  therefore arrive namespaced: their ``box-a/llama-3`` becomes ``<handle>/box-a/llama-3`` here.
* ``allow_nested_router`` is on. #139 refuses a server whose engine fingerprints as another
  buncha.ai, because an *accidental* nesting stacks queues, doubles health checks and nests ids. A
  peer is the deliberate case: the box behind the address really is another router, and the
  namespacing that made #139 refuse is here the feature rather than the accident.
* ``max_concurrent`` is ``0`` — unlimited (#697). Our router cannot know the remote fleet's
  admission shape, and inventing a cap would throttle another organisation's capacity on a guess.
  Making a peer's queue honest is #1179's, not this row's.
* ``residency_enabled`` is off. #439's hold defends a prefix on *this* machine's economics; a
  remote router does its own residency, and a hold here defends nothing we can measure.
* ``share_scope`` is ``owner``. Federated capacity is another organisation's hardware, so the
  account that invited the peer decides who may ask for it, exactly as it decides who may use its
  own machines.
* ``single_model_mode`` stays off, and inference cannot turn it on: the fingerprint of a buncha.ai
  peer is not one of the families #255 rules on, so nothing writes the flag from a probe.

**Lifecycle.** The row exists while the peer is verified. The handshake creates it, a pause switches
it off (and cuts the queue, #406), a resume switches it back, a re-point moves the address, and a
delete tombstones it through the same path as any server (§16.8), so request history keeps its
attribution. An unverified peer has no row at all: `docs/peering.md` §3's rule that nothing routes
until a key is proved is enforced by there being nothing to route. A verified peer that predates this
module is repaired at boot by `open_missing_catalogs()`, switched off when it is paused; resuming such
a peer creates its row too, because a running router does not re-run that sweep.

**The one thing that can stop it.** A live server already answering to the handle — only possible
for a row created before the namespace guard checked peers (§4), or under a concurrent create —
leaves the peer verified but catalog-less. The handshake refuses rather than verifying into that
state, because "verified" then means "has a namespace", and an operator who deletes or renames the
colliding machine can handshake again.
"""
from __future__ import annotations

from datetime import UTC, datetime

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import __version__
from ..admin.cascade import tombstone_server
from ..admin.name_checks import active_server_name_taken
from ..auth.keys import KeyPrincipal
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import (
    ConnectMode,
    InstanceIdentity,
    Peer,
    PeerState,
    Server,
    ServerStatus,
    ShareScope,
    utcnow,
)
from ..proxy.advertised import (
    advertised_architecture,
    advertised_entries,
    advertised_reasoning_levels,
    advertised_view,
)
from ..proxy.eligibility import authorized_servers
from ..proxy.protocols import OPENAI
from ..routing.cut import return_to_service, take_out_of_service
from .identity import (
    CATALOG_SKEW,
    PeerIdentityError,
    catalog_request_message,
    load_identity,
    sign_challenge,
    verify_challenge,
)

log = get_logger("peering")

# The sentence an operator reads when the handle they were given is already a machine's name. It
# names the fix rather than the collision, because the collision is not something the peer surface
# can undo: the other row has to go, or the handle has to change.
NAME_TAKEN_HINT = (
    "A server already answers to that handle, so this peer has no namespace to publish its models "
    "under. Delete or rename that server, then start the handshake again."
)


class PeerCatalogConflict(Exception):
    """The peer is proved, but its handle is not free, so its pseudo-server cannot be created."""


# The two edits a fleet's owner may make to a machine, which this row kind cannot take. Both wordings
# name the route that owns the fact instead of forbidding it silently, because there is no peers page in
# the UI yet and an operator reading a refusal needs the door, not a hint. Deleting is the more
# dangerous of the two: a tombstoned pseudo-server would leave an `active` peer with no catalog, and
# the boot sweep (`open_missing_catalogs`) would bring the row back at the next restart — an act that
# looks undone and then isn't.
FEDERATED_ROW_RENAME = (
    "A peer's server is named after the peer's handle, which is the namespace root of every federated "
    "model id (#1177 §4). Change the peer's label with PATCH /admin/api/v1/peers/{id} instead."
)
FEDERATED_ROW_DELETE = (
    "This server is the catalog of a federated peer. Delete the peer with "
    "DELETE /admin/api/v1/peers/{id}, which tombstones this row with it and releases its handle."
)
# The address is the peer's `base_url`, copied onto this row so the ordinary health cycle dials it.
# Editing it here would put a federation's target somewhere its own row does not say, and the next
# patch of the peer would silently move it back.
FEDERATED_ROW_ADDRESS = (
    "A peer's server answers at the peer's own address. Re-point the peer with "
    "PATCH /admin/api/v1/peers/{id} instead."
)


def federated_rename_refusal(server: Server, new_name: str) -> str | None:
    """Why ``new_name`` cannot be this row's name, or ``None`` when it can (#1177 part 3).

    An unchanged name is not an edit: the Servers card posts every field on every save, and refusing a
    save that repeated the name would make a peer's row uneditable in every other field.
    """
    if server.peer_id is None or new_name == server.name:
        return None
    return FEDERATED_ROW_RENAME


def federated_delete_refusal(server: Server) -> str | None:
    """Why this row cannot be deleted on its own, or ``None`` when it can (#1177 part 3)."""
    return FEDERATED_ROW_DELETE if server.peer_id is not None else None


def federated_address_refusal(server: Server, new_url: str) -> str | None:
    """Why ``new_url`` cannot be this row's dial target, or ``None`` when it can (#1177 part 3).

    Same shape as the rename check: a card that posts the URL it already holds is not re-pointing
    anything, so only a moved address is refused.
    """
    if server.peer_id is None or new_url == server.engine_url:
        return None
    return FEDERATED_ROW_ADDRESS


async def peer_server_row(db: AsyncSession, peer_id: int) -> Server | None:
    """The live pseudo-server of ``peer_id``, or ``None`` when it has none.

    Looked up by the marker rather than by name: a tombstoned peer releases its handle (§4), and a
    live server that happens to answer to that spelling afterwards is an ordinary machine.
    """
    return (
        await db.exec(
            select(Server).where(Server.peer_id == peer_id, Server.deleted_at.is_(None))
        )
    ).first()


async def ensure_peer_server(db: AsyncSession, peer: Peer, *, enabled: bool = True) -> Server:
    """Create or repair the verified peer's pseudo-server, in the caller's session.

    The write rides the caller's transaction: a handshake that commits the proof commits the row too,
    so there is no window in which a peer is ``active`` with nothing to route, and no window in which
    a row exists for a peer whose proof did not land.

    ``enabled`` is the **caller's** verdict on whether this row may carry traffic now, not a read of
    ``Peer.state``: the handshake claims the namespace before it writes the proof (§4), so the state in
    the caller's session is still ``invited`` or ``pending`` at this moment and a row built from it
    would open switched off. The handshake passes ``True`` because verification is what puts a
    federation in rotation; the boot sweep passes the peer's own state, so a paused peer's catalog opens
    dark and its resume is what switches it on.

    Repair covers a re-point: ``Peer.base_url`` is the address, so the row's dial target follows it.
    The name is not repaired — it is the peer's handle, and a peer's handle is not editable. An existing
    row's ``enabled`` is left alone: pause and resume own that flag (`set_peer_server_state`), and a
    switch the operator made on the Servers card is theirs to undo, not something a re-handshake moves.
    """
    server = await peer_server_row(db, peer.id or 0)
    if server is None:
        if await active_server_name_taken(db, peer.handle):
            # Folded, like every other name check (#677): a machine registered as `Box-A` would answer
            # the same prefix as the handle `box-a`. Only reachable for a row created before the
            # namespace guard checked peers (§4) — otherwise `name_checks` refuses the pairing.
            raise PeerCatalogConflict(NAME_TAKEN_HINT)
        server = Server(
            owner_id=peer.owner_id,
            name=peer.handle,
            display_name=peer.display_name,
            connect_mode=ConnectMode.direct,
            engine_url=peer.base_url,
            # Switched on only if the caller's act says so. The boot sweep opens a paused peer's
            # catalog dark (§ below): a relationship the operator paused must not be in rotation just
            # because its row now exists.
            enabled=enabled,
            # The remote box is a router, not an engine: #139's override is what lets discovery keep
            # its models instead of tombstoning them as an accidental nesting.
            allow_nested_router=True,
            max_concurrent=0,  # unlimited (#697): the remote router decides its own admission
            # #1199: the tenant the peer's traffic arrives under reaches this row through a grant,
            # and grants are consulted only under `specific` scope — under the default `owner` the
            # owner check runs first and the tenant's row would be dead weight. The owner itself is
            # exempt from the scope checks, so this widens nobody until a federation key mints a
            # grant. Legacy rows keep their old scope until the first mint repairs it.
            share_scope=ShareScope.specific,
            status=ServerStatus.offline,
            peer_id=peer.id,
        )
        db.add(server)
        log.info("peer_pseudo_server_created", peer_id=peer.id, handle=peer.handle,
                 base_url=peer.base_url)
        return server
    return await sync_peer_server(db, peer, server)


async def set_peer_server_state(db: AsyncSession, peer: Peer) -> tuple[Server | None, bool]:
    """Bring the pseudo-server in line with the peer's state, and say whether the queue must be cut.

    Returns ``(row, moved)``: ``row`` is the peer's pseudo-server or ``None`` when it has none, and
    ``moved`` says the flag actually flipped here. The caller makes the cut **after** its commit, for
    the reason #277 states at its own guard — a queue action taken for a write that did not land would
    strand waiters over a row that is still in rotation.

    A pause is #141's narrowing, so it cuts the way a disable cuts (#406): work waiting for this row is
    released rather than left to time out on a federation nobody wants. A resume returns it. The row is
    left alone when the peer has none, because creating one here would put a catalog behind a peer that
    has proved no key.
    """
    server = await peer_server_row(db, peer.id or 0)
    if server is None:
        return None, False
    want_enabled = peer.state is PeerState.active
    if server.enabled == want_enabled:
        return server, False
    server.enabled = want_enabled
    db.add(server)
    log.info("peer_pseudo_server_state", peer_id=peer.id, handle=peer.handle,
             enabled=want_enabled)
    return server, True


def cut_peer_queue(server_id: int, enabled: bool) -> None:
    """Reverse or apply the #406 cut for a peer row whose switch just moved, after its commit."""
    if enabled:
        return_to_service(server_id)
    else:
        take_out_of_service(server_id, reason="peer paused")


async def sync_peer_server(db: AsyncSession, peer: Peer, server: Server) -> Server:
    """Follow the peer's address and label onto its existing row.

    The row is passed in rather than looked up: every caller has already found it, and a second read
    of the same fact would let the two disagree about which row is this peer's catalog.

    Only a verified peer has a row at all, so this never puts a dial target behind a peer that has
    proved nothing. The label rides along because one federation should read as one thing on both
    pages; the *name* never moves, since it is the namespace root (§4).

    #529 needs no call: the outbound client cache keys on the row's dial identity, so a new address is
    a new client on the next request rather than a stale socket to hunt down.
    """
    if server.engine_url != peer.base_url or server.display_name != peer.display_name:
        server.engine_url = peer.base_url
        server.display_name = peer.display_name
        db.add(server)
        log.info("peer_pseudo_server_synced", peer_id=peer.id, handle=peer.handle,
                 base_url=peer.base_url)
    return server


async def remove_peer_server(db: AsyncSession, peer: Peer) -> None:
    """Tombstone the peer's pseudo-server with the peer (§16.8).

    The same path a server delete takes: the dial target and the stored key go, the model rows and
    share grants go, and the row itself stays so ``RequestLog`` and ``ServerMetrics`` keep pointing at
    what they were attributed to. Leaving the row live would keep a dead federation routable under a
    handle that has already been released for reuse.
    """
    server = await peer_server_row(db, peer.id or 0)
    if server is None:
        return
    await tombstone_server(db, server.id or 0)
    log.info("peer_pseudo_server_tombstoned", peer_id=peer.id, handle=peer.handle)


async def open_missing_catalogs() -> int:
    """Give every verified peer that has no pseudo-server one, at startup (#1177 part 3).

    A peer verified before this commit shipped has a proved identity and no row: nothing else creates
    one, because the handshake is the only other caller and it will not run again on its own. The
    sweep is what makes an upgraded database reach the state `docs/peering.md` describes rather than
    leaving a peer ``active`` with nothing in it.

    It sweeps **verified** peers, not only ``active`` ones. A peer verified before part 3 and then
    paused would otherwise stay catalog-less through its resume: `set_peer_server_state` follows a row
    that exists and creates none, so a resumed peer would be ``active`` with nowhere to route. Each row
    is opened with ``enabled`` from the peer's own state, so a paused peer's catalog is dark and
    opening it is not the same act as putting a relationship back in rotation.

    A collision is logged and skipped, not raised: booting is not the moment to refuse a federation
    because someone else's machine holds the name, and the peer's route reports it to the operator.
    """
    opened = 0
    async with get_session_factory()() as session:
        peers = (
            await session.exec(
                select(Peer).where(
                    Peer.deleted_at.is_(None),
                    Peer.remote_instance_id.is_not(None),
                )
            )
        ).all()
        for peer in peers:
            if await peer_server_row(session, peer.id or 0) is not None:
                continue  # already catalogued: the sweep repairs, it does not re-write what exists
            try:
                await ensure_peer_server(session, peer, enabled=peer.state is PeerState.active)
            except PeerCatalogConflict as exc:
                log.warning("peer_catalog_name_taken", peer_id=peer.id, handle=peer.handle,
                            detail=str(exc))
                continue
            opened += 1
        await session.commit()
    if opened:
        log.info("peer_catalogs_opened", peers=opened)
    return opened


# ------------------------------------------------------------------------ the local catalog door (#1190)

# The door a peer's router reads our hosted models at. It sits on `/peering/v1` for the reason §8 of
# `docs/peering.md` gives for the other two peering routes: an admin token must not be able to act as
# whoever holds it (#822), and this is a machine-to-machine read, not an operator's page.
CATALOG_PATH = "/peering/v1/catalog"
CATALOG_INSTANCE_HEADER = "X-Buncha-Peer-Instance"
CATALOG_TIMESTAMP_HEADER = "X-Buncha-Peer-Timestamp"
CATALOG_SIGNATURE_HEADER = "X-Buncha-Peer-Signature"

# Why a peer row's probe is refused when the door does not answer. Named apart from #139's
# `nested_router_refused` because the operator's fix is different: that one is "this machine is wired
# at the wrong address", this one is "the other router is behind the release that added the door".
HEALTH_CAUSE_PEER_CATALOG = "peer_catalog_refused"

# The refusal an operator reads when a peer's router will not answer its catalog door. It names the
# version requirement rather than the transport, because a `404` here is not a network failure.
PEER_CATALOG_UNANSWERED = (
    "This peer's router did not answer GET /peering/v1/catalog, so its models are not ingested. "
    "That door is what says which models a router hosts rather than which it relays from elsewhere "
    "(#1190); a peer behind that release federates nothing until it is upgraded."
)


class PeerCatalogRefusal(Exception):
    """The catalog door cannot answer this caller, with the status and the sentence for its operator.

    The same three fields :class:`peering.handshake.HandshakeRefusal` carries, for the same reason: the
    route needs a status, the log needs a name to count on, and the operator needs a sentence. It is a
    separate class because `handshake.py` imports this module, and a refusal defined there would be a
    circular import for a condition that is not a handshake.
    """

    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


# Every caller that fails to prove itself gets this one sentence, and nothing else (#1192 review).
#
# Three things are wrong in three different ways behind it — no peer answers to that instance id, the
# stamp is outside the replay window, the signature does not match the key that peer published — and a
# body that named which would let anyone with a client dial the door with a stale timestamp and read
# back whether this router has verified a given instance id. That is a map of the peer table, and §4.3
# promises the door cannot be used to build one, for the same reason §7 refuses to map an unknown
# peering code to a reason. The distinction is not thrown away: it is the `reason` field, which
# `peering/routes.py` writes to the log, so an operator debugging their own peer's clock still learns
# which half failed. Only the wire answer is deliberately blunt.
CATALOG_UNAUTHENTICATED = "This caller did not prove it is a peer this router has verified."


def catalog_request_headers(identity: InstanceIdentity) -> dict[str, str]:
    """The headers that say *this router* is asking, for a peer's catalog door (#1190).

    Signed with our own instance key rather than with a shared secret: the peering code expires after a
    week and is what a handshake spends, while a catalog is read on every health cycle for as long as
    the relationship lasts. §2's ruling is that identity is a key, so the key is the credential.
    """
    stamp = str(int(utcnow().timestamp()))
    return {
        CATALOG_INSTANCE_HEADER: identity.instance_id,
        CATALOG_TIMESTAMP_HEADER: stamp,
        CATALOG_SIGNATURE_HEADER: sign_challenge(
            identity, catalog_request_message(identity.instance_id, stamp)),
    }


async def hosted_catalog(db: AsyncSession, instance_id: str, timestamp: str,
                         signature: str) -> dict:
    """The models **this router hosts**, answered to a peer that proved its identity (#1190).

    `/v1/models` is the wrong answer for a peer. It lists what its caller may request, and a peer's
    listing includes the ids that peer federates from a third router — so pulling it made federation
    depth 2 reachable: A ingests B's `c-handle/model`, advertises it as `b-handle/c-handle/model`, and
    A's users spend C's capacity through two queues on nobody's agreement (#1190, #1177 scope item 6's
    "advertise-local-only, so federation depth is always 1"). This door answers the hosted half only.

    Three rules decide who is answered:

    * **Identity.** The signature is checked against the `remote_public_key` the handshake recorded for
      the peer claiming that instance id, so a stranger with a captured header cannot read a fleet.
      An instance nobody has verified, a stale timestamp, and a bad signature all answer `401` with the
      same sentence (`CATALOG_UNAUTHENTICATED`): the door does not say which half failed, for the same
      reason §7 keeps an unknown peering code from being mapped — a differing body would make the door
      an oracle for which instance ids this router has verified. Which one failed is the log's.
    * **State.** A paused relationship answers `409`. The party holding the credential is the peer
      itself, and it needs to know our operator stopped federating.
    * **Hosting.** The set is the inviting account's **own hosted machines** — `authorized_servers` for
      that account, live status, an active owner and its own blacklist included, then narrowed to
      `Server.peer_id IS NULL` and `Server.owner_id == peer.owner_id`. Reusing that envelope is the
      point, because the catalog is what this router can actually serve rather than a second list that
      could disagree with its admission rules; the owner filter is what keeps it an *outbound* answer,
      since the envelope also carries machines another owner shared publicly and those are not this
      inviter's to hand to an outsider (#141, #1196). A virtual profile is left out because a pool is a
      routing construct rather than a model on a machine of ours.

    The entry shape is the OpenAI listing's, so the pulling side parses it with the same code it uses
    for `/v1/models` and `context_length`, `capabilities` and `reasoning_levels` arrive filled rather
    than being re-probed from a router that has no engine to probe.
    """
    peer = await _peer_by_instance(db, instance_id)
    if peer is None:
        log.warning("peer_catalog_refused", reason="peer_unknown",
                    instance_claimed=instance_id[:64])
        raise PeerCatalogRefusal(401, "peer_unknown", CATALOG_UNAUTHENTICATED)
    if not _stamp_is_live(timestamp):
        log.warning("peer_catalog_refused", reason="request_stale", peer_id=peer.id,
                    handle=peer.handle)
        raise PeerCatalogRefusal(401, "request_stale", CATALOG_UNAUTHENTICATED)
    try:
        verify_challenge(peer.remote_public_key or "",
                         catalog_request_message(instance_id, timestamp), signature)
    except PeerIdentityError as exc:
        log.warning("peer_catalog_refused", reason="signature_invalid", peer_id=peer.id,
                    handle=peer.handle)
        raise PeerCatalogRefusal(401, "signature_invalid", CATALOG_UNAUTHENTICATED) from exc
    if peer.state is PeerState.paused:
        raise PeerCatalogRefusal(409, "peer_paused",
                                 "This router's operator has paused the peer. Resume it to federate.")

    identity = await load_identity(db)
    if identity is None:
        raise PeerCatalogRefusal(503, "identity_unavailable",
                                 "This router has not minted its peering identity yet.")

    principal = KeyPrincipal(key_id=None, user_id=peer.owner_id, priority=None,
                             privacy_mode=False, is_admin=False)
    # Two filters, and the second is the consent one (#1196). `authorized_servers` is a **read** rule:
    # it answers which machines this account may request, and it deliberately includes machines another
    # owner set `share_scope == all`. Reused as an outbound answer that becomes a write nobody agreed
    # to — another account's hardware routing for an outside router under a handle its owner does not
    # control — which is #141's narrowing rule pointed the other way. A peer therefore carries what its
    # inviter **owns**, and an account that wants its own machine federated invites the peer itself.
    hosted = [s for s in await authorized_servers(db, principal)
              if s.peer_id is None and s.owner_id == peer.owner_id]
    data: list[dict] = []
    for entry in await advertised_entries(db, hosted, peer.owner_id, OPENAI):
        if entry.is_profile:
            continue  # a pool routes; it is not a model this router hosts (§4.3)
        caps, ctx = advertised_view(entry.rows, OPENAI)
        data.append({
            "id": entry.public_id, "object": "model", "owned_by": entry.owner,
            "created": int(entry.updated_at.timestamp()) if entry.updated_at else 0,
            "capabilities": caps, "context_length": ctx,
            "architecture": advertised_architecture(entry.rows),
            "reasoning_levels": advertised_reasoning_levels(entry.rows),
        })
    log.info("peer_catalog_served", peer_id=peer.id, handle=peer.handle, models=len(data))
    return {
        "object": "list", "data": data,
        # The catalogue's own shape version, so a peer can tell a hosted-only answer from the
        # `/v1/models` body it used to read, and so #1179's lease columns have a revision to compare.
        "catalog_format": "peer-catalog/1",
        "router_version": __version__,
        "instance_id": identity.instance_id,
        "generated_at": utcnow().isoformat(),
    }


async def _peer_by_instance(db: AsyncSession, instance_id: str) -> Peer | None:
    """The live peer that holds this instance id as proved, or ``None``.

    Looked up by the **proved** id rather than by handle: a handle is what our operator typed, and the
    instance id is what the handshake verified (§2.1). One live peer claims one instance, which
    `handshake._claim_instance` refuses to break, so this first() is never ambiguous.
    """
    if not instance_id:
        return None
    return (
        await db.exec(
            select(Peer).where(
                Peer.remote_instance_id == instance_id,
                Peer.deleted_at.is_(None),
                Peer.remote_public_key.is_not(None),
            )
        )
    ).first()


def _stamp_is_live(timestamp: str) -> bool:
    """Whether a catalog request's timestamp is inside :data:`CATALOG_SKEW` of this clock.

    A non-numeric stamp is not live rather than an error to report: the caller's answer is the same
    `401` as a stale one, and a `500` on a malformed header would make the door's failure mode depend
    on what a stranger sent.
    """
    try:
        sent = datetime.fromtimestamp(int(timestamp), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return False
    return abs((utcnow() - sent).total_seconds()) <= CATALOG_SKEW.total_seconds()
