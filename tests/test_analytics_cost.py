"""#681: costs visible on the analytics page.

The Model Costs page (#162, #203, #217) exposes per-model prices, and the analytics page shows
tokens and requests, but the cost of a period is not shown. The maintainer wants the money visible
where the traffic is.

Cost = (cached_input_tokens x cost_cached_in_per_mtok
        + (prompt_tokens - cached_input_tokens) x cost_in_per_mtok
        + completion_tokens x cost_out_per_mtok) / 1_000_000

The rows the join cannot price contribute nothing: a refusal has no server, an unpriced model has
no prices, and a NULL cached count means "the engine did not report one", so the whole prompt is
billed at the base input price.
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    """Sign in as the bootstrap admin, following the repo's login convention."""
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _seed() -> int:
    """One server, two priced models, three served requests. Returns the admin's user id.

    Idempotent: if the seed server already exists, reuse it.
    """
    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        now = utcnow()
        async with factory() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                s.add(admin)
                await s.commit()
                await s.refresh(admin)

            # Reuse the seed server if it exists.
            srv = (await s.exec(select(Server).where(Server.name == "cost-seed-server"))).first()
            if srv is not None:
                return admin.id

            srv = Server(owner_id=admin.id, name="cost-seed-server", connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:9/", status="online")
            s.add(srv)
            await s.flush()

            # Model a: priced with a cached discount.
            s.add(ServerModel(
                server_id=srv.id, model_id="model-a", status=ModelStatus.ready,
                cost_in_per_mtok=3.0, cost_cached_in_per_mtok=0.5, cost_out_per_mtok=15.0,
            ))
            # Model b: priced, no cached discount stored.
            s.add(ServerModel(
                server_id=srv.id, model_id="model-b", status=ModelStatus.ready,
                cost_in_per_mtok=2.0, cost_cached_in_per_mtok=None, cost_out_per_mtok=10.0,
            ))

            # 1000 prompt (500 cached), 200 completion on model-a:
            #   (500 x 0.5 + 500 x 3.0 + 200 x 15.0) / 1M = $0.00475
            s.add(RequestLog(
                key_id=None, user_id=admin.id, auth_source="key", server_id=srv.id,
                model_requested="model-a", model_resolved="model-a",
                status=200, prompt_tokens=1000, cached_tokens=500, completion_tokens=200,
                latency_ms=1000, ttft_ms=100, streamed=True, ts=now - timedelta(minutes=5),
            ))
            # 800 prompt (0 cached), 100 completion on model-b:
            #   (0 x 2.0 + 800 x 2.0 + 100 x 10.0) / 1M = $0.0026
            s.add(RequestLog(
                key_id=None, user_id=admin.id, auth_source="key", server_id=srv.id,
                model_requested="model-b", model_resolved="model-b",
                status=200, prompt_tokens=800, cached_tokens=0, completion_tokens=100,
                latency_ms=800, ttft_ms=80, streamed=True, ts=now - timedelta(minutes=4),
            ))
            # 600 prompt (cached count not reported), 150 completion on model-a:
            #   (600 x 3.0 + 150 x 15.0) / 1M = $0.00405
            s.add(RequestLog(
                key_id=None, user_id=admin.id, auth_source="key", server_id=srv.id,
                model_requested="model-a", model_resolved="model-a",
                status=200, prompt_tokens=600, cached_tokens=None, completion_tokens=150,
                latency_ms=600, ttft_ms=60, streamed=True, ts=now - timedelta(minutes=3),
            ))
            await s.commit()
            return admin.id

    return asyncio.run(_go())


def test_the_cost_is_computed_from_prices_and_token_counts():
    """The three-way rule: cached at the cached price, uncached at the base price, output at output."""
    user_id = _seed()
    now = utcnow()

    async def _go():
        factory = get_session_factory()
        async with factory() as s:
            return await analytics.summary(s, since=now - timedelta(hours=1),
                                           until=now + timedelta(hours=1), user_id=user_id)

    summary = asyncio.run(_go())

    # Total = 0.00475 + 0.0026 + 0.00405
    assert summary["cost_total"] == pytest.approx(0.0114, rel=1e-3)
    # Input = cached (500 x 0.5) + uncached ((500 + 800 + 600) x base) = 0.00515
    assert summary["cost_input"] == pytest.approx(0.00515, rel=1e-3)
    # Cached input = 500 x 0.5 = 0.00025
    assert summary["cost_cached_input"] == pytest.approx(0.00025, rel=1e-3)
    # Output = (200 x 15.0) + (100 x 10.0) + (150 x 15.0) = 0.00625
    assert summary["cost_output"] == pytest.approx(0.00625, rel=1e-3)


def test_an_unpriced_model_and_a_refusal_contribute_nothing():
    """A row the join cannot price costs zero, and never raises."""
    user_id = _seed()
    now = utcnow()

    async def _go():
        factory = get_session_factory()
        async with factory() as s:
            srv = (await s.exec(select(Server).where(Server.name == "cost-seed-server"))).first()
            s.add(RequestLog(
                key_id=None, user_id=user_id, auth_source="key", server_id=srv.id,
                model_requested="model-unpriced", model_resolved="model-unpriced",
                status=200, prompt_tokens=1_000_000, cached_tokens=0, completion_tokens=1_000_000,
                latency_ms=1000, ttft_ms=100, streamed=True, ts=now - timedelta(minutes=2),
            ))
            # A refusal: no server at all, but tokens were counted.
            s.add(RequestLog(
                key_id=None, user_id=user_id, auth_source="key", server_id=None,
                model_requested="model-a", model_resolved=None,
                status=404, prompt_tokens=1_000_000, cached_tokens=0, completion_tokens=0,
                latency_ms=1, ttft_ms=None, streamed=False, ts=now - timedelta(minutes=1),
            ))
            await s.commit()
            return await analytics.summary(s, since=now - timedelta(hours=1),
                                           until=now + timedelta(hours=1), user_id=user_id)

    summary = asyncio.run(_go())
    # Unpriced model and refusal add nothing to the three priced requests.
    assert summary["cost_total"] == pytest.approx(0.0114, rel=1e-3)


def test_the_analytics_page_shows_the_cost():
    """The page renders the window's cost next to the token stats."""
    _seed()
    with TestClient(app) as client:
        _login(client)
        resp = client.get("/analytics")
        assert resp.status_code == 200
        html = resp.text
        # The cost stat carries its label and the window total, formatted as money.
        assert "Cost (USD)" in html
        assert "$" in html


def test_the_cost_is_printed_by_the_money_filter_and_not_by_nsep():
    """A dollar sum goes through `money`, which carries its own `$` and a decimal depth.

    `nsep` only groups thousands, so the sub-cent window in the seed rendered as a bare `0.0114` with
    no currency marker — the figure was there but unreadable as money, and a `$` hard-coded beside it
    would double once `money` supplied its own. Measured on the page: exactly one `$` in the cost
    stat, and the value shaped like money rather than like a token count.
    """
    _seed()
    with TestClient(app) as client:
        _login(client)
        html = client.get("/analytics").text
        stat = html[html.index("Cost (USD)") - 400:html.index("Cost (USD)")]
        value = stat[stat.rindex("stat-value") + len('stat-value">'):]
        value = value[:value.index("<")]
        assert value.startswith("$"), f"cost value is not money-shaped: {value!r}"
        assert not value.startswith("$$"), f"the template and the filter both printed a currency: {value!r}"
        # Four decimals are kept below a dollar, so a sub-cent window is not rounded away.
        assert value == "$0.0114", f"expected the window's four decimals, got {value!r}"


def test_the_sql_aggregate_agrees_with_a_row_by_row_reference():
    """The aggregate is a rewrite of a Python loop, so the loop is the oracle.

    The first version fetched every row in the window and summed in Python — correct, and two seconds
    of CPU plus the whole window held in memory to answer four numbers. This sums in SQL instead,
    which moves three pieces of arithmetic into the database: the cached-price fallback, the
    clamp on a cache-blind row, and the per-million divisor. Each is a place the SQL can disagree
    with the rule, so this recomputes the same window the slow way and compares.
    """
    user_id = _seed()
    now = utcnow()

    async def _go():
        factory = get_session_factory()
        async with factory() as s:
            priced = {
                row.model_id: (row.cost_in_per_mtok, row.cost_cached_in_per_mtok,
                               row.cost_out_per_mtok)
                for row in (await s.exec(select(ServerModel))).all()
            }
            rows = (await s.exec(
                select(
                    RequestLog.model_resolved, RequestLog.prompt_tokens,
                    RequestLog.cached_tokens, RequestLog.completion_tokens,
                ).where(RequestLog.server_id.isnot(None))
            )).all()
            summary = await analytics.summary(
                s, since=now - timedelta(hours=1), until=now + timedelta(hours=1), user_id=user_id
            )

        # The rule, spelled one row at a time, with no SQL arithmetic to hide behind.
        total = cached_total = output_total = 0.0
        for model_id, prompt, cached, completion in rows:
            price_in, price_cached, price_out = priced.get(model_id, (None, None, None))
            p_in = price_in or 0.0
            p_cached = price_cached if price_cached is not None else p_in
            p_out = price_out or 0.0
            prompt = prompt or 0
            cached = cached or 0
            uncached = max(0, prompt - cached)
            c_cached = cached * p_cached / 1_000_000
            c_out = (completion or 0) * p_out / 1_000_000
            total += c_cached + uncached * p_in / 1_000_000 + c_out
            cached_total += c_cached
            output_total += c_out

        return summary, total, cached_total, output_total

    summary, total, cached_total, output_total = asyncio.run(_go())
    assert summary["cost_total"] == pytest.approx(total, rel=1e-9)
    assert summary["cost_cached_input"] == pytest.approx(cached_total, rel=1e-9)
    assert summary["cost_output"] == pytest.approx(output_total, rel=1e-9)
    # The three figures are mutually consistent by construction: input is total minus output.
    assert summary["cost_input"] == pytest.approx(summary["cost_total"] - summary["cost_output"], rel=1e-9)


def test_a_cache_blind_row_cannot_bill_negative():
    """A row reporting more cached tokens than the prompt bills zero uncached, not a credit.

    #66's cache-blind engines report a cached count with no prompt to check it against, and the
    clamp is the only thing standing between such a row and a negative cost that would make the
    window look cheaper than it was. In SQL the clamp is `max(0, prompt - cached)`, which is a
    SQLite-only spelling of PostgreSQL's `greatest`, so it is worth a test rather than a comment.
    """
    user_id = _seed()
    now = utcnow()

    async def _go():
        factory = get_session_factory()
        async with factory() as s:
            srv = (await s.exec(select(Server).where(Server.name == "cost-seed-server"))).first()
            before = (await analytics.summary(
                s, since=now - timedelta(hours=1), until=now + timedelta(hours=1), user_id=user_id
            ))["cost_total"]
            # 100-token prompt claiming 999 cached: the uncached half must be 0, and the cached
            # half is capped by what the row actually claims, so the total stays positive.
            s.add(RequestLog(
                key_id=None, user_id=user_id, auth_source="key", server_id=srv.id,
                model_requested="model-a", model_resolved="model-a",
                status=200, prompt_tokens=100, cached_tokens=999, completion_tokens=0,
                latency_ms=10, ttft_ms=None, streamed=True, ts=now - timedelta(minutes=1),
            ))
            await s.commit()
            after = (await analytics.summary(
                s, since=now - timedelta(hours=1), until=now + timedelta(hours=1), user_id=user_id
            ))["cost_total"]
        return before, after

    before, after = asyncio.run(_go())
    # 999 cached x $0.5/M = $0.0004995, and nothing negative anywhere. `summary` rounds its cost
    # figures to six decimals, so this compares at the precision the function actually publishes
    # rather than at the precision of the arithmetic underneath it.
    assert after == pytest.approx(before + 999 * 0.5 / 1_000_000, abs=1e-6)
    assert after > 0