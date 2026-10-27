"""#162: the cached-input price on the remaining model-cost surfaces.

The REST round-trip for ``cost_cached_in_per_mtok`` lives in test_admin_phase8's model-cost
test; this file covers the three other surfaces the column had to land on:
- the SSR form, where a blank means *clear* — a different semantic from REST's
  "omitted key means no change";
- the served page, which now names three price columns;
- the bulk-config export/import round-trip: export keeps a row whose ONLY price is the
  cached one, and import fans the price out to every ServerModel row sharing the model id
  (the same mirror shape #150 gave the params section).
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server, ServerModel, ShareScope, User
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf")


def _seed_server_model(server_name: str, model_id: str) -> tuple[int, int]:
    """An offline server (dead engine_url — the cost surface only needs the rows to exist)
    plus one ServerModel row. Returns (server_id, model_row_id)."""

    async def _go() -> tuple[int, int]:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                # Seeding before app startup must create the bootstrap admin itself
                # (startup skips it once any user exists).
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            server = Server(
                owner_id=admin.id, name=server_name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:9/", share_scope=ShareScope.owner,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            row = ServerModel(server_id=server.id, model_id=model_id)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return server.id, row.id

    return asyncio.run(_go())


def _cost_row(client: TestClient, row_id: int) -> dict:
    return next(r for r in client.get("/admin/api/v1/models").json() if r["id"] == row_id)


def test_model_costs_page_and_form_carry_cached_price():
    tag = uuid.uuid4().hex[:8]
    server_id, row_id = _seed_server_model(f"ccost-{tag}", f"ccost-model-{tag}")
    with TestClient(app) as c:
        _login(c)

        r = c.post(f"/model-costs/{row_id}",
                   data={"cost_in": "1.5", "cost_cached": "0.15", "cost_out": "3.0",
                         "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303

        row = _cost_row(c, row_id)
        assert (row["cost_in_per_mtok"], row["cost_cached_in_per_mtok"],
                row["cost_out_per_mtok"]) == (1.5, 0.15, 3.0)

        # Served page: the third price column exists and renders its value. (#203 trimmed the
        # input values to bare decimals, so an integral price shows "3" rather than "3.0".)
        page = c.get("/model-costs").text
        start = page.index(f'action="/model-costs/{row_id}"')
        cell = page[start:page.index("</tr>", start)]
        assert 'name="cost_cached"' in cell
        assert 'value="0.15"' in cell and 'value="1.5"' in cell and 'value="3"' in cell

        # SSR clear semantics: a blank clears the cached price while in/out survive —
        # unlike REST, where an omitted key means "no change".
        c.post(f"/model-costs/{row_id}",
               data={"cost_in": "1.5", "cost_cached": "", "cost_out": "3.0",
                     "csrf_token": _csrf(c)}, follow_redirects=False)
        row = _cost_row(c, row_id)
        assert row["cost_cached_in_per_mtok"] is None and row["cost_in_per_mtok"] == 1.5

        c.delete(f"/admin/api/v1/servers/{server_id}")  # cascades the model row away


def test_bulk_config_export_and_import_carry_cached_cost():
    tag = uuid.uuid4().hex[:8]
    model_id = f"ccost-fan-{tag}"  # same model id on two servers: the fan-out shape
    a_srv, a_row = _seed_server_model(f"ccost-a-{tag}", model_id)
    b_srv, b_row = _seed_server_model(f"ccost-b-{tag}", model_id)
    with TestClient(app) as c:
        _login(c)

        # Only a cached price set: the row must survive the "no costs set" export guard
        # and carry nothing but what is actually set.
        c.patch(f"/admin/api/v1/models/{a_row}", json={"cost_cached_in_per_mtok": 0.15})
        entry = next(e for e in c.get("/admin/api/v1/config?format=json").json()["model_costs"]
                     if e["model"] == model_id)
        assert entry["cost_cached_in_per_mtok"] == 0.15
        assert "cost_in_per_mtok" not in entry

        imported = c.post(
            "/admin/api/v1/config?format=json",
            content=json.dumps({"model_costs": [{"model": model_id,
                                                 "cost_cached_in_per_mtok": 0.15}]}),
            headers={"content-type": "application/json"})
        assert imported.status_code == 200
        # Export aggregates by model id; import fans the price out to every row sharing it
        # — both seeded servers update, and the count says so.
        assert imported.json()["costs_updated"] == 2
        rows = {r["id"]: r for r in c.get("/admin/api/v1/models").json()}
        assert rows[a_row]["cost_cached_in_per_mtok"] == 0.15
        assert rows[b_row]["cost_cached_in_per_mtok"] == 0.15

        for srv in (a_srv, b_srv):
            c.delete(f"/admin/api/v1/servers/{srv}")
