"""#1190: the catalog door answers what this router **hosts**, so federation depth stays 1.

#1177 scope item 6 rules that a peer's catalog holds locally hosted models only. Reading
`GET /v1/models` broke that on the first commit that shipped a peer row: the wire listing answers what
its caller may request, and on a router that includes what it federates from somebody else. A's pull
of B's listing would store `c-box/mistral`, advertise it here as `b-handle/c-box/mistral`, and A's
users would spend C's capacity through two queues that neither operator agreed to — depth 2.

Five rules, each against that failure:

* **Only the hosted half.** A peer's own row and a virtual pool are both absent: one is another
  organisation's federation, the other is a routing construct rather than a model on a machine of ours.
* **Identity is the credential.** The door answers a caller that signed with the key its handshake
  proved, and refuses a stranger, an unverified instance, a bad signature and a stale request with the
  same `401`.
* **A closed relationship says so.** A paused peer gets `409`, because the party holding the credential
  is the peer itself and it needs to know our operator stopped federating.
* **The pull reads the door, not the wire listing.** Discovery stores what the door answered, and the
  federated id on `/v1/models` never reaches `ServerModel`.
* **A door that does not answer ingests nothing.** No fallback to another door: the alternative to a
  refused peer is a catalog with somebody else's models in it.
"""
from __future__ import annotations

import asyncio
import json
import os
from base64 import b64encode
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    Peer,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    VirtualProfile,
    utcnow,
)
from buncha_ai.peering.catalog import (
    CATALOG_INSTANCE_HEADER,
    CATALOG_PATH,
    CATALOG_SIGNATURE_HEADER,
    CATALOG_TIMESTAMP_HEADER,
    CATALOG_UNAUTHENTICATED,
    HEALTH_CAUSE_PEER_CATALOG,
)
from buncha_ai.peering.identity import CATALOG_SKEW, catalog_request_message, challenge_message
from buncha_ai.proxy import transport, upstream_clients
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.protocols import OPENAI
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
PEER_URL = "https://127.0.0.1:8443"
HOSTED_SERVER = "our-box"
HOSTED_MODEL = "llama-3"
# The door answers in public ids, the same spelling `/v1/models` uses: a peer stores them verbatim,
# so its own users ask for `<their-handle>/our-box/llama-3` and the namespacing composes.
HOSTED_PUBLIC = f"{HOSTED_SERVER}/{HOSTED_MODEL}"


@pytest.fixture(autouse=True)
def _ensure_schema():
    """Start the app once per test so create_all, the bootstrap admin and the identity row exist."""
    with TestClient(app):
        yield


def _clear() -> None:
    """Empty the fleet and the users this module may have filled, in foreign-key order."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            await session.exec(delete(ServerModel))
            await session.exec(delete(Server))
            await session.exec(delete(VirtualProfile))
            await session.exec(delete(Peer))
            await session.commit()

    asyncio.run(_go())


def _signed_in() -> TestClient:
    client = TestClient(app)
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    response = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                           "csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 303
    return client


def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


class _PeerRouter:
    """The peer's half: a keypair, the handshake that proves it, and the headers it reads with.

    It signs both messages with the same private key, which is the point of #1190's choice: the peering
    code is spent on the handshake and expires after a week, while the catalog is read on every health
    cycle for as long as the relationship lasts, so the read rides the identity instead.
    """

    def __init__(self) -> None:
        self.instance_id = str(uuid4())
        self.private = Ed25519PrivateKey.generate()
        self.public_key = b64encode(
            self.private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")

    def _sign(self, message: str) -> str:
        return b64encode(self.private.sign(message.encode("utf-8"))).decode("ascii")

    def verify_here(self, peer_id: int, code: str) -> None:
        """Prove this router to *our* router through the public door, the way a peer would."""
        with _signed_in() as client:
            nonce = client.post("/peering/v1/challenge", json={"code": code}).json()["nonce"]
            response = client.post("/peering/v1/handshake", json={
                "code": code,
                "instance_id": self.instance_id,
                "public_key": self.public_key,
                "nonce": nonce,
                "signature": self._sign(challenge_message(self.instance_id, nonce)),
            })
            assert response.status_code == 200, response.text

    def catalog_headers(self, *, skew_seconds: float = 0.0) -> dict[str, str]:
        """The signed read request, optionally sent from a clock that has drifted."""
        stamp = str(int((utcnow() + timedelta(seconds=skew_seconds)).timestamp()))
        return {
            CATALOG_INSTANCE_HEADER: self.instance_id,
            CATALOG_TIMESTAMP_HEADER: stamp,
            CATALOG_SIGNATURE_HEADER: self._sign(
                catalog_request_message(self.instance_id, stamp)),
        }


def _invite(handle: str) -> tuple[int, str]:
    with _signed_in() as client:
        response = client.post("/admin/api/v1/peers", json={"handle": handle, "base_url": PEER_URL})
        assert response.status_code == 201, response.text
        body = response.json()
        return int(body["id"]), body["peering_code"]


def _peer_connected(handle: str) -> _PeerRouter:
    """Invite, verify, and hand back the peer that can now read our door."""
    peer_id, code = _invite(handle)
    remote = _PeerRouter()
    remote.verify_here(peer_id, code)
    return remote


def _host_models(model_id: str = HOSTED_MODEL) -> None:
    """A machine of ours, online, answering one model: the half the door is allowed to show."""
    owner_id = _admin_id()

    async def _go() -> None:
        async with get_session_factory()() as session:
            server = Server(owner_id=owner_id, name="our-box", connect_mode=ConnectMode.direct,
                            engine_url="http://127.0.0.1:59999", status=ServerStatus.online)
            session.add(server)
            await session.commit()
            await session.refresh(server)
            session.add(ServerModel(server_id=server.id, model_id=model_id))
            await session.commit()

    asyncio.run(_go())


def _door(remote: _PeerRouter, **kwargs) -> httpx.Response:
    with TestClient(app) as client:
        return client.get(CATALOG_PATH, headers=remote.catalog_headers(**kwargs))


def _door_ids(body: dict) -> list[str]:
    return sorted(entry["id"] for entry in body["data"])


# ------------------------------------------------------------------------ what the door answers

def test_the_door_answers_a_verified_peer_with_the_models_this_router_hosts() -> None:
    """The hosted half, in the wire listing's own shape so the pull needs no second parser."""
    _clear()
    remote = _peer_connected("partner")
    _host_models()

    response = _door(remote)
    assert response.status_code == 200, response.text
    body = response.json()
    assert _door_ids(body) == [HOSTED_PUBLIC], (
        "the hosted model, in the public id this router already uses on its own wire")
    assert body["catalog_format"] == "peer-catalog/1", (
        "the shape version is how a peer tells a hosted-only answer from the /v1/models body")
    entry = body["data"][0]
    assert entry["object"] == "model" and entry["owned_by"] == HOSTED_SERVER


def test_the_door_leaves_out_what_this_router_itself_federates() -> None:
    """Depth stays 1: our own peer's models are not ours to hand on.

    This is the exact state the ticket was filed for. A second verified peer here stores
    `mistral` under its handle; if the door answered the wire listing, the first peer would ingest
    `second-partner/mistral` and route its users into a third organisation's queue.
    """
    _clear()
    first = _peer_connected("first-partner")
    _peer_connected("second-partner")

    async def _seed_federated() -> None:
        async with get_session_factory()() as session:
            peer = (await session.exec(select(Peer).where(Peer.handle == "second-partner"))).first()
            assert peer is not None
            server = (await session.exec(
                select(Server).where(Server.peer_id == peer.id))).first()
            assert server is not None
            server.status = ServerStatus.online
            session.add(server)
            session.add(ServerModel(server_id=server.id, model_id="mistral"))
            await session.commit()

    asyncio.run(_seed_federated())
    _host_models()

    body = _door(first).json()
    assert _door_ids(body) == [HOSTED_PUBLIC], (
        "a peer's answer is only what this router hosts, never what it relays onward")


def test_the_door_leaves_out_a_virtual_model() -> None:
    """A pool routes across machines; it is not a model this router hosts.

    Handing a profile to a peer would advertise an id whose members are chosen by *our* routing, on
    a wire where the peer has no idea a pool exists — and a peer's users could then steer our queue.
    """
    _clear()
    remote = _peer_connected("pool-watcher")
    _host_models()
    owner_id = _admin_id()

    async def _seed_profile() -> None:
        async with get_session_factory()() as session:
            session.add(VirtualProfile(owner_id=owner_id, name="fast-pool",
                                       entries_json=json.dumps([{"model": HOSTED_MODEL}])))
            await session.commit()

    asyncio.run(_seed_profile())

    ids = _door_ids(_door(remote).json())
    assert HOSTED_PUBLIC in ids, "the concrete model it pools is still hosted, and still listed"
    assert f"{ADMIN_USER}/fast-pool" not in ids, "the pool itself is a routing construct, not a host"


# ------------------------------------------------------------------------ who is answered

def test_the_door_refuses_every_caller_that_proves_nothing_with_one_body() -> None:
    """Four ways to fail the credential, one answer: the door cannot enumerate who is peered.

    §7's rule that an unknown peering code is not mapped to a reason, applied to a read. The three
    authentication failures are genuinely different — no peer answers to that instance id, the stamp is
    outside the replay window, the signature does not match the published key — and a body that said
    which would turn the door into an oracle: dial any instance id with a stale timestamp and read back
    whether this router has verified it. So all four refusals carry the same `detail`, and the
    distinction stays where an operator can read it — the `peer_catalog_refused` reason in the log.
    """
    _clear()
    remote = _peer_connected("partner")
    _host_models()

    stranger = _PeerRouter()
    forged = remote.catalog_headers()
    forged[CATALOG_SIGNATURE_HEADER] = b64encode(b"not-sig-not-sig-not-sig-not-sig-aaaa").decode()
    stale = remote.catalog_headers(skew_seconds=-CATALOG_SKEW.total_seconds() - 30)

    with TestClient(app) as client:
        refusals = {
            "no headers at all": client.get(CATALOG_PATH),
            "an instance nobody verified": client.get(CATALOG_PATH,
                                                    headers=stranger.catalog_headers()),
            "a verified peer, a forged signature": client.get(CATALOG_PATH, headers=forged),
            "a verified peer, a stale stamp": client.get(CATALOG_PATH, headers=stale),
        }
        for label, r in refusals.items():
            assert r.status_code == 401, (label, r.status_code, r.text)
            assert HOSTED_MODEL not in json.dumps(r.json()), f"{label} leaked the fleet"

        bodies = {r.json()["detail"] for r in refusals.values()}
        assert len(bodies) == 1, (
            "the door answered the four failures differently, so a caller can test whether an "
            f"instance id is peered here: {sorted(bodies)}")
        assert bodies == {CATALOG_UNAUTHENTICATED}


def test_the_door_refuses_a_bad_signature_from_a_verified_peer() -> None:
    """A verified relationship is not a shared secret anyone can sign with."""
    _clear()
    remote = _peer_connected("partner")
    _host_models()

    headers = remote.catalog_headers()
    headers[CATALOG_SIGNATURE_HEADER] = b64encode(b"not-sig-not-sig-not-sig-not-sig-aaaa").decode()
    with TestClient(app) as client:
        assert client.get(CATALOG_PATH, headers=headers).status_code == 401


def test_the_door_refuses_a_stale_request() -> None:
    """The timestamp window is the replay bound; the cost of a captured request is that window."""
    _clear()
    remote = _peer_connected("partner")
    _host_models()

    past = remote.catalog_headers(skew_seconds=-CATALOG_SKEW.total_seconds() - 30)
    with TestClient(app) as client:
        assert client.get(CATALOG_PATH, headers=past).status_code == 401


def test_a_paused_peer_is_told_the_relationship_is_closed() -> None:
    """`409`, not a silent `401`: the peer is the party holding the credential, and its operator has
    to learn that *our* side stopped federating rather than debugging a signature."""
    _clear()
    peer_id, code = _invite("partner")
    remote = _PeerRouter()
    remote.verify_here(peer_id, code)
    _host_models()

    with _signed_in() as client:
        assert client.patch(f"/admin/api/v1/peers/{peer_id}",
                            json={"state": "paused"}).status_code == 200

    response = _door(remote)
    assert response.status_code == 409, response.text
    assert HOSTED_MODEL not in json.dumps(response.json())


# ------------------------------------------------------------------------ the pulling side

def _peer_router_stub(monkeypatch, *, door_status: int = 200) -> tuple[list[str], list[dict]]:
    """A peer's router behind the ordinary outbound client: its door, and its wire listing.

    The two answers differ on purpose. `/peering/v1/catalog` holds only the models that box hosts;
    `/v1/models` also holds what that box federates from a third router. Whatever gets stored is
    therefore a measurement of which door discovery read.
    """
    dials: list[str] = []
    reads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        dials.append(f"{request.method} {request.url.path}")
        if request.url.path == CATALOG_PATH:
            reads.append(dict(request.headers))
            if door_status != 200:
                return httpx.Response(door_status, json={"detail": "no such door"})
            return httpx.Response(200, json={
                "object": "list", "catalog_format": "peer-catalog/1",
                "data": [{"id": "box-a/llama-3", "owned_by": "llama.cpp"},
                         {"id": "box-b/qwen-3", "owned_by": "vllm"}],
            })
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [
                {"id": "box-a/llama-3", "owned_by": "llama.cpp"},
                {"id": "box-b/qwen-3", "owned_by": "vllm"},
                {"id": "third-box/mistral", "owned_by": "partner's peer"},
            ]})
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json={"info": {"version": "0.2.1"},
                                             "paths": {"/admin/api/v1/servers": {}, "/v1/models": {}}})
        return httpx.Response(404, json={"detail": "not here"})

    def build(server: Server, protocol: str = OPENAI) -> httpx.AsyncClient:
        client = transport.build_client(server, protocol)
        client._transport = httpx.MockTransport(handler)
        return client

    monkeypatch.setattr(upstream_clients, "build_client", build)
    return dials, reads


def _peer_row(handle: str) -> Server:
    async def _go() -> Server:
        async with get_session_factory()() as session:
            peer = (await session.exec(select(Peer).where(Peer.handle == handle))).first()
            assert peer is not None
            row = (await session.exec(
                select(Server).where(Server.peer_id == peer.id))).first()
            assert row is not None
            return row

    return asyncio.run(_go())


def _stored_ids(server_id: int) -> list[str]:
    async def _go() -> list[str]:
        async with get_session_factory()() as session:
            return sorted(row.model_id for row in (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id))).all())

    return asyncio.run(_go())


def _live_ids(server_id: int) -> list[str]:
    """The ids the peer currently *holds*: tombstoned rows keep their attribution, not their routing."""
    async def _go() -> list[str]:
        async with get_session_factory()() as session:
            return sorted(row.model_id for row in (await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id,
                    ServerModel.deleted_at.is_(None)))).all())

    return asyncio.run(_go())


def _server_status(server_id: int) -> ServerStatus:
    async def _go() -> ServerStatus:
        async with get_session_factory()() as session:
            return (await session.get(Server, server_id)).status

    return asyncio.run(_go())


def test_the_pull_reads_the_catalog_door_and_stores_only_its_answer(monkeypatch) -> None:
    """The depth-1 rule enforced on the writing side: the federated id on the wire never lands.

    `/v1/models` in this stub lists a third router's model beside the two the peer hosts. Ingesting
    it is exactly the bug #1190 was filed for, so the assertion is about the stored rows rather than
    about which path was dialled — a header check alone would still pass if a later refactor read
    both doors and merged them.
    """
    _clear()
    _peer_connected("puller")
    server = _peer_row("puller")

    dials, reads = _peer_router_stub(monkeypatch)
    assert asyncio.run(discover_server(server.id or 0)) is True

    assert _stored_ids(server.id or 0) == ["box-a/llama-3", "box-b/qwen-3"]
    assert "GET " + CATALOG_PATH in dials
    assert reads, "the door was asked who is calling, not read as a public listing"
    assert reads[0][CATALOG_INSTANCE_HEADER.lower()], "our instance id travels with the read"
    assert reads[0][CATALOG_SIGNATURE_HEADER.lower()], "and it is signed with our peering key"


def test_a_peer_whose_door_does_not_answer_ingests_nothing(monkeypatch) -> None:
    """No fallback to `/v1/models`, because the only easier answer is the wrong one.

    A peer behind the release that added the door answers `404`. Reading its wire listing there would
    federate whatever that router relays, so the probe fails instead: no model rows, and the row reads
    degraded with the cause naming the peer's catalog (#1191's verdict, measured below).
    """
    _clear()
    _peer_connected("old-partner")
    server = _peer_row("old-partner")

    _peer_router_stub(monkeypatch, door_status=404)
    assert asyncio.run(discover_server(server.id or 0)) is False
    assert _stored_ids(server.id or 0) == [], (
        "a peer without the door federates nothing until it is upgraded")


def test_a_refused_door_tombstones_the_models_and_names_its_cause(monkeypatch) -> None:
    """#1191's ruling A: fail closed is a verdict on the row, not just an empty ingestion.

    The ids in the row came from a catalog the door used to answer. When the door stops answering,
    the verdict tombstones them — a peer whose router is behind the release must hold nothing, not
    the last list it could read — and the row reads degraded with the cause naming the peer's
    catalog rather than the probe count, because the fix is an upgrade on the other side.
    """
    _clear()
    _peer_connected("stale-partner")
    server = _peer_row("stale-partner")

    _peer_router_stub(monkeypatch)  # the door answers: the peer ingests first
    assert asyncio.run(discover_server(server.id or 0)) is True
    assert _live_ids(server.id or 0) == ["box-a/llama-3", "box-b/qwen-3"]

    _peer_router_stub(monkeypatch, door_status=404)  # the peer's router is behind the door
    with capture_logs() as logs:
        assert asyncio.run(discover_server(server.id or 0)) is False

    assert _live_ids(server.id or 0) == [], "fail closed: the peer holds no models"
    assert _stored_ids(server.id or 0) == ["box-a/llama-3", "box-b/qwen-3"], (
        "tombstoned, not deleted: the request ledger keeps its attribution (#88)")
    flips = [e for e in logs if e.get("event") == "server_health_changed"]
    assert flips and flips[-1]["new_status"] == "degraded", flips
    assert flips[-1]["cause"] == HEALTH_CAUSE_PEER_CATALOG
    assert flips[-1]["http_status"] == 404
    assert _server_status(server.id or 0) is ServerStatus.degraded


def test_a_peer_that_upgrades_regains_its_models_on_the_next_cycle(monkeypatch) -> None:
    """Fail closed is not a one-way door: the first cycle the door answers re-ingests (#88).

    The upgrade story option B was weighed against is the operator watching this row come back on its
    own — the tombstoned ids reappear live and the peer routes again without a second change here.
    """
    _clear()
    _peer_connected("upgrader")
    server = _peer_row("upgrader")

    _peer_router_stub(monkeypatch)
    assert asyncio.run(discover_server(server.id or 0)) is True
    _peer_router_stub(monkeypatch, door_status=404)
    assert asyncio.run(discover_server(server.id or 0)) is False
    assert _server_status(server.id or 0) is ServerStatus.degraded

    _peer_router_stub(monkeypatch)  # the peer upgraded: the door answers again
    assert asyncio.run(discover_server(server.id or 0)) is True
    assert _live_ids(server.id or 0) == ["box-a/llama-3", "box-b/qwen-3"], (
        "a tombstoned row that reappears is live again (#88)")
    assert _server_status(server.id or 0) is ServerStatus.online


# ------------------------------------------------------------------------ whose machines

def _other_account(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            existing = (await session.exec(select(User).where(User.username == username))).first()
            if existing is not None:
                return existing.id
            row = User(username=username, password_hash=hash_password("borrower-pass-1"),
                       is_admin=False)
            session.add(row)
            await session.commit()
            return row.id

    return asyncio.run(_go())


def _server_of(owner_id: int, name: str, model_id: str, scope: ShareScope) -> None:
    """A machine that answers, owned by someone, at a given share scope."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            server = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                            engine_url="http://127.0.0.1:59998", status=ServerStatus.online,
                            share_scope=scope)
            session.add(server)
            await session.commit()
            await session.refresh(server)
            session.add(ServerModel(server_id=server.id, model_id=model_id))
            await session.commit()

    asyncio.run(_go())


def test_a_machine_another_account_shared_publicly_is_not_federated() -> None:
    """`share_scope == all` grants use on *this* router's wire. It is not a licence to export.

    The door was answering the request envelope, and that envelope deliberately carries publicly
    shared machines, so inviting a peer published another account's hardware to an outside router
    under a handle its owner never controlled — #141's rule that no surface widens who may use
    someone else's object, applied outbound (#1196).
    """
    _clear()
    remote = _peer_connected("partner")
    _host_models()
    _server_of(_other_account("lender"), "lenders-box", "their-model", ShareScope.all)

    ids = _door_ids(_door(remote).json())
    assert ids == [HOSTED_PUBLIC], (
        "a peer carries what its inviter owns, not what its inviter is allowed to borrow")
    assert "lenders-box" not in json.dumps(_door(remote).json())


def test_the_inviter_can_federate_its_own_shared_machine() -> None:
    """The filter is about who owns the machine, not about who may request it.

    A server this account shares with everyone is still its own to federate; keeping it listed is
    what stops the fix from turning into a second sharing rule nobody asked for.
    """
    _clear()
    remote = _peer_connected("partner")
    _server_of(_admin_id(), "our-public-box", "shared-model", ShareScope.all)

    assert _door_ids(_door(remote).json()) == ["our-public-box/shared-model"]
