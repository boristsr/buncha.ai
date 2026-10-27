"""Cached vs uncached input tokens (#66).

Three layers are covered:
- the proxy extraction helper `_extract_cached_tokens` (OpenAI/vLLM nested, top-level, and
  Anthropic-style shapes; a reported 0 stays distinct from None "not reported");
- `_scan_sse_usage` now returning a (prompt, completion, cached) triple from a stream usage chunk;
- the analytics layer (summary / by-user / by-key / recent-requests) surfacing cached input and the
  derived uncached remainder, with NULL meaning "unknown" rather than a genuine 0.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ClientKey, RequestLog, User, utcnow
from llm_router.monitor import analytics
from llm_router.proxy.router import _extract_cached_tokens, _scan_sse_usage
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- extraction helper
def test_extract_cached_tokens_openai_nested_shape():
    usage = {"prompt_tokens": 120, "completion_tokens": 30,
             "prompt_tokens_details": {"cached_tokens": 80}}
    assert _extract_cached_tokens(usage) == 80


def test_extract_cached_tokens_top_level_shape():
    assert _extract_cached_tokens({"prompt_tokens": 50, "cached_tokens": 12}) == 12


def test_extract_cached_tokens_anthropic_shape():
    usage = {"input_tokens": 200, "cache_read_input_tokens": 150, "output_tokens": 40}
    assert _extract_cached_tokens(usage) == 150


def test_extract_cached_tokens_reports_zero_as_known_not_unknown():
    # A genuine "nothing was cached" (0) must not be confused with "not reported" (None).
    assert _extract_cached_tokens({"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 0}}) == 0


def test_extract_cached_tokens_absent_is_none():
    assert _extract_cached_tokens({"prompt_tokens": 10, "completion_tokens": 5}) is None


def test_scan_sse_usage_captures_cached_from_usage_chunk():
    chunk = (
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,'
        b'"prompt_tokens_details":{"cached_tokens":3}}}\n\n'
        b"data: [DONE]\n\n"
    )
    assert _scan_sse_usage(chunk) == (5, 2, 3)


def test_scan_sse_usage_without_cached_leaves_none():
    chunk = b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n'
    assert _scan_sse_usage(chunk) == (5, 2, None)


# --------------------------------------------------------------------------- analytics aggregation
def _seed() -> dict:
    """One account + key with three served rows that differ only in their cached reporting.

    r1: prompt 100, cached 40  -> uncached 60   (partial cache hit)
    r2: prompt 100, cached 0   -> uncached 100  (reported, nothing cached)
    r3: prompt 100, cached None-> uncached None (engine did not report it)
    """
    tag = uuid.uuid4().hex[:10]
    user = f"cache-{tag}"
    key = f"k-{tag}"
    info: dict = {}

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True))
                await session.commit()

            u = User(username=user, password_hash=hash_password("passw0rd123"), is_admin=False)
            session.add(u)
            await session.commit()
            await session.refresh(u)
            k = ClientKey(user_id=u.id, name=key, key_hash=hash_token(generate_client_key()),
                          key_prefix="sk-lr-cache")
            session.add(k)
            await session.commit()
            await session.refresh(k)

            model = f"cache-model-{tag}"

            def log(cached) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=u.id, key_id=k.id, status=200, latency_ms=500,
                    prompt_tokens=100, completion_tokens=10, cached_tokens=cached,
                )

            session.add_all([log(40), log(0), log(None)])
            await session.commit()
            info.update(user=user, key=key, user_id=u.id, model=model)

    asyncio.run(_go())
    return info


def _run(coro_fn):
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return await coro_fn(session)

    return asyncio.run(_go())


def test_summary_reports_cached_and_uncached_input():
    info = _seed()
    s = _run(lambda sess: analytics.summary(
        sess, since=utcnow() - timedelta(hours=1), user_id=info["user_id"]))
    # cached sum treats the NULL row as 0; uncached = prompt(300) - cached(40) = 260.
    assert s["prompt_tokens"] == 300
    assert s["cached_tokens"] == 40
    assert s["uncached_tokens"] == 260
    # #201: the output side and the combined volume, which is what the dashboard now renders.
    assert s["completion_tokens"] == 30
    assert s["total_tokens"] == 330  # prompt(300) + completion(30), cached not double-counted


def test_usage_by_user_and_key_split_cached_from_uncached():
    info = _seed()
    since = utcnow() - timedelta(hours=1)
    users = _run(lambda s: analytics.usage_by_user(s, since=since, user_id=info["user_id"], limit=1000))
    keys = _run(lambda s: analytics.usage_by_key(s, since=since, user_id=info["user_id"], limit=1000))
    u = next(r for r in users if r["username"] == info["user"])
    k = next(r for r in keys if r["key_name"] == info["key"])
    for row in (u, k):
        assert row["prompt_tokens"] == 300
        assert row["cached_tokens"] == 40
        assert row["uncached_tokens"] == 260


def test_recent_requests_keeps_unknown_cached_distinct_from_zero():
    info = _seed()
    rows = _run(lambda s: analytics.recent_requests(
        s, since=utcnow() - timedelta(hours=1), user_id=info["user_id"], limit=1000))
    rows = [r for r in rows if r["model"] == info["model"]]
    assert len(rows) == 3
    by_cached = {r["cached_tokens"]: r for r in rows}
    # Reported cached 40 and 0 carry a computed uncached value...
    assert by_cached[40]["uncached_tokens"] == 60
    assert by_cached[0]["uncached_tokens"] == 100
    # ...while the unreported (None) row leaves uncached unknown (None), not 100.
    assert by_cached[None]["uncached_tokens"] is None


# --------------------------------------------------------------------------- SSR surfaces
def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_analytics_page_shows_cached_and_uncached_input():
    _seed()
    with TestClient(app) as c:
        _login(c)
        html = c.get("/analytics?window=1").text
    assert "Cached input" in html
    assert "Uncached input" in html


def test_request_log_page_shows_cached_uncached_column():
    _seed()
    with TestClient(app) as c:
        _login(c)
        html = c.get("/requests?window=1").text
    assert "Cached / Uncached in" in html
