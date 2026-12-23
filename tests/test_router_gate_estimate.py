"""#1102: router-derived load windows for gate-less machines (Option F2).

`warm_gate_ms` is stamped only on `single_model_mode` machines. On a gate-less box a model swap's
wait sits inside TTFT, so the router records its own flip predicate (`router_flip`) and a derived
window (`router_gate_estimate_ms`) in separate columns, seeded from each (server, model) pair's
in-memory median of clean non-flip turns. The gate's column keeps its #211 meaning.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import statistics
import uuid

import pytest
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
from buncha_ai.models import ClientKey, RequestLog, User, utcnow
from buncha_ai.routing.last_used import LastUsedRegistry, last_used_registry
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.security import hash_password
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
MIGRATION_FILE = "b2e4f6a8c1d3_router_gate_estimate_ledger_columns.py"
ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def test_the_baseline_median_and_flip_excess_are_separate_from_absent():
    reg = LastUsedRegistry()
    assert reg.ttft_baseline(1, "m") is None
    assert reg.gate_estimate_ms(1, "m", 500) is None, "no baseline must stay NULL, not 0"

    for value in (100, 120, 140):
        reg.record_ttft_baseline(1, "m", value)
    assert reg.ttft_baseline(1, "m") == 120
    assert reg.gate_estimate_ms(1, "m", 500) == 380
    assert reg.gate_estimate_ms(1, "m", 90) == 0, "a flip below baseline is a real 0, not null"
    assert reg.ttft_baseline(1, "other") is None, "pairs are isolated"
    assert reg.ttft_baseline(2, "m") is None, "servers are isolated"

    reg.drop(1)
    assert reg.ttft_baseline(1, "m") is None
    assert reg.ttft_baseline(1, "other") is None


def test_the_new_ledger_columns_are_nullable_with_no_default():
    for name in ("router_flip", "router_gate_estimate_ms"):
        column = models.RequestLog.__table__.columns[name]
        assert column.nullable is True, name
        assert column.default is None and column.server_default is None, name


def test_the_migration_upgrades_a_legacy_table_and_downgrades_cleanly(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "router_gate_migration", os.path.join(VERSIONS_DIR, MIGRATION_FILE)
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
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row", status=200))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        columns = {c["name"]: c for c in inspect(conn).get_columns("requestlog")}
        assert columns["router_flip"]["nullable"] is True
        assert columns["router_gate_estimate_ms"]["nullable"] is True
        assert conn.execute(sa.text(
            "SELECT router_flip, router_gate_estimate_ms FROM requestlog WHERE id = 1"
        )).one() == (None, None)

        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, router_flip, router_gate_estimate_ms)"
            " VALUES (2, 'new/row', 200, 1, 220)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT router_flip, router_gate_estimate_ms FROM requestlog WHERE id = 2"
        )).one() == (1, 220)

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
    with engine.connect() as conn:
        names = {c["name"] for c in inspect(conn).get_columns("requestlog")}
        assert "router_flip" not in names and "router_gate_estimate_ms" not in names
    engine.dispose()


@pytest.mark.slow
async def test_gate_less_flip_stamps_flag_and_derived_window_without_touching_the_gate_column():
    last_used_registry.clear()
    try:
        async with sim_fleet(
            engines=[EngineSpec(
                name="box", models=("m1", "m2"), turn_ms=60, swap_ms=220, loaded="m1"
            )],
            servers=[ServerSpec(name="box", engine="box", single_model_mode=False)],
            keys=[KeySpec(label="caller")],
        ) as fleet:
            for i in range(2):
                r = await fleet.chat("caller", "m1", chain=f"m1-{i}", turn=1)
                assert r.status_code == 200, r.text
            clean_m1 = await fleet.rows(models=["m1"])
            assert len(clean_m1) == 2
            assert all(row.router_flip is False for row in clean_m1)
            assert all(row.router_gate_estimate_ms is None for row in clean_m1)
            assert all(row.warm_gate_ms is None for row in clean_m1)
            baseline = statistics.median(int(row.ttft_ms or 0) for row in clean_m1)

            # First m2 turn follows m1, but this pair has no clean m2 baseline yet: flag true,
            # estimate absent rather than invented.
            r = await fleet.chat("caller", "m2", chain="m2-0", turn=1)
            assert r.status_code == 200, r.text
            first_m2 = await fleet.rows(models=["m2"])
            assert len(first_m2) == 1
            assert first_m2[0].router_flip is True
            assert first_m2[0].router_gate_estimate_ms is None
            assert first_m2[0].warm_gate_ms is None

            # Same model again is non-flip and seeds the m2 baseline.
            r = await fleet.chat("caller", "m2", chain="m2-1", turn=1)
            assert r.status_code == 200, r.text
            second_m2 = (await fleet.rows(models=["m2"]))[-1]
            assert second_m2.router_flip is False
            assert second_m2.router_gate_estimate_ms is None

            # Swap back to m1: this pair has a clean baseline and the engine charged the swap.
            r = await fleet.chat("caller", "m1", chain="m1-flip", turn=1)
            assert r.status_code == 200, r.text
            flip_m1 = (await fleet.rows(models=["m1"]))[-1]
            assert flip_m1.router_flip is True
            assert flip_m1.warm_gate_ms is None
            expected = max(0, round(int(flip_m1.ttft_ms or 0) - baseline))
            assert flip_m1.router_gate_estimate_ms == expected
            assert flip_m1.router_gate_estimate_ms >= 100

            # The turn after a flip is non-flip again and never carries an estimate.
            r = await fleet.chat("caller", "m1", chain="m1-flip-2", turn=1)
            assert r.status_code == 200, r.text
            after_m1 = (await fleet.rows(models=["m1"]))[-1]
            assert after_m1.router_flip is False
            assert after_m1.router_gate_estimate_ms is None
    finally:
        last_used_registry.clear()


@pytest.mark.slow
async def test_an_always_resident_box_has_no_flips_and_no_estimates():
    last_used_registry.clear()
    try:
        async with sim_fleet(
            engines=[EngineSpec(name="box", models=("m1",), turn_ms=50, loaded="m1")],
            servers=[ServerSpec(name="box", engine="box", single_model_mode=False)],
            keys=[KeySpec(label="caller")],
        ) as fleet:
            for i in range(3):
                r = await fleet.chat("caller", "m1", chain=f"same-{i}", turn=1)
                assert r.status_code == 200, r.text
            rows = await fleet.rows(models=["m1"])
            assert len(rows) == 3
            assert all(row.router_flip is False for row in rows)
            assert all(row.router_gate_estimate_ms is None for row in rows)
            assert all(row.warm_gate_ms is None for row in rows)
    finally:
        last_used_registry.clear()


@pytest.mark.slow
async def test_a_gated_machine_keeps_the_router_estimate_columns_null():
    last_used_registry.clear()
    try:
        async with sim_fleet(
            engines=[EngineSpec(
                name="box", models=("m1", "m2"), turn_ms=50, swap_ms=200,
                loaded="m1", native_load_state=True,
            )],
            servers=[ServerSpec(
                name="box", engine="box", single_model_mode=True, engine_type="lmstudio"
            )],
            keys=[KeySpec(label="caller")],
        ) as fleet:
            for i in range(2):
                r = await fleet.chat("caller", "m1", chain=f"gated-{i}", turn=1)
                assert r.status_code == 200, r.text
            rows = await fleet.rows(models=["m1"])
            assert len(rows) == 2
            assert all(row.warm_gate_ms is not None for row in rows)
            assert all(row.router_flip is None for row in rows)
            assert all(row.router_gate_estimate_ms is None for row in rows)
    finally:
        last_used_registry.clear()


def test_the_analytics_listing_carries_the_router_estimate_fields():
    async def _seed() -> str:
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
                user_id=admin.id, name="gate-estimate-key",
                key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-est",
            )
            session.add(key)
            await session.commit()
            await session.refresh(key)
            model = "router-gate-estimate-row"
            session.add(RequestLog(
                ts=utcnow(), user_id=admin.id, key_id=key.id,
                model_requested=model, model_resolved=model,
                status=200, latency_ms=300, ttft_ms=280, queue_wait_ms=0,
                router_flip=True, router_gate_estimate_ms=220,
            ))
            await session.commit()
            return model

    model = asyncio.run(_seed())
    with TestClient(app) as c:
        c.get("/login")
        csrf = c.cookies.get("lr_csrf")
        r = c.post(
            "/login",
            data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r.status_code == 303
        payload = c.get("/admin/api/v1/analytics/requests?window=1&limit=500").json()
    by_model = {row["model"]: row for row in payload}
    assert model in by_model
    assert by_model[model]["router_flip"] is True
    assert by_model[model]["router_gate_estimate_ms"] == 220
    assert by_model[model]["warm_gate_ms"] is None


@pytest.mark.slow
async def test_a_nested_router_relay_box_is_excluded_from_the_load_instrument():
    """A nested-router server forwards to another router and loads no weights (#139, #1102).

    Its model changes are not swaps, so even with several models it must leave both router-derived
    columns NULL rather than stamping a flip and a fabricated load estimate.
    """
    last_used_registry.clear()
    try:
        async with sim_fleet(
            engines=[EngineSpec(
                name="box", models=("m1", "m2"), turn_ms=40, swap_ms=220, loaded="m1"
            )],
            servers=[ServerSpec(
                name="box", engine="box", single_model_mode=False, engine_type="llm_router"
            )],
            keys=[KeySpec(label="caller")],
        ) as fleet:
            sid = fleet.server_ids["box"]
            async with get_session_factory()() as s:
                row = await s.get(models.Server, sid)
                assert row is not None
                row.allow_nested_router = True
                s.add(row)
                await s.commit()
            for chain, model in (("relay-1", "m1"), ("relay-2", "m2")):
                r = await fleet.chat("caller", model, chain=chain, turn=1)
                assert r.status_code == 200, r.text
            rows = await fleet.rows(models=["m1", "m2"])
            assert len(rows) == 2
            assert all(row.router_flip is None for row in rows)
            assert all(row.router_gate_estimate_ms is None for row in rows)
    finally:
        last_used_registry.clear()


@pytest.mark.slow
async def test_a_responses_state_relay_row_leaves_router_flip_null():
    """The Responses-API relay routes are not dispatch attempts, so the question was never asked.

    `GET/DELETE /v1/responses/{id}` and `POST …/cancel` forward to one known server without a
    candidate walk or a slot; their rows carry no `router_flip` and no estimate (NULL, not false).
    """
    from test_api_surface import (
        _admin_id,
        _client,
        _create_direct_server,
        _create_key,
        _shutdown,
        _start,
    )
    from test_api_surface import (
        engine_app as surface_engine,
    )

    last_used_registry.clear()
    engine = await _start(surface_engine)
    router = await _start(app)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_name = f"relay-gate-{uuid.uuid4().hex[:8]}"
        sid = await _create_direct_server(admin_id, engine.port, name=server_name)
        async with _client(router.port, key) as client:
            created = await client.post(
                "/v1/responses",
                json={"model": f"{server_name}/chat-{engine.port}", "input": "hi"},
            )
            assert created.status_code == 200, created.text
            rid = created.json()["id"]
            got = await client.get(f"/v1/responses/{rid}")
            assert got.status_code == 200, got.text

        await flush_logs()
        async with get_session_factory()() as session:
            rows = list((await session.exec(
                select(RequestLog).where(
                    RequestLog.model_requested == "/v1/responses/{response_id}",
                    RequestLog.server_id == sid,
                )
            )).all())
        assert rows, "the relay route wrote no row"
        assert all(row.router_flip is None for row in rows)
        assert all(row.router_gate_estimate_ms is None for row in rows)
    finally:
        last_used_registry.clear()
        await _shutdown(engine, router)
