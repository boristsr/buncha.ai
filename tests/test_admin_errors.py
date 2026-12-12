"""#125: error breakdowns on the admin pages — per-class counts on analytics, per-server recent
failures on the server cards, and an errors-only request-log view.

A deterministic seeded failure mix makes counts and ordering exact:
  server A: upstream_5xx (500), upstream_5xx (500), transport_error (status 0)
  server B: upstream_4xx (400), warm_probe_failed (502), + one served 200 (the exclusion case)
The seeded rows carry timestamps from the seeding instant forward, and unit queries scope to
the fixture's two fresh server ids — structurally isolated, so nothing any other test logged
can enter them.
Out-of-queue refusals now log null-server rows (#133), but every unit query here passes
`server_ids` for the fixture's two fresh servers and the page fixtures key on fixture-only model
names — refusal rows enter neither view structurally, which is the exclusion #133 prescribes.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, RequestLog, Server, User, utcnow
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
# Port 9 (discard): direct discovery probes it and fails fast.
DEAD_ENGINE = "http://127.0.0.1:9/"

CLASSES = ("upstream_5xx", "upstream_4xx", "transport_error", "warm_probe_failed")


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _seed_errors() -> dict:
    """Two fresh servers + six logged attempts (five failed, one served), oldest-first.

    Returns {since, a, b, a_id, b_id, fail_model, served_model}. Isolation is structural,
    not time-based: the servers are freshly created, so *only this fixture's rows* can
    attribute to their ids, and every unit query passes `server_ids`. `fail_model` appears
    only on the failed rows and `served_model` only on the 200 row, so page tests can assert
    inclusion and exclusion by model name regardless of what other tests left in the log.
    """
    tag = uuid.uuid4().hex[:10]
    a, b = f"err125-a-{tag}", f"err125-b-{tag}"
    fail_model, served_model = f"fail125-{tag}", f"served125-{tag}"
    info: dict = {}
    since = utcnow()

    async def _go() -> None:
        # The suite starts from an empty test DB (conftest wipes it); a file that happens to
        # collect first must bring up the schema itself.
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER)
            )).first()
            if admin is None:
                # The app bootstraps its admin on first startup; a file that seeds before any
                # TestClient starts must create the row itself (same idiom as test_analytics_usage).
                admin = User(
                    username=ADMIN_USER,
                    password_hash=hash_password(ADMIN_PASS),
                    is_admin=True,
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            sa = Server(owner_id=admin.id, name=a, connect_mode=ConnectMode.direct,
                        engine_url=DEAD_ENGINE)
            sb = Server(owner_id=admin.id, name=b, connect_mode=ConnectMode.direct,
                        engine_url=DEAD_ENGINE)
            session.add_all([sa, sb])
            await session.commit()
            await session.refresh(sa)
            await session.refresh(sb)

            rows = [
                (sa.id, fail_model, 500, "upstream_5xx"),
                (sb.id, fail_model, 400, "upstream_4xx"),
                (sa.id, fail_model, 500, "upstream_5xx"),
                (sb.id, fail_model, 502, "warm_probe_failed"),
                (sa.id, fail_model, 0, "transport_error"),
                (sb.id, served_model, 200, None),
            ]
            for i, (sid, model, status, cls) in enumerate(rows):
                session.add(RequestLog(
                    ts=since + timedelta(seconds=i),
                    server_id=sid, model_requested=model, model_resolved=model,
                    status=status, error_class=cls, latency_ms=100 + 10 * i,
                ))
            await session.commit()
            info.update(a_id=sa.id, b_id=sb.id)

    asyncio.run(_go())
    return {
        "since": since, "a": a, "b": b,
        "fail_model": fail_model, "served_model": served_model, **info,
    }


# --------------------------------------------------------------------------- analytics query
def test_errors_by_class_counts_statuses_and_orders():
    seed = _seed_errors()

    async def _go() -> None:
        async with get_session_factory()() as session:
            rows = await analytics.errors_by_class(
                db=session, since=seed["since"],
                server_ids=[seed["a_id"], seed["b_id"]],
            )
            by = {r["error_class"]: r for r in rows}
            assert set(by) == set(CLASSES)  # the 200 row is excluded entirely; no "other" row
            assert by["upstream_5xx"]["count"] == 2 and rows[0]["error_class"] == "upstream_5xx"
            # A status-0 transport failure counts like an upstream 5xx (#125 predicate).
            assert by["transport_error"]["statuses"] == "0"
            assert by["upstream_5xx"]["statuses"] == "500"
            assert by["upstream_4xx"]["statuses"] == "400"
            assert by["warm_probe_failed"]["statuses"] == "502"
            assert all(r["last_ts"] is not None for r in rows)
            assert sum(r["count"] for r in rows) == 5

    asyncio.run(_go())


def test_recent_errors_per_server_newest_first_excluding_successes():
    seed = _seed_errors()

    async def _go() -> None:
        async with get_session_factory()() as session:
            errs = await analytics.recent_errors(
                db=session, since=seed["since"],
                server_ids=[seed["a_id"], seed["b_id"]],
            )
            assert set(errs) == {seed["a_id"], seed["b_id"]}  # only the fixture's servers
            a = errs[seed["a_id"]]
            b = errs[seed["b_id"]]
            # Insertion was oldest-first, so newest-first == reverse id order. Server B's 200 row
            # never appears. Fresh servers ⇒ nothing else can attribute to these ids.
            assert [e["error_class"] for e in a] == ["transport_error", "upstream_5xx", "upstream_5xx"]
            assert [e["status"] for e in a] == [0, 500, 500]
            assert [e["error_class"] for e in b] == ["warm_probe_failed", "upstream_4xx"]
            assert all(e["model"] == seed["fail_model"] for e in a + b)

    asyncio.run(_go())


def test_recent_requests_errors_only_toggle():
    seed = _seed_errors()

    async def _go() -> None:
        async with get_session_factory()() as session:
            mine = [seed["a_id"], seed["b_id"]]
            full = await analytics.recent_requests(
                db=session, since=seed["since"], limit=100, server_ids=mine
            )
            errs = await analytics.recent_requests(
                db=session, since=seed["since"], limit=100, errors_only=True, server_ids=mine
            )
            assert len(full) == 6 and len(errs) == 5
            assert all(r["error_class"] is not None or r["status"] >= 400 for r in errs)
            assert all(r["model"] == seed["fail_model"] for r in errs)

    asyncio.run(_go())


# --------------------------------------------------------------------------- SSR surfaces
def _listed_models(body: str) -> list[str]:
    """The model ids the request *table* lists.

    #764 added a Model dropdown to this page, and a dropdown offers every model in the window —
    filtered or not — so a model id is in the page whether or not the filter returned a row for it.
    Reading the whole body therefore says nothing about which rows came back; the cells do.
    """
    import re
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.DOTALL)
    return [cell for row in rows for cell in re.findall(r"<td[^>]*>([^<]*)</td>", row)]


def test_requests_page_error_column_and_errors_only_toggle():
    seed = _seed_errors()
    with TestClient(app) as c:
        _login(c)
        all_page = c.get("/requests?window=1").text
        assert 'href="/requests?window=1&errors_only=1"' in all_page
        assert seed["fail_model"] in all_page and seed["served_model"] in all_page
        for cls in CLASSES:
            assert cls in all_page

        only = c.get("/requests?window=1&errors_only=1").text
        listed = _listed_models(only)
        assert any(seed["fail_model"] in one for one in listed)
        # A served request is not an error row. It is still an *option* in the Model dropdown,
        # which is what the dropdown is for, so only the rows are checked here.
        assert not any(seed["served_model"] in one for one in listed)
        assert 'href="/requests?window=1"' in only  # toggle back to the full view
        for cls in CLASSES:
            assert cls in only


def test_analytics_page_shows_errors_by_class_table():
    seed = _seed_errors()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/analytics?window=1").text
        assert "Errors by class" in page
        zone = page[page.index("Errors by class"): page.index("Errors by class") + 2500]
        for cls in CLASSES:
            assert cls in zone
        assert seed["served_model"] not in zone


def test_server_cards_show_recent_errors():
    seed = _seed_errors()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/servers").text
        assert f"<strong>{seed['a']}</strong>" in page
        assert f"<strong>{seed['b']}</strong>" in page
        assert "Recent errors (24h)" in page
        # These model ids exist on this page *only* inside the seeded cards' error mini-tables.
        assert seed["fail_model"] in page
        for cls in CLASSES:
            assert cls in page
        assert seed["served_model"] not in page  # successes are not recent *errors*
