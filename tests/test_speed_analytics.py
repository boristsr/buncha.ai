"""Speed analytics (#86): tokens/sec at three granularities, exposed to agents.

`speed_report` groups served requests by model, by server, and by (server, model_resolved), and
computes prefill / decode / output tokens-per-second — each gated on a minimum sample count so a
lone request never ranks a model. The same numbers ride on the model catalog (and therefore the MCP
`list_models` tool) and on `GET /admin/api/v1/analytics/speed`. This suite checks the arithmetic,
the sample gate, the per-(server,model) breakdown, and both API surfaces.

The second gate is on the *content* of a sample (#216): a reply that generated almost nothing —
the shape a probe or a load-test request answers with — measures scheduling rather than generation,
so it is excluded from the decode and output rates and from their sample counts. That is what lets
a surface distinguish "not enough traffic yet" from "traffic that never generated anything".
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ConnectMode,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
    utcnow,
)
from llm_router.monitor import analytics
from llm_router.security import hash_password

DEAD_ENGINE = "http://127.0.0.1:59995"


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
    """An admin-owned server with two models and a controlled set of request logs.

    "fast" has three served streamed requests (identical primitives) → clean rates; "single" has one
    served request → every rate is gated away; a 500 on "fast" is not served and must not count.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    admin_name, admin_pass = f"speed-admin-{suffix}", "speedpass123"
    fast = f"fast-{suffix}"
    single = f"single-{suffix}"
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=admin_name, password_hash=hash_password(admin_pass), is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        srv = Server(owner_id=admin.id, name=f"speed-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
        s.add(srv)
        await s.commit()
        await s.refresh(srv)
        s.add_all([
            ServerModel(server_id=srv.id, model_id=fast, status=ModelStatus.ready),
            ServerModel(server_id=srv.id, model_id=single, status=ModelStatus.ready),
        ])

        def log(model, *, status=200, prompt=None, ttft=None, completion=None, latency=None):
            return RequestLog(
                user_id=admin.id, server_id=srv.id, model_requested=model, model_resolved=model,
                status=status, prompt_tokens=prompt, ttft_ms=ttft, completion_tokens=completion,
                latency_ms=latency, streamed=True,
            )

        # "fast": 3 served requests, each prompt 1000 / ttft 1000ms / completion 500 / latency 2000ms
        #   → prefill 1000 tok/s, decode 500 tok/s (window 1000ms), output 250 tok/s.
        for _ in range(3):
            s.add(log(fast, prompt=1000, ttft=1000, completion=500, latency=2000))
        # "single": exactly one served request → below the sample gate → all rates None.
        s.add(log(single, prompt=1000, ttft=1000, completion=500, latency=2000))
        # A failed request on "fast" is not served and must not enter any sample count.
        s.add(log(fast, status=500, prompt=1000, ttft=1000, completion=500, latency=2000))

        await s.commit()
        sid = srv.id

    return {"admin_name": admin_name, "admin_pass": admin_pass, "server_id": sid, "fast": fast, "single": single}


def test_speed_report_groups_and_gates():
    seed = asyncio.run(_seed())

    async def _go():
        await _ensure_tables()
        async with get_session_factory()() as s:
            # limit=None → every (server, model) group, not just the top-50-by-samples board
            # cut. This test seeds 1-3 sample groups; a full-suite run accumulates enough
            # other groups that a seeded low-rank row would otherwise fall off the cut —
            # the same silent-zero pitfall #86 flagged for the catalog.
            return await analytics.speed_report(
                s, since=utcnow() - timedelta(hours=24), user_id=None, min_samples=3,
                limit=None,
            )

    report = asyncio.run(_go())

    models = {m["model"]: m for m in report["models"]}
    fast = models[seed["fast"]]
    assert fast["samples"] == 3
    assert fast["prefill_tps"] == 1000.0
    assert fast["decode_tps"] == 500.0
    assert fast["output_tps"] == 250.0

    # "single" has one served request → below the gate → no rate, but the sample count is reported.
    single = models[seed["single"]]
    assert single["samples"] == 1
    assert single["prefill_tps"] is None and single["decode_tps"] is None and single["output_tps"] is None

    # Per-(server, model) breakdown exists for both models on the server.
    sm = {(e["server_id"], e["model"]): e for e in report["server_models"]}
    assert (seed["server_id"], seed["fast"]) in sm
    assert sm[(seed["server_id"], seed["fast"])]["decode_tps"] == 500.0

    # Per-server aggregates the served requests across both models (the 500 is excluded).
    server = next(e for e in report["servers"] if e["server_id"] == seed["server_id"])
    assert server["samples"] == 4  # 3 fast + 1 single, failed request excluded
    assert server["prefill_tps"] == 1000.0


def test_analytics_speed_endpoint():
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        r = c.get("/admin/api/v1/analytics/speed?window=24h")
        assert r.status_code == 200
        body = r.json()
        assert {"models", "servers", "server_models", "window_start", "min_samples"} <= set(body)
        fast = next((m for m in body["models"] if m["model"] == seed["fast"]), None)
        assert fast is not None and fast["decode_tps"] == 500.0 and fast["samples"] == 3


def test_model_catalog_surfaces_speed():
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        catalog = c.get("/admin/api/v1/model-catalog?window=24h").json()
        by_model = {row["model_id"]: row for row in catalog}

        fast = by_model[seed["fast"]]
        assert fast["prefill_tps"] == 1000.0
        assert fast["decode_tps"] == 500.0
        assert fast["output_tps"] == 250.0
        assert fast["samples"] == 3 and fast["decode_samples"] == 3
        assert fast["window"] == "24h"

        # A model with too few samples is present but has no rate (the gate holds on the catalog too).
        single = by_model[seed["single"]]
        assert single["samples"] == 1
        assert single["decode_tps"] is None


# --------------------------------------------------------------------------- content gate (#216)
async def _seed_generated(*, short: int, long_: int) -> dict:
    """A server with two models whose served requests differ only in how much they generated.

    Both groups clear the *request* gate of three, so only the content gate can explain a missing
    generation rate — the distinction #216 asks the surfaces to make. "probe" answers one token
    three times (the shape a load-test or warm-up probe sends); "mixed" answers two short replies
    and three real ones, which is what proves a short sample is excluded rather than poisoning the
    group's other samples.

    Long replies reuse the primitives above: 1,000 prompt tokens in 1 s TTFT → 1,000 prefill tok/s,
    500 completion tokens in the 1 s after it → 500 decode, 250 output. A short reply is a 1-token
    answer in a 10 ms decode window, which would read as 100 tok/s if it counted.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    admin_name, admin_pass = f"gated-admin-{suffix}", "gatepass123"
    probe, mixed = f"probe-{suffix}", f"mixed-{suffix}"
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=admin_name, password_hash=hash_password(admin_pass),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        srv = Server(owner_id=admin.id, name=f"gated-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
        s.add(srv)
        await s.commit()
        await s.refresh(srv)
        s.add_all([
            ServerModel(server_id=srv.id, model_id=probe, status=ModelStatus.ready),
            ServerModel(server_id=srv.id, model_id=mixed, status=ModelStatus.ready),
        ])

        def log(model, *, completion, latency):
            return RequestLog(
                user_id=admin.id, server_id=srv.id, model_requested=model, model_resolved=model,
                status=200, prompt_tokens=1000, ttft_ms=1000, completion_tokens=completion,
                latency_ms=latency, streamed=True,
            )

        for _ in range(short):
            s.add(log(probe, completion=1, latency=1010))
        for _ in range(short):
            s.add(log(mixed, completion=1, latency=1010))
        for _ in range(long_):
            s.add(log(mixed, completion=500, latency=2000))
        await s.commit()
        sid = srv.id
    return {"admin_name": admin_name, "admin_pass": admin_pass, "server_id": sid,
            "probe": probe, "mixed": mixed}


def _report(**over) -> dict:
    async def _go() -> dict:
        await _ensure_tables()
        async with get_session_factory()() as s:
            return await analytics.speed_report(
                s, since=utcnow() - timedelta(hours=24), user_id=None, min_samples=3,
                limit=None, **over,
            )

    return asyncio.run(_go())


def test_a_reply_that_generated_nothing_is_not_a_generation_sample():
    """#216: three probe-shaped 1-token answers clear the request gate and still measure nothing."""
    seed = asyncio.run(_seed_generated(short=3, long_=0))
    entry = {m["model"]: m for m in _report()["models"]}[seed["probe"]]

    # Served requests are counted — the model did answer three times — and prefill is real, because
    # a probe sends its whole prompt: excluding short replies from prefill would erase a valid rate.
    assert entry["samples"] == 3
    assert entry["prefill_tps"] == 1000.0
    # The generation rates have no samples at all, so they are not reported.
    assert entry["decode_tps"] is None and entry["output_tps"] is None
    assert entry["decode_samples"] == 0 and entry["output_samples"] == 0


def test_a_short_sample_is_excluded_without_distorting_the_group():
    """Mixed traffic: the short replies drop out, the measured ones still produce the rate."""
    seed = asyncio.run(_seed_generated(short=2, long_=3))
    entry = {m["model"]: m for m in _report()["models"]}[seed["mixed"]]

    assert entry["samples"] == 5                      # every served request counts
    assert entry["decode_samples"] == 3 and entry["output_samples"] == 3
    assert (entry["prefill_tps"], entry["decode_tps"], entry["output_tps"]) == (1000.0, 500.0, 250.0)


def test_the_text_floor_is_a_parameter_not_a_hardcoded_state():
    """Lowering the gate to 1 token brings the probe-only model's rates back, so the floor is a
    measurement choice the caller can inspect — and the report states it either way."""
    seed = asyncio.run(_seed_generated(short=3, long_=0))
    default = {m["model"]: m for m in _report()["models"]}[seed["probe"]]
    assert default["decode_tps"] is None

    relaxed = {m["model"]: m for m in _report(min_text_tokens=1)["models"]}[seed["probe"]]
    assert relaxed["decode_samples"] == 3 and relaxed["decode_tps"] == 100.0
    assert relaxed["output_tps"] == 1.0


def test_speed_endpoint_reports_and_accepts_both_gates():
    seed = asyncio.run(_seed_generated(short=3, long_=0))
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        body = c.get("/admin/api/v1/analytics/speed?window=24h").json()
        assert {"min_samples", "min_text_tokens"} <= set(body)
        assert body["min_samples"] == 3
        assert body["min_text_tokens"] == analytics.SPEED_MIN_TEXT_TOKENS
        probe = next(m for m in body["models"] if m["model"] == seed["probe"])
        assert probe["samples"] == 3 and probe["decode_tps"] is None
        assert probe["decode_samples"] == 0

        lowered = c.get("/admin/api/v1/analytics/speed?window=24h&min_text_tokens=1&"
                        "min_samples=3").json()
        again = next(m for m in lowered["models"] if m["model"] == seed["probe"])
        assert again["decode_tps"] == 100.0
