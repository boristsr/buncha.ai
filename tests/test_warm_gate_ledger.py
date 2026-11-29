"""#211: the warm-handoff load window as a ledger column, end to end on the read surfaces.

`proxy/router.py` stamps `RequestLog.warm_gate_ms` on each engine attempt (the capture tests are in
`tests/test_warm_guard.py`). This file pins what the number has to *do* once it exists:

* the column is nullable with no default, so rows written before #211 stay NULL — "no gate ran" — and a
  router that has not been upgraded yet keeps inserting without it;
* the migration chain stays single-headed, so a new revision cannot fork the schema;
* the request-log page renders absent and zero differently, which is the #66 discipline the ticket's
  decision 2 requires (`NULL` = no gate on this attempt, `0` = the gate ran and the model was resident);
* `GET /analytics/requests` carries the field on every row, so a cost model can sum the three
  consecutive windows — queue wait, load window, engine time — instead of pricing a swap at zero.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import re
import uuid

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateTable
from sqlmodel import select

from llm_router import models
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ClientKey, RequestLog, User, utcnow
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
# The #211 revision and the head it extends (`docs/development.md`: one linear chain).
GATE_REVISION = "b8d2f7a4c1e6"
GATE_REVISION_FILE = "b8d2f7a4c1e6_warm_gate_ledger_column.py"
PREVIOUS_HEAD = "a9c4e6b2d8f3"
# #208's `auth_source` column, #234 Part 2's `gap_reason` on top of it, #276's
# `user.sessions_invalidated_at` above those, #288's `credentials_invalidated_at` plus the
# `accountedit` table above that, #284's `server.insecure_transport` above that, #285's
# `serveredit.source` above that, #255's single-model provenance columns above that, #292's
# `accountedit.kind` above that, and #277's `server.disabled_by_guard` above that. The check below is
# about staying single-headed, not about which ticket wrote the last revision, so it names the head it
# expects.
AUTH_SOURCE_REVISION = "e7b2d5a8c3f1"
GAP_REVISION = "f8a2c5d9b3e1"
SESSION_REVISION = "f9b4d6e0a2c3"
REVOCATION_REVISION = "fa7b2c9e4d15"
TRANSPORT_REVISION = "a4c8e2f7d1b5"
EDIT_SOURCE_REVISION = "b7d2f1a8c3e6"
# #255: `server.single_model_human_set_at` / `_inferred_at` / `_evidence`, and `serveredit.actor_id`
# made nullable so a router-authored verdict row can name the router rather than a person.
INFERENCE_REVISION = "c9e4a2f6d8b3"
# #292: `accountedit.kind`, nullable, so the three administrator acts a history row can record are
# readable as three sentences instead of being guessed at.
ACCOUNT_KIND_REVISION = "d1f4a9c7b2e8"
# #277: `server.disabled_by_guard`, nullable, so lifting the private-engine URL switch can put back
# exactly the rows it stopped and leave a server its owner had already turned off.
GUARD_REVISION = "e3b7d1c9a4f2"
# #197: the durable route matrix (#192's shape one dimension wider), first stored as
# `server.route_matrix_json`.
ROUTE_MATRIX_REVISION = "ab6d3f7c2e91"
# #293: `deletionvault`, the encrypted identity an erasure destroys. A new table rather than a column,
# which is why its revision creates a table through the skew-tolerant helpers (#257) instead of an
# `add_column` — and why an upgrade onto it starts empty: nothing is kept until the next erasure.
DELETION_VAULT_REVISION = "b7c1e4a9d2f5"
# #332: `route_verdict`, one row per (server, route), replacing #197's JSON document (#308's answer). This
# revision both creates the table and drops the column it backfilled from, so `downgrade` has to rebuild
# the documents — the reason it is the one revision in this chain that carries a two-way data migration.
ROUTE_VERDICT_REVISION = "c7e2b9d5a8f3"
# #289: `server.guard_reason`, nullable — the sentence a guard produced when it took a row out, so the
# card and the API can name the address without a lookup at render time. The marker says who did it;
# this says what it saw.
GUARD_REASON_REVISION = "d4a8f2c6b9e1"
# #341: `requestlog.admission_note`, the bounded `server_id:reason` pairs saying which hosts admission
# ruled out on a refusal. A plain nullable column with no backfill, so it rides the same batch-ALTER
# path as the timing columns above.
ADMISSION_NOTE_REVISION = "c9e5a1b7d3f2"
# #352: the three `requestlog` columns the pin-displacement shadow writes — `flip_verdict`,
# `flip_pinned_server_id`, `flip_cost_ms`. The pinned-server id is deliberately a bare integer with
# no foreign key: a shadow row must survive the machine it names being deleted, because the row is
# evidence about a server that no longer exists rather than a claim about one that does.
PIN_FLIP_REVISION = "d8f3b2e7a1c6"
# #353: `user.locale`, the account's own UI language. Nullable, because "no choice yet" has to mean
# follow the operator's `ui_locale` default rather than freeze every existing account on English.
USER_LOCALE_REVISION = "e1c7a9f4b2d8"
# #344: the five `requestlog` columns the resident-model eviction shadow writes — `shadow_evict_verdict`,
# `shadow_evict_model`, `shadow_evict_cost_ms`, `shadow_evict_saved_ms`, `shadow_evict_waiters`. Like
# #352's pinned-server id, `shadow_evict_model` is a plain string with no foreign key: it names a model
# this machine may no longer even list, and the row is evidence about a cache rather than a reference to
# a row that has to exist.
EVICTION_SHADOW_REVISION = "a3f8d2c6b9e1"
# #315: the five `requestlog` columns the shared-backlog shadow writes — `backlog_verdict`,
# `backlog_alt_rank`, `backlog_alt_wait_ms`, `backlog_alt_model`, `backlog_alt_count`. Like #344's
# `shadow_evict_model`, the model and the rank are plain values with no foreign key: they describe a
# candidate for one slot at one instant, and the row is evidence about a dispatch rather than a
# reference to a key or a server that has to keep existing.
SHARED_BACKLOG_REVISION = "b4d7e1c9a2f6"
# #397: `backlog_alt_startable`, the one column this revision adds. It carries what the shared-backlog
# shadow could ask but never answer — whether this machine could have *begun* the model it is being
# said to have deserved the slot for — and it is nullable with no backfill for the same reason #315's
# five are: a row written by a router that could not see load state must read as "not asked", never as
# a claim about a machine nobody checked.
STARTABILITY_REVISION = "c7a4f1d8e2b9"
# #413: `modelbenchmark`, a new table rather than ledger columns — a benchmark run is a measurement the
# router took deliberately, and it must not be reachable from any traffic aggregate. The revision adds
# the table and no column to `requestlog`, which is the point: nothing in §10's readers can pick it up.
BENCHMARK_REVISION = "d5a9c2f7b1e8"
# #381 Phase 1: the six `requestlog` columns the rotation-lease shadow writes — `shadow_lease_verdict`,
# `shadow_lease_owner`, `shadow_lease_hold_ms`, `shadow_lease_wait_ms`, `shadow_lease_waiters`,
# `shadow_lease_age_ms`. Nullable with no default and no backfill, like every shadow's columns before
# them: a row written by a router that never asked the question must read as "not asked", never as a
# rule that declined. `shadow_lease_owner` carries a model name and no foreign key for the same reason
# #344's `shadow_evict_model` does — it describes one machine at one instant.
LEASE_SHADOW_REVISION = "e7b3c4a8d1f5"
# #439 Phase 3: the acting half of the residency rule. One column on `server` — `residency_enabled`,
# the machine's own switch, because #438 measured the economics per box rather than per engine family —
# and the three nullable `requestlog` columns the hold writes: `residency_wait_ms` (the wait taken
# *before* a slot, so 0 answers "asked and admitted" and NULL answers "never asked"),
# `residency_saved_ms` (the re-prefill the hold was buying) and `residency_declined_by` (the rule that
# refused a hold that was considered). Same discipline as every shadow's columns above: no default, no
# backfill, and a row written by a router with neither switch on reads as "not asked", never as a rule
# that declined.
RESIDENCY_ENFORCE_REVISION = "f2c8a4e6b7d1"
# #342's one nullable column on `clientkey` — `waiting_bound`, the exception an admin names for one
# credential beside the router-wide `queue_per_key_depth`. Nullable because "no exception" is a real
# answer a key minted before the column has to keep.
KEY_WAITING_BOUND_REVISION = "b7d3f0a6c2e4"
# #355's four nullable `requestlog` columns — `chain_reconstructable`, `chain_replay_cost_ms`,
# `chain_alt_startable`, `chain_alt_count`. They describe the **shape of a request body** the router
# held in memory and threw away, and hold none of it, which is the privacy half of the ruling these
# columns exist to test. Nullable with no default and no backfill like every shadow before them: a row
# written by a router that never asked — or a chained turn whose own machine could take it, where no
# counterfactual was needed — must read as "not asked", never as "this chain could not move".
CHAIN_SHADOW_REVISION = "d8e4b2a9c1f7"
# #491's two nullable integer columns on `servermetrics` — `ok_1h` and `bad_1h`, the counts
# `error_rate_1h` was computed from. The ratio alone cannot rebuild the rolling 1 h error window after
# a restart (it has no denominator), so SPEC-S1's remaining half stores the measurement behind it.
# Nullable with no default and no backfill like every column before them: a row written before the
# column cannot describe a window nobody counted, and an empty window is "not measured", not zero.
ERROR_WINDOW_REVISION = "e4c7a9d2b5f8"
# #475's five nullable columns on `requestlog` — `warm_wait_verdict`, `warm_wait_spared_server_id`,
# `warm_wait_ms`, `warm_wait_cost_ms`, `warm_wait_drain_measured`. They put both sides of one admission
# decision on the row that made it: how long the machine with the model already resident was projected to
# free up, and what rebuilding the prompt on the machine actually chosen was expected to cost. Nullable
# with no default and no backfill like every shadow before them: a row written by a router that never
# asked this question cannot describe a trade nobody weighed, and "the order gave nothing up" has to stay
# distinguishable from "the order was right" (#66).
WARM_WAIT_REVISION = "a7d4e6c9b2f8"
# #514's one nullable column on `requestlog` — `conv_parent_verdict`, what the `previous_response_id`
# the caller supplied contributed to the identity the row already names — and the two nullable columns
# on `responsestate` that make a parent readable: `conversation_id` and `conv_turn_no`, the identity the
# turn that minted the id resolved to. A chain written before this revision has NULL in both, which is
# "not recorded" rather than an identity of turn 0, and its hard route works untouched. Nullable with no
# default and no backfill like every instrument before them: a row whose caller named no parent must read
# as "not asked", never as a verdict the router never reached (#66).
PARENT_EVIDENCE_REVISION = "b3e8d1c7a4f2"
# #355's two nullable `requestlog` columns — `chain_rehome_server_id`, `chain_rehome_reason`. They are
# the first pair in this chain that records a routing rule **acted on** rather than a counterfactual
# considered: which server a chained turn left, and which of the three ways that server could not serve
# it. Nullable with no default and no backfill like every instrument before them: a router that never had
# the behaviour never made the decision, and a pinned chain must read "did not move", never "could not
# have moved" (#66). The id is a bare integer with no foreign key, as `flip_pinned_server_id` is, so a
# row outlives a deleted machine and still names it.
CHAIN_REHOME_REVISION = "c4f9a2e6b7d1"
# #513's three nullable `requestlog` columns — `queue_displacements`, `queue_times_displaced`,
# `queue_pushed_by_rank`. They are the first pair of columns in this chain that record what one
# request's admission *did to another's place*, in both directions, and the third names the rank that
# did it: a count alone could not show whether the pushes ran down the priority ladder as ruled.
# Nullable with no default and no backfill like every instrument before them — a request that took a
# free slot or queued below the bound was never asked either question, and writing 0 would make
# "not asked" and "asked and nothing happened" the same number (#66).
DISPLACEMENT_REVISION = "d7a4c9f2e8b3"
HEAD_REVISION = DISPLACEMENT_REVISION


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _seed_gate_rows() -> dict[str, str]:
    """Three rows under one dedicated key: no gate (`NULL`), resident (`0`), and a real load window.

    The three share every other timing column, so the only difference between the rendered rows is the
    load window itself — the pair the ticket says must stay distinguishable, plus a seconds-scale value
    of the kind B13 measured on `2080ti`.
    """
    tag = uuid.uuid4().hex[:10]
    models_by_gate = {
        "none": f"gate-none-{tag}",
        "zero": f"gate-zero-{tag}",
        "load": f"gate-load-{tag}",
    }

    async def _go() -> None:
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
                admin = User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            else:
                await session.refresh(admin)
            key = ClientKey(
                user_id=admin.id, name=f"gate-key-{tag}",
                key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-gate",
            )
            session.add(key)
            await session.commit()
            await session.refresh(key)
            common = {
                "user_id": admin.id, "key_id": key.id, "status": 200,
                "latency_ms": 222, "ttft_ms": 11, "queue_wait_ms": 5,
            }
            for gate in ("none", "zero", "load"):
                session.add(RequestLog(
                    ts=utcnow(), model_requested=models_by_gate[gate],
                    model_resolved=models_by_gate[gate],
                    prompt_tokens=1, completion_tokens=1,
                    warm_gate_ms=None if gate == "none" else (0 if gate == "zero" else 4212),
                    **common,
                ))
            await session.commit()

    asyncio.run(_go())
    return models_by_gate


def _timing_cells(html: str, model: str, gate_cell: str) -> bool:
    """True when the row for `model` shows queue wait 5, the given load cell, then TTFT 11.

    Scoping to the row keeps the assertion independent of anything else the shared test log holds, and
    naming the three cells in order is what proves the columns are consecutive rather than overlapping.
    """
    row = html[html.index(model):]
    return re.search(rf"<td>5</td>\s*<td>{re.escape(gate_cell)}</td>\s*<td>11</td>", row) is not None


# --------------------------------------------------------------------------- schema
def test_the_ledger_column_is_nullable_with_no_default():
    """Existing rows must mean "no gate ran", never a 0 nobody earned (#66)."""
    column = models.RequestLog.__table__.columns["warm_gate_ms"]
    assert column.nullable is True
    assert column.default is None and column.server_default is None


def test_the_migration_is_the_single_head_of_the_chain():
    """The new revision extends the chain rather than forking it.

    Read straight off the revision files: a second head would make `alembic upgrade head` refuse to pick
    a branch, which is exactly what two migrations written off the same head produces.
    """
    revisions: dict[str, str | None] = {}
    for name in sorted(os.listdir(VERSIONS_DIR)):
        if not name.endswith(".py"):
            continue
        source = pathlib.Path(VERSIONS_DIR, name).read_text(encoding="utf-8")
        revision = re.search(r"^revision = ['\"](.+?)['\"]", source, re.M)
        down = re.search(r"^down_revision = ['\"](.+?)['\"]", source, re.M)
        assert revision is not None, name
        revisions[revision.group(1)] = down.group(1) if down else None

    known = set(revisions)
    assert all(parent in known for parent in revisions.values() if parent), "a revision points off-chain"
    heads = [rev for rev in revisions if rev not in revisions.values()]
    assert heads == [HEAD_REVISION], f"expected one head, got {heads}"
    assert revisions[GATE_REVISION] == PREVIOUS_HEAD
    assert revisions[AUTH_SOURCE_REVISION] == GATE_REVISION, "#208 did not extend #211's revision"
    assert revisions[GAP_REVISION] == AUTH_SOURCE_REVISION, "#234 did not extend #208's revision"
    assert revisions[SESSION_REVISION] == GAP_REVISION, "#276 did not extend #234's revision"
    assert revisions[REVOCATION_REVISION] == SESSION_REVISION, "#288 did not extend #276's revision"
    assert revisions[TRANSPORT_REVISION] == REVOCATION_REVISION, "#284 did not extend #288's revision"
    assert revisions[EDIT_SOURCE_REVISION] == TRANSPORT_REVISION, "#285 did not extend #284's revision"
    assert revisions[INFERENCE_REVISION] == EDIT_SOURCE_REVISION, "#255 did not extend #285's revision"
    assert revisions[ACCOUNT_KIND_REVISION] == INFERENCE_REVISION, \
        "#292 did not extend #255's revision"
    assert revisions[GUARD_REVISION] == ACCOUNT_KIND_REVISION, \
        "#277 did not extend #292's revision"
    assert revisions[ROUTE_MATRIX_REVISION] == GUARD_REVISION, \
        "#197 did not extend #277's revision"
    assert revisions[DELETION_VAULT_REVISION] == ROUTE_MATRIX_REVISION, \
        "#293 did not extend #197's revision"
    assert revisions[ROUTE_VERDICT_REVISION] == DELETION_VAULT_REVISION, \
        "#332 did not extend #293's revision"
    assert revisions[GUARD_REASON_REVISION] == ROUTE_VERDICT_REVISION, \
        "#289 did not extend #332's revision"
    assert revisions[ADMISSION_NOTE_REVISION] == GUARD_REASON_REVISION, \
        "#341 did not extend #289's revision"
    assert revisions[PIN_FLIP_REVISION] == ADMISSION_NOTE_REVISION, \
        "#352 did not extend #341's revision"
    assert revisions[USER_LOCALE_REVISION] == PIN_FLIP_REVISION, \
        "#353 did not extend #352's revision"
    assert revisions[EVICTION_SHADOW_REVISION] == USER_LOCALE_REVISION, \
        "#344 did not extend #353's revision"
    assert revisions[SHARED_BACKLOG_REVISION] == EVICTION_SHADOW_REVISION, \
        "#315 did not extend #344's revision"
    assert revisions[STARTABILITY_REVISION] == SHARED_BACKLOG_REVISION, \
        "#397 did not extend #315's revision"
    assert revisions[BENCHMARK_REVISION] == STARTABILITY_REVISION, \
        "#413 did not extend #397's revision"
    assert revisions[LEASE_SHADOW_REVISION] == BENCHMARK_REVISION, \
        "#381 did not extend #413's revision"
    assert revisions[RESIDENCY_ENFORCE_REVISION] == LEASE_SHADOW_REVISION, \
        "#439 did not extend #381's revision"
    assert revisions[KEY_WAITING_BOUND_REVISION] == RESIDENCY_ENFORCE_REVISION, \
        "#342 did not extend #439's revision"
    assert revisions[CHAIN_SHADOW_REVISION] == KEY_WAITING_BOUND_REVISION, \
        "#355 did not extend #342's revision"
    assert revisions[ERROR_WINDOW_REVISION] == CHAIN_SHADOW_REVISION, \
        "#491 did not extend #355's revision"
    assert revisions[WARM_WAIT_REVISION] == ERROR_WINDOW_REVISION, \
        "#475 did not extend #491's revision"
    assert revisions[PARENT_EVIDENCE_REVISION] == WARM_WAIT_REVISION, \
        "#514 did not extend #475's revision"
    assert revisions[CHAIN_REHOME_REVISION] == PARENT_EVIDENCE_REVISION, \
        "#355's re-home columns did not extend #514's revision"
    assert revisions[DISPLACEMENT_REVISION] == CHAIN_REHOME_REVISION, \
        "#513's displacement columns did not extend #355's revision"


def test_a_database_written_before_the_column_upgrades_to_rows_that_read_null(tmp_path):
    """Round-trip on the migration's own operation: a `requestlog` without the column.

    The migration is a batch ALTER (`docs/development.md`), so applying it to a schema that predates
    #211 is the case that matters — an old row must come back as absent, never as a 0 the engine never
    earned, and a new row must be able to store a meaningful 0.
    """
    spec = importlib.util.spec_from_file_location(
        "warm_gate_migration", os.path.join(VERSIONS_DIR, GATE_REVISION_FILE)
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
        Column("queue_wait_ms", Integer, nullable=True),
        Column("latency_ms", Integer, nullable=True),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row", status=200))

    with engine.connect() as conn:
        # The revision's own `upgrade()`, run against the pre-#211 table. `batch_alter_table` is what
        # SQLite needs to add a column at all, so this exercises the migration body, not a hand-written
        # ALTER.
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        gate = [c for c in inspect(conn).get_columns("requestlog") if c["name"] == "warm_gate_ms"]
        assert gate and gate[0]["nullable"] is True, "the column is missing or NOT NULL"
        assert conn.execute(sa.text(
            "SELECT warm_gate_ms FROM requestlog WHERE id = 1"
        )).scalar() is None, "a pre-#211 row read back as a number"
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, warm_gate_ms)"
            " VALUES (2, 'new/row', 200, 0)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT warm_gate_ms FROM requestlog WHERE id = 2"
        )).scalar() == 0, "a resident model's 0 is not distinguishable from absent"
    engine.dispose()


# --------------------------------------------------------------------------- the surfaces that read it
def test_the_request_page_shows_no_gate_and_a_resident_model_differently():
    rows = _seed_gate_rows()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/requests?window=1").text

    assert "Load wait (ms)" in page
    # The header explains the column, because the number is meaningless without the slot-held rule.
    assert "milliseconds between getting a slot and dispatching" in page
    assert _timing_cells(page, rows["none"], "—"), "NULL renders as a number instead of a dash"
    assert _timing_cells(page, rows["zero"], "0"), "a resident model lost its 0"
    assert _timing_cells(page, rows["load"], "4,212"), "the load window is not on the row"
    assert not _timing_cells(page, rows["none"], "0"), "absent and zero collapse into each other"


def test_the_analytics_api_carries_the_window_on_every_row():
    rows = _seed_gate_rows()
    with TestClient(app) as c:
        _login(c)
        payload = c.get("/admin/api/v1/analytics/requests?window=1&limit=500").json()

    by_model = {row["model"]: row for row in payload}
    assert set(rows.values()) <= set(by_model), "a seeded row is missing from the listing"
    assert by_model[rows["none"]]["warm_gate_ms"] is None
    assert by_model[rows["zero"]]["warm_gate_ms"] == 0
    assert by_model[rows["load"]]["warm_gate_ms"] == 4212
    # The three windows the ticket made additive are all present on the same row.
    row = by_model[rows["load"]]
    assert (row["queue_wait_ms"], row["latency_ms"]) == (5, 222)
