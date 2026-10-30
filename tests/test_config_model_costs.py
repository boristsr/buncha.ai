"""#253: a model price belongs to a server, so the config document must carry that server.

Version 1 collected `model_costs` by bare model id across every server hosting that id. Two hosts of
one id therefore exported a single number — whichever row was read last won the merge, a tombstoned
row included — and the import wrote that number onto *every* row carrying the id, pricing machines
nobody had priced. Version 2 gives the entry its server, the same shape the capability section has
used since #144. Four rules this suite pins:

* **One entry per `(server, model)` row.** Two hosts of one id keep their own numbers on export, and
  an import touches only the row its entry names.
* **A dead row is not configuration.** A tombstoned model row (#88) and a row on a deleted server are
  skipped on export, and a version-1 entry no longer writes through them (#229's rule).
* **A version 1 document is still read**, and read as fleet-wide: it has no server to attribute its
  number to, so applying it to every live row is the honest reading of what it says. The `version`
  field is what lets a reader tell the two shapes apart.
* **An entry ahead of the fleet is skipped and counted**, not fatal and never an invented
  `ServerModel` row, exactly like the capability section.
* **A price entry only lands on a server the importing account owns** (#243). This route is admin-only
  and writes without asking anybody, so without that check it would be a door around the strict-owner
  rule; a version 1 entry is fleet-wide within the importer's own fleet for the same reason.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import yaml
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server, ServerModel, User, utcnow
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:9/"


# --------------------------------------------------------------------------- helpers
async def _ensure_tables() -> None:
    async with get_engine().begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _admin_id() -> int:
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is None:
            admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
            session.add(admin)
            await session.commit()
        assert admin.id is not None
        return admin.id


async def _add_user(username: str) -> int:
    """A normal account, so an import has somebody else's server to refuse (#243)."""
    async with get_session_factory()() as session:
        user = User(username=username, password_hash=hash_password("foreignpwd1"), is_admin=False)
        session.add(user)
        await session.commit()
        assert user.id is not None
        return user.id


async def _add_server(name: str, owner_id: int | None = None) -> int:
    """A server and its owner. `owner_id` defaults to the bootstrap admin, who runs every import
    here, so the default is the *allowed* case and passing an id makes it the foreign one."""
    async with get_session_factory()() as session:
        srv = Server(owner_id=owner_id or await _admin_id(), name=name,
                     connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
        session.add(srv)
        await session.commit()
        assert srv.id is not None
        return srv.id


async def _add_model(server_id: int, model_id: str, *,
                     prices: dict[str, float] | None = None, tombstoned: bool = False) -> int:
    """A discovered-looking row, optionally already priced, optionally no longer advertised (#88)."""
    async with get_session_factory()() as session:
        row = ServerModel(
            server_id=server_id, model_id=model_id,
            cost_in_per_mtok=(prices or {}).get("in"),
            cost_cached_in_per_mtok=(prices or {}).get("cached"),
            cost_out_per_mtok=(prices or {}).get("out"),
            deleted_at=utcnow() if tombstoned else None,
        )
        session.add(row)
        await session.commit()
        assert row.id is not None
        return row.id


async def _tombstone_server(name: str) -> None:
    async with get_session_factory()() as session:
        srv = (await session.exec(select(Server).where(Server.name == name))).first()
        assert srv is not None
        srv.deleted_at = utcnow()
        session.add(srv)
        await session.commit()


async def _prices(server_name: str, model_id: str) -> dict[str, float | None]:
    """What the row actually holds now — the ground truth each assertion reads."""
    async with get_session_factory()() as session:
        srv = (await session.exec(select(Server).where(Server.name == server_name))).first()
        assert srv is not None and srv.id is not None
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == srv.id, ServerModel.model_id == model_id))).first()
        assert row is not None
        return {"in": row.cost_in_per_mtok, "cached": row.cost_cached_in_per_mtok,
                "out": row.cost_out_per_mtok}


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303


def _export(client: TestClient) -> dict:
    r = client.get("/admin/api/v1/config?format=json")
    assert r.status_code == 200, r.text
    return r.json()


def _costs(doc: dict) -> dict[tuple[str, str], dict]:
    return {(e["server"], e["model"]): e for e in doc.get("model_costs", [])}


def _import(client: TestClient, doc: dict, *, fmt: str = "json") -> dict:
    if fmt == "yaml":
        r = client.post("/admin/api/v1/config?format=yaml", content=yaml.safe_dump(doc),
                        headers={"content-type": "application/x-yaml"})
    else:
        r = client.post("/admin/api/v1/config?format=json", json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _fleet() -> tuple[str, str, str, str]:
    """Two live servers hosting the same bare id at different prices, one deleted server still
    holding a priced row, and a tombstoned row on a live server.

    Every dead row carries the same model id, which is what makes a version-1 entry reach them.
    Returns `(server_a, server_b, deleted_server, model)`.
    """
    suffix = uuid.uuid4().hex[:8]
    a, b = f"cfgcosta-{suffix}", f"cfgcostb-{suffix}"
    gone = f"cfgcostgone-{suffix}"
    model = f"costmodel-{suffix}"

    async def _go() -> None:
        await _ensure_tables()
        id_a, id_b, id_gone = await _add_server(a), await _add_server(b), await _add_server(gone)
        await _add_model(id_a, model, prices={"in": 0.1, "cached": 0.02, "out": 0.3})
        await _add_model(id_b, model, prices={"in": 0.9, "cached": 0.4, "out": 2.0})
        await _add_model(id_gone, model, prices={"in": 5.0, "out": 9.0})
        await _tombstone_server(gone)
        await _add_model(id_a, f"{model}-deadrow", prices={"in": 7.0}, tombstoned=True)

    asyncio.run(_go())
    return a, b, gone, model


def _drop(servers: list[str]) -> None:
    """Tombstone the seeded servers and delete their model rows, so the shared database keeps its
    shape and this suite's prices never leak into another test's export."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            for name in servers:
                srv = (await session.exec(select(Server).where(Server.name == name))).first()
                if srv is None or srv.id is None:
                    continue
                for row in (await session.exec(
                        select(ServerModel).where(ServerModel.server_id == srv.id))).all():
                    await session.delete(row)
                srv.deleted_at = utcnow()
                session.add(srv)
                await session.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- export
def test_the_export_gives_every_price_its_own_server():
    """One entry per `(server, model)` row: the same id on two boxes exports both numbers, not the
    last one read. That merge is what #253 removes."""
    a, b, gone, model = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            costs = _costs(_export(c))
            assert costs[(a, model)]["cost_in_per_mtok"] == 0.1
            assert costs[(b, model)]["cost_in_per_mtok"] == 0.9, \
                "the twin's price is a different number, and the document must hold both"
            assert costs[(a, model)]["cost_cached_in_per_mtok"] == 0.02
            assert costs[(b, model)]["cost_out_per_mtok"] == 2.0
            assert costs[(a, model)]["server"] == a
            assert costs[(a, model)]["model"] == model, \
                "the bare engine id, not the `server/model` public id — an engine id may hold a `/`"
    finally:
        _drop([a, b, gone])


def test_a_dead_row_is_not_configuration():
    """A tombstoned model row (#88) and a row on a deleted server leave no entry. Either one used to
    be able to win the merge and then bill a live server a price nobody set on it (#229)."""
    a, b, gone, model = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            costs = _costs(_export(c))
            assert not any(e["server"] == gone for e in costs.values()), \
                "a row on a deleted server has nothing to bill"
            assert not any(e["model"].endswith("-deadrow") for e in costs.values()), \
                "a row the engine stopped advertising is not something to restore"
            assert {k for k in costs if k[1] == model} == {(a, model), (b, model)}
    finally:
        _drop([a, b, gone])


def test_an_unpriced_row_exports_no_entry():
    """A row with no prices at all is not written as three nulls — the export carries only prices
    somebody actually set."""
    suffix = uuid.uuid4().hex[:8]
    name = f"cfgcostfree-{suffix}"
    model = f"costmodel-{suffix}"

    async def _go() -> None:
        await _ensure_tables()
        await _add_model(await _add_server(name), model)

    asyncio.run(_go())
    try:
        with TestClient(app) as c:
            _login(c)
            assert (name, model) not in _costs(_export(c))
    finally:
        _drop([name])


def test_the_document_declares_version_2_and_a_round_trip_is_stable():
    """The version field is what tells a reader which shape a file is, so an export must say 2 — and
    entries are ordered by `(server, model)` so replaying the cycle changes nothing, in either format."""
    a, b, gone, model = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            doc = _export(c)
            assert doc["version"] == 2
            assert _import(c, doc)["costs_updated"] >= 1
            assert _costs(_export(c)) == _costs(doc), "export → import → export is the same document"

            entries = doc["model_costs"]
            assert entries == sorted(entries, key=lambda e: (e["server"], e["model"])), \
                "an export is ordered, so a checked-in config document does not churn on re-export"

            as_yaml = {"model_costs": list(_costs(doc).values())}
            assert _import(c, as_yaml, fmt="yaml")["costs_updated"] >= 1
            assert _costs(_export(c)) == _costs(doc), "the YAML leg round-trips too"
            assert asyncio.run(_prices(a, model)) == {"in": 0.1, "cached": 0.02, "out": 0.3}
            assert asyncio.run(_prices(b, model)) == {"in": 0.9, "cached": 0.4, "out": 2.0}
    finally:
        _drop([a, b, gone])


# --------------------------------------------------------------------------- import
def test_an_import_writes_the_row_it_names_and_nobody_else():
    """The bug this ticket exists for: a price for one host used to land on every host of the id. An
    entry naming one box leaves its twin exactly as it was."""
    a, b, gone, model = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {"model_costs": [
                {"server": b, "model": model, "cost_in_per_mtok": 0.5}]})
            assert result["costs_updated"] == 1
            assert asyncio.run(_prices(b, model)) == {"in": 0.5, "cached": 0.4, "out": 2.0}, \
                "one field named, one field written — the rest of the row's price is left alone"
            assert asyncio.run(_prices(a, model)) == {"in": 0.1, "cached": 0.02, "out": 0.3}, \
                "the twin's price is not this entry's to touch"
    finally:
        _drop([a, b, gone])


def test_a_version_1_document_is_still_read_as_fleet_wide():
    """An entry with no server predates #253 and has nothing to attribute its number to, so it means
    "every host of this id". Inventing a server would misstate more than applying it everywhere does.
    What version 1 no longer reaches is the dead rows — the half of the old bug that billed a live
    server from a row nothing routes to."""
    a, b, gone, model = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            legacy = {"version": 1, "model_costs": [
                {"model": model, "cost_in_per_mtok": 0.75}]}
            assert _import(c, legacy)["costs_updated"] == 2

            assert asyncio.run(_prices(a, model))["in"] == 0.75
            assert asyncio.run(_prices(b, model))["in"] == 0.75
            assert asyncio.run(_prices(a, model))["out"] == 0.3, "fields the entry omits survive"

            async def _dead_rows_untouched() -> None:
                async with get_session_factory()() as session:
                    srv = (await session.exec(select(Server).where(Server.name == gone))).first()
                    assert srv is not None and srv.id is not None
                    dead = (await session.exec(select(ServerModel).where(
                        ServerModel.server_id == srv.id,
                        ServerModel.model_id == model))).first()
                    assert dead is not None and dead.cost_in_per_mtok == 5.0, \
                        "a row on a deleted server is not priced by a fleet-wide entry"

            async def _tombstone_untouched() -> None:
                async with get_session_factory()() as session:
                    srv = (await session.exec(select(Server).where(Server.name == a))).first()
                    assert srv is not None and srv.id is not None
                    row = (await session.exec(select(ServerModel).where(
                        ServerModel.server_id == srv.id,
                        ServerModel.model_id == f"{model}-deadrow"))).first()
                    assert row is not None and row.cost_in_per_mtok == 7.0, \
                        "a tombstoned row keeps its old price instead of taking this one"

            asyncio.run(_dead_rows_untouched())
            asyncio.run(_tombstone_untouched())
    finally:
        _drop([a, b, gone])


def test_an_entry_ahead_of_the_fleet_is_skipped_and_said():
    """Import routinely runs before discovery. An unknown server, or a model no engine has advertised
    onto one yet, is skipped and counted — never fatal, never an invented `ServerModel` row — and
    re-importing once the fleet is known is what applies the price."""
    a, _b, gone, model = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            ghost = f"cfgcostghost-{uuid.uuid4().hex[:8]}"
            result = _import(c, {"model_costs": [
                {"server": ghost, "model": model, "cost_in_per_mtok": 0.4},
                {"server": gone, "model": model, "cost_in_per_mtok": 0.4},
                {"server": a, "model": f"never-discovered-{uuid.uuid4().hex[:8]}",
                 "cost_in_per_mtok": 0.4},
            ]})
            assert result["costs_skipped"] == 3
            assert result["costs_updated"] == 0
            assert asyncio.run(_prices(a, model))["in"] == 0.1

            async def _no_ghost() -> None:
                async with get_session_factory()() as session:
                    assert (await session.exec(
                        select(Server).where(Server.name == ghost))).first() is None
                    assert (await session.exec(select(ServerModel).where(
                        ServerModel.model_id.startswith("never-discovered-")))).first() is None, \
                        "an unattachable price must not conjure a model row the engine never advertised"

            asyncio.run(_no_ghost())
            assert _import(c, {"model_costs": [
                {"server": a, "model": model, "cost_in_per_mtok": 0.4}]
            })["costs_updated"] == 1, "the skip was not a rejection"
    finally:
        _drop([a, gone])


def test_a_price_on_a_dead_row_is_refused_as_a_skip_not_a_write():
    """A version-2 entry naming a live server but a tombstoned model is refused: the row still exists,
    so writing it would put a price on a model no engine advertises (#229's 410 rule, expressed as a
    counted skip in a bulk document)."""
    a, _b, gone, model = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {"model_costs": [
                {"server": a, "model": f"{model}-deadrow", "cost_in_per_mtok": 1.0}]})
            assert result["costs_skipped"] == 1
            assert result["costs_updated"] == 0
            assert asyncio.run(_prices(a, f"{model}-deadrow"))["in"] == 7.0
    finally:
        _drop([a, gone])


def test_an_entry_naming_a_server_the_importer_does_not_own_is_skipped():
    """#243's strict-owner rule would have a door around it if this route kept writing prices without
    asking: `POST /config` is admin-only, so an entry naming another account's server is skipped and
    counted, and the owning account's own entry still lands."""
    suffix = uuid.uuid4().hex[:8]
    mine, theirs = f"cfgcostmine-{suffix}", f"cfgcosttheirs-{suffix}"
    model = f"costmodel-{suffix}"

    async def _go() -> None:
        await _ensure_tables()
        foreign = await _add_user(f"cfgcostowner-{suffix}")
        await _add_model(await _add_server(mine), model)
        await _add_model(await _add_server(theirs, owner_id=foreign), model,
                         prices={"in": 5.0, "out": 9.0})

    asyncio.run(_go())
    try:
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {"model_costs": [
                {"server": mine, "model": model, "cost_in_per_mtok": 0.6},
                {"server": theirs, "model": model, "cost_in_per_mtok": 0.6},
            ]})
            assert result["costs_updated"] == 1
            assert result["costs_skipped"] == 1
            assert asyncio.run(_prices(mine, model))["in"] == 0.6
            assert asyncio.run(_prices(theirs, model)) == {"in": 5.0, "cached": None, "out": 9.0}, \
                "the refused entry wrote nothing to the foreign row"
    finally:
        _drop([mine, theirs])


def test_a_version_1_entry_reaches_only_the_importers_own_rows():
    """Fleet-wide means the importer's fleet (#243): a bare-id entry prices every live row *on servers
    this account owns*, and a twin on somebody else's machine keeps its number."""
    suffix = uuid.uuid4().hex[:8]
    mine, theirs = f"cfgcostv1mine-{suffix}", f"cfgcostv1theirs-{suffix}"
    model = f"costmodel-{suffix}"

    async def _go() -> None:
        await _ensure_tables()
        foreign = await _add_user(f"cfgcostv1owner-{suffix}")
        await _add_model(await _add_server(mine), model, prices={"in": 0.2})
        await _add_model(await _add_server(theirs, owner_id=foreign), model, prices={"in": 8.0})

    asyncio.run(_go())
    try:
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {"version": 1, "model_costs": [
                {"model": model, "cost_in_per_mtok": 0.9}]})
            assert result["costs_updated"] == 1
            assert asyncio.run(_prices(mine, model))["in"] == 0.9
            assert asyncio.run(_prices(theirs, model))["in"] == 8.0
    finally:
        _drop([mine, theirs])


def test_an_older_document_without_the_section_changes_nothing():
    """A document with no `model_costs` key must leave every price where it was — the same
    no-op-on-absence rule every other section follows, which is what keeps old exports usable."""
    a, b, gone, model = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            legacy = {k: v for k, v in _export(c).items() if k != "model_costs"}

            assert _import(c, legacy)["costs_updated"] == 0
            assert asyncio.run(_prices(a, model)) == {"in": 0.1, "cached": 0.02, "out": 0.3}
            assert asyncio.run(_prices(b, model)) == {"in": 0.9, "cached": 0.4, "out": 2.0}
    finally:
        _drop([a, b, gone])
