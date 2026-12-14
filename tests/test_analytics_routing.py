"""Routing / pinning analytics (§11): pin effectiveness, warm-model effectiveness,
latency/throughput breakdown, and the detailed per-request log — verified against
seeded RequestLog rows and the SSR / REST surfaces."""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _seed() -> dict:
    """Insert an admin, a key, a server, and three request rows for a unique model.

    Row A: served, pin HIT, model READY, streamed, with usage → decode + prefill rates.
    Row B: served, pin RENEWED, model LOADING, non-streaming (ttft == latency).
    Row C: 502 error → excluded from every effectiveness / latency average.
    """
    model = f"routing-report-{uuid.uuid4().hex[:10]}"
    key_raw = generate_client_key()
    info: dict = {}

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            key = ClientKey(
                user_id=admin.id, name="routing-key", key_hash=hash_token(key_raw),
                key_prefix="sk-lr-rt", priority=KeyPriority.medium,
            )
            session.add(key)
            await session.commit()
            await session.refresh(key)
            server = Server(
                owner_id=admin.id, name="routing-server", connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:1",
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)

            common = {
                "ts": utcnow(), "model_requested": model, "model_resolved": model,
                "user_id": admin.id, "key_id": key.id, "server_id": server.id,
            }
            session.add_all([
                RequestLog(**common, status=200, latency_ms=1000, ttft_ms=200, queue_wait_ms=50,
                           prompt_tokens=100, completion_tokens=800, pin_state="hit",
                           model_status="ready", streamed=True, client_ip="10.1.2.3"),
                RequestLog(**common, status=200, latency_ms=500, ttft_ms=500, queue_wait_ms=0,
                           prompt_tokens=50, completion_tokens=100, pin_state="renewed",
                           model_status="loading", streamed=False, client_ip="10.9.9.9"),
                RequestLog(**common, status=502, error_class="transport_error", latency_ms=100,
                           ttft_ms=None, queue_wait_ms=10, pin_state="hit",
                           model_status="ready", streamed=False, client_ip="10.1.2.3"),
            ])
            await session.commit()
            info.update(model=model, key_id=key.id, server_id=server.id, admin_id=admin.id)

    asyncio.run(_go())
    return info


def _run(coro_fn):
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return await coro_fn(session)

    return asyncio.run(_go())


# --------------------------------------------------------------------------- effectiveness + breakdown
def test_routing_by_model_effectiveness_and_breakdown():
    info = _seed()
    model = info["model"]
    rows = _run(lambda s: analytics.routing_by_model(s, since=utcnow() - timedelta(hours=1), limit=1000))
    entry = next((r for r in rows if r["model"] == model), None)
    assert entry is not None

    # Pinning effectiveness (served rows only: the 502 is excluded).
    assert entry["requests"] == 3
    assert entry["served"] == 2
    assert entry["pin_hit"] == 1
    assert entry["pin_renewed"] == 1
    assert entry["pin_created"] == 0
    assert entry["pin_hit_rate"] == 0.5  # 1 hit / (1 hit + 1 renewed)

    # Warm-model effectiveness.
    assert entry["warm_ready"] == 1
    assert entry["warm_loading"] == 1
    assert entry["warm_unloaded"] == 0
    assert entry["warm_ready_rate"] == 0.5

    # Latency / throughput breakdown.
    assert entry["avg_queue_wait_ms"] == 25.0   # (50 + 0) / 2
    assert entry["avg_ttft_ms"] == 350.0        # (200 + 500) / 2
    assert entry["avg_decode_ms"] == 800.0      # only the streamed row has a decode window
    assert entry["avg_latency_ms"] == 750.0     # (1000 + 500) / 2
    # #620's ruling 23071: only the streamed row is a prefill sample. The other row was answered in one
    # piece, so its `ttft_ms` is its `latency_ms` and its "rate" is 50 tokens over a window that contains
    # the reply — the number #436 measured at 302.3 tok/s fleet-wide against 17,726.3 for streamed rows.
    # The refusal is counted, so a dash here says the traffic was there and the window was not.
    assert entry["avg_prefill_tps"] == 500.0    # 100 tokens over the streamed row's 200 ms
    assert entry["prefill_samples"] == 1
    assert entry["prefill_refused_non_streamed"] == 1
    assert entry["prefill_refused_no_clock"] == 0
    assert entry["avg_decode_tps"] == 1000.0    # 800 / 0.8 (streamed row only)
    assert entry["avg_output_tps"] == 500.0     # (800/1.0 + 100/0.5) / 2 = (800 + 200) / 2


def test_avg_prefill_tps_counts_only_the_tokens_the_engine_had_to_compute():
    """#486: the throughput breakdown divides the **uncached** prompt, not the reported one.

    Three served rows on one model, all with a 200 ms first-token clock:

      A — 1,000 prompt tokens, 950 of them served from the engine's prefix cache → 50 computed → 250 tok/s
      B — 1,000 prompt tokens, none cached → 5,000 tok/s
      C — 1,000 prompt tokens, all cached → nothing to compute, so no rate at all: its first byte is
            a cache lookup, and averaging a 0 in would report a speed the machine did not run at.

    The mean of the two that measured is 2,625. The whole-prompt formula would have said 5,000 for
    all three rows, which is the figure that read as an 8-bit MoE moving 180,000 tokens a second.
    """
    model = f"prefill-uncached-{uuid.uuid4().hex[:10]}"

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            server = Server(
                owner_id=admin.id, name=f"prefill-{uuid.uuid4().hex[:6]}",
                connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:1",
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            for cached in (950, 0, 1_000):
                session.add(RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=admin.id, server_id=server.id, status=200,
                    latency_ms=1000, ttft_ms=200, prompt_tokens=1_000, cached_tokens=cached,
                    completion_tokens=500, streamed=True,
                ))
            await session.commit()

    asyncio.run(_go())
    rows = _run(lambda s: analytics.routing_by_model(s, since=utcnow() - timedelta(hours=1), limit=1000))
    entry = next((r for r in rows if r["model"] == model), None)
    assert entry is not None
    assert entry["served"] == 3
    assert entry["avg_prefill_tps"] == 2625.0


def test_routing_report_and_by_server_present():
    info = _seed()
    report = _run(lambda s: analytics.routing_report(s, since=utcnow() - timedelta(hours=1)))
    for key in ("requests", "served", "pin_hit", "pin_hit_rate", "warm_ready_rate",
                "avg_queue_wait_ms", "avg_ttft_ms", "avg_decode_ms", "avg_prefill_tps",
                "avg_decode_tps", "avg_output_tps"):
        assert key in report
    assert report["requests"] >= 3
    assert report["pin_hit"] >= 1

    servers = _run(lambda s: analytics.routing_by_server(s, since=utcnow() - timedelta(hours=1), limit=1000))
    entry = next((r for r in servers if r["server_id"] == info["server_id"]), None)
    assert entry is not None
    assert entry["requests"] == 3
    assert entry["pin_hit"] == 1


# --------------------------------------------------------------------------- detailed request log
def test_recent_requests_joins_names_and_derives_rates():
    info = _seed()
    model = info["model"]
    rows = _run(lambda s: analytics.recent_requests(s, since=utcnow() - timedelta(hours=1), limit=100))
    mine = [r for r in rows if r["model"] == model]
    assert len(mine) == 3

    hit = next(r for r in mine if r["pin_state"] == "hit" and r["status"] == 200)
    assert hit["client_ip"] == "10.1.2.3"
    assert hit["key_name"] == "routing-key"
    assert hit["username"] == ADMIN_USER
    assert hit["server_name"] == "routing-server"
    assert hit["prefill_ms"] == 200
    assert hit["decode_ms"] == 800
    assert hit["prefill_tps"] == 500.0
    assert hit["decode_tps"] == 1000.0
    assert hit["output_tps"] == 800.0

    renewed = next(r for r in mine if r["pin_state"] == "renewed")
    assert renewed["decode_ms"] is None  # non-streaming: ttft == latency, no decode window
    assert renewed["decode_tps"] is None
    # #620's ruling 23071: that same row has no prefill window either. Its `ttft_ms` is the whole
    # attempt, so 50 tokens over it is not a prefill rate, and `prefill_ms` goes with the rate because
    # a duration is the same claim in milliseconds. What the row still says honestly is its first-token
    # time and its end-to-end rate.
    assert renewed["prefill_ms"] is None
    assert renewed["prefill_tps"] is None
    assert renewed["ttft_ms"] == 500, "a first token is a real first token on any engine"
    assert renewed["output_tps"] == 200.0

    errored = next(r for r in mine if r["status"] == 502)
    assert errored["prefill_tps"] is None
    assert errored["decode_tps"] is None


# --------------------------------------------------------------------------- SSR + REST surfaces
def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_analytics_and_requests_pages_render_routing():
    info = _seed()
    model = info["model"]
    with TestClient(app) as c:
        _login(c)

        analytics_page = c.get("/analytics?window=1")
        assert analytics_page.status_code == 200
        assert "Routing effectiveness" in analytics_page.text
        assert "Latency" in analytics_page.text
        assert "Per-server stats" in analytics_page.text  # #204: one table, not "By server" + "Routing by server"

        requests_page = c.get("/requests?window=1")
        assert requests_page.status_code == 200
        assert "Request log" in requests_page.text
        assert model in requests_page.text
        assert "10.1.2.3" in requests_page.text


def test_analytics_rest_routing_and_requests():
    info = _seed()
    model = info["model"]
    with TestClient(app) as c:
        _login(c)

        routing = c.get("/admin/api/v1/analytics/routing?window=1")
        assert routing.status_code == 200
        body = routing.json()
        assert "pin_hit_rate" in body and "warm_ready_rate" in body and "avg_decode_tps" in body

        servers = c.get("/admin/api/v1/analytics/routing/servers?window=1")
        assert servers.status_code == 200
        assert isinstance(servers.json(), list)

        models_r = c.get("/admin/api/v1/analytics/routing/models?window=1")
        assert models_r.status_code == 200
        assert any(r["model"] == model for r in models_r.json())

        requests = c.get("/admin/api/v1/analytics/requests?window=1&limit=100")
        assert requests.status_code == 200
        mine = [r for r in requests.json() if r["model"] == model]
        assert len(mine) == 3
        assert all("client_ip" in r and "key_name" in r and "queue_wait_ms" in r for r in mine)
