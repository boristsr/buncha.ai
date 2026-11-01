"""Soft-delete guarantees (§16.8): tombstoning preserves analytics attribution,
anonymizes users and servers, revokes keys, and excludes tombstones from routing.

These complement the Phase 8 admin tests, which cover the CRUD surface; here we assert
the *invariants* the redesign is for — stats are never destroyed by a delete.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlmodel import select

from llm_router import models
from llm_router.auth.keys import KeyPrincipal, authenticate_client_key, clear_key_cache
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ProfileUser,
    RequestLog,
    Server,
    ServerMetrics,
    ShareScope,
    User,
    VirtualProfile,
)
from llm_router.proxy.eligibility import accessible_profiles, authorized_servers
from llm_router.security import hash_password, sha256_hex

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- helpers
def _ensure_admin() -> int:
    """Guarantee the schema + bootstrap admin exist; return the admin id."""

    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(models.User).where(models.User.username == ADMIN_USER))).first()
            if admin is None:
                admin = models.User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            return admin.id

    return asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf")


def _create_direct_server(client: TestClient) -> int:
    srv = client.post(
        "/admin/api/v1/servers",
        json={"name": f"sd-{uuid.uuid4().hex[:8]}", "connect_mode": "direct",
              "engine_url": "http://127.0.0.1:9/"},
    )
    assert srv.status_code == 201
    return srv.json()["id"]


def _seed_stats(server_id: int, *, user_id: int | None = None, key_id: int | None = None) -> None:
    """Attach a ServerMetrics row and a RequestLog to a server (analytics that must survive)."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(ServerMetrics(server_id=server_id))
            session.add(RequestLog(user_id=user_id, key_id=key_id, server_id=server_id,
                                   model_requested="m", status=200))
            await session.commit()

    asyncio.run(_go())


def _fetch_server(server_id: int) -> Server | None:
    async def _go() -> Server | None:
        factory = get_session_factory()
        async with factory() as session:
            return await session.get(Server, server_id)

    return asyncio.run(_go())


def _fetch_user(user_id: int) -> models.User | None:
    async def _go() -> models.User | None:
        factory = get_session_factory()
        async with factory() as session:
            return await session.get(models.User, user_id)

    return asyncio.run(_go())


def _metrics_for(server_id: int) -> list[ServerMetrics]:
    async def _go() -> list[ServerMetrics]:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(
                select(ServerMetrics).where(ServerMetrics.server_id == server_id)
            )).all()

    return asyncio.run(_go())


def _logs_for_server(server_id: int) -> list[RequestLog]:
    async def _go() -> list[RequestLog]:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(
                select(RequestLog).where(RequestLog.server_id == server_id)
            )).all()

    return asyncio.run(_go())


# --------------------------------------------------------------------------- server tombstone
def test_server_tombstone_preserves_stats_and_wipes_secrets():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        server_id = _create_direct_server(client=c)
        _seed_stats(server_id)

        assert c.delete(f"/admin/api/v1/servers/{server_id}").status_code == 204

    server = _fetch_server(server_id)
    assert server is not None, "tombstoned server row must survive"
    assert server.deleted_at is not None
    assert server.engine_url == ""            # dial target wiped
    assert server.engine_api_key_enc is None  # upstream key wiped
    assert server.tunnel_token_hash is None   # tunnel key wiped

    # Stats survive and stay attributed.
    assert len(_metrics_for(server_id)) == 1
    logs = _logs_for_server(server_id)
    assert logs and all(log.server_id == server_id for log in logs)


def test_server_tombstone_excluded_from_routing():
    _ensure_admin()
    admin_id = _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        server_id = _create_direct_server(client=c)

        async def _seed_model() -> None:
            factory = get_session_factory()
            async with factory() as session:
                session.add(models.ServerModel(server_id=server_id, model_id="elig-model"))
                await session.commit()

        asyncio.run(_seed_model())

        principal = KeyPrincipal(key_id=1, user_id=admin_id, priority=KeyPriority.medium,
                                 privacy_mode=False, is_admin=True)

        async def _eligible() -> list[int]:
            factory = get_session_factory()
            async with factory() as session:
                return [s.id for s in await authorized_servers(session, principal)]

        assert server_id in asyncio.run(_eligible())

        assert c.delete(f"/admin/api/v1/servers/{server_id}").status_code == 204
        # After tombstone the hot path no longer sees the server.
        assert server_id not in asyncio.run(_eligible())


def test_tombstoned_server_rejects_mutation():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        server_id = _create_direct_server(client=c)
        assert c.delete(f"/admin/api/v1/servers/{server_id}").status_code == 204
        # A tombstoned server cannot be edited or re-tokenized.
        assert c.patch(f"/admin/api/v1/servers/{server_id}", json={"name": "x"}).status_code == 410
        assert c.post(f"/admin/api/v1/servers/{server_id}/regenerate-token").status_code == 410


# --------------------------------------------------------------------------- user deactivate
def _seed_user_stack(user_id: int) -> dict:
    """Give a user a server, key, metrics, and a request log attributed to all three."""
    raw = "sk-lr-" + uuid.uuid4().hex

    async def _go() -> dict:
        factory = get_session_factory()
        async with factory() as session:
            server = Server(
                owner_id=user_id, name=f"sd-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:9/", engine_api_key_enc="secret-blob",
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            key = ClientKey(user_id=user_id, name="k", key_hash=sha256_hex(raw), key_prefix="sk-lr-x")
            session.add(key)
            await session.commit()
            await session.refresh(key)
            session.add(ServerMetrics(server_id=server.id))
            session.add(RequestLog(user_id=user_id, key_id=key.id, server_id=server.id,
                                   model_requested="m", status=200))
            await session.commit()
            return {"server_id": server.id, "key_id": key.id, "raw": raw}

    return asyncio.run(_go())


def test_user_deactivate_anonymizes_and_preserves_stats():
    _ensure_admin()
    username = f"sduser-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        created = c.post("/admin/api/v1/users",
                         json={"username": username, "password": "passw0rd123", "email": "a@b.com"})
        uid = created.json()["id"]
        stack = _seed_user_stack(uid)

        # The key authenticates while the account is live.
        clear_key_cache()

        async def _auth() -> bool:
            factory = get_session_factory()
            async with factory() as session:
                return await authenticate_client_key(stack["raw"], session) is not None

        assert asyncio.run(_auth()) is True

        assert c.delete(f"/admin/api/v1/users/{uid}").status_code == 204

    user = _fetch_user(uid)
    assert user is not None, "deactivated user row must survive"
    assert user.deleted_at is not None
    assert user.is_active is False
    assert user.is_admin is False
    assert user.email is None
    assert user.username.startswith("deleted-") and user.username != username

    # Key is revoked but kept; server is tombstoned but kept.
    async def _check_dependents() -> tuple[bool, bool]:
        factory = get_session_factory()
        async with factory() as session:
            key = await session.get(ClientKey, stack["key_id"])
            server = await session.get(Server, stack["server_id"])
            return key is not None and key.revoked_at is not None, server is not None and server.deleted_at is not None

    key_revoked, server_tombstoned = asyncio.run(_check_dependents())
    assert key_revoked and server_tombstoned

    # The deactivated key no longer authenticates.
    clear_key_cache()
    assert asyncio.run(_auth()) is False

    # Stats survive and keep full attribution (user / key / server).
    assert len(_metrics_for(stack["server_id"])) == 1
    logs = _logs_for_server(stack["server_id"])
    assert logs and all(
        log.user_id == uid and log.key_id == stack["key_id"] and log.server_id == stack["server_id"]
        for log in logs
    )


def test_deactivated_user_cannot_be_reactivated_or_edited():
    _ensure_admin()
    username = f"sduser2-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = c.post("/admin/api/v1/users", json={"username": username, "password": "passw0rd123"}).json()["id"]
        assert c.delete(f"/admin/api/v1/users/{uid}").status_code == 204
        # A tombstoned account is inert: no edit, no reactivation, no re-delete.
        assert c.patch(f"/admin/api/v1/users/{uid}", json={"is_active": True}).status_code == 410
        assert c.delete(f"/admin/api/v1/users/{uid}").status_code == 410
        # SSR toggle refuses to resurrect it.
        toggle = c.post(f"/users/{uid}/toggle-active", data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert toggle.status_code == 303
        assert _fetch_user(uid).is_active is False


# --------------------------------------------------------------------------- list filters
def test_disable_flushes_key_cache_immediately_both_surfaces():
    """#168 gap 4: both disable surfaces (REST PATCH, SSR toggle) flush the process-local
    key cache, so a disabled account's client keys stop authenticating immediately instead
    of riding the warm ≤60 s cache that short-circuits the DB's inactive-owner rejection.
    Each surface is verified against its own warmed key: the second key is re-warmed after
    the first flush so the web-toggle assertion proves the web path's own flush."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        uids, raws = [], []
        for label in ("rest", "ssr"):
            created = c.post("/admin/api/v1/users", json={
                "username": f"sdcache-{label}-{uuid.uuid4().hex[:8]}", "password": "passw0rd123"})
            uid = created.json()["id"]
            uids.append(uid)
            raws.append(_seed_user_stack(uid)["raw"])

        async def _auth(raw: str) -> bool:
            factory = get_session_factory()
            async with factory() as session:
                return await authenticate_client_key(raw, session) is not None

        # Warm both keys into the cache while the accounts are live.
        assert asyncio.run(_auth(raws[0])) is True
        assert asyncio.run(_auth(raws[1])) is True

        # REST deactivation: key dies on the very next attempt (no manual clear_key_cache).
        assert c.patch(f"/admin/api/v1/users/{uids[0]}", json={"is_active": False}).status_code == 200
        assert asyncio.run(_auth(raws[0])) is False

        # Re-warm the second key (the global flush evicted it too), then disable through
        # the web toggle: its next attempt must miss the cache as well.
        assert asyncio.run(_auth(raws[1])) is True
        toggle = c.post(f"/users/{uids[1]}/toggle-active", data={"csrf_token": _csrf(c)},
                        follow_redirects=False)
        assert toggle.status_code == 303
        assert asyncio.run(_auth(raws[1])) is False


def test_user_delete_tombstones_profiles_and_wipes_grants():
    """#168 gap 2: the account tombstone cascades to virtual profiles.

    Their pools get ``deleted_at`` stamped (rows kept for analytics), grant rows are
    wiped in BOTH directions — grantees of their own pools, and their own grants held on
    other users' live pools — and the pools vanish from every user's accessible set.
    """
    _ensure_admin()

    async def _seed() -> tuple[int, int, int, int, int]:
        factory = get_session_factory()
        async with factory() as s:
            victim = User(username=f"g2v-victim-{uuid.uuid4().hex[:8]}",
                          password_hash=hash_password("passw0rd123"))
            grantee = User(username=f"g2v-grantee-{uuid.uuid4().hex[:8]}",
                           password_hash=hash_password("passw0rd123"))
            third = User(username=f"g2v-third-{uuid.uuid4().hex[:8]}",
                         password_hash=hash_password("passw0rd123"))
            s.add_all([victim, grantee, third])
            await s.commit()
            pool_v = VirtualProfile(
                owner_id=victim.id, name=f"g2v-pool-{uuid.uuid4().hex[:8]}",
                entries_json='[{"model": "g2v-model"}]', share_scope=ShareScope.specific,
            )
            pool_t = VirtualProfile(
                owner_id=third.id, name=f"g2v-other-{uuid.uuid4().hex[:8]}",
                entries_json='[{"model": "g2v-model"}]', share_scope=ShareScope.specific,
            )
            s.add_all([pool_v, pool_t])
            await s.commit()
            await s.refresh(pool_v)
            await s.refresh(pool_t)
            s.add(ProfileUser(profile_id=pool_v.id, user_id=grantee.id))  # victim's pool -> grantee
            s.add(ProfileUser(profile_id=pool_t.id, user_id=victim.id))   # third's pool  -> victim
            await s.commit()
            return victim.id, grantee.id, third.id, pool_v.id, pool_t.id

    def _accessible(user_id: int) -> set[int]:
        async def _go() -> set[int]:
            factory = get_session_factory()
            async with factory() as s:
                return {p.id for p in await accessible_profiles(s, user_id)}

        return asyncio.run(_go())

    victim, grantee, third, pool_v, pool_t = asyncio.run(_seed())
    try:
        assert pool_v in _accessible(grantee)  # sane baseline: both grants work before the delete
        assert pool_t in _accessible(victim)

        with TestClient(app) as c:
            _login(c)
            assert c.delete(f"/admin/api/v1/users/{victim}").status_code == 204

        assert pool_v not in _accessible(grantee)  # the dead pool no longer serves its grantee
        assert pool_v not in _accessible(victim)   # ...and is invisible to its dead owner
        assert pool_t in _accessible(third)        # the third party's live pool is untouched

        async def _check() -> tuple[object, int, int]:
            factory = get_session_factory()
            async with factory() as s:
                p = await s.get(VirtualProfile, pool_v)
                own = len((await s.exec(select(ProfileUser).where(ProfileUser.profile_id == pool_v))).all())
                held = len((await s.exec(select(ProfileUser).where(ProfileUser.user_id == victim))).all())
                return p.deleted_at, own, held

        deleted_at, own_grants, grants_held = asyncio.run(_check())
        assert deleted_at is not None   # tombstone, not removal
        assert own_grants == 0          # grantees of their pool are wiped with it
        assert grants_held == 0         # their grants on foreign pools are wiped with the account
    finally:
        async def _clean() -> None:
            factory = get_session_factory()
            async with factory() as s:
                for pid in (pool_v, pool_t):
                    p = await s.get(VirtualProfile, pid)
                    if p:
                        await s.delete(p)
                # #294: deleting an account now writes an `accountedit` row pointing at it, and the FK
                # is declared without ON DELETE cascade, so the history row goes before the users.
                await s.exec(delete(models.AccountEdit).where(
                    models.AccountEdit.user_id.in_([victim, grantee, third])
                ))
                for uid in (victim, grantee, third):
                    u = await s.get(User, uid)
                    if u:
                        await s.delete(u)
                await s.commit()

        asyncio.run(_clean())


def test_deleted_users_servers_leave_the_eligible_fleet():
    """#168 gap 7: pin the DELETE half of the disable/delete semantics.

    The #142 revisit pinned the disable side (cascade + no-enable-behind-a-disabled-owner,
    tests/test_server_enabled.py). Here the guarantee is that an account tombstone removes
    the account's servers from every live key's routable fleet — checked from a third party
    whose access was a `share_scope=all` grant, with `require_live=False` so a lingering
    status badge can never mask the exclusion, and from the (dead) owner's own view.
    """
    _ensure_admin()

    async def _seed() -> tuple[int, int, KeyPrincipal, KeyPrincipal]:
        factory = get_session_factory()
        async with factory() as session:
            victim = User(username=f"sdfl-victim-{uuid.uuid4().hex[:8]}",
                          password_hash=hash_password("passw0rd123"))
            third = User(username=f"sdfl-third-{uuid.uuid4().hex[:8]}",
                         password_hash=hash_password("passw0rd123"))
            session.add_all([victim, third])
            await session.commit()
            await session.refresh(victim)
            await session.refresh(third)
            server = Server(
                owner_id=victim.id, name=f"sdfl-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9/",
                share_scope=ShareScope.all,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            uid_victim, sid = victim.id, server.id
            p_third = KeyPrincipal(key_id=0, user_id=third.id, priority=KeyPriority.medium,
                                   privacy_mode=False, is_admin=False)
            p_victim = KeyPrincipal(key_id=0, user_id=victim.id, priority=KeyPriority.medium,
                                    privacy_mode=False, is_admin=False)
            return uid_victim, sid, p_third, p_victim

    def _fleet(principal: KeyPrincipal) -> set[int]:
        async def _go() -> set[int]:
            factory = get_session_factory()
            async with factory() as session:
                return {s.id for s in await authorized_servers(session, principal, require_live=False)}

        return asyncio.run(_go())

    uid_victim, sid, p_third, p_victim = asyncio.run(_seed())
    assert sid in _fleet(p_third)   # sane starting state: the all-scope grant serves the third party
    assert sid in _fleet(p_victim)  # the owner sees their own server

    with TestClient(app) as c:
        _login(c)
        assert c.delete(f"/admin/api/v1/users/{uid_victim}").status_code == 204

    assert sid not in _fleet(p_third)   # third-party grants never outlive the server's tombstone
    assert sid not in _fleet(p_victim)  # the anonymized owner has no fleet either


def test_deleted_filter_all_active_deleted():
    _ensure_admin()
    username = f"sduser3-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = c.post("/admin/api/v1/users", json={"username": username, "password": "passw0rd123"}).json()["id"]
        server_id = _create_direct_server(client=c)
        assert c.delete(f"/admin/api/v1/users/{uid}").status_code == 204
        assert c.delete(f"/admin/api/v1/servers/{server_id}").status_code == 204

        users_all = {u["id"] for u in c.get("/admin/api/v1/users").json()}
        users_active = {u["id"] for u in c.get("/admin/api/v1/users?deleted=active").json()}
        users_deleted = {u["id"] for u in c.get("/admin/api/v1/users?deleted=deleted").json()}
        assert uid in users_all and uid not in users_active and uid in users_deleted

        servers_all = {s["id"] for s in c.get("/admin/api/v1/servers").json()}
        servers_active = {s["id"] for s in c.get("/admin/api/v1/servers?deleted=active").json()}
        servers_deleted = {s["id"] for s in c.get("/admin/api/v1/servers?deleted=deleted").json()}
        assert server_id in servers_all and server_id not in servers_active and server_id in servers_deleted

        # SSR pages render the tombstone with a badge under the deleted filter.
        page = c.get("/servers?deleted=deleted")
        assert page.status_code == 200 and "deleted" in page.text
