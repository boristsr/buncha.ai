"""#64: the capability overlay — declared tags beside the engine-reported floor.

Two columns describe what a model on a server can do, and they must stay separable:

* ``capabilities_json`` (#85) is the **floor** — what the engine's own endpoint reported, rewritten
  by every discovery pass that learns something;
* ``capability_overlay_json`` (#64) is the **overlay** — what no endpoint can report: the
  operator's ``declared`` tags (authoritative) and ``protocols`` observations keyed by the #192
  protocol names.

Pinned here:

* precedence — declared > door > floor, and an absent key is **unknown**, never a fabricated
  ``false`` (#64 comment 5206: an explicit ``false`` excludes a candidate, an absent key only
  ranks it last — a strict "must declare" rule would 404 every oMLX model);
* discovery rewrites the floor, and writes only the probe-owned key of the overlay's door scope: a
  declared tag survives a health cycle that changes the engine's answer — the params (#150) and
  cost-column (#162) precedent — and so do the operator's own words about a door;
* the REST write path replaces one scope at a time: a present key replaces it, ``{}`` clears it
  back to "inherit the floor", an omitted or null key leaves it alone;
* unknown flags, non-bool values and protocols the router cannot speak are a 400 rather than a
  quietly dropped fact — a typo'd flag would store a fact nobody can read back;
* owner-or-admin visibility, mirroring the servers and model-params surfaces;
* ``structured_output`` joins the vocabulary, and the spellings an engine would use map onto that
  one key — no bundled adapter reports it today, so it is normally the overlay's word.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid

import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from llm_router.capabilities import (
    CAP_KEYS,
    CapabilitiesError,
    overlay_json,
    parse_flags,
    parse_overlay,
    stored_capabilities,
    validate_flags,
    validate_protocol_map,
)
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ConnectMode,
    RouteVerdict,
    Server,
    ServerEdit,
    ServerModel,
    ShareScope,
    User,
)
from llm_router.names import public_id
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.engines import normalize_capabilities
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


# --------------------------------------------------------------------------- helpers


def _login(client: TestClient) -> None:
    client.get("/login")
    client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )


def _admin_id() -> int:
    async def _go() -> int:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _seed_server(name: str, owner_id: int, *, share_scope: ShareScope = ShareScope.owner,
                 engine_url: str = DEAD_ENGINE) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=engine_url, share_scope=share_scope)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str, reported: dict[str, bool] | None = None,
                overlay: dict | None = None) -> int:
    """A row whose floor and overlay are both already written — the state a live row reaches once
    an operator has declared something."""
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = ServerModel(
                server_id=server_id, model_id=model_id,
                capabilities_json=json.dumps(reported or {}),
                capability_overlay_json=json.dumps(overlay or {}),
            )
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return row.id

    return asyncio.run(_go())


def _row(row_id: int) -> tuple[str, str]:
    async def _go() -> tuple[str, str]:
        async with get_session_factory()() as s:
            row = await s.get(ServerModel, row_id)
            assert row is not None
            return row.capabilities_json, row.capability_overlay_json

    return asyncio.run(_go())


def _view(row_id: int, protocol: str | None) -> dict[str, bool]:
    """The merged capability map the router would act on for this row on ``protocol``."""
    async def _go() -> dict[str, bool]:
        async with get_session_factory()() as s:
            return stored_capabilities(await s.get(ServerModel, row_id), protocol)

    return asyncio.run(_go())


def _server_name(server_id: int) -> str:
    async def _go() -> str:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            assert srv is not None
            return srv.name

    return asyncio.run(_go())


def _cleanup(server_ids: list[int]) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            for sid in server_ids:
                for row in (await s.exec(
                    select(ServerModel).where(ServerModel.server_id == sid)
                )).all():
                    await s.delete(row)
                # #273: an overlay written on somebody else's row now leaves an edit row behind, and
                # it references the server, so the trail goes before the server does.
                for edit in (await s.exec(
                    select(ServerEdit).where(ServerEdit.server_id == sid)
                )).all():
                    await s.delete(edit)
                # #332: the route battery writes a verdict row per route on a fingerprint cycle, and the
                # FK has no cascade (§9's convention, so a hard delete is refused rather than orphaning
                # rows). Production never hard-deletes a server — `admin/cascade.py` clears these on the
                # tombstone — but a test that removes the row has to clear them the same way.
                for verdict in (await s.exec(
                    select(RouteVerdict).where(RouteVerdict.server_id == sid)
                )).all():
                    await s.delete(verdict)
                srv = await s.get(Server, sid)
                if srv:
                    await s.delete(srv)
            await s.commit()

    return asyncio.run(_go())


def _drop_user(user_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            user = await s.get(User, user_id)
            if user:
                await s.delete(user)
            await s.commit()

    return asyncio.run(_go())


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


async def _start(engine_app: FastAPI, port: int):
    config = uvicorn.Config(engine_app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"engine on port {port} failed to start")


async def _stop(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


# --------------------------------------------------------------------------- the overlay contract


def test_an_upgraded_row_or_a_corrupt_blob_reads_as_no_overlay():
    """A row written before #64 keeps answering exactly as it did before: inherit the floor."""
    for raw in (None, "", "{}", "not json", '["tools"]', '{"declared": 7}'):
        assert parse_overlay(raw).is_empty(), raw
    # A non-bool value is dropped rather than coerced, and a door the router cannot speak is
    # ignored: an observation only exists for a protocol in #192's vocabulary.
    parsed = parse_overlay('{"declared": {"tools": "yes", "vision": true},'
                           ' "protocols": {"anthropic": {"tools": true}, "grpc": {"tools": true}}}')
    assert parsed.declared == {"vision": True}
    assert parsed.protocols == {"anthropic": {"tools": True}}


def test_overlay_serialization_is_stable_so_a_row_does_not_churn():
    once = overlay_json({"vision": True, "tools": False}, {"anthropic": {"tools": True}})
    assert once == overlay_json({"tools": False, "vision": True}, {"anthropic": {"tools": True}})
    assert json.loads(once) == {
        "declared": {"tools": False, "vision": True},
        "protocols": {"anthropic": {"tools": True}},
    }
    assert overlay_json({}, {}) == "{}"  # an empty overlay is stored as "{}", not two empty scopes


def test_precedence_is_declared_then_door_then_floor():
    admin = _admin_id()
    sid = _seed_server(f"prec-{uuid.uuid4().hex[:8]}", admin)
    row = _seed_model(sid, "m", {"tools": True, "vision": False},
                      {"protocols": {"anthropic": {"tools": False, "reasoning": True}},
                       "declared": {"vision": True}})
    try:
        # The door-independent view (what the catalog answers): the floor plus the operator's word.
        assert _view(row, None) == {"tools": True, "vision": True}
        # The OpenAI door has no observation: floor + declared.
        assert _view(row, "openai") == {"tools": True, "vision": True}
        # On the Anthropic door the door's own observation outranks the engine's general answer,
        # and the operator's word outranks both.
        assert _view(row, "anthropic") == {"tools": False, "vision": True, "reasoning": True}
        # Nobody mentioned these, so they are absent — "unknown", not a fabricated False.
        assert "embedding" not in _view(row, "anthropic")
        assert "structured_output" not in _view(row, "anthropic")
        # A corrupt floor blob reads as "nothing known" rather than raising on the routing path.
        assert parse_flags("{bad") == {}
        assert parse_flags({"tools": "true"}) == {}
    finally:
        _cleanup([sid])


def test_structured_output_is_in_the_vocabulary_and_maps_from_the_spellings_engines_use():
    """No bundled adapter reports structured output today, so an absent key has to mean "unknown" —
    the eligibility policy ranks such a candidate last rather than excluding it. The fold is here so
    an engine that does publish the fact lands on the shared key instead of being dropped."""
    assert "structured_output" in CAP_KEYS
    assert normalize_capabilities(["completion", "structured_output"]) == {"structured_output": True}
    assert normalize_capabilities({"supports_structured_output": True}) == {"structured_output": True}
    # A reported False is preserved, not folded into "unknown".
    assert normalize_capabilities({"json_schema": False}) == {"structured_output": False}


# --------------------------------------------------------------------------- validation

class _raises:
    """Context manager asserting the message rather than only the exception type."""

    def __init__(self, exc: type[Exception], needle: str) -> None:
        self.exc = exc
        self.needle = needle

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind, value, tb) -> bool:
        assert kind is self.exc, f"expected {self.exc.__name__}, got {kind}"
        assert self.needle in str(value), str(value)
        return True




def test_a_typo_is_refused_rather_than_stored_as_a_fact_nobody_can_read():
    assert validate_flags({"tools": True}, field="declared") == {"tools": True}
    with _raises(CapabilitiesError, "unknown capability"):
        validate_flags({"structured_ouput": True}, field="declared")
    with _raises(CapabilitiesError, "must be true or false"):
        validate_flags({"tools": "true"}, field="declared")
    assert validate_protocol_map({"anthropic": {"tools": True}}, field="protocols") == \
        {"anthropic": {"tools": True}}
    with _raises(CapabilitiesError, "unknown protocol"):
        validate_protocol_map({"mastodon": {"tools": True}}, field="protocols")


# --------------------------------------------------------------------------- REST surface


def test_the_layers_are_reported_apart_so_a_reader_knows_who_said_what():
    admin = _admin_id()
    sid = _seed_server(f"list-{uuid.uuid4().hex[:8]}", admin)
    row = _seed_model(sid, "chat", {"tools": True},
                      {"declared": {"structured_output": True},
                       "protocols": {"anthropic": {"tools": False}}})
    try:
        with TestClient(app) as c:
            _login(c)
            entry = next(e for e in c.get("/admin/api/v1/model-capabilities").json()
                         if e["id"] == row)
            assert entry["reported"] == {"tools": True}
            assert entry["declared"] == {"structured_output": True}
            assert entry["protocols"] == {"anthropic": {"tools": False}}
            assert entry["server"] == _server_name(sid) and entry["model"] == "chat"
            fields = c.get("/admin/api/v1/model-capabilities/fields").json()
            assert [f["key"] for f in fields] == list(CAP_KEYS)
            assert all(f["label"] and f["hint"] for f in fields)
    finally:
        _cleanup([sid])


def test_a_write_replaces_one_scope_and_leaves_the_other():
    admin = _admin_id()
    sid = _seed_server(f"patch-{uuid.uuid4().hex[:8]}", admin)
    row = _seed_model(sid, "chat", {"tools": True},
                      {"declared": {"tools": False}, "protocols": {"anthropic": {"vision": True}}})
    try:
        with TestClient(app) as c:
            _login(c)
            url = f"/admin/api/v1/model-capabilities/{row}"
            # The other scope is untouched: a declared `false` keeps excluding on that door.
            out = c.patch(url, json={"protocols": {"openai": {"embedding": True}}}).json()
            assert out["declared"] == {"tools": False}
            assert out["protocols"] == {"openai": {"embedding": True}}, \
                "replacing the protocols scope drops the other door's observation"
            # `{}` clears a scope back to "inherit the engine's answer".
            out = c.patch(url, json={"declared": {}, "protocols": {}}).json()
            assert out["declared"] == {} and out["protocols"] == {}
            assert json.loads(_row(row)[1]) == {}
            # A value replaces the scope, stored in vocabulary order so the bytes stay stable.
            out = c.patch(url, json={"declared": {"vision": True, "tools": True}}).json()
            assert out["declared"] == {"tools": True, "vision": True}
            assert list(json.loads(_row(row)[1])["declared"]) == ["tools", "vision"]
            # null means "I did not touch this scope" (the servers surface's partial semantics).
            assert c.patch(url, json={"declared": None}).json()["declared"] == \
                {"tools": True, "vision": True}
            assert c.patch(url, json={}).json()["declared"] == {"tools": True, "vision": True}
            # The floor is never written by this endpoint.
            assert json.loads(_row(row)[0]) == {"tools": True}
    finally:
        _cleanup([sid])


def test_a_refused_write_stores_nothing_at_all():
    admin = _admin_id()
    sid = _seed_server(f"bad-{uuid.uuid4().hex[:8]}", admin)
    row = _seed_model(sid, "chat", {"tools": True}, {"declared": {"vision": True}})
    try:
        with TestClient(app) as c:
            _login(c)
            url = f"/admin/api/v1/model-capabilities/{row}"
            for body in ({"declared": {"toolz": True}}, {"declared": {"tools": "yes"}},
                         {"declared": {"tools": None}}, {"declared": {"tools": 1}},
                         {"protocols": {"anthropic": {"tools": 1}}},
                         {"protocols": {"anthropic": "true"}},
                         {"protocols": {"mastodon": {"tools": True}}}):
                assert c.patch(url, json=body).status_code == 400, body
            # A scope that is not an object at all is a schema error, not a rule error: the admin
            # API's convention is 422 for a malformed body and 400 for a rejected capability fact.
            for body in ({"declared": [1, 2]}, {"protocols": "anthropic"}):
                assert c.patch(url, json=body).status_code == 422, body
            assert json.loads(_row(row)[1]) == {"declared": {"vision": True}}, \
                "a rejected request must leave the stored overlay exactly as it was"
            assert c.patch(url, json={"declared": dict.fromkeys(CAP_KEYS, True)}).status_code == 200
    finally:
        _cleanup([sid])


def test_a_non_owner_cannot_edit_a_model_row_they_may_not_see():
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    owner_name = f"cap-owner-{tag}"
    owner_pass = f"{owner_name}-pw-1234"

    async def _seed() -> tuple[int, int, int, int]:
        async with get_session_factory()() as s:
            owner = User(username=owner_name, password_hash=hash_password(owner_pass), is_admin=False)
            s.add(owner)
            await s.commit()
            await s.refresh(owner)
            mine = Server(owner_id=admin, name=f"mine-{tag}", connect_mode=ConnectMode.direct,
                          engine_url=DEAD_ENGINE)
            theirs = Server(owner_id=owner.id, name=f"theirs-{tag}", connect_mode=ConnectMode.direct,
                            engine_url=DEAD_ENGINE, share_scope=ShareScope.all)
            s.add(mine)
            s.add(theirs)
            await s.commit()
            await s.refresh(mine)
            await s.refresh(theirs)
            mine_row = ServerModel(server_id=mine.id, model_id="a", capabilities_json='{"tools": true}')
            their_row = ServerModel(server_id=theirs.id, model_id="b", capabilities_json='{"tools": true}')
            s.add(mine_row)
            s.add(their_row)
            await s.commit()
            await s.refresh(mine_row)
            await s.refresh(their_row)
            return owner.id, mine.id, theirs.id, their_row.id

    owner_id, mine_sid, their_sid, their_row = asyncio.run(_seed())
    async def _mine_row() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(ServerModel).where(ServerModel.server_id == mine_sid))).first()
            assert row is not None and row.id is not None
            return row.id

    mine_row = asyncio.run(_mine_row())
    try:
        # The owner edits their own row; a shared-but-not-owned row answers 404, not 403.
        with TestClient(app) as c:
            c.get("/login")
            c.post("/login", data={"username": owner_name, "password": owner_pass,
                                   "csrf_token": c.cookies.get("lr_csrf")}, follow_redirects=False)
            ids = [e["id"] for e in c.get("/admin/api/v1/model-capabilities").json()]
            assert ids == [their_row], "a viewer sees only their own servers' rows"
            assert c.patch(f"/admin/api/v1/model-capabilities/{their_row}",
                           json={"declared": {"embedding": True}}).status_code == 200
            assert c.patch(f"/admin/api/v1/model-capabilities/{mine_row}",
                           json={"declared": {"embedding": True}}).status_code == 404
            assert c.get("/admin/api/v1/model-capabilities/fields").status_code == 200
        # An admin edits every server's row.
        with TestClient(app) as c:
            _login(c)
            assert c.patch(f"/admin/api/v1/model-capabilities/{their_row}",
                           json={"protocols": {"anthropic": {"tools": False}}}).status_code == 200
    finally:
        _cleanup([mine_sid, their_sid])
        _drop_user(owner_id)


# --------------------------------------------------------------------------- discovery + catalog


def _lm_engine(state: dict) -> FastAPI:
    """A minimal LM Studio-shaped engine whose answers can change between two discovery passes."""
    engine = FastAPI()

    @engine.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "my-model", "object": "model", "owned_by": "organization_owner"},
        ]}

    @engine.get("/api/v0/models")
    async def native():
        return {"object": "list", "version": "0.4.0", "data": [
            {"id": "my-model", "type": "llm", "max_context_length": state["ctx"],
             "capabilities": state["caps"], "state": "loaded"},
        ]}

    return engine


def test_discovery_rewrites_the_floor_and_never_the_overlay():
    """The column this ticket adds must survive the cycle that rewrites the engine's answer."""
    # LM Studio's native `capabilities` is a per-model map; `tool_use` folds onto `tools`.
    state = {"ctx": 8192, "caps": {"tool_use": True}}
    declared = {"declared": {"structured_output": True}, "protocols": {"anthropic": {"tools": False}}}

    # The port is chosen before the row exists: a direct server points at it from the moment
    # discovery first probes it.
    port = _free_port()
    sid = _seed_server(f"disc-{uuid.uuid4().hex[:8]}", _admin_id(),
                       engine_url=f"http://127.0.0.1:{port}")

    async def _go() -> None:
        server, task = await _start(_lm_engine(state), port)
        try:
            assert await discover_server(sid)

            async def _read() -> tuple[int, str, str]:
                async with get_session_factory()() as s:
                    row = (await s.exec(
                        select(ServerModel).where(ServerModel.server_id == sid)
                    )).first()
                    assert row is not None and row.id is not None
                    return row.id, row.capabilities_json, row.capability_overlay_json

            row_id, floor, overlay = await _read()
            assert json.loads(floor) == {"tools": True}
            # The first pass is a fingerprint cycle, and this mock mounts no embeddings route — the
            # probe records that negative, which is all it is allowed to record (#64).
            assert json.loads(overlay) == {"protocols": {"openai": {"embedding": False}}}

            async with get_session_factory()() as s:
                row = await s.get(ServerModel, row_id)
                assert row is not None
                row.capability_overlay_json = json.dumps(declared)
                s.add(row)
                await s.commit()

            # The engine changes its answer (bigger window, now reports structured output as false)
            # and discovery runs again — a forced re-probe, the most aggressive cycle there is.
            state["ctx"] = 16384
            state["caps"] = {"tool_use": True, "structured_output": False}
            assert await discover_server(sid, force_reprobe=True)

            row_id, floor, overlay = await _read()
            assert json.loads(floor) == {"tools": True, "structured_output": False}
            # The declared scope and the operator's own door word survive the most aggressive cycle
            # there is; the only thing discovery rewrites is the key its probe owns.
            assert json.loads(overlay) == {
                "declared": declared["declared"],
                "protocols": {"anthropic": {"tools": False}, "openai": {"embedding": False}},
            }
            async with get_session_factory()() as s:
                row = await s.get(ServerModel, row_id)
                assert row is not None and row.context_length == 16384
                # The operator's word still outranks the engine's fresh `false`.
                assert stored_capabilities(row)["structured_output"] is True
        finally:
            await _stop((server, task))

    asyncio.run(_go())
    _cleanup([sid])


def test_the_catalog_reports_the_declared_layer_next_to_an_empty_floor():
    """The live-fleet case this column exists for: oMLX reports nothing, so the operator's word is
    the only thing that says an embedding model embeds."""
    admin = _admin_id()
    sid = _seed_server(f"cat-{uuid.uuid4().hex[:8]}", admin)
    _seed_model(sid, "embed-model", {}, {"declared": {"embedding": True}})
    try:
        with TestClient(app) as c:
            _login(c)
            entry = next(e for e in c.get("/admin/api/v1/model-catalog").json()
                         if e["public_id"] == public_id(_server_name(sid), "embed-model"))
            assert entry["capabilities"] == {}
            assert entry["declared_capabilities"] == {"embedding": True}
    finally:
        _cleanup([sid])
