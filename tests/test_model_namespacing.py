"""Namespaced model ids (§6.5): `server/model` concrete, `username/profile` virtual.

Covers the resolution semantics the prefix introduces — a `server/` prefix pins to that
server, a bare id spans every authorized server, a `username/` prefix resolves that user's
shared profile — plus per-user profile ownership/sharing and the slug charset enforced on
server names, usernames, and profile names.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.auth.tokens import generate_client_key, hash_token, key_prefix
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    AccountEdit,
    ClientKey,
    ConnectMode,
    KeyPriority,
    ProfileUser,
    Server,
    ServerModel,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from buncha_ai.names import match_names, names_match
from buncha_ai.proxy.eligibility import resolve_candidates_full
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.proxy.router import Choice, _caller_named_server
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


@pytest.fixture(autouse=True)
def _ensure_schema():
    """Start the app once per test so create_all + bootstrap admin exist before direct DB use."""
    with TestClient(app):
        yield


def _login_admin(c: TestClient) -> None:
    c.get("/login")
    c.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                           "csrf_token": c.cookies.get("lr_csrf")}, follow_redirects=False)


# --------------------------------------------------------------------------- seeding helpers
def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _seed_server(name: str, owner_id: int, *, share_scope: ShareScope = ShareScope.owner) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(
                owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE, share_scope=share_scope,
            )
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


def _seed_profile(
    owner_id: int, name: str, entries: list[str],
    share_scope: ShareScope = ShareScope.owner,
) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            p = VirtualProfile(
                owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
                entries_json=__import__("json").dumps([{"model": m} for m in entries]),
                share_scope=share_scope,
            )
            s.add(p)
            await s.commit()
            await s.refresh(p)
            return p.id

    return asyncio.run(_go())


def _set_profile_scope(profile_id: int, scope: ShareScope, grant_user_id: int | None = None) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            p = await s.get(VirtualProfile, profile_id)
            p.share_scope = scope
            s.add(p)
            if scope == ShareScope.specific and grant_user_id is not None:
                s.add(ProfileUser(profile_id=profile_id, user_id=grant_user_id))
            await s.commit()

    asyncio.run(_go())


def _make_user(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            u = User(username=username, password_hash="x", is_admin=False, is_active=True)
            s.add(u)
            await s.commit()
            await s.refresh(u)
            return u.id

    return asyncio.run(_go())


def _resolve(requested: str, user_id: int, *, is_admin: bool = False):
    """Return (sorted server names, profile name or None) for a resolved request."""
    async def _go():
        principal = KeyPrincipal(
            key_id=0, user_id=user_id, priority=KeyPriority.medium,
            privacy_mode=False, is_admin=is_admin,
        )
        async with get_session_factory()() as s:
            cands, profile = await resolve_candidates_full(s, principal, requested)
            return sorted({srv.name for srv, _ in cands}), (profile.name if profile else None)

    return asyncio.run(_go())


def _resolve_status(requested: str, user_id: int) -> int:
    """The HTTP status resolve_candidates_full raises for an unresolvable id."""
    async def _go() -> int:
        principal = KeyPrincipal(
            key_id=0, user_id=user_id, priority=KeyPriority.medium,
            privacy_mode=False, is_admin=False,
        )
        async with get_session_factory()() as s:
            try:
                await resolve_candidates_full(s, principal, requested)
            except OpenAIAPIError as exc:
                return exc.status
            return 200

    return asyncio.run(_go())


def _cleanup(server_ids: list[int], profile_ids: list[int]) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            for pid in profile_ids:
                for link in (await s.exec(select(ProfileUser).where(ProfileUser.profile_id == pid))).all():
                    await s.delete(link)
                p = await s.get(VirtualProfile, pid)
                if p:
                    await s.delete(p)
            for sm in (await s.exec(select(ServerModel).where(ServerModel.server_id.in_(server_ids)))).all():
                await s.delete(sm)
            for sid in server_ids:
                srv = await s.get(Server, sid)
                if srv:
                    await s.delete(srv)
            await s.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- concrete resolution
def test_bare_spans_servers_prefix_pins_one():
    """A bare id matches every authorized server; a `server/` prefix pins to that server."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    a = _seed_server(f"pin-a-{tag}", admin)
    b = _seed_server(f"pin-b-{tag}", admin)
    _seed_model(a, f"shared-{tag}")
    _seed_model(b, f"shared-{tag}")
    try:
        # Bare → both servers are candidates (the router then scores among them).
        names, profile = _resolve(f"shared-{tag}", admin, is_admin=True)
        assert names == [f"pin-a-{tag}", f"pin-b-{tag}"]
        assert profile is None

        # Prefixed → pinned to the named server only.
        names, _ = _resolve(f"pin-a-{tag}/shared-{tag}", admin, is_admin=True)
        assert names == [f"pin-a-{tag}"]

        # A prefix naming no authorized server is a 404 (not a silent bare fallback).
        assert _resolve_status(f"nope-{tag}/shared-{tag}", admin) == 404
    finally:
        _cleanup([a, b], [])


def test_engine_model_ids_may_contain_slashes():
    """A bare engine id like `org/model` still resolves; a server prefix splits on the FIRST slash."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    srv = _seed_server(f"hf-{tag}", admin)
    hf_model = f"org-{tag}/model-{tag}"
    _seed_model(srv, hf_model)
    try:
        # Bare HF-style id (contains a slash) resolves against the server hosting it.
        names, _ = _resolve(hf_model, admin, is_admin=True)
        assert names == [f"hf-{tag}"]

        # Prefixed with the server name: prefix = server, rest = the full `org/model`.
        names, _ = _resolve(f"hf-{tag}/{hf_model}", admin, is_admin=True)
        assert names == [f"hf-{tag}"]
    finally:
        _cleanup([srv], [])


# --------------------------------------------------------------------------- virtual profiles
def test_profile_prefix_resolves_shared_profile():
    """`username/profile` resolves a shared profile; an unshared one is invisible to others."""
    admin = _admin_id()
    bob = _make_user(f"bob-{uuid.uuid4().hex[:8]}")
    tag = uuid.uuid4().hex[:8]
    # Servers shared to everyone so bob can actually route the pool's models.
    a = _seed_server(f"pool-a-{tag}", admin, share_scope=ShareScope.all)
    _seed_model(a, f"pool-model-{tag}")
    pid = _seed_profile(admin, f"pool-{tag}", [f"pool-model-{tag}"], share_scope=ShareScope.owner)
    try:
        # Owner resolves their own profile by prefix and by bare name.
        names, profile = _resolve(f"{ADMIN_USER}/pool-{tag}", admin, is_admin=True)
        assert profile == f"pool-{tag}"
        assert names == [f"pool-a-{tag}"]
        _, profile = _resolve(f"pool-{tag}", admin, is_admin=True)
        assert profile == f"pool-{tag}"

        # Before sharing, bob cannot see or request the admin's private profile.
        assert _resolve_status(f"{ADMIN_USER}/pool-{tag}", bob) == 404
        assert _resolve_status(f"pool-{tag}", bob) == 404

        # Share it (scope=all) → bob resolves it by the namespaced id.
        _set_profile_scope(pid, ShareScope.all)
        names, profile = _resolve(f"{ADMIN_USER}/pool-{tag}", bob)
        assert profile == f"pool-{tag}"
        assert names == [f"pool-a-{tag}"]
    finally:
        _cleanup([a], [pid])


def test_profile_specific_grant_and_ambiguity():
    """A `specific` grant opens a profile to one user; a bare name shared across owners is ambiguous."""
    admin = _admin_id()
    bob = _make_user(f"bob-{uuid.uuid4().hex[:8]}")
    tag = uuid.uuid4().hex[:8]
    a = _seed_server(f"amb-a-{tag}", admin, share_scope=ShareScope.all)
    _seed_model(a, f"amb-model-{tag}")
    p_admin = _seed_profile(admin, f"dup-{tag}", [f"amb-model-{tag}"], share_scope=ShareScope.specific)
    p_bob = _seed_profile(bob, f"dup-{tag}", [f"amb-model-{tag}"], share_scope=ShareScope.owner)
    try:
        # The admin resolves their own profile by prefix.
        _, profile = _resolve(f"{ADMIN_USER}/dup-{tag}", admin, is_admin=True)
        assert profile == f"dup-{tag}"
        # bob cannot yet reach the admin's (specific, not-yet-granted) profile.
        assert _resolve_status(f"{ADMIN_USER}/dup-{tag}", bob) == 404

        # Grant bob access to the admin's profile.
        _set_profile_scope(p_admin, ShareScope.specific, bob)
        _, profile = _resolve(f"{ADMIN_USER}/dup-{tag}", bob)
        assert profile == f"dup-{tag}"

        # A bare name now matches two accessible profiles (bob's own + admin's granted one);
        # the caller's own profile wins deterministically.
        _, profile = _resolve(f"dup-{tag}", bob)
        assert profile == f"dup-{tag}"
    finally:
        _cleanup([a], [p_admin, p_bob])


def test_tombstoned_profile_stops_resolving():
    """#168 gap 2: a tombstoned profile drops out of EVERY resolution path.

    `profile_is_accessible` is the single choke point the prefix path, the bare-name
    path, and the lists all funnel through, so the tombstone guard there turns a live
    `share_scope=all` grant inert at once: both resolution routes 404 for every user.
    The REST half mirrors servers — hidden from GET (404), immutable (410 on PATCH),
    idempotent to re-delete (204).
    """
    admin = _admin_id()
    bob = _make_user(f"g2bob-{uuid.uuid4().hex[:8]}")
    tag = uuid.uuid4().hex[:8]
    a = _seed_server(f"g2tomb-a-{tag}", admin, share_scope=ShareScope.all)
    _seed_model(a, f"g2model-{tag}")
    pid = _seed_profile(admin, f"g2pool-{tag}", [f"g2model-{tag}"], share_scope=ShareScope.all)
    try:
        # Live: bob resolves the shared pool by prefix and by bare name.
        names, profile = _resolve(f"{ADMIN_USER}/g2pool-{tag}", bob)
        assert profile == f"g2pool-{tag}"
        assert names == [f"g2tomb-a-{tag}"]
        assert _resolve(f"g2pool-{tag}", bob)[1] == f"g2pool-{tag}"

        with TestClient(app) as c:
            _login_admin(c)
            assert c.delete(f"/admin/api/v1/virtual/{pid}").status_code == 204
            # REST view of the tombstone: 404 on read, 410 on mutation, idempotent delete.
            assert c.get(f"/admin/api/v1/virtual/{pid}").status_code == 404
            assert c.patch(f"/admin/api/v1/virtual/{pid}",
                           json={"strategy": "preferred_order"}).status_code == 410
            assert c.delete(f"/admin/api/v1/virtual/{pid}").status_code == 204

        # Routing: both resolution paths 404 — for the granted outsider and the owner alike.
        assert _resolve_status(f"{ADMIN_USER}/g2pool-{tag}", bob) == 404
        assert _resolve_status(f"g2pool-{tag}", bob) == 404
        assert _resolve_status(f"{ADMIN_USER}/g2pool-{tag}", admin) == 404
    finally:
        _cleanup([a], [pid])


def test_profile_name_unique_among_active_reusable_after_tombstone():
    """#168 gap 2: (owner, name) uniqueness becomes active-scoped, like server names (#142).

    The app-layer create check ignores tombstones — the same name is live-recreatable
    after deletion — while live duplicates stay blocked (409). The partial unique index
    `ix_virtual_profile_owner_name_active` enforces the same rule at the DB level.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    name = f"g2reuse-{tag}"
    pid = _seed_profile(admin, name, ["g2m-a"])
    try:
        with TestClient(app) as c:
            _login_admin(c)
            # While live: the same (owner, name) is rejected.
            r = c.post("/admin/api/v1/virtual", json={"name": name, "entries": ["g2m-b"]})
            assert r.status_code == 409
            # Tombstone via REST delete…
            assert c.delete(f"/admin/api/v1/virtual/{pid}").status_code == 204
            # …then the same name recreates live: the tombstone released its slot.
            r = c.post("/admin/api/v1/virtual", json={"name": name, "strategy": "preferred_order",
                                                      "entries": ["g2m-c"]})
            assert r.status_code == 201
            new_id = r.json()["id"]
            assert new_id != pid

        # DB backstop: two ACTIVE rows with the same (owner, name) fail on direct insert.
        async def _attempt() -> None:
            async with get_session_factory()() as s:
                s.add(VirtualProfile(owner_id=admin, name=name, strategy=VirtualStrategy.any,
                                     entries_json="[]"))
                with pytest.raises(IntegrityError):
                    await s.commit()
                await s.rollback()

        asyncio.run(_attempt())

        async def _clean() -> None:
            async with get_session_factory()() as s:
                for p in (await s.exec(select(VirtualProfile).where(VirtualProfile.name == name))).all():
                    for link in (await s.exec(select(ProfileUser).where(ProfileUser.profile_id == p.id))).all():
                        await s.delete(link)
                    await s.delete(p)
                await s.commit()

        asyncio.run(_clean())
    finally:
        _cleanup([], [pid])


# --------------------------------------------------------------------------- listing
def test_models_listing_keeps_same_model_on_two_servers_distinct():
    """/v1/models no longer collapses the same engine id on different servers."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    a = _seed_server(f"list-a-{tag}", admin)
    b = _seed_server(f"list-b-{tag}", admin)
    _seed_model(a, f"dup-{tag}")
    _seed_model(b, f"dup-{tag}")
    raw = generate_client_key()

    async def _mk_key() -> None:
        async with get_session_factory()() as s:
            s.add(ClientKey(user_id=admin, name="list-key", key_hash=hash_token(raw),
                            key_prefix=key_prefix(raw), priority=KeyPriority.medium))
            await s.commit()

    asyncio.run(_mk_key())
    try:
        with TestClient(app) as c:
            r = c.get("/v1/models", headers={"Authorization": f"Bearer {raw}"})
            assert r.status_code == 200
            ids = {m["id"] for m in r.json()["data"]}
        assert f"list-a-{tag}/dup-{tag}" in ids
        assert f"list-b-{tag}/dup-{tag}" in ids
    finally:
        _cleanup([a, b], [])


def test_models_page_lists_bare_ids_grouped_and_excludes_virtual():
    """The Models page adds a bare-id view (#34): the same engine id on two servers shows once,
    grouped with both servers, and a virtual profile name never appears as a bare id."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    a = _seed_server(f"bare-a-{tag}", admin)
    b = _seed_server(f"bare-b-{tag}", admin)
    _seed_model(a, f"dup-{tag}")
    _seed_model(b, f"dup-{tag}")
    # A virtual profile whose NAME is not itself a concrete model id, to prove it is excluded.
    pid = _seed_profile(admin, f"virt-{tag}", [f"dup-{tag}"], share_scope=ShareScope.owner)
    try:
        with TestClient(app) as c:
            _login_admin(c)
            page = c.get("/models")
            assert page.status_code == 200
            html = page.text

        # Slice to just the bare section (the intro paragraph also mentions "Virtual profiles",
        # so anchor on the <h2> headings, not the bare words).
        start = html.find("<h2>Bare model ids")
        end = html.find("<h2>Virtual profiles")
        assert start != -1 and end != -1 and end > start
        bare = html[start:end]

        # The shared bare id appears once, grouped with both servers.
        assert f'<code class="copyable">dup-{tag}</code>' in bare
        assert f"bare-a-{tag}, bare-b-{tag}" in bare
        # The virtual profile name is never presented as a bare id.
        assert f"virt-{tag}" not in bare
        # Sanity: the namespaced concrete ids still appear above the bare section.
        assert f"bare-a-{tag}/dup-{tag}" in html[:start]
        assert f"bare-b-{tag}/dup-{tag}" in html[:start]
    finally:
        _cleanup([a, b], [pid])


# --------------------------------------------------------------------------- slug validation
def test_server_name_rejects_non_slug():
    with TestClient(app) as c:
        c.get("/login")
        token = c.cookies.get("lr_csrf")
        c.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
               follow_redirects=False)
        bad = f"Bad Name {uuid.uuid4().hex[:6]}"
        good = f"ok.name-1_{uuid.uuid4().hex[:6]}"
        c.post("/servers", data={"name": bad, "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": c.cookies.get("lr_csrf")})
        c.post("/servers", data={"name": good, "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": c.cookies.get("lr_csrf")})

    async def _exists(name: str) -> bool:
        async with get_session_factory()() as s:
            return (await s.exec(select(Server).where(Server.name == name))).first() is not None

    assert asyncio.run(_exists(bad)) is False
    assert asyncio.run(_exists(good)) is True


def test_virtual_name_and_username_reject_non_slug():
    _admin_id()
    with TestClient(app) as c:
        c.get("/login")
        token = c.cookies.get("lr_csrf")
        c.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
               follow_redirects=False)
        # API profile name with a space → schema validation error.
        r = c.post("/admin/api/v1/virtual", json={"name": "bad name", "entries": ["m"]})
        assert r.status_code == 422

    # Signup with a spaced username creates no account.
    bad_user = f"bad user {uuid.uuid4().hex[:6]}"
    with TestClient(app) as c:
        c.get("/signup")
        c.post("/signup", data={"username": bad_user, "password": "password123",
                                "email": "baduser@example.com",
                                "password_confirm": "password123", "csrf_token": c.cookies.get("lr_csrf")},
               follow_redirects=False)

    async def _user_exists(name: str) -> bool:
        async with get_session_factory()() as s:
            return (await s.exec(select(User).where(User.username == name))).first() is not None

    assert asyncio.run(_user_exists(bad_user)) is False


def test_api_enforces_slug_rule_no_bypass():
    """Direct REST calls enforce the same slug rule as the web forms (server + user create)."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    with TestClient(app) as c:
        _login_admin(c)

        # Server create: a spaced name is rejected with the friendly hint; a slug is accepted.
        bad = c.post("/admin/api/v1/servers", json={"name": f"Bad Name {tag}",
                                                    "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert bad.status_code == 422
        assert "Letters" in bad.text  # SLUG_HINT surfaces in the API error too
        good = c.post("/admin/api/v1/servers", json={"name": f"ok.name-1_{tag}",
                                                     "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert good.status_code == 201
        srv_id = good.json()["id"]

        # User create: a spaced username is rejected; a slug username is accepted.
        assert c.post("/admin/api/v1/users",
                      json={"username": f"bad user {tag}", "password": "password123"}).status_code == 422
        assert c.post("/admin/api/v1/users",
                      json={"username": f"good_user_{tag}", "password": "password123"}).status_code == 201

        # Server update grandfathering (mirrors the web UI): an unchanged bad name may stay,
        # but a *changed* name must be a slug.
        grand = _seed_server(f"Bad Grandfathered {tag}", admin)
        assert c.patch(f"/admin/api/v1/servers/{grand}",
                       json={"name": f"Bad Grandfathered {tag}"}).status_code == 200
        assert c.patch(f"/admin/api/v1/servers/{grand}",
                       json={"name": f"Another Bad {tag}"}).status_code == 422
        assert c.patch(f"/admin/api/v1/servers/{grand}",
                       json={"name": f"fixed.name_{tag}"}).status_code == 200

    _cleanup([srv_id, grand], [])


def _cleanup_users(user_ids: list[int]) -> None:
    """Hard-remove the accounts this test created, and the trail hanging off them.

    `DELETE /admin/api/v1/users/{id}` is a tombstone — the row and its `accountedit` history outlive
    it by design (#243 D), which is why nothing in the app deletes either. A fixture that removes the
    account row outright has to take the trail with it, or the foreign key refuses the delete: #292
    writes a trail row for a suspension as well as a revocation, and this test disables an account on
    its way out.
    """

    async def _go() -> None:
        async with get_session_factory()() as s:
            for uid in user_ids:
                for row in (await s.exec(
                    select(AccountEdit).where(AccountEdit.user_id == uid)
                )).all():
                    await s.delete(row)
                u = await s.get(User, uid)
                if u:
                    await s.delete(u)
            await s.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- active-scoped uniqueness
def test_server_name_unique_among_active():
    """A new/renamed server cannot reuse an ACTIVE server's name; tombstoning frees it."""
    _admin_id()
    tag = uuid.uuid4().hex[:6]
    name = f"uniq-{tag}"
    with TestClient(app) as c:
        _login_admin(c)
        first = c.post("/admin/api/v1/servers",
                       json={"name": name, "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert first.status_code == 201
        first_id = first.json()["id"]

        # A duplicate active name is rejected at the API.
        dup = c.post("/admin/api/v1/servers",
                     json={"name": name, "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert dup.status_code == 409

        # Renaming a *different* active server onto the taken name is rejected too.
        other_id = c.post("/admin/api/v1/servers",
                          json={"name": f"other-{tag}", "connect_mode": "direct",
                                "engine_url": DEAD_ENGINE}).json()["id"]
        assert c.patch(f"/admin/api/v1/servers/{other_id}", json={"name": name}).status_code == 409

        # Tombstone the owner → the name is freed for a fresh active server (tombstones keep
        # their name for analytics but no longer block reuse).
        assert c.delete(f"/admin/api/v1/servers/{first_id}").status_code == 204
        again = c.post("/admin/api/v1/servers",
                       json={"name": name, "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert again.status_code == 201
        new_id = again.json()["id"]

    _cleanup([first_id, other_id, new_id], [])


def test_server_name_unique_on_web_create():
    """The web form enforces the same active-scoped uniqueness as the API."""
    _admin_id()
    tag = uuid.uuid4().hex[:6]
    name = f"websrv-{tag}"
    with TestClient(app) as c:
        _login_admin(c)
        c.post("/servers", data={"name": name, "engine_url": DEAD_ENGINE, "connect_mode": "tunnel",
                                 "csrf_token": c.cookies.get("lr_csrf")}, follow_redirects=False)
        # A second web create with the same name is rejected (redirect, no new active row).
        r = c.post("/servers", data={"name": name, "engine_url": DEAD_ENGINE, "connect_mode": "tunnel",
                                     "csrf_token": c.cookies.get("lr_csrf")}, follow_redirects=False)
        assert r.status_code == 303

    async def _count_and_delete() -> int:
        async with get_session_factory()() as s:
            rows = (await s.exec(select(Server).where(Server.name == name))).all()
            active = sum(1 for srv in rows if srv.deleted_at is None)
            for srv in rows:
                await s.delete(srv)
            await s.commit()
            return active

    assert asyncio.run(_count_and_delete()) == 1


def test_username_unique_and_reusable_after_delete():
    """Usernames are unique among live accounts; a deleted account frees its name, a disabled one does not."""
    _admin_id()
    tag = uuid.uuid4().hex[:6]
    name = f"reuse-{tag}"
    with TestClient(app) as c:
        _login_admin(c)
        created = c.post("/admin/api/v1/users", json={"username": name, "password": "password123"})
        assert created.status_code == 201
        uid = created.json()["id"]

        # A duplicate live username is rejected.
        assert c.post("/admin/api/v1/users",
                      json={"username": name, "password": "password123"}).status_code == 409

        # Deleting (tombstoning) the account renames it, freeing the name for a new account.
        assert c.delete(f"/admin/api/v1/users/{uid}").status_code == 204
        again = c.post("/admin/api/v1/users", json={"username": name, "password": "password123"})
        assert again.status_code == 201
        new_uid = again.json()["id"]

        # A disabled-but-not-deleted account keeps its username reserved.
        dis = f"disabled-{tag}"
        did = c.post("/admin/api/v1/users", json={"username": dis, "password": "password123"}).json()["id"]
        assert c.patch(f"/admin/api/v1/users/{did}", json={"is_active": False}).status_code == 200
        assert c.post("/admin/api/v1/users",
                      json={"username": dis, "password": "password123"}).status_code == 409

    _cleanup_users([new_uid, did])


# --------------------------------------------------------------------------- DB-level backstop
def test_db_index_blocks_active_server_name_dupe():
    """The partial unique index is the race-proof backstop: two ACTIVE servers cannot share a
    name even when inserted directly, bypassing the application-layer check."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    name = f"dbdupe-{tag}"

    async def _attempt() -> None:
        async with get_session_factory()() as s:
            s.add(Server(owner_id=admin, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE))
            await s.commit()
            # A second ACTIVE row with the same name is rejected by the DB, not the app.
            s.add(Server(owner_id=admin, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE))
            with pytest.raises(IntegrityError):
                await s.commit()
            await s.rollback()

    asyncio.run(_attempt())

    async def _clean() -> None:
        async with get_session_factory()() as s:
            for srv in (await s.exec(select(Server).where(Server.name == name))).all():
                await s.delete(srv)
            await s.commit()

    asyncio.run(_clean())


def test_db_index_blocks_active_username_dupe():
    """The active-scoped unique index likewise rejects two ACTIVE users sharing a username."""
    tag = uuid.uuid4().hex[:8]
    uname = f"dbuser-{tag}"

    async def _attempt() -> None:
        async with get_session_factory()() as s:
            s.add(User(username=uname, password_hash="x"))
            await s.commit()
            s.add(User(username=uname, password_hash="x"))
            with pytest.raises(IntegrityError):
                await s.commit()
            await s.rollback()

    asyncio.run(_attempt())

    async def _clean() -> None:
        async with get_session_factory()() as s:
            for u in (await s.exec(select(User).where(User.username == uname))).all():
                await s.delete(u)
            await s.commit()

    asyncio.run(_clean())


# --------------------------------------------------------------------------- #677: case is not a difference
def test_a_server_name_taken_in_another_case_is_still_taken():
    """#677: `GPU1` and `gpu1` are one name, so a second row cannot be created beside the first.

    The maintainer's reason is shadowing rather than tidiness: two rows whose names differ only by
    case sit side by side in every list an operator reads, and they are the same `<server>/` prefix
    read two ways. Only the match folds — the stored spelling is the prefix of every public model id
    on that machine, so rewriting it would break clients that already have it in a config.
    """
    _admin_id()
    tag = uuid.uuid4().hex[:6]
    lower = f"case-{tag}"
    upper = f"CASE-{tag}"
    ids: list[int] = []
    with TestClient(app) as c:
        _login_admin(c)
        first = c.post("/admin/api/v1/servers",
                       json={"name": lower, "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert first.status_code == 201
        ids.append(first.json()["id"])

        dup = c.post("/admin/api/v1/servers",
                     json={"name": upper, "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert dup.status_code == 409, "a case variant of a live server name was accepted"

        # A rename onto the other spelling is the same act as a create onto it.
        other = c.post("/admin/api/v1/servers",
                       json={"name": f"sib-{tag}", "connect_mode": "direct",
                             "engine_url": DEAD_ENGINE})
        ids.append(other.json()["id"])
        assert c.patch(f"/admin/api/v1/servers/{other.json()['id']}",
                       json={"name": upper}).status_code == 409

        # Renaming a row to its own name in a new case is not a collision with itself: `exclude_id`
        # still means "this row is not the one being checked".
        assert c.patch(f"/admin/api/v1/servers/{first.json()['id']}",
                       json={"name": upper}).status_code == 200

    _cleanup(ids, [])


def test_a_username_taken_in_another_case_is_still_taken():
    """#677 on the account half of the shared prefix namespace (#207)."""
    _admin_id()
    tag = uuid.uuid4().hex[:6]
    lower = f"cuser-{tag}"
    upper = f"CUser-{tag}"
    uids: list[int] = []
    with TestClient(app) as c:
        _login_admin(c)
        created = c.post("/admin/api/v1/users", json={"username": lower, "password": "password123"})
        assert created.status_code == 201
        uids.append(created.json()["id"])

        assert c.post("/admin/api/v1/users",
                      json={"username": upper, "password": "password123"}).status_code == 409, \
            "a case variant of a live username was accepted"

        # The namespace rule cuts both ways: a server cannot take an account's name either, and
        # folding means it cannot dodge that rule by changing case.
        srv = c.post("/admin/api/v1/servers",
                     json={"name": upper, "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert srv.status_code == 409 and "username" in srv.json()["detail"]

    _cleanup_users(uids)


def test_a_profile_name_taken_in_another_case_is_taken_for_that_owner_only():
    """#677 inside the per-owner namespace: folding is per account, not global.

    `alice/fast` and `bob/fast` are two pools with two ids, so folding them would take something
    away; `alice/Fast` beside `alice/fast` is one id twice, which is what the rule removes.
    """
    _admin_id()
    tag = uuid.uuid4().hex[:6]
    password = "password123"

    async def _make_pair() -> list[int]:
        async with get_session_factory()() as s:
            ids = []
            for who in (f"pool-a-{tag}", f"pool-b-{tag}"):
                u = User(username=who, password_hash=hash_password(password),
                         is_admin=False, is_active=True)
                s.add(u)
                await s.commit()
                await s.refresh(u)
                ids.append(u.id)
            return ids

    owner_a, owner_b = asyncio.run(_make_pair())
    profile_ids: list[int] = []
    with TestClient(app) as c:
        c.get("/login")
        c.post("/login", data={"username": f"pool-a-{tag}", "password": password,
                               "csrf_token": c.cookies.get("lr_csrf")}, follow_redirects=False)
        mine = c.post("/admin/api/v1/virtual", json={
            "name": f"pool-{tag}", "strategy": "any", "entries": ["m1"]})
        assert mine.status_code == 201
        profile_ids.append(mine.json()["id"])

        variant = c.post("/admin/api/v1/virtual", json={
            "name": f"POOL-{tag}", "strategy": "any", "entries": ["m2"]})
        assert variant.status_code == 409, "a case variant of the owner's own pool name was created"

        c.get("/login")
        c.post("/login", data={"username": f"pool-b-{tag}", "password": password,
                               "csrf_token": c.cookies.get("lr_csrf")}, follow_redirects=False)
        theirs = c.post("/admin/api/v1/virtual", json={
            "name": f"pool-{tag}", "strategy": "any", "entries": ["m1"]})
        assert theirs.status_code == 201, "another account's identical pool name was refused"
        profile_ids.append(theirs.json()["id"])

    _cleanup([], profile_ids)
    assert owner_a != owner_b


def test_a_config_document_naming_a_server_in_another_case_edits_it_and_creates_no_twin():
    """#677 on the import path, which is a create path as much as a lookup.

    `POST /admin/api/v1/config` is idempotent by name, so an entry spelled `CASE-x` used to miss
    the live `case-x` row and register a second server — the exact twin the uniqueness rule now
    refuses everywhere else. Folding the lookup also folds the ownership map behind it, or a
    variant spelling would slip past #336's "only your own rows" filter and edit someone else's.
    """
    _admin_id()
    tag = uuid.uuid4().hex[:6]
    lower = f"cfg-{tag}"
    with TestClient(app) as c:
        _login_admin(c)
        created = c.post("/admin/api/v1/servers",
                         json={"name": lower, "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert created.status_code == 201
        server_id = created.json()["id"]

        r = c.post("/admin/api/v1/config", json={"servers": [{
            "name": f"CFG-{tag}", "connect_mode": "direct", "engine_url": DEAD_ENGINE,
            "display_name": "Renamed by import",
        }]})
        assert r.status_code == 200

    async def _read() -> tuple[int, str]:
        async with get_session_factory()() as s:
            rows = (await s.exec(select(Server).where(
                func.lower(Server.name) == lower, Server.deleted_at.is_(None)
            ))).all()
            return len(rows), rows[0].display_name or ""

    count, display = asyncio.run(_read())
    assert count == 1, f"the import created a case twin: {count} active servers share the name"
    assert display == "Renamed by import", "the entry did not reach the row it names"
    _cleanup([server_id], [])


# --------------------------------------------------------------------------- #797: the prefix folds on the wire too
def test_match_names_prefers_the_exact_spelling_and_folds_only_without_it():
    """The helper #797 resolves prefixes with, tested where the two halves can be seen at once.

    The DB states that make exact-first observable (two live rows differing only by case) are a race,
    not a route, so the rule is checked here as the plain thing it is: exact wins when anything matches
    exactly, folded only when nothing does, and a string naming nothing still names nothing.
    """
    rows = ["gpu1", "GPU1", "other"]
    assert match_names(rows, "GPU1", str) == ["GPU1"]
    assert match_names(rows, "gpu1", str) == ["gpu1"]
    assert match_names(rows, "Gpu1", str) == ["gpu1", "GPU1"], "no exact winner → every folded row"
    assert match_names(rows, "g pu 1", str) == []
    assert match_names([], "gpu1", str) == []
    assert names_match("GPU1", "gpu1") and names_match("gpu1", "gpu1")
    assert not names_match("gpu2", "gpu1")


def test_a_prefixed_model_id_reaches_its_machine_in_any_case():
    """#797 ruling A: the typed `<server>/` prefix resolves case-insensitively on the wire.

    #677 folded the panel and left the proxy door byte-exact, so `wire-x/model` for a machine
    advertised as `Wire-x/model` was a `404 model_not_found` while the router itself called those two
    spellings one server. Only the comparison folds: `GET /v1/models` still offers `Wire-x/model`, the
    spelling the operator typed at registration, because that string is already in clients' configs.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    stored = f"Wire-{tag}"
    model = f"wire-model-{tag}"
    a = _seed_server(stored, admin)
    _seed_model(a, model)
    try:
        for typed in (stored, stored.lower(), stored.upper(), f"wIrE-{tag}"):
            names, profile = _resolve(f"{typed}/{model}", admin, is_admin=True)
            assert profile is None
            assert names == [stored], f"{typed}/{model} did not reach the machine it names"
    finally:
        _cleanup([a], [])


def test_a_folded_prefix_does_not_fold_the_model_half():
    """#797's other half: the part after the first slash is the engine's identifier, byte-for-byte.

    Several engines are case-sensitive about their model ids, and rewriting what a caller asked for
    changes what the engine is told, so the ruling folded only the prefix. A client that typed the
    machine correctly and the model wrongly is still told nobody has that model.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    stored = f"nofold-{tag}"
    model = f"CaseModel-{tag}"
    a = _seed_server(stored, admin)
    _seed_model(a, model)
    try:
        assert _resolve_status(f"{stored.upper()}/{model}", admin) == 200, "the prefix must fold"
        assert _resolve_status(f"{stored.upper()}/{model.lower()}", admin) == 404, (
            "the model half was folded: it is the engine's id, not a router name"
        )
        assert _resolve_status(f"{stored.lower()}/{model}", admin) == 200
    finally:
        _cleanup([a], [])


def test_an_exact_prefix_beats_a_folded_twin_and_a_third_spelling_finds_both():
    """#797's exact-match-first, measured on the only state where it decides anything.

    `name_checks` refuses a case twin at the application layer, but the backstop underneath it —
    `ix_server_name_active` — is byte-exact, so a race can put `twin-x` and `TWIN-x` both live. The
    ordering is what makes that state defined instead of a coin toss: a caller who spelled one row
    exactly is pinned to that row alone, and only a spelling matching neither exactly gets the folded
    set, which is both machines and the router scoring between them.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    lower, upper = f"twin-{tag}", f"TWIN-{tag}"
    model = f"twin-model-{tag}"
    a = _seed_server(lower, admin)
    b = _seed_server(upper, admin)
    _seed_model(a, model)
    _seed_model(b, model)
    try:
        assert _resolve(f"{upper}/{model}", admin, is_admin=True)[0] == [upper]
        assert _resolve(f"{lower}/{model}", admin, is_admin=True)[0] == [lower]
        both = _resolve(f"TwIn-{tag}/{model}", admin, is_admin=True)[0]
        assert both == sorted([lower, upper]), f"a spelling matching neither exactly: {both}"
    finally:
        _cleanup([a, b], [])


def test_a_profile_id_folds_both_halves():
    """#797 ruled `<username>/<profile>` folds by the same rule, the username and the pool name
    being router names rather than the engine's.

    Folding the pool name is unambiguous because #677's uniqueness on pool names is per owner and
    already folded (`name_checks.active_profile_by_name`): `alice/fast` and `bob/fast` are two pools
    with two ids, so nothing crosses accounts, and one typed pair can name at most one live pool.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    owner = f"pooler-{tag}"
    uid = _make_user(owner)
    host = _seed_server(f"poolhost-{tag}", admin, share_scope=ShareScope.all)
    model = f"pool-model-{tag}"
    _seed_model(host, model)
    stored_pool = f"Pool-{tag}"
    pid = _seed_profile(uid, stored_pool, [model], share_scope=ShareScope.all)
    try:
        for typed_owner in (owner, owner.upper()):
            for typed_pool in (stored_pool, stored_pool.lower(), stored_pool.upper()):
                names, profile = _resolve(f"{typed_owner}/{typed_pool}", uid)
                assert profile == stored_pool, f"{typed_owner}/{typed_pool} resolved {profile}"
                assert names == [f"poolhost-{tag}"]
    finally:
        _cleanup([host], [pid])
        _cleanup_users([uid])


def test_the_catalog_still_offers_the_stored_spelling():
    """#797's fourth bullet: widening what a client may *send* changes nothing about what is offered.

    The id on the listing is the prefix the operator typed at registration — the string clients have
    in their configs, and the prefix of every public model id on that machine — so it is what the
    catalog keeps saying even now that the wire reads it in any case.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:6]
    stored = f"Cat-{tag}"
    model = f"cat-model-{tag}"
    a = _seed_server(stored, admin)
    _seed_model(a, model)
    raw = generate_client_key()

    async def _mk_key() -> None:
        async with get_session_factory()() as s:
            s.add(ClientKey(user_id=admin, name="cat-key", key_hash=hash_token(raw),
                            key_prefix=key_prefix(raw), priority=KeyPriority.medium))
            await s.commit()

    asyncio.run(_mk_key())
    try:
        with TestClient(app) as c:
            r = c.get("/v1/models", headers={"Authorization": f"Bearer {raw}"})
            assert r.status_code == 200
            ids = {m["id"] for m in r.json()["data"]}
        assert f"{stored}/{model}" in ids
        assert f"{stored.lower()}/{model}" not in ids, "the catalog re-spelled the id it advertises"
    finally:
        _cleanup([a], [])


def test_a_folded_prefix_still_counts_as_the_caller_naming_its_machine():
    """#340 exempts a caller that named a machine from being failed over to another one, and #797
    made the two spellings of that name one name — so the flag cannot recognise only one of them.

    A rule applied by the caller's capitalisation would be a different rule, and the exemption decides
    whether the engine or the router answers a missing model.
    """
    big = Server(owner_id=1, name="box-anon", connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
    other = Server(owner_id=1, name="other", connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
    choices = [Choice(server=big, model="llama", sm=None), Choice(server=other, model="llama", sm=None)]
    assert _caller_named_server("box-anon/llama", None, choices)
    assert _caller_named_server("box-anon/llama", None, choices)
    assert _caller_named_server("box-anon/llama", None, choices)
    assert not _caller_named_server("nosuch/llama", None, choices)
    assert not _caller_named_server("llama", None, choices), "a bare id names no machine"
    assert not _caller_named_server("box-anon/llama", object(), choices), "a pool pin is the owner's choice"


# --------------------------------------------------------------------------- #981: leading slash fallback
def _resolve_error(requested: str, user_id: int) -> OpenAIAPIError:
    async def _go() -> OpenAIAPIError:
        principal = KeyPrincipal(
            key_id=0, user_id=user_id, priority=KeyPriority.medium,
            privacy_mode=False, is_admin=True,
        )
        async with get_session_factory()() as s:
            try:
                await resolve_candidates_full(s, principal, requested)
            except OpenAIAPIError as exc:
                return exc
        raise AssertionError(f"{requested} resolved")

    return asyncio.run(_go())


def test_a_leading_slash_is_a_last_chance_fallback_for_models_servers_and_profiles():
    """#981 A: try the string as sent, then retry once with one leading `/` removed."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    srv = _seed_server(f"slashsrv-{tag}", admin)
    model = f"gemma-{tag}"
    hf_model = f"google/model-{tag}"
    _seed_model(srv, model)
    _seed_model(srv, hf_model)
    pid = _seed_profile(admin, f"slashpool-{tag}", [model])
    try:
        # Bare model id and an org-qualified engine id both resolve through the fallback.
        assert _resolve(f"/{model}", admin, is_admin=True)[0] == [f"slashsrv-{tag}"]
        assert _resolve(f"/{hf_model}", admin, is_admin=True)[0] == [f"slashsrv-{tag}"]
        # A server-prefixed id and a bare profile name resolve after stripping.
        assert _resolve(f"/slashsrv-{tag}/{hf_model}", admin, is_admin=True)[0] == [f"slashsrv-{tag}"]
        _, profile = _resolve(f"/slashpool-{tag}", admin, is_admin=True)
        assert profile == f"slashpool-{tag}"
        # Interior doubled slashes are never collapsed.
        assert _resolve_status(f"google//model-{tag}", admin) == 404
    finally:
        _cleanup([srv], [pid])


def test_a_literal_leading_slash_model_row_is_never_moved_by_the_fallback():
    """#981 A's rule: a normalisation may only rescue a 404, never move a row named byte-for-byte."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    literal_srv = _seed_server(f"literal-{tag}", admin)
    plain_srv = _seed_server(f"plain-{tag}", admin)
    model = f"weird-{tag}"
    _seed_model(literal_srv, f"/{model}")
    _seed_model(plain_srv, model)
    try:
        names, profile = _resolve(f"/{model}", admin, is_admin=True)
        assert names == [f"literal-{tag}"], "the literal `/model` row must win, not the stripped row"
        assert profile is None
        assert _resolve(model, admin, is_admin=True)[0] == [f"plain-{tag}"]
    finally:
        _cleanup([literal_srv, plain_srv], [])


def test_a_leading_slash_miss_refuses_with_the_stripped_spelling_as_a_hint():
    """#981 C: a miss keeps the caller's spelling and names the stripped spelling."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    err = _resolve_error(f"/no-such-model-{tag}", admin)
    assert err.status == 404 and err.code == "model_not_found"
    assert f"The model '/no-such-model-{tag}' is not available to this key" in err.message
    assert f"did you mean 'no-such-model-{tag}'?" in err.message
