"""#144: a capability declaration is configuration, so the config document must round-trip it.

The overlay (#64) is the operator's own record of facts no engine endpoint can report — a vLLM
box's tool-choice launch flag, an oMLX model that really does embed. Losing those on an
export/import cycle would mean re-declaring the fleet by hand, which is exactly what the bulk
document exists to avoid. Two rules this suite pins:

* **The entry names its server.** A declared tag is about a model *on one box*; the same bare id
  hosted elsewhere is a different deployment with different facts — the same rule per-model prices
  follow since #253 made a price per `(server, model)` too.
* **Only the operator's words are exported.** Discovery's probe owns `embedding` inside a door's
  observation map and re-derives it every fingerprint cycle, so the document must not carry it: an
  import that wrote it would read as a human claim, and the next probe overwrites or withdraws it
  anyway.

Import stays additive and idempotent like every other section: a present scope replaces that scope,
an absent one is left alone, and an entry this instance cannot yet honour — a server it does not
have, a model not discovered onto a server yet — is skipped and counted rather than becoming a
half-imported document or an invented `ServerModel` row.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

import yaml
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from llm_router.capabilities import overlay_json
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


async def _add_server(name: str) -> int:
    async with get_session_factory()() as session:
        srv = Server(owner_id=await _admin_id(), name=name, connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE)
        session.add(srv)
        await session.commit()
        assert srv.id is not None
        return srv.id


async def _add_model(server_id: int, model_id: str, *, overlay: dict | None = None) -> int:
    """A discovered-looking row, optionally already carrying discovery's own probe verdict."""
    async with get_session_factory()() as session:
        row = ServerModel(
            server_id=server_id, model_id=model_id,
            capability_overlay_json="{}" if overlay is None else overlay_json(
                declared=overlay.get("declared", {}), protocols=overlay.get("protocols", {})),
        )
        session.add(row)
        await session.commit()
        assert row.id is not None
        return row.id


async def _overlay_of(server_name: str, model_id: str) -> dict:
    """What the row's overlay actually holds now — the ground truth each assertion reads."""
    async with get_session_factory()() as session:
        srv = (await session.exec(select(Server).where(Server.name == server_name))).first()
        assert srv is not None and srv.id is not None
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == srv.id, ServerModel.model_id == model_id))).first()
        assert row is not None
        return json.loads(row.capability_overlay_json or "{}")


def _row_id(server: str, model_id: str) -> int:
    """The row id `PATCH /admin/api/v1/model-capabilities/{row}` takes."""
    async def _go() -> int:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == server))).first()
            assert srv is not None and srv.id is not None
            row = (await session.exec(select(ServerModel).where(
                ServerModel.server_id == srv.id, ServerModel.model_id == model_id))).first()
            assert row is not None and row.id is not None
            return row.id
    return asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303


def _declare(client: TestClient, row_id: int, body: dict) -> dict:
    r = client.patch(f"/admin/api/v1/model-capabilities/{row_id}", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _export(client: TestClient) -> dict:
    r = client.get("/admin/api/v1/config?format=json")
    assert r.status_code == 200, r.text
    return r.json()


def _caps(doc: dict) -> dict[tuple[str, str], dict]:
    return {(e["server"], e["model"]): e for e in doc.get("model_capabilities", [])}


def _import(client: TestClient, doc: dict, *, fmt: str = "json") -> dict:
    if fmt == "yaml":
        r = client.post("/admin/api/v1/config?format=yaml", content=yaml.safe_dump(doc),
                        headers={"content-type": "application/x-yaml"})
    else:
        r = client.post("/admin/api/v1/config?format=json", json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _fleet() -> tuple[str, str, str, str]:
    """Two servers hosting the same bare id, plus a second model on the first whose overlay holds
    only discovery's probe verdict — #144's per-server case and the probe-owned-key case at once.

    Returns `(server_a, server_b, model_shared, model_only_on_a)`.
    """
    suffix = uuid.uuid4().hex[:8]
    a, b = f"cfgcapa-{suffix}", f"cfgcapb-{suffix}"
    shared, only_a = f"capmodel-{suffix}", f"capother-{suffix}"

    async def _go() -> None:
        await _ensure_tables()
        id_a, id_b = await _add_server(a), await _add_server(b)
        await _add_model(id_a, shared)
        await _add_model(id_b, shared)
        await _add_model(id_a, only_a, overlay={"protocols": {"anthropic": {"embedding": False}}})

    asyncio.run(_go())
    return a, b, shared, only_a


def _drop(servers: list[str]) -> None:
    """Tombstone the seeded servers and delete their model rows.

    A server row cannot be hard-deleted here (other tables hold foreign keys to it), but a
    tombstone is enough: the whole-fleet export selects live servers only, so the shared test
    database keeps its shape and another test's declarations never leak into this one's export.
    """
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
def test_the_export_carries_the_operators_words_and_nobody_elses():
    """Declared tags and the operator's own door words are exported per (server, model); a row whose
    overlay holds only discovery's probe key is not exported at all."""
    a, b, shared, only_a = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            _declare(c, _row_id(a, shared),
                     {"declared": {"tools": True, "structured_output": False},
                      "protocols": {"anthropic": {"tools": False}}})

            caps = _caps(_export(c))
            entry = caps[(a, shared)]
            assert entry["declared"] == {"tools": True, "structured_output": False}
            assert entry["protocols"] == {"anthropic": {"tools": False}}
            assert (b, shared) not in caps, "nothing is declared about the twin's box"
            assert (a, only_a) not in caps, \
                "a row holding only discovery's `embedding` verdict exports nothing — that is re-derived"
            assert not any("embedding" in (e.get("protocols") or {}) for e in caps.values()), \
                "no probe-owned key reaches a door map in the document, whatever fleet it was taken from"
    finally:
        _drop([a, b])


def test_a_round_trip_is_idempotent_in_json_and_yaml():
    """Importing an export changes nothing about the overlay, in either format, so a config cycle can
    be replayed as often as an operator likes."""
    a, b, shared, _only_a = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            _declare(c, _row_id(a, shared),
                     {"declared": {"vision": True}, "protocols": {"openai": {"reasoning": True}}})

            doc = _export(c)
            assert _import(c, doc)["capabilities_updated"] >= 1
            assert _caps(_export(c)) == _caps(doc), "export → import → export is the same document"

            as_yaml = {"model_capabilities": list(_caps(doc).values())}
            assert _import(c, dict(as_yaml), fmt="yaml")["capabilities_updated"] >= 1
            assert _caps(_export(c)) == _caps(doc), "the YAML leg round-trips too"
            assert asyncio.run(_overlay_of(a, shared)) == {
                "declared": {"vision": True}, "protocols": {"openai": {"reasoning": True}}}
    finally:
        _drop([a, b])


# --------------------------------------------------------------------------- import
def test_an_import_writes_the_server_it_names_and_nobody_else():
    """The same bare id on two boxes: an entry naming one leaves the other exactly as it was."""
    a, b, shared, _only_a = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            _declare(c, _row_id(b, shared), {"declared": {"embedding": True}})

            result = _import(c, {"model_capabilities": [
                {"server": a, "model": shared, "declared": {"tools": True}}]})
            assert result["capabilities_updated"] == 1
            assert asyncio.run(_overlay_of(a, shared)) == {"declared": {"tools": True}}
            assert asyncio.run(_overlay_of(b, shared)) == {"declared": {"embedding": True}}, \
                "the twin's declaration is not this entry's to touch"
    finally:
        _drop([a, b])


def test_a_present_scope_replaces_and_an_absent_one_is_left_alone():
    """The same contract as `PATCH /model-capabilities/{row}`: a present scope replaces it — `{}`
    clears it — and an entry that omits a scope does not erase what the operator already wrote."""
    a, _b, shared, _only_a = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            _declare(c, _row_id(a, shared), {"declared": {"tools": True, "vision": False},
                                             "protocols": {"anthropic": {"tools": False}}})

            _import(c, {"model_capabilities": [{"server": a, "model": shared,
                                               "declared": {"reasoning": True}}]})
            assert asyncio.run(_overlay_of(a, shared)) == {
                "declared": {"reasoning": True}, "protocols": {"anthropic": {"tools": False}}}, \
                "declared replaced, the door's own word untouched"

            _import(c, {"model_capabilities": [{"server": a, "model": shared, "declared": {}}]})
            assert asyncio.run(_overlay_of(a, shared)) == {"protocols": {"anthropic": {"tools": False}}}, \
                "an empty scope clears back to 'inherit the engine's answer'"
    finally:
        _drop([a])


def test_an_entry_ahead_of_the_fleet_is_skipped_and_said():
    """Import routinely runs before discovery. An unknown server, or a model not yet discovered onto
    one, is skipped and counted — never fatal, never an invented `ServerModel` row — and re-importing
    once the fleet is known is what applies it."""
    a, _b, shared, _only_a = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            ghost = f"cfgcapghost-{uuid.uuid4().hex[:8]}"
            result = _import(c, {"model_capabilities": [
                {"server": ghost, "model": shared, "declared": {"tools": True}},
                {"server": a, "model": f"never-discovered-{uuid.uuid4().hex[:8]}",
                 "declared": {"tools": True}},
            ]})
            assert result["capabilities_skipped"] == 2
            assert result["capabilities_updated"] == 0
            assert asyncio.run(_overlay_of(a, shared)) == {}

            async def _no_ghost() -> None:
                async with get_session_factory()() as session:
                    assert (await session.exec(
                        select(Server).where(Server.name == ghost))).first() is None

            asyncio.run(_no_ghost())
            assert _import(c, {"model_capabilities": [
                {"server": a, "model": shared, "declared": {"tools": True}}]
            })["capabilities_updated"] == 1, "the skip was not a rejection"
    finally:
        _drop([a])


def test_a_value_outside_the_vocabulary_leaves_the_row_alone():
    """A typo is skipped and counted rather than stored, and it costs the operator nothing: the row
    keeps the facts it already had instead of being half-written from the unreadable entry."""
    a, _b, shared, _only_a = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            _declare(c, _row_id(a, shared), {"declared": {"tools": True}})

            typo = _import(c, {"model_capabilities": [
                {"server": a, "model": shared, "declared": {"structured_ouput": True}}]})
            assert typo["capabilities_skipped"] == 1
            assert asyncio.run(_overlay_of(a, shared)) == {"declared": {"tools": True}}

            not_boolean = _import(c, {"model_capabilities": [
                {"server": a, "model": shared, "declared": {"tools": "yes"}}]})
            assert not_boolean["capabilities_skipped"] == 1
            assert asyncio.run(_overlay_of(a, shared)) == {"declared": {"tools": True}}, \
                "a truthy string must never read as a declared true"
    finally:
        _drop([a])


def test_an_older_document_without_the_section_changes_nothing():
    """A document written before #144 has no `model_capabilities` key: replaying it must leave every
    overlay where it was, which is what keeps old exports usable after this section exists."""
    a, _b, shared, only_a = _fleet()
    try:
        with TestClient(app) as c:
            _login(c)
            _declare(c, _row_id(a, shared), {"declared": {"tools": False}})
            legacy = {k: v for k, v in _export(c).items() if k != "model_capabilities"}

            assert _import(c, legacy)["capabilities_updated"] == 0
            assert asyncio.run(_overlay_of(a, shared)) == {"declared": {"tools": False}}
            assert asyncio.run(_overlay_of(a, only_a)) == {
                "protocols": {"anthropic": {"embedding": False}}}, \
                "discovery's verdict survives a replay of an older document"
    finally:
        _drop([a])
