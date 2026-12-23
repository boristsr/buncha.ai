"""#234 Part 2: the attempt row says *why* the router asked a host that cannot answer.

Routing already skips a server whose gap it remembers, so that candidate spends no slot, no round trip
and no row (#233) — which means every gap row in the ledger is an attempt that learned something, and
`RequestLog.gap_reason` says which kind. This file covers the ledger and the two surfaces that read it;
`test_endpoint_gap_walk.py` proves the reasons come out of a real dispatch, and `test_route_gap_memory.py`
pins the vocabulary itself.

Two honesty rules the tests exist to hold (#66):
  * a row written before #234 must read as *absent*, not as `never_tried` — otherwise old rows claim the
    router had no knowledge when the router simply did not record any;
  * the reason is a fact about the router's choice on the viewer's own server, not an identity, so it
    survives #206 masking while the key and account behind it do not.
"""
from __future__ import annotations

import asyncio
import html
import importlib.util
import os
import uuid

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateTable
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, RequestLog, Server, ShareScope, User, utcnow
from buncha_ai.monitor import analytics
from buncha_ai.proxy.route_gaps import GAP_NEVER_TRIED, GAP_REASONS, GAP_ROUTE_ANSWERED
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
GAP_REVISION_FILE = "f8a2c5d9b3e1_gap_reason_ledger_column.py"
GAP_ENDPOINT = "unsupported_endpoint"


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


# --------------------------------------------------------------------------- schema + migration
def test_the_ledger_column_is_nullable_with_no_default():
    """An old gap row means "not recorded", never a `never_tried` nobody observed (#66)."""
    column = models.SQLModel.metadata.tables["requestlog"].columns["gap_reason"]
    assert column.nullable is True
    assert column.default is None and column.server_default is None


def test_the_vocabulary_the_column_stores_is_the_gap_table_s_own():
    """The ledger must not invent its own words for the reason: routing writes these constants."""
    assert GAP_NEVER_TRIED in GAP_REASONS and GAP_ROUTE_ANSWERED in GAP_REASONS


def test_a_database_written_before_the_column_upgrades_to_rows_that_read_null(tmp_path):
    """Round-trip on the migration's own operation: a `requestlog` without the column.

    A row from before #234 must come back as absent rather than as any reason, and a new row must be able
    to store one — the same absent-is-not-a-value contract #208 and #211 hold for their columns.
    """
    spec = importlib.util.spec_from_file_location(
        "gap_reason_migration", os.path.join(VERSIONS_DIR, GAP_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'ledger.db'}"))
    legacy = Table(
        "requestlog", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("model_requested", String, nullable=False),
        Column("status", Integer, nullable=False),
        Column("error_class", String, nullable=True),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(
            id=1, model_requested="old/gap", status=404, error_class=GAP_ENDPOINT
        ))

    with engine.connect() as conn:
        # The revision's own `upgrade()`, run against the pre-#234 table. `batch_alter_table` is what
        # SQLite needs to add a column at all, so this exercises the migration body, not an ALTER.
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        column = [c for c in inspect(conn).get_columns("requestlog") if c["name"] == "gap_reason"]
        assert column and column[0]["nullable"] is True, "the column is missing or NOT NULL"
        assert conn.execute(sa.text(
            "SELECT gap_reason FROM requestlog WHERE id = 1"
        )).scalar() is None, "a pre-#234 row read back as a reason"
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, error_class, gap_reason)"
            f" VALUES (2, 'new/gap', 404, '{GAP_ENDPOINT}', '{GAP_NEVER_TRIED}')"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT gap_reason FROM requestlog WHERE id = 2"
        )).scalar() == GAP_NEVER_TRIED


# --------------------------------------------------------------------------- the surfaces that read it
def _seed_rows() -> dict:
    """One server owned by `peer`, with three attempts: a gap row naming its reason, a gap row from
    before #234 (reason absent), and a served row.

    The named row belongs to `grant`, so it is at once the masking case and the row the admin and the
    account owner both read in full.
    """
    tag = uuid.uuid4().hex[:10]
    by_case = {case: f"gap-{case}-{tag}" for case in ("named", "old", "served")}
    peer, grant = f"gap-peer-{tag}", f"gap-grant-{tag}"

    async def _go() -> dict:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER)
            )).first()
            if admin is None:
                # A file that seeds before app startup must create the bootstrap admin itself
                # (see test_admin_number_format): startup skips it once any user exists.
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()

            ids: dict[str, int] = {}
            for name in (peer, grant):
                user = User(username=name, password_hash=hash_password(f"{name}-pw-1234"))
                session.add(user)
                await session.commit()
                await session.refresh(user)
                assert user.id is not None
                ids[name] = user.id

            server = Server(owner_id=ids[peer], name=f"gap-srv-{tag}",
                            engine_url="http://127.0.0.1:1", share_scope=ShareScope.all)
            session.add(server)
            await session.commit()
            await session.refresh(server)
            assert server.id is not None

            grant_key = ClientKey(user_id=ids[grant], name=f"gap-key-{tag}",
                                  key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-grp")
            session.add(grant_key)
            await session.commit()
            await session.refresh(grant_key)

            session.add(RequestLog(
                ts=utcnow(), model_requested=by_case["named"], model_resolved=by_case["named"],
                server_id=server.id, user_id=ids[grant], key_id=grant_key.id, status=404,
                error_class=GAP_ENDPOINT, gap_reason=GAP_ROUTE_ANSWERED, latency_ms=12,
            ))
            # A gap row written by a router that did not record the reason: absent, not `never_tried`.
            session.add(RequestLog(
                ts=utcnow(), model_requested=by_case["old"], model_resolved=by_case["old"],
                server_id=server.id, user_id=ids[peer], status=404, error_class=GAP_ENDPOINT,
                latency_ms=12,
            ))
            session.add(RequestLog(
                ts=utcnow(), model_requested=by_case["served"], model_resolved=by_case["served"],
                server_id=server.id, user_id=ids[peer], status=200, latency_ms=90,
            ))
            await session.commit()
        return {"models": by_case, "peer": peer, "grant": grant, "key": grant_key.name}

    return asyncio.run(_go())


def _row_segment(html: str, model: str) -> str:
    """The markup from `model` to the end of its row: enough to scope every assertion to one row.

    The search starts at the request-log table, because #764's Model dropdown lists every model in
    the window as an `<option>` *before* the table does — searching the whole page would scope to a
    dropdown entry and read the next table's cells as this row's.
    """
    from_table = html.index('class="data request-log"')
    row = html[html.index(model, from_table):]
    return row[:row.index("</tr>")]


def test_the_requests_page_names_the_reason_beside_the_error_class():
    seed = _seed_rows()
    named, old, served = (seed["models"]["named"], seed["models"]["old"], seed["models"]["served"])

    with TestClient(app) as c:
        _login(c, ADMIN_USER, ADMIN_PASS)
        page = c.get("/requests?window=1").text

    # The header explains the column, because a bare `route_answered` means nothing to an operator.
    assert "Why this host was asked for a route it does not mount" in page
    for word in sorted(GAP_REASONS):
        assert f"`{word}`" in page, f"the tooltip skips {word}"

    cell = _row_segment(page, named)
    assert GAP_ENDPOINT in cell and f">{GAP_ROUTE_ANSWERED}</span>" in cell

    # A row predating #234 keeps its error class and gains no invented reason; a served row is a dash.
    old_row = _row_segment(page, old)
    assert f"{GAP_ENDPOINT}</td>" in old_row, "a row with no reason gained a span anyway"
    assert not any(f">{word}</span>" in old_row for word in GAP_REASONS)
    assert GAP_ENDPOINT not in _row_segment(page, served) and ">—</td>" in _row_segment(page, served)


def test_the_analytics_api_carries_the_reason_on_every_row():
    seed = _seed_rows()
    with TestClient(app) as c:
        _login(c, ADMIN_USER, ADMIN_PASS)
        payload = c.get("/admin/api/v1/analytics/requests?window=1&limit=500").json()

    by_model = {r["model"]: r for r in payload if r["model"] in seed["models"].values()}
    assert by_model[seed["models"]["named"]]["gap_reason"] == GAP_ROUTE_ANSWERED
    assert by_model[seed["models"]["old"]]["gap_reason"] is None
    assert by_model[seed["models"]["served"]]["gap_reason"] is None


def test_a_shared_server_owner_keeps_the_reason_but_not_the_tenant():
    """The reason describes the router's choice on the viewer's engine, so #206 does not hide it."""
    seed = _seed_rows()
    named = seed["models"]["named"]

    with TestClient(app) as c:
        _login(c, seed["peer"], f"{seed['peer']}-pw-1234")
        page = c.get("/requests?window=1").text
        rows = c.get("/admin/api/v1/analytics/requests?window=1&limit=500").json()

    assert "another user's key" in html.unescape(page)  # the identity behind the row is masked
    foreign = next(r for r in rows if r["model"] == named)
    assert foreign["masked"] is True and foreign["key_id"] is None
    assert foreign["username"] != seed["grant"] and foreign["key_name"] != seed["key"]
    assert foreign["gap_reason"] == GAP_ROUTE_ANSWERED  # routing's fault to explain, not a name

    # It is a per-attempt fact, so Part 1's windowed-withholding list must not claim it (#206): a
    # grantee who is told the attempt happened must be told why it happened.
    assert "gap_reason" not in analytics.WINDOWED_SERVER_FIELDS


def test_the_reason_is_documented_on_the_route_that_returns_it():
    """The OpenAPI description is the contract an agent reads (#242), so it must name the vocabulary."""
    with TestClient(app) as c:
        schema = c.get("/openapi.json").json()
    description = schema["paths"]["/admin/api/v1/analytics/requests"]["get"]["description"]
    for word in sorted(GAP_REASONS):
        assert word in description, f"the REST contract does not document {word}"
