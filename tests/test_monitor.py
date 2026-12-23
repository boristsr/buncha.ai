"""Phase 7 monitoring tests (§11, §16.7): health-check degraded/recovery with the
consecutive-failure threshold, retention pruning, and the dashboard / analytics pages.
"""
from __future__ import annotations

import os
import uuid
from datetime import timedelta

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlmodel import select

import live_uvicorn
from buncha_ai import models
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ConnectionPin,
    ConnectMode,
    PendingSignup,
    RequestLog,
    ResponseState,
    Server,
    ServerMetrics,
    ServerStatus,
    User,
    utcnow,
)
from buncha_ai.monitor.health import clear_health_state, failure_count, health_check_cycle
from buncha_ai.monitor.retention import prune_expired
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


# `live_uvicorn` instead of a hand-picked port: #935. A released port can be taken by another process
# before uvicorn binds it, and the failure lands as CancelledError in whoever is waiting for the server.
_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


async def _ensure_tables() -> None:
    """Create the schema for tests that use the DB without starting the router app."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(models.SQLModel.metadata.create_all)


async def _make_owner() -> int:
    """Ensure a user exists to own test servers (bootstrap admin may not be created
    unless the router app has run)."""
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=f"owner-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _ensure_admin() -> int:
    """Ensure the bootstrap admin exists with the known test password. `bootstrap_admin`
    only runs on an empty users table, so tests that create users first must ensure it."""
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        admin = User(
            username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
        )
        session.add(admin)
        await session.commit()
        await session.refresh(admin)
        return admin.id


async def _make_direct_server(owner_id: int, port: int) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"health-{port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}",
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return server.id


async def _server_status(server_id: int) -> ServerStatus:
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        return server.status


# --------------------------------------------------------------------------- health checks
async def test_health_degrades_after_consecutive_failures_and_recovers():
    state = {"fail": True}
    engine = FastAPI()

    @engine.get("/v1/models")
    async def _models():
        if state["fail"]:
            return JSONResponse({"error": "engine down"}, status_code=500)
        return {"object": "list", "data": [{"id": "hm", "object": "model", "owned_by": "mock"}]}

    engine_pair = await _start(engine)
    port = engine_pair.port
    clear_health_state()
    try:
        owner = await _make_owner()
        server_id = await _make_direct_server(owner, port)

        # Below the threshold: a single blip must not flap the server out of routing.
        await health_check_cycle()
        assert failure_count(server_id) == 1
        assert await _server_status(server_id) != ServerStatus.degraded

        threshold = get_settings().health_failure_threshold
        for _ in range(threshold - 1):
            await health_check_cycle()
        assert failure_count(server_id) == threshold
        assert await _server_status(server_id) == ServerStatus.degraded

        # Recovery: a successful probe returns the server to online and clears the count.
        state["fail"] = False
        await health_check_cycle()
        assert failure_count(server_id) == 0
        assert await _server_status(server_id) == ServerStatus.online
    finally:
        clear_health_state()
        await _shutdown(engine_pair)


async def test_health_skips_offline_tunnel_server():
    """A tunnel server whose WS is down is left offline and not probed (§11)."""
    owner = await _make_owner()
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner, name="tunnel-offline", connect_mode=ConnectMode.tunnel,
            engine_url="http://127.0.0.1:1", tunnel_token_hash="unused-hash",
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id

    clear_health_state()
    await health_check_cycle()
    # Not probed → no probe failure recorded, status stays offline (the endpoint owns liveness),
    # but its offline backoff still advances so requests to its cached models back off (#32).
    assert failure_count(server_id) == 0
    assert await _server_status(server_id) == ServerStatus.offline
    async with factory() as session:
        srv = await session.get(Server, server_id)
        assert srv.backoff_attempt >= 1


# --------------------------------------------------------------------------- retention
async def test_retention_prunes_old_logs_and_expired_state():
    settings = get_settings()
    owner = await _make_owner()
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner, name="retention", connect_mode=ConnectMode.direct,
            engine_url="http://127.0.0.1:1",
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        sid = server.id

    now = utcnow()
    old = now - timedelta(days=settings.request_log_retention_days + 1)
    async with factory() as session:
        session.add(RequestLog(ts=old, model_requested="old-model", status=200, server_id=sid))
        session.add(RequestLog(ts=now, model_requested="recent-model", status=200, server_id=sid))
        session.add(ServerMetrics(server_id=sid, ts=old))
        session.add(ServerMetrics(server_id=sid, ts=now))
        session.add(ResponseState(
            response_id="old-resp", server_id=sid, model="m", expires_at=now - timedelta(seconds=10)
        ))
        session.add(ResponseState(
            response_id="live-resp", server_id=sid, model="m", expires_at=now + timedelta(hours=1)
        ))
        # #401: `connection_pin` had foreign keys but no rule, so an expired pin row was permanent.
        # #868 takes the credential out of the pin's identity, so the two rows are seeded on conversation
        # ids directly; the machine is still a real server, because that foreign key survives.
        session.add(ConnectionPin(
            conversation_id="conv-retention-old", model="old-pin", server_id=sid,
            expires_at=now - timedelta(seconds=10),
        ))
        session.add(ConnectionPin(
            conversation_id="conv-retention-live", model="live-pin", server_id=sid,
            expires_at=now + timedelta(hours=1),
        ))
        session.add(PendingSignup(
            username="old-pending", password_hash="x",
            requested_at=now - timedelta(days=settings.pending_signup_expiry_days + 1),
        ))
        session.add(PendingSignup(username="fresh-pending", password_hash="x", requested_at=now))
        await session.commit()
        pin_sid = sid

    counts = await prune_expired()
    assert counts["request_log"] >= 1
    assert counts["server_metrics"] >= 1
    assert counts["response_state"] >= 1
    assert counts["connection_pin"] >= 1
    assert counts["pending_signup"] >= 1

    async with factory() as session:
        assert (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == "old-model")
        )).all() == []
        assert len((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == "recent-model")
        )).all()) == 1
        assert await session.get(ResponseState, "old-resp") is None
        assert await session.get(ResponseState, "live-resp") is not None
        kept = (await session.exec(
            select(ConnectionPin).where(ConnectionPin.server_id == pin_sid)
        )).all()
        assert [p.model for p in kept] == ["live-pin"], (
            f"#401: retention pruned or kept the wrong pins: "
            f"{[(p.model, p.server_id) for p in kept]} on server {pin_sid}"
        )
        pending = (await session.exec(select(PendingSignup.username))).all()
        assert "old-pending" not in pending and "fresh-pending" in pending


async def test_retention_keeps_pending_signups_when_expiry_is_zero(monkeypatch):
    """`pending_signup_expiry_days = 0` keeps today's keep-forever behaviour (#1023)."""
    settings = get_settings()
    monkeypatch.setattr(settings, "pending_signup_expiry_days", 0)
    factory = get_session_factory()
    async with factory() as session:
        session.add(PendingSignup(
            username="never-expired", password_hash="x",
            requested_at=utcnow() - timedelta(days=999),
        ))
        await session.commit()
    counts = await prune_expired()
    assert counts["pending_signup"] == 0
    async with factory() as session:
        assert (await session.exec(
            select(PendingSignup).where(PendingSignup.username == "never-expired")
        )).first() is not None


# --------------------------------------------------------------------------- dashboard / analytics
async def test_dashboard_and_analytics_pages_render_for_admin():
    router = await _start(router_app)
    router_port = router.port
    try:
        # Ensure the admin (bootstrap skips when other tests created users first) and
        # seed a request log so the pages have data to render.
        admin_id = await _ensure_admin()
        factory = get_session_factory()
        async with factory() as session:
            # The analytics "by model" table is a top-20 ordered by request count, and other
            # test modules have already logged their own port-unique models by now. Seed the
            # probe model above the busiest of them so it surfaces regardless of test order.
            top = (await session.exec(
                select(func.count()).select_from(RequestLog)
                .group_by(RequestLog.model_requested).order_by(func.count().desc()).limit(1)
            )).all()
            seed_n = (int(top[0]) if top else 0) + 2
            for _ in range(seed_n):
                session.add(RequestLog(
                    ts=utcnow(), model_requested="analytics-probe-model", status=200,
                    user_id=admin_id, key_id=None, server_id=None, latency_ms=42,
                ))
            await session.commit()

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}", follow_redirects=False
        ) as client:
            await client.get("/login")  # sets the lr_csrf cookie
            csrf = client.cookies.get("lr_csrf")
            assert csrf
            login = await client.post(
                "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": csrf}
            )
            assert login.status_code == 303  # signed-in → redirect to /

            dash = await client.get("/")
            assert dash.status_code == 200
            assert "Dashboard" in dash.text
            assert "Servers" in dash.text

            analytics = await client.get("/analytics")
            assert analytics.status_code == 200
            assert "Analytics" in analytics.text
            assert "analytics-probe-model" in analytics.text  # seeded row surfaces in "by model"
    finally:
        await _shutdown(router)
