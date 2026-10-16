"""Thorough coverage of model-sharing scopes (§6.5, §10.3): owner / all / specific across
servers and virtual profiles, and the authorization boundaries they enforce.

For each scope the suite exercises every layer the ticket calls out:
  • authorized_servers                    — which servers a key may route to
  • profile_is_accessible / accessible_profiles — which virtual profiles a user may request
  • resolve_candidates_full               — prefix precedence (a `server/` prefix pins, a
                                            `username/` prefix resolves a shared profile, a bare
                                            id matches concrete models before a same-named profile)
  • GET /v1/models                        — the per-viewer catalog (concrete + virtual)
  • request authorization boundaries      — a user cannot use a server or profile they cannot see
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.auth.keys import KeyPrincipal, clear_key_cache
from llm_router.auth.tokens import generate_client_key, hash_token, key_prefix
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ProfileUser,
    Server,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from llm_router.proxy.eligibility import (
    accessible_profiles,
    authorized_servers,
    resolve_candidates_full,
)
from llm_router.proxy.errors import OpenAIAPIError

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
DEAD_ENGINE = "http://127.0.0.1:59999"


@pytest.fixture(autouse=True)
def _ensure_schema():
    """Start the app once per test so create_all + the bootstrap admin exist before direct DB use."""
    with TestClient(app):
        yield


# --------------------------------------------------------------------------- seeding helpers
def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _make_user(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            u = User(username=username, password_hash="x", is_admin=False, is_active=True)
            s.add(u)
            await s.commit()
            await s.refresh(u)
            return u.id

    return asyncio.run(_go())


def _seed_server(name: str, owner_id: int, scope: ShareScope = ShareScope.owner) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE, share_scope=scope)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerModel(server_id=server_id, model_id=model_id))
            await s.commit()

    asyncio.run(_go())


def _seed_profile(owner_id: int, name: str, entries: list[str],
                  scope: ShareScope = ShareScope.owner) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            p = VirtualProfile(owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
                               entries_json=__import__("json").dumps([{"model": m} for m in entries]),
                               share_scope=scope)
            s.add(p)
            await s.commit()
            await s.refresh(p)
            return p.id

    return asyncio.run(_go())


def _grant_server(server_id: int, user_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerUser(server_id=server_id, user_id=user_id))
            await s.commit()

    asyncio.run(_go())


def _set_server_scope(server_id: int, scope: ShareScope) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            srv.share_scope = scope
            s.add(srv)
            await s.commit()

    asyncio.run(_go())


def _grant_profile(profile_id: int, user_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ProfileUser(profile_id=profile_id, user_id=user_id))
            await s.commit()

    asyncio.run(_go())


def _set_profile_scope(profile_id: int, scope: ShareScope) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            p = await s.get(VirtualProfile, profile_id)
            p.share_scope = scope
            s.add(p)
            await s.commit()

    asyncio.run(_go())


def _make_key(user_id: int) -> str:
    raw = generate_client_key()

    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ClientKey(user_id=user_id, name=f"k-{uuid.uuid4().hex[:6]}",
                            key_hash=hash_token(raw), key_prefix=key_prefix(raw),
                            priority=KeyPriority.medium))
            await s.commit()

    asyncio.run(_go())
    clear_key_cache()
    return raw


# --------------------------------------------------------------------------- observation helpers
def _server_ids(user_id: int, privacy: bool = False) -> list[int]:
    principal = KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                             privacy_mode=privacy, is_admin=False)

    async def _go() -> list[int]:
        async with get_session_factory()() as s:
            return [x.id for x in await authorized_servers(s, principal)]

    return asyncio.run(_go())


def _profile_ids(user_id: int) -> list[int]:
    async def _go() -> list[int]:
        async with get_session_factory()() as s:
            return [p.id for p in await accessible_profiles(s, user_id)]

    return asyncio.run(_go())


def _resolve(requested: str, user_id: int):
    async def _go():
        principal = KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                                 privacy_mode=False, is_admin=False)
        async with get_session_factory()() as s:
            cands, profile = await resolve_candidates_full(s, principal, requested)
            return sorted({srv.name for srv, _ in cands}), (profile.name if profile else None)

    return asyncio.run(_go())


def _resolve_status(requested: str, user_id: int) -> int:
    async def _go() -> int:
        principal = KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                                 privacy_mode=False, is_admin=False)
        async with get_session_factory()() as s:
            try:
                await resolve_candidates_full(s, principal, requested)
            except OpenAIAPIError as exc:
                return exc.status
            return 200

    return asyncio.run(_go())


def _v1_ids(raw_key: str) -> set[str]:
    with TestClient(app) as c:
        r = c.get("/v1/models", headers={"Authorization": f"Bearer {raw_key}"})
        assert r.status_code == 200
        return {m["id"] for m in r.json()["data"]}


def _cleanup(server_ids: list[int], profile_ids: list[int], user_ids: list[int]) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            for pid in profile_ids:
                for link in (await s.exec(select(ProfileUser).where(ProfileUser.profile_id == pid))).all():
                    await s.delete(link)
                p = await s.get(VirtualProfile, pid)
                if p:
                    await s.delete(p)
            for sid in server_ids:
                for sm in (await s.exec(select(ServerModel).where(ServerModel.server_id == sid))).all():
                    await s.delete(sm)
                for gu in (await s.exec(select(ServerUser).where(ServerUser.server_id == sid))).all():
                    await s.delete(gu)
                srv = await s.get(Server, sid)
                if srv:
                    await s.delete(srv)
            for uid in user_ids:
                for k in (await s.exec(select(ClientKey).where(ClientKey.user_id == uid))).all():
                    await s.delete(k)
                u = await s.get(User, uid)
                if u:
                    await s.delete(u)
            await s.commit()

    asyncio.run(_go())
    clear_key_cache()


# --------------------------------------------------------------------------- servers: authorized_servers
def test_server_share_scope_gates_authorized_servers():
    """owner → only the owner; specific → only the grantee; all → every active user's key."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    bob = _make_user(f"bob-{tag}")
    carol = _make_user(f"carol-{tag}")
    sid = _seed_server(f"srv-{tag}", admin, ShareScope.owner)
    try:
        assert sid in _server_ids(admin)
        assert sid not in _server_ids(bob)
        assert sid not in _server_ids(carol)

        # A grant only takes effect once the scope is `specific` (an owner-scope server
        # excludes non-owners regardless of any ServerUser row).
        _set_server_scope(sid, ShareScope.specific)
        _grant_server(sid, bob)
        assert sid in _server_ids(bob)
        assert sid not in _server_ids(carol)

        _set_server_scope(sid, ShareScope.all)
        assert sid in _server_ids(bob)
        assert sid in _server_ids(carol)
    finally:
        _cleanup([sid], [], [bob, carol])


def test_privacy_mode_confines_a_key_to_its_own_servers():
    """A privacy-mode key never routes through a server shared to it by someone else (§6.5)."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    bob = _make_user(f"bob-{tag}")
    sid = _seed_server(f"priv-{tag}", admin, ShareScope.all)  # shared to everyone
    try:
        assert sid in _server_ids(bob, privacy=False)   # a normal key may use the shared server
        assert sid not in _server_ids(bob, privacy=True)  # a private key may not
    finally:
        _cleanup([sid], [], [bob])


# --------------------------------------------------------------------------- profiles: accessible_profiles
def test_profile_share_scope_gates_accessible_profiles():
    """owner → only the owner; specific → only the grantee; all → every user."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    bob = _make_user(f"bob-{tag}")
    carol = _make_user(f"carol-{tag}")
    sid = _seed_server(f"pool-{tag}", admin, ShareScope.all)  # pool model routable by everyone
    _seed_model(sid, f"m-{tag}")
    pid = _seed_profile(admin, f"prof-{tag}", [f"m-{tag}"], ShareScope.owner)
    try:
        assert pid in _profile_ids(admin)
        assert pid not in _profile_ids(bob)
        assert pid not in _profile_ids(carol)

        _set_profile_scope(pid, ShareScope.specific)
        _grant_profile(pid, bob)
        assert pid in _profile_ids(bob)
        assert pid not in _profile_ids(carol)

        _set_profile_scope(pid, ShareScope.all)
        assert pid in _profile_ids(bob)
        assert pid in _profile_ids(carol)
    finally:
        _cleanup([sid], [pid], [bob, carol])


# --------------------------------------------------------------------------- resolve: prefix precedence
def test_prefix_precedence_and_visibility_boundaries():
    """A `server/` prefix pins, a `username/` prefix resolves a shared profile, and a bare id
    matches concrete models before a same-named profile — with 404s where the target is invisible."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    bob = _make_user(f"bob-{tag}")
    srv = _seed_server(f"pin-{tag}", admin, ShareScope.specific)  # bob cannot see it (no grant yet)
    _seed_model(srv, f"m-{tag}")
    pid = _seed_profile(admin, f"vp-{tag}", [f"m-{tag}"], ShareScope.owner)  # bob cannot see it
    dup = _seed_server(f"dup-{tag}", admin, ShareScope.all)
    _seed_model(dup, f"shared-{tag}")
    pid2 = _seed_profile(admin, f"shared-{tag}", [f"shared-{tag}"], ShareScope.all)
    try:
        # Prefixes naming targets bob cannot access are 404s, not silent bare fallbacks.
        assert _resolve_status(f"pin-{tag}/m-{tag}", bob) == 404
        assert _resolve_status(f"{ADMIN_USER}/vp-{tag}", bob) == 404

        # Grant the server → the pinned prefix resolves to exactly that server.
        _grant_server(srv, bob)
        names, profile = _resolve(f"pin-{tag}/m-{tag}", bob)
        assert names == [f"pin-{tag}"] and profile is None

        # Share the profile → the username/ prefix resolves to it.
        _set_profile_scope(pid, ShareScope.all)
        _, profile = _resolve(f"{ADMIN_USER}/vp-{tag}", bob)
        assert profile == f"vp-{tag}"

        # Concrete wins over a same-named profile: a bare id resolves to the server, not the profile.
        names, profile = _resolve(f"shared-{tag}", bob)
        assert profile is None and f"dup-{tag}" in names
    finally:
        _cleanup([srv, dup], [pid, pid2], [bob])


# --------------------------------------------------------------------------- /v1/models per viewer
def test_v1_models_listing_reflects_share_scope_per_viewer():
    """The catalog a key sees is exactly what its scope grants: concrete ids from authorized
    servers plus virtual profiles it can access."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    bob = _make_user(f"bob-{tag}")
    carol = _make_user(f"carol-{tag}")
    sid = _seed_server(f"cat-{tag}", admin, ShareScope.specific)
    _seed_model(sid, f"cm-{tag}")
    pid = _seed_profile(admin, f"vp-{tag}", [f"cm-{tag}"], ShareScope.owner)
    bob_key = _make_key(bob)
    carol_key = _make_key(carol)
    try:
        # Before any grant: neither sees the specific server's model nor the owner-scope profile.
        assert f"cat-{tag}/cm-{tag}" not in _v1_ids(bob_key)
        assert f"{ADMIN_USER}/vp-{tag}" not in _v1_ids(bob_key)

        # Grant the server to bob only → bob sees the concrete id, carol does not.
        _grant_server(sid, bob)
        assert f"cat-{tag}/cm-{tag}" in _v1_ids(bob_key)
        assert f"cat-{tag}/cm-{tag}" not in _v1_ids(carol_key)

        # Share the profile to all → both viewers see the virtual id.
        _set_profile_scope(pid, ShareScope.all)
        assert f"{ADMIN_USER}/vp-{tag}" in _v1_ids(bob_key)
        assert f"{ADMIN_USER}/vp-{tag}" in _v1_ids(carol_key)
    finally:
        _cleanup([sid], [pid], [bob, carol])


# --------------------------------------------------------------------------- request authorization
def test_users_cannot_use_servers_or_profiles_they_cannot_see():
    """Every request form (bare, server/, username/, bare profile name) is gated by visibility."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    bob = _make_user(f"bob-{tag}")
    srv = _seed_server(f"own-{tag}", admin, ShareScope.owner)
    _seed_model(srv, f"mo-{tag}")
    pid = _seed_profile(admin, f"pv-{tag}", [f"mo-{tag}"], ShareScope.owner)
    try:
        # Owner-scope server + profile are invisible to bob → all four forms 404.
        assert _resolve_status(f"mo-{tag}", bob) == 404
        assert _resolve_status(f"own-{tag}/mo-{tag}", bob) == 404
        assert _resolve_status(f"{ADMIN_USER}/pv-{tag}", bob) == 404
        assert _resolve_status(f"pv-{tag}", bob) == 404

        # The owner resolves all four.
        assert _resolve_status(f"mo-{tag}", admin) == 200
        assert _resolve_status(f"own-{tag}/mo-{tag}", admin) == 200
        assert _resolve_status(f"{ADMIN_USER}/pv-{tag}", admin) == 200
        assert _resolve_status(f"pv-{tag}", admin) == 200
    finally:
        _cleanup([srv], [pid], [bob])
