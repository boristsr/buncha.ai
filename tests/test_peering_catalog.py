"""#1177 stage 1, part 3: the pseudo-server a peer's catalog lives in, and who may touch it.

Four rules, each against the failure it exists for:

* **Verification is what opens the row.** A peer that has proved its key gets a `direct` server named
  after its handle; a peer that has not gets none, so "nothing routes until a key is proved" (§3) is
  enforced by there being nothing to route.
* **The row follows the peer.** Pausing takes it out of rotation, a resume puts it back, a re-point
  moves its address, and deleting the peer tombstones it with the peer (§16.8).
* **The Servers card cannot edit what the peer owns** (§4.1). A rename, a re-point and a lone delete of
  a federated row answer `409`, while its ordinary controls — sharing, availability, and the client key
  the peer's router accepts — keep working.
* **A federated id is only reachable by its full form** (#1186's ruling). A bare model id never
  matches a peer's row, so no request lands on another organisation's machines unless its caller
  named the peer.
"""
from __future__ import annotations

import asyncio
import os
from base64 import b64encode
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlmodel import select

from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.auth.tokens import generate_client_key, hash_token, key_prefix
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    EngineType,
    KeyPriority,
    Peer,
    PeerState,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.peering.catalog import (
    PeerCatalogConflict,
    ensure_peer_server,
    open_missing_catalogs,
)
from buncha_ai.peering.identity import challenge_message
from buncha_ai.proxy import transport, upstream_clients
from buncha_ai.proxy.admission import PEER_UNNAMED, AdmissionTrace
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.eligibility import resolve_candidates_full
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.proxy.protocols import OPENAI

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
PEER_URL = "https://127.0.0.1:8443"
PEER_HANDLE = "federation-partner"


@pytest.fixture(autouse=True)
def _ensure_schema():
    """Start the app once per test so create_all and the bootstrap admin exist before direct DB use."""
    with TestClient(app):
        yield


def _signed_in(username: str, password: str) -> TestClient:
    client = TestClient(app)
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    response = client.post("/login", data={"username": username, "password": password,
                                           "csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 303, f"{username} could not sign in ({response.status_code})"
    return client


def _admin() -> TestClient:
    return _signed_in(ADMIN_USER, ADMIN_PASS)


def _clear() -> None:
    """Empty the fleet this module may have filled.

    Every server goes, not only the peer rows: conftest recreates the schema per module (#148), so
    a plain box seeded by one test is this module's own state, and leaving it behind makes the next
    test's candidate list depend on which ran first.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            await session.exec(delete(ServerModel))
            await session.exec(delete(Server))
            await session.exec(delete(Peer))
            await session.commit()

    asyncio.run(_go())


def _user_id(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


class _RemoteRouter:
    """The peer's half of one handshake: a key, and a signature over this router's nonce."""

    def __init__(self) -> None:
        self.instance_id = str(uuid4())
        self.private = Ed25519PrivateKey.generate()
        self.public_key = b64encode(
            self.private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")

    def sign_for(self, instance_id: str, nonce: str) -> str:
        return b64encode(self.private.sign(challenge_message(instance_id, nonce).encode("utf-8"))).decode("ascii")


def _verify_through_the_door(client: TestClient, peer_id: int, code: str) -> None:
    """Prove a peer the way its router would: a challenge, then a signature over that nonce."""
    remote = _RemoteRouter()
    nonce = client.post("/peering/v1/challenge", json={"code": code}).json()["nonce"]
    response = client.post("/peering/v1/handshake", json={
        "code": code,
        "instance_id": remote.instance_id,
        "public_key": remote.public_key,
        "nonce": nonce,
        "signature": remote.sign_for(remote.instance_id, nonce),
    })
    assert response.status_code == 200, response.text
    assert client.get(f"/admin/api/v1/peers/{peer_id}").json()["state"] == "active"


def _invite(handle: str = PEER_HANDLE) -> tuple[int, str]:
    """Invite a peer through the admin route and hand back its id and shown-once code."""
    with _admin() as client:
        response = client.post("/admin/api/v1/peers", json={"handle": handle, "base_url": PEER_URL})
        assert response.status_code == 201, response.text
        body = response.json()
        return int(body["id"]), body["peering_code"]


def _peer_server(peer_id: int) -> Server | None:
    async def _go() -> Server | None:
        async with get_session_factory()() as session:
            return (
                await session.exec(
                    select(Server).where(Server.peer_id == peer_id, Server.deleted_at.is_(None))
                )
            ).first()

    return asyncio.run(_go())


def _all_servers() -> list[Server]:
    async def _go() -> list[Server]:
        async with get_session_factory()() as session:
            return list((await session.exec(select(Server))).all())

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(ServerModel(server_id=server_id, model_id=model_id))
            await session.commit()

    asyncio.run(_go())


def _bring_online(server_id: int) -> None:
    """Say the host answers, so a candidate list is about eligibility and not about health.

    A pseudo-server starts `offline` because nothing has probed it yet; these tests ask who *may*
    route, so the ordinary health verdict is written here rather than waited for.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(Server, server_id)
            assert row is not None
            row.status = ServerStatus.online
            session.add(row)
            await session.commit()

    asyncio.run(_go())


def _seed_plain_server(name: str, owner_id: int) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            server = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                            engine_url="http://127.0.0.1:59999")
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return server.id

    return asyncio.run(_go())


def _resolve(requested: str, user_id: int, trace: AdmissionTrace | None = None) -> list[str]:
    """The server names a request for `requested` would be routed to."""
    async def _go() -> list[str]:
        principal = KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                                 privacy_mode=False, is_admin=False)
        async with get_session_factory()() as session:
            cands, _profile = await resolve_candidates_full(session, principal, requested,
                                                            trace=trace)
            return [server.name for server, _model in cands]

    return asyncio.run(_go())


def _refuse(requested: str, user_id: int, trace: AdmissionTrace | None = None) -> int:
    """The status a request for `requested` earns, with its exclusion note filled into `trace`."""
    async def _go() -> int:
        principal = KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                                 privacy_mode=False, is_admin=False)
        async with get_session_factory()() as session:
            try:
                await resolve_candidates_full(session, principal, requested, trace=trace)
            except OpenAIAPIError as exc:
                return exc.status
            raise AssertionError(f"{requested} resolved, and should not have")

    return asyncio.run(_go())


# --------------------------------------------------------------------------- opening the row
def test_a_verified_peer_gets_a_server_named_after_its_handle():
    """The handshake is the only door to this row, and it is what §1 promised: routable as a server."""
    _clear()
    peer_id, code = _invite()
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)

    server = _peer_server(peer_id)
    assert server is not None, "verification opened no pseudo-server"
    assert server.name == PEER_HANDLE
    assert server.connect_mode is ConnectMode.direct
    assert server.engine_url == PEER_URL
    assert server.peer_id == peer_id
    assert server.enabled is True
    # A router behind the address, on purpose: #139's refusal is for an accidental nesting, and a peer
    # is the deliberate one.
    assert server.allow_nested_router is True
    assert server.max_concurrent == 0, "the remote router decides its own admission (#697)"
    assert server.residency_enabled is False
    # #1199: `specific`, because the tenant the peer's traffic arrives under reaches this row
    # through a `ServerUser` grant, and a grant is consulted only under that scope. The inviter
    # keeps routing either way — the owner is exempt from the scope checks — so this widens
    # nobody but the tenant the mint anchors.
    assert server.share_scope is ShareScope.specific
    assert server.owner_id == _user_id(ADMIN_USER)


def test_a_peer_that_has_not_verified_has_no_server_row():
    """An invite reserves a handle and nothing else: no row means no route, which is §3's rule."""
    _clear()
    peer_id, _code = _invite(handle="unverified-peer")
    assert _peer_server(peer_id) is None
    assert _all_servers() == []


def test_a_peer_verified_before_the_catalog_shipped_gets_one_at_boot():
    """The upgrade case: a proved peer with no row, which nothing else would ever create."""
    _clear()
    peer_id, _code = _invite(handle="upgraded-peer")

    async def _prove() -> None:
        async with get_session_factory()() as session:
            peer = await session.get(Peer, peer_id)
            assert peer is not None
            peer.remote_instance_id = "instance-of-an-old-peer"
            peer.remote_public_key = b64encode(b"\x01" * 32).decode("ascii")
            peer.state = PeerState.active
            session.add(peer)
            await session.commit()

    asyncio.run(_prove())
    assert _peer_server(peer_id) is None

    assert _sweep() == 1
    server = _peer_server(peer_id)
    assert server is not None and server.name == "upgraded-peer"
    # A second pass adds nothing: the sweep is a repair, not a creator of duplicates.
    assert _sweep() == 0
    assert len([s for s in _all_servers() if s.peer_id is not None]) == 1


def test_a_paused_peer_from_before_the_catalog_shipped_is_opened_disabled():
    """The upgrade gap #1189's review found: a verified peer that was paused never got a row.

    The boot sweep used to ask only for `state == active`, and `PATCH state: active` followed a row that
    existed and created none, so this peer came back `active` with nowhere to route — the invariant
    `docs/peering.md` §4.1 states, broken on a real upgraded database.
    """
    _clear()
    peer_id, _code = _invite(handle="paused-upgrade")
    _prove_paused(peer_id)
    assert _peer_server(peer_id) is None

    assert _sweep() == 1, "a verified peer is repaired whatever its state: a resume needs a row to follow"
    server = _peer_server(peer_id)
    assert server is not None and server.name == "paused-upgrade"
    assert server.enabled is False, (
        "opening a catalog is not the same act as putting a relationship back in rotation")

    with _admin() as client:
        resumed = client.patch(f"/admin/api/v1/peers/{peer_id}", json={"state": "active"})
        assert resumed.status_code == 200, resumed.text
    assert _peer_server(peer_id).enabled is True


def test_resuming_a_verified_peer_with_no_row_creates_one():
    """The repair on the route itself: a running router never re-runs the boot sweep."""
    _clear()
    peer_id, _code = _invite(handle="resumed-without-row")
    _prove_paused(peer_id)
    assert _peer_server(peer_id) is None

    with _admin() as client:
        resumed = client.patch(f"/admin/api/v1/peers/{peer_id}", json={"state": "active"})
        assert resumed.status_code == 200, resumed.text

    server = _peer_server(peer_id)
    assert server is not None, "an `active` peer must have somewhere to route, sweep or no sweep"
    assert server.enabled is True and server.engine_url == PEER_URL


def test_a_paused_peer_cannot_re_verify_and_its_resume_is_what_switches_the_catalog_on():
    """A peer paused after verification stays out of rotation until its own operator resumes it.

    The handshake refuses a paused peer on both doors (#141: an outside party holding the peering code
    must not widen a relationship this router's owner narrowed), so re-verification is not the way back
    in — and it is not needed, because `PATCH state: active` follows the row that already exists.
    """
    _clear()
    peer_id, code = _invite(handle="reverified")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        assert _peer_server(peer_id).enabled is True

        paused = client.patch(f"/admin/api/v1/peers/{peer_id}", json={"state": "paused"})
        assert paused.status_code == 200, paused.text
        assert _peer_server(peer_id).enabled is False

        refused = client.post("/peering/v1/challenge", json={"code": code})
        assert refused.status_code == 409, refused.text
        assert "paused" in refused.json()["detail"].lower()
        assert _peer_server(peer_id).enabled is False, (
            "a refusal changes nothing: the row the operator switched off stays off")

        back = client.patch(f"/admin/api/v1/peers/{peer_id}", json={"state": "active"})
        assert back.status_code == 200, back.text

    assert _peer_server(peer_id).enabled is True


def test_a_re_handshake_does_not_undo_the_operators_switch_on_the_row():
    """Verification puts a *new* catalog in rotation; it does not override an existing switch.

    The Servers card owns `enabled` on this row like on any machine (#33). A peer that re-handshakes
    after its operator rotated its identity therefore must not switch itself back into rotation over an
    operator's own decision — that would be the outside party widening a relationship (#141).
    """
    _clear()
    peer_id, code = _invite(handle="switched-off")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        server = _peer_server(peer_id)

        off = client.patch(f"/admin/api/v1/servers/{server.id}", json={"enabled": False})
        assert off.status_code == 200, off.text

        _verify_through_the_door(client, peer_id, code)

    assert _peer_server(peer_id).enabled is False


def test_a_name_already_held_by_a_machine_stops_the_catalog_not_the_boot():
    """The collision the guard cannot prevent: a machine that took the handle before it checked peers."""
    _clear()
    admin_id = _user_id(ADMIN_USER)
    peer_id, code = _invite(handle="taken-handle")
    # Seeded directly, because the invite guard would refuse this pairing through the route. A row
    # registered before peers were a holder is the case §4 leaves to the handshake to catch.
    _seed_plain_server("taken-handle", admin_id)

    with _admin() as client:
        nonce = client.post("/peering/v1/challenge", json={"code": code}).json()["nonce"]
        remote = _RemoteRouter()
        refused = client.post("/peering/v1/handshake", json={
            "code": code, "instance_id": remote.instance_id, "public_key": remote.public_key,
            "nonce": nonce, "signature": remote.sign_for(remote.instance_id, nonce),
        })
        assert refused.status_code == 409, refused.text
        assert "handle" in refused.json()["detail"].lower()

    peer = _peer_state(peer_id)
    assert peer is not PeerState.active, "a peer with no namespace must not read as federating"
    assert _peer_server(peer_id) is None


def test_the_boot_sweep_skips_a_peer_whose_handle_is_taken():
    """Startup reports a collision rather than refusing to boot over somebody else's machine name."""
    _clear()
    admin_id = _user_id(ADMIN_USER)
    peer_id, _code = _invite(handle="taken-at-boot")
    _seed_plain_server("taken-at-boot", admin_id)

    async def _activate_without_a_row() -> None:
        async with get_session_factory()() as session:
            row = await session.get(Peer, peer_id)
            assert row is not None
            row.state = PeerState.active
            row.remote_instance_id = "colliding-instance"
            row.remote_public_key = b64encode(b"\x02" * 32).decode("ascii")
            session.add(row)
            await session.commit()

    asyncio.run(_activate_without_a_row())
    assert _sweep() == 0
    assert _peer_server(peer_id) is None


def _prove_paused(peer_id: int) -> None:
    """Write a proof and pause the row, the way a peer verified before part 3 would look.

    Direct, because no route produces this state: part 2's handshake always made a peer `active`, and
    part 3's row is exactly what this database never got.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            peer = await session.get(Peer, peer_id)
            assert peer is not None
            peer.remote_instance_id = f"instance-{peer_id}"
            peer.remote_public_key = b64encode(b"\x02" * 32).decode("ascii")
            peer.verified_at = utcnow()
            peer.state = PeerState.paused
            session.add(peer)
            await session.commit()

    asyncio.run(_go())


def _sweep() -> int:
    """Run the boot sweep from a sync test: it opens the rows a peer verified before part 3."""
    return asyncio.run(open_missing_catalogs())


def _peer_state(peer_id: int) -> PeerState:
    async def _go() -> PeerState:
        async with get_session_factory()() as session:
            row = await session.get(Peer, peer_id)
            assert row is not None
            return row.state

    return asyncio.run(_go())


def test_the_pseudo_server_refuses_its_own_name_when_the_handle_is_taken():
    """The guard inside `ensure_peer_server`, named for the row it protects."""
    _clear()
    admin_id = _user_id(ADMIN_USER)
    _seed_plain_server("shadowed", admin_id)

    async def _go() -> None:
        async with get_session_factory()() as session:
            peer = Peer(owner_id=admin_id, handle="shadowed", base_url=PEER_URL,
                        state=PeerState.active, remote_instance_id="x", verified_at=None)
            session.add(peer)
            await session.commit()
            await session.refresh(peer)
            try:
                await ensure_peer_server(session, peer)
            except PeerCatalogConflict as exc:
                assert "handle" in str(exc).lower()
            else:
                raise AssertionError("a handle a machine holds let a second row take it")

    asyncio.run(_go())


# --------------------------------------------------------------------------- following the peer
def test_pausing_a_peer_takes_its_server_out_of_rotation():
    _clear()
    peer_id, code = _invite(handle="pausable")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        assert _peer_server(peer_id).enabled is True

        paused = client.patch(f"/admin/api/v1/peers/{peer_id}", json={"state": "paused"})
        assert paused.status_code == 200 and paused.json()["state"] == "paused"
        assert _peer_server(peer_id).enabled is False

        back = client.patch(f"/admin/api/v1/peers/{peer_id}", json={"state": "active"})
        assert back.status_code == 200
        assert _peer_server(peer_id).enabled is True


def test_repointing_a_peer_moves_its_server_address():
    _clear()
    peer_id, code = _invite(handle="repointed")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        moved = client.patch(f"/admin/api/v1/peers/{peer_id}",
                             json={"base_url": "https://127.0.0.1:9443"})
        assert moved.status_code == 200
    assert _peer_server(peer_id).engine_url == "https://127.0.0.1:9443"


def test_deleting_a_peer_tombstones_its_server_and_drops_its_models():
    _clear()
    peer_id, code = _invite(handle="departed")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        server = _peer_server(peer_id)
        _seed_model(server.id, "their-box/llama-3")

        assert client.delete(f"/admin/api/v1/peers/{peer_id}").status_code == 204

    tombstoned = next(s for s in _all_servers() if s.id == server.id)
    assert tombstoned.deleted_at is not None, "a dead federation must not stay routable"
    assert tombstoned.engine_url == "", "the dial target goes with the tombstone"
    async def _models_gone() -> int:
        async with get_session_factory()() as session:
            return len((await session.exec(
                select(ServerModel).where(ServerModel.server_id == server.id)
            )).all())

    assert asyncio.run(_models_gone()) == 0


def test_the_server_surface_cannot_rename_repoint_or_delete_a_peers_row():
    """A peer's name is its handle (§4) and its address is the peer's own — the Servers card owns neither."""
    _clear()
    peer_id, code = _invite(handle="untouchable")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        server = _peer_server(peer_id)

        renamed = client.patch(f"/admin/api/v1/servers/{server.id}", json={"name": "renamed-row"})
        assert renamed.status_code == 409, renamed.text
        assert "handle" in renamed.json()["detail"].lower()

        repointed = client.patch(f"/admin/api/v1/servers/{server.id}",
                                 json={"engine_url": "https://127.0.0.1:9999"})
        assert repointed.status_code == 409, repointed.text
        assert "/admin/api/v1/peers/" in repointed.json()["detail"]

        deleted = client.delete(f"/admin/api/v1/servers/{server.id}")
        assert deleted.status_code == 409, deleted.text
        assert "peer" in deleted.json()["detail"].lower()

        # An echoed name or URL is not an edit (#243), so the card keeps its other controls — and the
        # peer's own client key belongs here: this row is a `direct` server, so the ordinary engine-key
        # field is how its operator says "dial us with this credential".
        kept = client.patch(f"/admin/api/v1/servers/{server.id}",
                            json={"name": server.name, "engine_url": server.engine_url,
                                  "display_name": "Their gateway",
                                  "upstream_api_key": "sk-lr-their-key"})
        assert kept.status_code == 200, kept.text

    row = _peer_server(peer_id)
    assert row.deleted_at is None
    assert row.engine_url == PEER_URL
    assert row.display_name == "Their gateway"
    assert row.engine_api_key_enc, "the peer's inference credential is stored like any engine key"


# --------------------------------------------------------------------------- routing to a peer
def test_a_bare_model_id_never_reaches_a_peers_machines():
    """#1186's ruling: federated capacity is asked for by its full id, or not at all."""
    _clear()
    admin_id = _user_id(ADMIN_USER)
    peer_id, code = _invite(handle="federated")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        peer_server = _peer_server(peer_id)
        _seed_model(peer_server.id, "their-box/llama-3")
        local = _seed_plain_server("local-box", admin_id)
        _seed_model(local, "their-box/llama-3")
        _bring_online(peer_server.id)
        _bring_online(local)

        trace = AdmissionTrace()
        assert _resolve("their-box/llama-3", admin_id, trace) == ["local-box"], (
            "a bare id must not be served from another organisation's router")
        assert PEER_UNNAMED in trace.reason_codes(), "the note says why the peer was not used"

        named = _resolve("federated/their-box/llama-3", admin_id)
        assert named == ["federated"], "naming the peer is the one way in"


def test_a_federated_model_is_refused_as_unknown_when_no_local_box_has_it():
    """The refusal a caller gets is the ordinary one, with the peer exclusion on the note."""
    _clear()
    admin_id = _user_id(ADMIN_USER)
    peer_id, code = _invite(handle="onlypeer")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        peer_server = _peer_server(peer_id)
        _seed_model(peer_server.id, "nothing-local/llama-3")
        _bring_online(peer_server.id)

        trace = AdmissionTrace()
        assert _refuse("nothing-local/llama-3", admin_id, trace) == 404
        assert PEER_UNNAMED in trace.reason_codes()


def test_a_federated_model_appears_in_the_model_list_under_its_full_id():
    """Advertised ids are what a caller can ask for, so the handle has to be on them."""
    _clear()
    admin_id = _user_id(ADMIN_USER)
    peer_id, code = _invite(handle="listed")

    async def _mint() -> str:
        async with get_session_factory()() as session:
            plain = generate_client_key()
            session.add(ClientKey(user_id=admin_id, name="listing", key_hash=hash_token(plain),
                                  key_prefix=key_prefix(plain)))
            await session.commit()
            return plain

    key = asyncio.run(_mint())
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        peer_server = _peer_server(peer_id)
        _seed_model(peer_server.id, "their-box/llama-3")
        _bring_online(peer_server.id)

    listed = TestClient(app).get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["data"]] == ["listed/their-box/llama-3"]


# --------------------------------------------------------------------------- the refresh that fills the row
def _peer_router_stub(monkeypatch) -> tuple[list[str], list[str]]:
    """A peer's own router behind the ordinary outbound client, and what it was asked for.

    Patched at `build_client`, the cache's construction seam, so `client_for`, its handle bookkeeping
    and the credential decryption are the real ones and only the socket is replaced. The answer
    carries the #139 router fingerprint on purpose: `/openapi.json` advertising `/admin/api/v1/*` is
    the conclusive signal, so a peer row is probed exactly like a machine an operator mis-wired.

    The catalog is read at `/peering/v1/catalog`, not at `/v1/models` (#1190): the wire listing on a
    router answers what its callers may request, which includes what it federates from elsewhere. Both
    doors answer here so a pull that read the wrong one still shows up in `dials`.
    """
    dials: list[str] = []
    auth: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        dials.append(f"{request.method} {request.url.path}")
        auth.append(request.headers.get("authorization", ""))
        if request.url.path in ("/v1/models", "/peering/v1/catalog"):
            return httpx.Response(200, json={"data": [
                {"id": "box-a/llama-3", "owned_by": "llama.cpp"},
                {"id": "box-b/qwen-3", "owned_by": "vllm"},
            ]})
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json={"info": {"version": "0.2.1"},
                                             "paths": {"/admin/api/v1/servers": {}, "/v1/models": {}}})
        return httpx.Response(404, json={"detail": "not here"})

    def build(server: Server, protocol: str = OPENAI) -> httpx.AsyncClient:
        # The real construction, so the credential injection, the base URL and the timeout are the
        # shipped ones; only the socket is replaced.
        client = transport.build_client(server, protocol)
        client._transport = httpx.MockTransport(handler)
        return client

    monkeypatch.setattr(upstream_clients, "build_client", build)
    return dials, auth


def _model_ids(server_id: int) -> list[str]:
    async def _go() -> list[str]:
        async with get_session_factory()() as session:
            return [row.model_id for row in (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id)
            )).all()]

    return asyncio.run(_go())


def test_the_ordinary_discovery_cycle_is_what_fills_a_peer_row(monkeypatch):
    """Part 3 adds no loop: the health cycle's own probe is the catalog refresh (§4.1).

    This is the proof behind that claim, which the rest of the module takes for granted by writing
    `status` and model rows directly. A peer's row starts `offline`, and only a real probe — through
    `discover_server`, which is what `monitor/health.py` calls — should bring it online and put its
    advertised ids in `ServerModel`.
    """
    _clear()
    peer_id, code = _invite()
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        server = _peer_server(peer_id)
        assert server is not None and server.status is ServerStatus.offline, (
            "a peer's row starts unprobed: nothing has dialed it yet")
        pasted = client.patch(f"/admin/api/v1/servers/{server.id}",
                              json={"upstream_api_key": "sk-theirs"})
        assert pasted.status_code == 200, pasted.text

    dials, auth = _peer_router_stub(monkeypatch)
    assert asyncio.run(discover_server(server.id or 0)) is True

    row = _peer_server(peer_id)
    assert row is not None and row.status is ServerStatus.online, (
        "the same probe any engine gets is what says a peer answers")
    assert sorted(_model_ids(server.id or 0)) == ["box-a/llama-3", "box-b/qwen-3"], (
        "their ids are stored verbatim, so the public id on our wire is <handle>/<their id>")
    assert any(header == "Bearer sk-theirs" for header in auth), (
        "the credential the operator pasted is what dials the peer's door")
    assert "GET /peering/v1/catalog" in dials, (
        "the catalog itself is read at the identity-gated door, not at the wire listing (#1190)")
    assert "GET /openapi.json" in dials, "the row was fingerprinted, so #139's nesting check really ran"
    assert row.engine_type == EngineType.llm_router.value, (
        "the answer behind a peer address is detected as another buncha.ai, and kept anyway")


def test_a_peer_row_that_gives_up_the_nested_override_is_refused_like_any_nesting(monkeypatch):
    """The override on the row is what protects federation — discovery is not lenient about routers.

    An operator can clear `allow_nested_router` on the Servers card. #139 then applies to this row as
    it applies to a mis-wired machine: cached models go and the row is held degraded, because the
    alternative is routing into a second router's queue with nothing saying so.
    """
    _clear()
    peer_id, code = _invite(handle="nested-off")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        server = _peer_server(peer_id)
        assert server is not None

    async def _clear_override() -> None:
        async with get_session_factory()() as session:
            row = await session.get(Server, server.id)
            assert row is not None
            row.allow_nested_router = False
            session.add(row)
            await session.commit()

    asyncio.run(_clear_override())
    _peer_router_stub(monkeypatch)
    assert asyncio.run(discover_server(server.id or 0, force_reprobe=True)) is False

    row = _peer_server(peer_id)
    assert row is not None and row.status is ServerStatus.degraded, (
        "#139 refuses a router behind a row that no longer allows the nesting")
    assert _model_ids(server.id or 0) == [], "a refusal leaves no models to route into that queue"
