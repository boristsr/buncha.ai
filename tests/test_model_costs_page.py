"""#203: the model-costs page renders each price under its own header, formatted and labelled.

The page used to declare six headers over a `colspan="4"` cell holding the whole edit form, bind
raw DB floats into the inputs, offer no currency marker, and let "blank the field and save" be
the only way to unprice a model. These tests pin the corrected markup (header/unit alignment,
`nfield` values without separator or float noise, real labels, `step="any"`, the no-JS
`.table-scroll` wrapper) and the explicit `clear` submission.
"""
from __future__ import annotations

import asyncio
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


def _seed_row(model_id: str, **prices) -> tuple[int, int]:
    """An offline server + one ServerModel row carrying the given prices (None = unpriced)."""

    async def _go() -> tuple[int, int]:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            server = Server(
                owner_id=admin.id, name=model_id, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:9/", share_scope=ShareScope.owner,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            row = ServerModel(
                server_id=server.id, model_id=model_id,
                cost_in_per_mtok=prices.get("cost_in"),
                cost_cached_in_per_mtok=prices.get("cost_cached"),
                cost_out_per_mtok=prices.get("cost_out"),
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return server.id, row.id

    return asyncio.run(_go())


def _row_prices(row_id: int) -> tuple[float | None, float | None, float | None]:
    async def _go() -> tuple:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(ServerModel, row_id)
            return (row.cost_in_per_mtok, row.cost_cached_in_per_mtok, row.cost_out_per_mtok)

    return asyncio.run(_go())


def test_each_price_sits_under_its_own_header():
    tag = uuid.uuid4().hex[:8]
    server_id, row_id = _seed_row(f"costs-ui-{tag}", cost_in=1.5, cost_cached=0.15, cost_out=3.0)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/model-costs").text

    # No merged cell, no empty trailing header: six headers, six cells.
    assert 'colspan="4"' not in page
    for header in ('<th class="num">Cost in ($/Mtok)</th>',
                   '<th class="num">Cost cached in ($/Mtok)</th>',
                   '<th class="num">Cost out ($/Mtok)</th>',
                   "<th>Actions</th>"):
        assert header in page
    assert "<th></th>" not in page
    # The row's form is declared once and the inputs attach to it (HTML5 `form`), so the
    # submit still carries all three fields plus the CSRF token.
    assert f'<form id="cost-{row_id}" method="post" action="/model-costs/{row_id}">' in page
    for name in ("cost_in", "cost_cached", "cost_out"):
        assert f'name="{name}"\n                       form="cost-{row_id}"' in page
    assert 'name="csrf_token"' in page
    # Real labels instead of the lowercase inline spans, and a step that cannot truncate a
    # sub-cent stored price.
    assert 'aria-label="Cost in ($/Mtok)"' in page
    assert 'aria-label="Cost cached in ($/Mtok)"' in page
    assert 'aria-label="Cost out ($/Mtok)"' in page
    assert page.count('step="any"') == 3 and 'step="0.01"' not in page
    # No-JS horizontal scroll (#68 shape), and an explicit clear button.
    assert '<div class="table-scroll">' in page
    assert 'name="clear" value="1"' in page
    with TestClient(app) as c:
        c.delete(f"/admin/api/v1/servers/{server_id}")


def test_field_values_are_clean_decimals_never_float_noise_or_separators():
    tag = uuid.uuid4().hex[:8]
    # 0.1 + 0.2 is the classic binary artifact; 1234.5 would need a separator for display but
    # a number input must hold the bare digits.
    server_id, row_id = _seed_row(
        f"costs-float-{tag}", cost_in=0.1 + 0.2, cost_cached=None, cost_out=1234.5
    )
    with TestClient(app) as c:
        _login(c)
        page = c.get("/model-costs").text
    assert 'value="0.3"' in page and "0.30000000000000004" not in page
    assert 'value="1234.5"' in page and "1,234.5" not in page
    # Unpriced renders an empty field, not 0 — blank is the unset state (#162).
    start = page.index(f'id="cost-{row_id}"')
    cell = page[start:page.index("</tr>", start)]
    assert f'name="cost_cached"\n                       form="cost-{row_id}"' in cell
    assert 'value=""' in cell
    with TestClient(app) as c:
        c.delete(f"/admin/api/v1/servers/{server_id}")


def test_clear_button_unprices_all_three_fields():
    tag = uuid.uuid4().hex[:8]
    server_id, row_id = _seed_row(f"costs-clear-{tag}")
    with TestClient(app) as c:
        _login(c)
        r = c.post(f"/model-costs/{row_id}",
                   data={"cost_in": "1.5", "cost_cached": "0.15", "cost_out": "3.0",
                         "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert _row_prices(row_id) == (1.5, 0.15, 3.0)

        r = c.post(f"/model-costs/{row_id}",
                   data={"cost_in": "1.5", "cost_cached": "0.15", "cost_out": "3.0",
                         "clear": "1", "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert _row_prices(row_id) == (None, None, None)
        assert "Costs cleared." in c.get("/model-costs").text
        # The field-by-field blank-means-clear contract still holds.
        c.post(f"/model-costs/{row_id}",
               data={"cost_in": "", "cost_cached": "0.2", "cost_out": "3.0",
                     "csrf_token": _csrf(c)}, follow_redirects=False)
        assert _row_prices(row_id) == (None, 0.2, 3.0)
        c.delete(f"/admin/api/v1/servers/{server_id}")


def test_servers_page_model_table_formats_prices():
    tag = uuid.uuid4().hex[:8]
    model_id = f"costs-srv-{tag}"
    server_id, _row_id = _seed_row(model_id, cost_in=1234.5678, cost_out=0.0025)
    with TestClient(app) as c:
        _login(c)
        page = c.get(f"/servers?filter={model_id}").text
    assert '<th class="num">Cost in / out ($/Mtok)</th>' in page
    assert "1,234.5678 / 0.0025" in page
    with TestClient(app) as c:
        c.delete(f"/admin/api/v1/servers/{server_id}")
