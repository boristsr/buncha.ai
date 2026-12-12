"""Per-model concurrency capacity API (#83).

Capacity for a model = the live, enabled servers offering it, each contributing its own
``max_concurrent``. This suite checks the arithmetic, that disabled / degraded / tombstoned
contributors are excluded, the per-model endpoint (including 404), and that a normal user only sees
capacity backed by their own servers.
"""
from __future__ import annotations

import asyncio
import uuid

from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerModel, ServerStatus, ShareScope, User, utcnow
from buncha_ai.security import hash_password

DEAD_ENGINE = "http://127.0.0.1:59996"


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


async def _seed() -> dict:
    """An admin with four servers (two live, one disabled, one degraded) and a normal user with one.

    Model "x" is offered by all four admin servers, but only the two live ones should count; "gone"
    is tombstoned on a live server; "z" lives only on the normal user's server.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    admin_name, admin_pass = f"cap-admin-{suffix}", "cappass123"
    user_name, user_pass = f"cap-user-{suffix}", "cappass123"
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=admin_name, password_hash=hash_password(admin_pass), is_admin=True, is_active=True)
        user = User(username=user_name, password_hash=hash_password(user_pass), is_admin=False, is_active=True)
        s.add_all([admin, user])
        await s.commit()
        await s.refresh(admin)
        await s.refresh(user)

        live_a = Server(owner_id=admin.id, name=f"capA-{suffix}", connect_mode=ConnectMode.direct,
                        engine_url=DEAD_ENGINE, max_concurrent=4, share_scope=ShareScope.owner)
        live_b = Server(owner_id=admin.id, name=f"capB-{suffix}", connect_mode=ConnectMode.direct,
                        engine_url=DEAD_ENGINE, max_concurrent=6, share_scope=ShareScope.owner)
        disabled = Server(owner_id=admin.id, name=f"capC-{suffix}", connect_mode=ConnectMode.direct,
                          engine_url=DEAD_ENGINE, max_concurrent=10, enabled=False, share_scope=ShareScope.owner)
        degraded = Server(owner_id=admin.id, name=f"capD-{suffix}", connect_mode=ConnectMode.direct,
                          engine_url=DEAD_ENGINE, max_concurrent=10, status=ServerStatus.degraded,
                          share_scope=ShareScope.owner)
        user_srv = Server(owner_id=user.id, name=f"capE-{suffix}", connect_mode=ConnectMode.direct,
                          engine_url=DEAD_ENGINE, max_concurrent=3, share_scope=ShareScope.owner)
        s.add_all([live_a, live_b, disabled, degraded, user_srv])
        await s.commit()
        for srv in (live_a, live_b, disabled, degraded, user_srv):
            await s.refresh(srv)

        s.add_all([
            ServerModel(server_id=live_a.id, model_id="x"),
            ServerModel(server_id=live_a.id, model_id="y"),
            ServerModel(server_id=live_a.id, model_id="gone", deleted_at=utcnow()),  # tombstoned (#88)
            ServerModel(server_id=live_b.id, model_id="x"),
            ServerModel(server_id=disabled.id, model_id="x"),   # on a disabled server
            ServerModel(server_id=degraded.id, model_id="x"),   # on a degraded server
            ServerModel(server_id=user_srv.id, model_id="z"),
        ])
        await s.commit()

    return {
        "admin_name": admin_name, "admin_pass": admin_pass,
        "user_name": user_name, "user_pass": user_pass,
        "live_a": live_a.id, "live_b": live_b.id,
    }


def test_capacity_sums_live_servers_and_lists_contributors():
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        agg = c.get("/admin/api/v1/model-capacity").json()
        cap = {row["model"]: row for row in agg}

        # "x" is offered by four admin servers, but only the two live ones count: 4 + 6.
        assert cap["x"]["capacity"] == 10
        assert {s["server_id"] for s in cap["x"]["servers"]} == {seed["live_a"], seed["live_b"]}
        assert cap["x"]["capacity"] == sum(s["max_concurrent"] for s in cap["x"]["servers"])

        # "y" is on one live server only.
        assert cap["y"]["capacity"] == 4

        # Tombstoned "gone" is not a capacity entry at all.
        assert "gone" not in cap


def test_capacity_per_model_endpoint_and_404():
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        one = c.get("/admin/api/v1/model-capacity/x").json()
        assert one["model"] == "x"
        assert one["capacity"] == 10
        assert len(one["servers"]) == 2

        assert c.get("/admin/api/v1/model-capacity/unknown").status_code == 404
        # A model that exists only as a tombstone has no live offering → 404.
        assert c.get("/admin/api/v1/model-capacity/gone").status_code == 404


def test_an_unlimited_contributor_leaves_the_sum_answerless():
    """#697: a machine with no ceiling answers any count, so `capacity` has no number to report.

    `0 + 4` reads as 4, which would tell a client to self-throttle against a bound the fleet does not
    have; the contributor list alone does not say which entry was the unlimited one either. `null`
    beside the list — where the uncapped machine is still visible with its `0` — is the answer that
    cannot be misread as a ceiling.
    """
    async def _seed() -> dict:
        await _ensure_tables()
        suffix = uuid.uuid4().hex[:8]
        name, pw = f"cap-unlim-{suffix}", "cappass123"
        factory = get_session_factory()
        async with factory() as s:
            admin = User(username=name, password_hash=hash_password(pw), is_admin=True, is_active=True)
            s.add(admin)
            await s.commit()
            await s.refresh(admin)
            free = Server(owner_id=admin.id, name=f"unlim-{suffix}", connect_mode=ConnectMode.direct,
                          engine_url=DEAD_ENGINE, max_concurrent=0, share_scope=ShareScope.owner)
            capped = Server(owner_id=admin.id, name=f"capped-{suffix}", connect_mode=ConnectMode.direct,
                            engine_url=DEAD_ENGINE, max_concurrent=4, share_scope=ShareScope.owner)
            s.add_all([free, capped])
            await s.commit()
            await s.refresh(free)
            await s.refresh(capped)
            s.add_all([
                ServerModel(server_id=free.id, model_id="any"),
                ServerModel(server_id=capped.id, model_id="any"),
                ServerModel(server_id=capped.id, model_id="capped-only"),
            ])
            await s.commit()
        return {"name": name, "pw": pw, "free": free.id}

    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["name"], seed["pw"])
        rows = {row["model"]: row for row in c.get("/admin/api/v1/model-capacity").json()}

        assert rows["any"]["capacity"] is None
        assert {s["max_concurrent"] for s in rows["any"]["servers"]} == {0, 4}
        assert seed["free"] in {s["server_id"] for s in rows["any"]["servers"]}

        # A model nobody leaves uncapped still sums exactly as it did before this rule existed.
        assert rows["capped-only"]["capacity"] == 4
        assert c.get("/admin/api/v1/model-capacity/any").json()["capacity"] is None


def test_capacity_is_scoped_to_the_owner():
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["user_name"], seed["user_pass"])
        agg = c.get("/admin/api/v1/model-capacity").json()
        models = {row["model"] for row in agg}
        # A normal user sees only their own server's model, not the admin's "x"/"y".
        assert models == {"z"}
        assert agg[0]["capacity"] == 3
