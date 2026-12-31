"""#1199's ruling, measured: the credential a peer's router presents at our `/v1`.

The 2026-12-29 ruling (A + 2 + medium) says the inbound half of federation is a synthetic tenant
account `peer_<handle>` owning no servers, with an ordinary client key minted under it at the `medium`
rung, on demand and out of band — and #1198's ticket lists what the tests must prove once the
credential lands. Each test here is one of those clauses:

* **The key routes.** A peer's router presenting the minted key resolves `<handle>/<their id>` end to
  end — through the grant, not around it — and the ledger row is attributed to the tenant, not to the
  operator who minted (#1198's acceptance criterion, and #133's "no silent attribution" applied to a
  federation).
* **The mint is a widening, so it is gated.** Owner only, `active` peers only, and a live account
  squatting the pinned tenant name is a refusal rather than something to route around.
* **The credential follows the federation.** Pausing darkens it (#406's rule applied to the account),
  resuming reopens it, and deleting the peer revokes it through the one account cascade — tombstoning
  the tenant so the name frees for a re-invite while the request history keeps its attribution.
* **Shown once, stored hashed, at the ruled rung.** The mint response is the only place the value
  exists; the row keeps a SHA-256, and the priority is `medium` — the `anonymous` rung is ruled out
  for peers entirely (#208).

The routing-scope question the ticket raised is answered by data, not code: the tenant reaches the
pseudo-server through the `share_scope=specific` grant #129 §3 names, and nothing in the request path
changed. The end-to-end test is the proof that the grant alone is enough.
"""
from __future__ import annotations

import asyncio
import json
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

from buncha_ai.auth.tokens import hash_token, key_prefix
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectionPin,
    KeyPriority,
    ModelBenchmark,
    Peer,
    RequestLog,
    ResponseState,
    RouteVerdict,
    Server,
    ServerMetrics,
    ServerModel,
    ServerStatus,
    ServerUser,
    ShareScope,
    User,
)
from buncha_ai.peering.identity import challenge_message
from buncha_ai.proxy import transport, upstream_clients
from buncha_ai.proxy.protocols import OPENAI
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.pins import pin_table
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
PEER_URL = "https://127.0.0.1:8443"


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


def _account(username: str, password: str) -> int:
    """An ordinary account, created directly so the test is about the mint, not about signup."""
    async def _go() -> int:
        async with get_session_factory()() as session:
            existing = (await session.exec(select(User).where(User.username == username))).first()
            if existing is not None:
                return existing.id
            row = User(username=username, password_hash=hash_password(password), is_admin=False)
            session.add(row)
            await session.commit()
            return row.id

    return asyncio.run(_go())


def _clear() -> None:
    """Empty the fleet and every tenant this module may have filled.

    Conftest recreates the schema per module (#148), so this module's own state is what the next test
    would otherwise inherit: peers and their pseudo-servers, the keys minted under tenants, the tenant
    accounts themselves, and the ledger rows this module's own requests wrote — which outlive the rows
    they name, so they go first.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            # The rows a served request leaves behind, first: they outlive the servers, keys and
            # accounts they name, and the foreign keys say so.
            await session.exec(delete(RequestLog))
            await session.exec(delete(RouteVerdict))
            await session.exec(delete(ServerMetrics))
            await session.exec(delete(ModelBenchmark))
            await session.exec(delete(ConnectionPin))
            await session.exec(delete(ResponseState))
            await session.exec(delete(ServerModel))
            await session.exec(delete(ServerUser))
            await session.exec(delete(Server))
            await session.exec(delete(Peer))
            await session.exec(delete(ClientKey).where(ClientKey.name.startswith("federation:")))
            await session.exec(delete(User).where(User.username.like("peer\\_%", escape="\\")))
            await session.commit()

    asyncio.run(_go())
    # The in-memory registries outlive the rows they measured: a metrics entry left behind rewrites
    # its server at the next shutdown, against a row this cleanup just deleted. Same module state as
    # the tables above, so it goes with them.
    metrics_registry.clear()
    pin_table.clear()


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


def _invite(handle: str) -> tuple[int, str]:
    """Invite a peer through the admin route and hand back its id and shown-once code."""
    with _admin() as client:
        response = client.post("/admin/api/v1/peers", json={"handle": handle, "base_url": PEER_URL})
        assert response.status_code == 201, response.text
        body = response.json()
        return int(body["id"]), body["peering_code"]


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


def _peer_server(peer_id: int) -> Server | None:
    async def _go() -> Server | None:
        async with get_session_factory()() as session:
            return (
                await session.exec(
                    select(Server).where(Server.peer_id == peer_id, Server.deleted_at.is_(None))
                )
            ).first()

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(ServerModel(server_id=server_id, model_id=model_id))
            await session.commit()

    asyncio.run(_go())


def _bring_online(server_id: int) -> None:
    """Say the peer's address answers, so admission is about eligibility and not about health."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(Server, server_id)
            assert row is not None
            row.status = ServerStatus.online
            session.add(row)
            await session.commit()

    asyncio.run(_go())


def _mint(client: TestClient, peer_id: int) -> dict:
    response = client.post(f"/admin/api/v1/peers/{peer_id}/federation-key")
    assert response.status_code == 201, response.text
    return response.json()


def _tenant_of(peer_id: int) -> User | None:
    async def _go() -> User | None:
        async with get_session_factory()() as session:
            row = await session.get(Peer, peer_id)
            assert row is not None
            return await session.get(User, row.tenant_user_id) if row.tenant_user_id else None

    return asyncio.run(_go())


def _peer_row(peer_id: int) -> Peer:
    async def _go() -> Peer:
        async with get_session_factory()() as session:
            row = await session.get(Peer, peer_id)
            assert row is not None
            return row

    return asyncio.run(_go())


def _engine_stub(monkeypatch) -> None:
    """The peer's router answering the dial our pseudo-server makes.

    Patched at `build_client`, the cache's construction seam, so `client_for`, its handle bookkeeping
    and the credential decryption are the real ones and only the socket is replaced — the same seam
    `test_peering_catalog.py`'s discovery stub uses. The chat answer is the ordinary completion shape;
    the point of the test is the admission in front of it, not the tokens behind it.
    """
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/chat/completions":
            body = json.loads(request.content)
            return httpx.Response(200, json={
                "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })
        return httpx.Response(404, json={"detail": "not here"})

    def build(server: Server, protocol: str = OPENAI) -> httpx.AsyncClient:
        client = transport.build_client(server, protocol)
        client._transport = httpx.MockTransport(handler)
        return client

    monkeypatch.setattr(upstream_clients, "build_client", build)


def _chat(key: str, model: str) -> httpx.Response:
    return TestClient(app).post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
    )


def _verified_peer_with_model(handle: str) -> tuple[int, str, Server, dict]:
    """The whole setup every end-to-end test starts from: invited, verified, minted, seeded, online."""
    peer_id, code = _invite(handle)
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        server = _peer_server(peer_id)
        assert server is not None
        _seed_model(server.id, "their-box/llama-3")
        _bring_online(server.id)
        body = _mint(client, peer_id)
    return peer_id, body["key"], server, body


# --------------------------------------------------------------------------- the key routes (#1198)
def test_the_federation_key_routes_a_peer_model_end_to_end(monkeypatch):
    """#1198's acceptance criterion: the minted credential resolves the federated id at our `/v1`.

    The whole inbound half in one request: the tenant's key authenticates, the grant on the
    `share_scope=specific` pseudo-server admits `<handle>/their-box/llama-3`, the dial reaches the
    peer's address, and the ledger row names the **tenant** — not the operator who minted the key —
    at the `medium` rung the ruling fixed.
    """
    _clear()
    handle = "e2e-peer"
    peer_id, key, server, _body = _verified_peer_with_model(handle)
    tenant = _tenant_of(peer_id)
    assert tenant is not None and tenant.username == f"peer_{handle}"

    _engine_stub(monkeypatch)
    response = _chat(key, f"{handle}/their-box/llama-3")
    assert response.status_code == 200, response.text

    # The tenant owns no servers — the ruling's first "not in question" (#1199): a federation is not
    # an account with capacity, it is an account with a grant.
    async def _owned() -> list[int]:
        async with get_session_factory()() as session:
            return list((await session.exec(
                select(Server).where(Server.owner_id == tenant.id)
            )).all())

    assert asyncio.run(_owned()) == []
    grants = asyncio.run(_grants(server.id, tenant.id))
    assert len(grants) == 1, "the grant #129 §3 names is what carries the tenant, and only once"

    # The ledger: attributed to the tenant, at the ruled rung, for the full id that was asked.
    asyncio.run(flush_logs())

    async def _rows() -> list[RequestLog]:
        async with get_session_factory()() as session:
            return list((await session.exec(
                select(RequestLog).where(
                    RequestLog.model_requested == f"{handle}/their-box/llama-3",
                    RequestLog.user_id == tenant.id,
                )
            )).all())

    rows = asyncio.run(_rows())
    assert len(rows) == 1, f"the request should have left exactly one tenant-attributed row: {rows}"
    assert rows[0].status == 200
    assert rows[0].key_priority == KeyPriority.medium, "the rung the 2026-12-29 ruling fixed"
    assert rows[0].server_id == server.id


async def _grants(server_id: int, user_id: int) -> list[ServerUser]:
    async with get_session_factory()() as session:
        return list((await session.exec(
            select(ServerUser).where(ServerUser.server_id == server_id, ServerUser.user_id == user_id)
        )).all())


def test_a_second_mint_rotates_like_a_key_and_reuses_the_tenant():
    """The tenant is created at the first mint and reused after, so rotation is the ordinary kind.

    A second mint adds a key under the same account — mint a new one, revoke the old, no second
    identity — and the grant is anchored once: two keys, one `ServerUser` row, one tenant.
    """
    _clear()
    peer_id, code = _invite("rotate-peer")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        first = _mint(client, peer_id)
        second = _mint(client, peer_id)

    assert first["key"] != second["key"], "two mints are two credentials, shown once each"
    peer = _peer_row(peer_id)
    tenant_id = peer.tenant_user_id
    assert tenant_id is not None
    tenant = _tenant_of(peer_id)
    assert tenant is not None and tenant.username == "peer_rotate-peer"

    async def _keys() -> list[ClientKey]:
        async with get_session_factory()() as session:
            return list((await session.exec(
                select(ClientKey).where(ClientKey.user_id == tenant_id)
            )).all())

    keys = asyncio.run(_keys())
    assert len(keys) == 2
    server = _peer_server(peer_id)
    assert len(asyncio.run(_grants(server.id, tenant_id))) == 1


def test_the_shown_key_is_stored_only_as_a_hash_at_the_medium_rung():
    """Shown once, hashed like every other credential, at the rung the ruling fixed.

    The mint response is the only place the value exists: the row keeps `hash_token(raw)` and the
    prefix, never the key itself — #325's precedent for a shown-once credential applied to the
    inbound half. And the priority is `medium`: the `anonymous` rung is ruled out for peers (#208),
    so the key is an ordinary hand-minted rung, not a keyless one.
    """
    _clear()
    peer_id, code = _invite("hash-peer")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        body = _mint(client, peer_id)

    raw = body["key"]
    assert raw.startswith("sk-lr-"), "an ordinary client key, the shape the proxy door already resolves"
    assert body["priority"] == KeyPriority.medium.value
    assert body["name"] == "federation:hash-peer"

    async def _row() -> ClientKey:
        async with get_session_factory()() as session:
            return (await session.exec(
                select(ClientKey).where(ClientKey.name == "federation:hash-peer")
            )).first()

    row = asyncio.run(_row())
    assert row.key_hash == hash_token(raw)
    assert row.key_prefix == key_prefix(raw)
    assert raw not in (row.key_hash, row.key_prefix)
    assert row.privacy_mode is False, "the tenant's whole point is reaching servers it does not own"


# --------------------------------------------------------------------------- the mint's gates
def test_minting_is_refused_until_the_peer_has_handshook():
    """The grant lands on a pseudo-server an unverified peer does not have, so `invited` is a 409.

    Minting is the widening #141 reserves, and an unverified peer has nowhere to route: the handshake
    is what opens the row, and the key is what opens the door — in that order.
    """
    _clear()
    peer_id, _code = _invite("pending-peer")
    with _admin() as client:
        response = client.post(f"/admin/api/v1/peers/{peer_id}/federation-key")
    assert response.status_code == 409
    assert "active peer" in response.json()["detail"]
    assert _peer_row(peer_id).tenant_user_id is None, "a refused mint creates no tenant"


def test_a_stranger_and_an_administrator_are_refused_the_mint():
    """Owner only: a foreign peer is a 404, and an administrator holding the row is a 403.

    The mint hands another router a credential into this account's advertised models — the widening
    #822 reserves for the account's own operator — so the narrowing rule an administrator gets on
    pause and delete does not reach it. The stranger never learns the peer exists; the administrator
    is told precisely why.
    """
    _clear()
    owner_id = _account("mint-owner", "mint-owner-pass-1")
    stranger_id = _account("mint-stranger", "mint-stranger-pass-1")
    with _signed_in("mint-owner", "mint-owner-pass-1") as owner:
        response = owner.post("/admin/api/v1/peers",
                              json={"handle": "guarded-peer", "base_url": PEER_URL})
        assert response.status_code == 201, response.text
        peer_id = int(response.json()["id"])
        with _admin() as admin:
            _verify_through_the_door(admin, peer_id, response.json()["peering_code"])
    assert owner_id != stranger_id

    stranger = _signed_in("mint-stranger", "mint-stranger-pass-1")
    refused = stranger.post(f"/admin/api/v1/peers/{peer_id}/federation-key")
    assert refused.status_code == 404, "a foreign peer answers the same as a missing one (#141)"

    admin = _admin()
    refused_by_admin = admin.post(f"/admin/api/v1/peers/{peer_id}/federation-key")
    assert refused_by_admin.status_code == 403, "an administrator may narrow, never mint (#141)"
    assert "owner" in refused_by_admin.json()["detail"].lower()
    assert _peer_row(peer_id).tenant_user_id is None, "neither refusal created a tenant"


def test_a_live_account_squatting_the_tenant_name_is_refused():
    """The ruling pins `peer_<handle>`, so a squatter is a refusal rather than something to route around.

    The handle was legal at invite — `squat-peer` is not `peer_squat-peer` — so the collision is only
    knowable at the mint, where #822's rule applies: a credential is created by the account's own
    operator, not by whatever spelling happened to be free. The fix the refusal names is the operator's
    to make: remove the squatter, or re-invite under a different handle.
    """
    _clear()
    peer_id, code = _invite("squat-peer")
    _account("peer_squat-peer", "squatter-pass-1")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        response = client.post(f"/admin/api/v1/peers/{peer_id}/federation-key")
    assert response.status_code == 409
    assert "peer_<handle>" in response.json()["detail"]
    assert _peer_row(peer_id).tenant_user_id is None


def test_the_mint_repairs_a_pseudo_server_that_predates_the_grant():
    """A row created before #1199 carries the old default scope, where a grant would be dead weight.

    The mint consults the scope and repairs it to `specific` in the same act as the grant, so a peer
    verified before this shipped routes for its tenant on the first mint — no migration, and no second
    door for the operator to find. The owner keeps routing either way; the repair widens nobody but
    the tenant.
    """
    _clear()
    peer_id, code = _invite("legacy-peer")
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        server = _peer_server(peer_id)
        assert server.share_scope is ShareScope.specific, "a fresh row already carries the scope"

        async def _age_the_row() -> None:
            async with get_session_factory()() as session:
                row = await session.get(Server, server.id)
                row.share_scope = ShareScope.owner
                session.add(row)
                await session.commit()

        asyncio.run(_age_the_row())
        _mint(client, peer_id)

    assert _peer_server(peer_id).share_scope is ShareScope.specific


def test_the_mint_preserves_an_explicit_all_scope(monkeypatch):
    """The repair fires only on the `owner` default: an explicit `all` is never narrowed by a mint.

    A pseudo-server whose operator set `share_scope = all` admitted every account to the peer's
    federated models; a mint that quietly narrowed the row to `specific` would cut all of those
    accounts off the moment the owner minted the peer's key. Under `all` the tenant already
    reaches the models through the existing read envelope, so the mint leaves the scope alone and
    the grant it adds is harmless there — the tenant still routes.
    """
    _clear()
    handle = "all-peer"
    peer_id, code = _invite(handle)
    with _admin() as client:
        _verify_through_the_door(client, peer_id, code)
        server = _peer_server(peer_id)
        assert server is not None
        _seed_model(server.id, "their-box/llama-3")
        _bring_online(server.id)

        async def _open_the_scope() -> None:
            async with get_session_factory()() as session:
                row = await session.get(Server, server.id)
                row.share_scope = ShareScope.all
                session.add(row)
                await session.commit()

        asyncio.run(_open_the_scope())
        body = _mint(client, peer_id)

    assert _peer_server(peer_id).share_scope is ShareScope.all, "an explicit `all` survives the mint"

    _engine_stub(monkeypatch)
    response = _chat(body["key"], f"{handle}/their-box/llama-3")
    assert response.status_code == 200, response.text


# --------------------------------------------------------------------------- the credential follows the federation
def test_pausing_darkens_the_key_and_resuming_reopens_it(monkeypatch):
    """#406's rule applied to the account: a paused federation's credential answers `401`.

    Pausing deactivates the tenant and drops its cached principals after the commit (#959's
    ordering), so the key is dark at the door the moment the pause lands — not eventually dark as a
    cache ages out. Resuming reactivates and needs no eviction: a refused key is never cached, so
    the next lookup is already honest.
    """
    _clear()
    handle = "pause-peer"
    peer_id, key, _server, _body = _verified_peer_with_model(handle)
    _engine_stub(monkeypatch)
    model = f"{handle}/their-box/llama-3"

    assert _chat(key, model).status_code == 200

    with _admin() as client:
        paused = client.patch(f"/admin/api/v1/peers/{peer_id}", json={"state": "paused"})
        assert paused.status_code == 200, paused.text
    dark = _chat(key, model)
    assert dark.status_code == 401, "a paused federation must not still be dialable"
    assert dark.json()["error"]["type"] == "authentication_error"

    with _admin() as client:
        resumed = client.patch(f"/admin/api/v1/peers/{peer_id}", json={"state": "active"})
        assert resumed.status_code == 200, resumed.text
    assert _chat(key, model).status_code == 200, "resume reopens the federation, key and all"


def test_deleting_the_peer_revokes_the_key_and_frees_the_tenant_name(monkeypatch):
    """The tombstone takes the credential out of rotation, exactly as it takes out both codes.

    Deleting a peer runs the one account cascade on the tenant: keys revoked, account tombstoned and
    renamed — so the deleted relationship is not dialable on our `/v1`, the tenant name frees for a
    re-invite, and the request history keeps its attribution (#168's rule, applied to a federation).
    """
    _clear()
    handle = "delete-peer"
    peer_id, key, _server, _body = _verified_peer_with_model(handle)
    _engine_stub(monkeypatch)
    model = f"{handle}/their-box/llama-3"
    tenant = _tenant_of(peer_id)
    assert tenant is not None

    with _admin() as client:
        gone = client.delete(f"/admin/api/v1/peers/{peer_id}")
        assert gone.status_code == 204, gone.text

    dead = _chat(key, model)
    assert dead.status_code == 401, "a tombstoned federation must not stay dialable"

    async def _tomb() -> tuple[str, bool, bool]:
        async with get_session_factory()() as session:
            row = await session.get(User, tenant.id)
            key_row = (await session.exec(
                select(ClientKey).where(ClientKey.user_id == tenant.id)
            )).first()
            return row.username, row.deleted_at is not None, key_row.revoked_at is not None

    username, tombstoned, key_revoked = asyncio.run(_tomb())
    assert tombstoned and key_revoked
    assert username != f"peer_{handle}", "the tombstone renames, so the name frees for a re-invite"

    # The name is free again: the same handle invites, verifies and mints a fresh tenant.
    new_peer_id, code = _invite(handle)
    with _admin() as client:
        _verify_through_the_door(client, new_peer_id, code)
        fresh_server = _peer_server(new_peer_id)
        _seed_model(fresh_server.id, "their-box/llama-3")
        _bring_online(fresh_server.id)
        fresh = _mint(client, new_peer_id)
    assert fresh["key"] != key
    new_tenant = _tenant_of(new_peer_id)
    assert new_tenant is not None and new_tenant.id != tenant.id
    assert _chat(fresh["key"], model).status_code == 200


def test_the_peering_code_is_still_not_a_wire_credential():
    """#1199 adds a credential; it does not repurpose the invite secret (#1198's first clause).

    The peering code is spent on one handshake and expires; the proxy door resolves a bearer among
    client keys, and the code has no row there. Presenting it at `/v1` is still `401` — the
    federation key is the only credential a peer's router may present, and this is the line the two
    must not blur.
    """
    _clear()
    _peer_id, code = _invite("code-peer")
    listing = TestClient(app).get("/v1/models", headers={"Authorization": f"Bearer {code}"})
    assert listing.status_code == 401
    assert listing.json()["error"]["type"] == "authentication_error"