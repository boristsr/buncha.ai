"""#786: a cache-reuse share states the population it was taken over.

`cached_tokens` is a sum over the rows whose engine published a cache counter, while `prompt_tokens` is
every row in the window. The two populations differ wherever an engine publishes nothing — which is this
fleet's LM Studio boxes (#437: 0 of 3,879 served rows carried a count in a 7-day read) — so the digest's
old single percentage blended how well the caches worked with how much traffic ran on mute engines, and on
a fleet of mute engines it read `0.0 %`, the one claim about the caches those boxes cannot support.
`analytics.html`'s column header already says a 0 cached tile is "unknown rather than 'nothing was
cached'"; this is the same distinction reaching the text block and the REST read.

Two accounts hold the two shapes, so neither is blended into the other by the module:

* `cache-reporter` — two rows whose engine reported a cached count (1,000 prompt, 900 cached each) and one
  that did not (1,000 prompt, no count). Blend 60.0 %, share over reporting prompt 90.0 %, reporting
  coverage 66.7 %. Three different numbers is the finding, so all three are asserted.
* `cache-muted` — reporting coverage 0, where the line has to say so in words.

Reads are scoped to each account (`user_id=`): the module shares one database with the rest of the suite,
and an unscoped window would answer with everyone's traffic.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.digest import digest_text
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, ConnectMode, RequestLog, Server, ShareScope, User, utcnow
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
REPORTER = "cache-reporter"
MUTED = "cache-muted"
MODEL = f"c786-{uuid.uuid4().hex[:8]}"
WINDOW = timedelta(hours=1)


def _seed() -> dict:
    """Two accounts on their own servers: reported traffic on one, mute traffic on the other.

    Built once per run — the usernames are fixed and the guard is the reporter's key row — because every
    assertion below names exact figures, and a dataset that grew per test would make each one a sum over
    whatever ran first.
    """
    async def _go() -> dict:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            ids: dict[str, int] = {}
            for name in (REPORTER, MUTED):
                user = (await session.exec(select(User).where(User.username == name))).first()
                if user is None:
                    user = User(username=name, password_hash=hash_password("passw0rd123"))
                    session.add(user)
                    await session.commit()
                    await session.refresh(user)
                ids[name] = int(user.id)

            if (await session.exec(select(ClientKey).where(ClientKey.name == f"{REPORTER}-key"))).first():
                return ids

            server_id: dict[str, int] = {}
            for name in (REPORTER, MUTED):
                server = Server(owner_id=ids[name], name=f"{name}-srv",
                                connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9",
                                share_scope=ShareScope.owner, max_concurrent=1)
                session.add(server)
                await session.commit()
                await session.refresh(server)
                server_id[name] = int(server.id)

            key = ClientKey(user_id=ids[REPORTER], name=f"{REPORTER}-key",
                            key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-c6")
            session.add(key)
            await session.commit()
            await session.refresh(key)

            now = utcnow()
            # Reported twice, mute once: prompt 3,000, cached 1,800, reporting prompt 2,000.
            for cached in (900, 900, None):
                session.add(RequestLog(
                    ts=now, model_requested=f"{MODEL}-a", model_resolved=f"{MODEL}-a",
                    user_id=ids[REPORTER], key_id=int(key.id), server_id=server_id[REPORTER],
                    status=200, latency_ms=400, ttft_ms=60, prompt_tokens=1000,
                    completion_tokens=50, cached_tokens=cached,
                ))
            session.add(RequestLog(
                ts=now, model_requested=f"{MODEL}-b", model_resolved=f"{MODEL}-b",
                user_id=ids[MUTED], key_id=int(key.id), server_id=server_id[MUTED],
                status=200, latency_ms=400, ttft_ms=60, prompt_tokens=500,
                completion_tokens=50, cached_tokens=None,
            ))
            await session.commit()
            return ids

    return asyncio.run(_go())


def _run(coro_fn):
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return await coro_fn(session)

    return asyncio.run(_go())


def _digest(user_id: int) -> dict:
    return _run(lambda s: analytics.routing_digest(s, since=utcnow() - WINDOW, until=None,
                                                   user_id=user_id))


def _summary(user_id: int) -> dict:
    return _run(lambda s: analytics.summary(s, since=utcnow() - WINDOW, until=None, user_id=user_id))


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303


# --------------------------------------------------------------------------- the denominator
def test_routing_digest_counts_the_prompt_the_cache_share_came_from() -> None:
    """The new total is the reporting rows' prompt — not every row's, and not their cached slice."""
    totals = _digest(_seed()[REPORTER])["totals"]
    assert totals["prompt_tokens"] == 3000
    assert totals["cached_tokens"] == 1800
    assert totals["cache_reporting_prompt_tokens"] == 2000, (
        "two rows of 1,000 prompt carried a cache count and one carried none; the denominator behind the "
        "cached slice is the two, and using every row is the blend #786 is about")


def test_the_digest_line_prints_both_shares_and_the_coverage() -> None:
    """60.0 % of everything, 90.0 % of what was reported, over 66.7 % of the prompt: three numbers."""
    text = digest_text(_digest(_seed()[REPORTER]), period="in the last hour")
    assert "60.0 % of prompt tokens" in text, text
    assert "90.0 % of the 66.7 % whose engine reported a cache count" in text, text


def test_a_window_of_mute_engines_says_not_measured_rather_than_0_percent() -> None:
    """`0.0 %` here is a claim about caches, and these engines published nothing to support it.

    This line is the reading #437's maintainer quoted as "like 90% of tokens are cached", so it has to be
    honest at the other end of the scale too.
    """
    text = digest_text(_digest(_seed()[MUTED]), period="in the last hour")
    reuse = [line for line in text.splitlines() if "cache reuse" in line]
    assert len(reuse) == 1, text
    assert "not measured - no engine published a cache count in this window" in reuse[0], reuse[0]
    assert "0.0 %" not in reuse[0], reuse[0]


def test_uncached_tokens_keeps_its_conservative_meaning() -> None:
    """Prompt minus *known*-cached is still what the Analytics tiles and the cost columns use (#162).

    `summary` is the surface that carries it — the digest's own totals list the token counts but not the
    derived remainder — and the identity is asserted so a future change to the new denominator cannot
    quietly move the number the Analytics tiles print.
    """
    ids = _seed()
    s = _summary(ids[REPORTER])
    assert s["uncached_tokens"] == s["prompt_tokens"] - s["cached_tokens"] == 1200
    muted = _summary(ids[MUTED])
    assert muted["cached_tokens"] == 0 and muted["uncached_tokens"] == 500
    assert muted["cache_reporting_prompt_tokens"] == 0


# --------------------------------------------------------------------------- the REST read
def test_summary_reports_the_same_field_for_a_scoped_read() -> None:
    ids = _seed()
    s = _summary(ids[REPORTER])
    assert s["cache_reporting_prompt_tokens"] == 2000
    assert s["prompt_tokens"] == 3000 and s["cached_tokens"] == 1800
    muted = _summary(ids[MUTED])
    assert muted["cache_reporting_prompt_tokens"] == 0


def test_the_admin_endpoint_carries_the_key() -> None:
    """A script or an MCP caller reads this rather than dividing the two numbers it already had."""
    _seed()
    with TestClient(app) as c:
        _login(c)
        body = c.get("/admin/api/v1/analytics/summary", params={"window": "24h"}).json()
        assert "cache_reporting_prompt_tokens" in body, sorted(body)
        assert isinstance(body["cache_reporting_prompt_tokens"], int)


def test_the_field_is_documented_where_a_caller_reads_it() -> None:
    doc = (pathlib.Path(__file__).resolve().parents[1] / "docs" / "admin-api.md").read_text(encoding="utf-8")
    assert "cache_reporting_prompt_tokens" in doc
