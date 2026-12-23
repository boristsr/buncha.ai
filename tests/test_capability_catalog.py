"""#64 commit 6: finding a model by what it can do — the catalog search, the MCP tool, the badges.

Step 4's operator-facing half. The proxy already says what a listed model can do (#64 commit 5); this
is the surface an operator or an agent uses to *look for* one, and it has to keep the sources of a
capability apart, because they mean different things:

* `capabilities` — what the engine reported (#85). oMLX publishes nothing, so this is often `{}`.
* `declared_capabilities` — the operator's word (`PATCH /admin/api/v1/model-capabilities/{row}`), the
  only way a fact no endpoint can report becomes knowable: tool-calling on a vLLM box is a launch
  flag, and an embedding model on a silent engine is findable only because somebody declared it.
* `protocol_capabilities` — what one wire was observed to do. Door-scoped by nature: the Messages API
  has no embeddings endpoint, so that door answers `embedding: false` for every model however the
  engine's floor claims.
* `effective_capabilities` — the map routing acts on: declared > that door's observation > floor.

`capabilities=` matches that last map and requires a **strict** `true`. Deliberately stricter than
routing, which reads an absent key as unknown and still tries that candidate last (comment 5206's
decision 2): a search that returned every silent engine would answer "which models say they can
embed" with "all of them". `protocol=` additionally restricts to servers speaking that door, exactly
as #192's candidacy does, so an agent hunting for a Messages-door model is never pointed at an
OpenAI-only engine.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import httpx
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from buncha_ai.auth.tokens import hash_token
from buncha_ai.capabilities import overlay_json
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    AdminApiToken,
    ConnectMode,
    ModelStatus,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
)
from buncha_ai.security import hash_password
from buncha_ai_mcp.client import RouterClient
from buncha_ai_mcp.server import build_server

DEAD_ENGINE = "http://127.0.0.1:59993"


# --------------------------------------------------------------------------- seeding
async def _ensure_tables() -> None:
    async with get_engine().begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _seed() -> dict:
    """One admin who owns two servers, and five rows chosen so every layer is visible at once.

    Seeded directly rather than discovered: what is being pinned is what the catalog reports and
    filters from the three capability layers, and a live engine would rewrite the floor on its own.
    The overlay values are the shapes the real surfaces write — the admin PATCH for `declared`, and
    commit 4's probe for a door observation, which is why `doorway` carries the Messages door's
    `embedding: false` exactly as the live fleet's rows do.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    owner_name, owner_pass = f"cap-owner-{suffix}", "cappass123"
    async with get_session_factory()() as session:
        owner = User(username=owner_name, password_hash=hash_password(owner_pass), is_admin=True)
        session.add(owner)
        await session.commit()
        await session.refresh(owner)

        dual = Server(
            owner_id=owner.id, name=f"capdual-{suffix}", connect_mode=ConnectMode.direct,
            engine_url=DEAD_ENGINE, share_scope=ShareScope.owner, enabled=True,
            status=ServerStatus.online, protocols_json=json.dumps(["openai", "anthropic"]),
        )
        floor_only = Server(
            owner_id=owner.id, name=f"capopen-{suffix}", connect_mode=ConnectMode.direct,
            engine_url=DEAD_ENGINE, share_scope=ShareScope.owner, enabled=True,
            status=ServerStatus.online, protocols_json=json.dumps([]),
        )
        session.add(dual)
        session.add(floor_only)
        await session.commit()
        await session.refresh(dual)
        await session.refresh(floor_only)

        rows = [
            # The engine says it can do tools; nothing else is known.
            (dual.id, f"able-{suffix}", {"tools": True}, None),
            # The engine says tools, the operator says no: the declared false is what excludes it.
            (dual.id, f"denier-{suffix}", {"tools": True}, {"declared": {"tools": False}}),
            # Embeds on the OpenAI wire; the Messages door was shown not to (commit 4's probe shape).
            (dual.id, f"doorway-{suffix}", {"embedding": True},
             {"protocols": {"anthropic": {"embedding": False}}}),
            # A floor `false`: the engine answered "no", which is not the same as its saying nothing.
            (dual.id, f"negative-{suffix}", {"vision": False}, None),
            # A silent engine whose owner declared the tag — the only way this row is findable.
            (floor_only.id, f"silent-{suffix}", {}, {"declared": {"embedding": True}}),
        ]
        for server_id, model_id, floor, overlay in rows:
            session.add(ServerModel(
                server_id=server_id, model_id=model_id, status=ModelStatus.ready,
                capabilities_json=json.dumps(floor),
                capability_overlay_json="{}" if overlay is None else overlay_json(
                    declared=overlay.get("declared", {}), protocols=overlay.get("protocols", {})),
            ))
        await session.commit()
    return {
        "owner_name": owner_name,
        "owner_pass": owner_pass,
        "owner_id": owner.id,
        "dual": dual.name,
        "floor_only": floor_only.name,
        "able": f"able-{suffix}",
        "denier": f"denier-{suffix}",
        "doorway": f"doorway-{suffix}",
        "negative": f"negative-{suffix}",
        "silent": f"silent-{suffix}",
    }


def _pid(server: str, model: str) -> str:
    return f"{server}/{model}"


def _login(client: TestClient, username: str, password: str) -> None:
    """Log the seeded owner into the web session, which the admin API also accepts."""
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": username, "password": password,
                                    "csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303


def _catalog(client: TestClient, query: str = "") -> list[dict]:
    r = client.get(f"/admin/api/v1/model-catalog{query}")
    assert r.status_code == 200, r.text
    return r.json()


def _ids(rows: list[dict]) -> set[str]:
    return {row["public_id"] for row in rows}


# --------------------------------------------------------------------------- what a row reports
def test_the_catalog_reports_who_said_what():
    """Four fields, four sources: the engine's floor, the operator's word, one door's observation, and
    the map routing would act on. `protocol` is None when no door was asked for."""
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])
        by_id = {row["public_id"]: row for row in _catalog(c)}

        able = by_id[_pid(seed["dual"], seed["able"])]
        assert able["capabilities"] == {"tools": True}
        assert able["declared_capabilities"] == {}
        assert able["protocol_capabilities"] == {}
        assert able["effective_capabilities"] == {"tools": True}
        assert able["protocol"] is None

        denier = by_id[_pid(seed["dual"], seed["denier"])]
        assert denier["capabilities"] == {"tools": True}, "the engine's answer is still reported"
        assert denier["declared_capabilities"] == {"tools": False}
        assert denier["effective_capabilities"] == {"tools": False}, "declared outranks the floor"

        doorway = by_id[_pid(seed["dual"], seed["doorway"])]
        assert doorway["protocol_capabilities"] == {"anthropic": {"embedding": False}}
        assert doorway["effective_capabilities"] == {"embedding": True}, \
            "a door observation says something about one wire, so it is not applied unasked"

        silent = by_id[_pid(seed["floor_only"], seed["silent"])]
        assert silent["capabilities"] == {}, "an engine that publishes nothing stays empty"
        assert silent["declared_capabilities"] == {"embedding": True}
        assert silent["effective_capabilities"] == {"embedding": True}

        negative = by_id[_pid(seed["dual"], seed["negative"])]
        assert negative["capabilities"] == {"vision": False}, "an engine's `no` is reported as such"


def test_the_catalog_searches_the_map_routing_would_use():
    """`capabilities=` keeps a row only when its view says `true` — the engine's floor, or a declared
    tag on an engine that said nothing — and never a row whose capability someone ruled out."""
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])

        tools = _ids(_catalog(c, "?capabilities=tools"))
        assert tools == {_pid(seed["dual"], seed["able"])}, \
            "the denier's declared false is not true, so it is not findable"

        embedding = _ids(_catalog(c, "?capabilities=embedding"))
        assert embedding == {_pid(seed["dual"], seed["doorway"]),
                             _pid(seed["floor_only"], seed["silent"])}, \
            "a declared tag makes an engine that published nothing findable — the reason to declare"

        assert _ids(_catalog(c, "?capabilities=tools,embedding")) == set(), \
            "a row must satisfy every listed capability, not any one of them"

        assert _ids(_catalog(c, "?capabilities=vision")) == set(), \
            "the floor's `vision: false` reads as a denial, not as a claim"


def test_the_catalog_speaks_one_door_at_a_time():
    """`protocol=` evaluates the door's own view *and* restricts to servers that speak it, so a search
    cannot offer a model its caller could not reach on that wire (#192 Seam B)."""
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])

        anthropic = _ids(_catalog(c, "?protocol=anthropic"))
        assert anthropic == {_pid(seed["dual"], m) for m in
                             (seed["able"], seed["denier"], seed["doorway"], seed["negative"])}, \
            "the OpenAI-only server is invisible on that door, exactly as it is in routing"

        assert _ids(_catalog(c, "?capabilities=embedding&protocol=anthropic")) == set(), \
            "the Messages door cannot embed whatever the engine claims, and the other server is not on it"

        embeddings_here = _ids(_catalog(c, "?capabilities=embedding&protocol=openai"))
        assert embeddings_here == {_pid(seed["dual"], seed["doorway"]),
                                   _pid(seed["floor_only"], seed["silent"])}, \
            "on a door with no such observation both rows still answer true"

        row = next(r for r in _catalog(c, "?protocol=anthropic")
                   if r["public_id"] == _pid(seed["dual"], seed["doorway"]))
        assert row["protocol"] == "anthropic", "the row says which door its view was computed for"
        assert row["effective_capabilities"] == {"embedding": False}


def test_a_search_that_cannot_match_is_said_so_rather_than_returning_nothing():
    """A flag or a door outside the vocabulary is refused. An empty list would read as a truthful "no
    model here does that" when it really means the caller's spelling matched nothing at all."""
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])

        bad = c.get("/admin/api/v1/model-catalog?capabilities=tool_calling")
        assert bad.status_code == 400
        assert "tool_calling" in bad.json()["detail"] and "structured_output" in bad.json()["detail"]

        bad_door = c.get("/admin/api/v1/model-catalog?protocol=graphql")
        assert bad_door.status_code == 400
        assert "graphql" in bad_door.json()["detail"] and "anthropic" in bad_door.json()["detail"]


# --------------------------------------------------------------------------- the MCP tool
async def _mcp_call(seed: dict, **kwargs) -> list[dict]:
    """Drive the real tool client against the ASGI app with a freshly minted admin token."""
    async with app.router.lifespan_context(app):
        raw = f"lr-cap-{uuid.uuid4().hex}"
        async with get_session_factory()() as session:
            session.add(AdminApiToken(
                user_id=seed["owner_id"], created_by=seed["owner_id"], name="cap-test",
                token_hash=hash_token(raw),
            ))
            await session.commit()
        client = RouterClient(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"Authorization": f"Bearer {raw}"}, timeout=30))
        try:
            return await client.list_models(**kwargs)
        finally:
            await client.aclose()


def test_the_mcp_tool_advertises_and_passes_the_search():
    """The agent's `list_models` grows the same two arguments and they reach the catalog, so an agent
    can ask for an embedding-capable model without knowing which engines report anything."""
    seed = asyncio.run(_seed())

    async def _schema() -> set[str]:
        tools = await build_server(RouterClient(httpx.AsyncClient())).list_tools()
        return set(next(t for t in tools if t.name == "list_models").input_schema["properties"])

    assert {"capabilities", "protocol", "window"} <= asyncio.run(_schema())

    found = asyncio.run(_mcp_call(seed, capabilities="embedding"))
    assert {row["public_id"] for row in found} == {_pid(seed["dual"], seed["doorway"]),
                                                   _pid(seed["floor_only"], seed["silent"])}
    assert all("effective_capabilities" in row and "declared_capabilities" in row for row in found), \
        "a row tells the agent which layer said what, not only the verdict"

    assert asyncio.run(_mcp_call(seed, capabilities="embedding", protocol="anthropic")) == []


# --------------------------------------------------------------------------- the UI badges
def test_the_model_browser_shows_the_overlay_beside_the_engine_floor():
    """The engine's column and the operator/door column are separate cells, because the second one
    outranks the first: an operator has to see which answer the router will act on, and who gave it.
    """
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])
        html = c.get("/models").text
        assert "Declared / observed" in html
        assert "declared: embedding" in html, "the declared tag that makes a silent engine findable"
        assert "declared: no tools" in html, "a declared exclusion is the fact the operator added"
        assert "anthropic: no embedding" in html, "the door's own observation, named by its door"
        assert "no vision" in html, "an engine's explicit false is rendered, because #64 acts on it"
        assert 'class="tag tag-supported" title="Operator declaration on every door: embedding is supported' in html
        assert 'class="tag tag-refused" title="Observed on the anthropic wire: embedding is not supported' in html


def test_the_server_card_shows_the_same_two_columns():
    """The owner's model table on the server card is the same contract (#64): the engine's floor, and
    beside it what the operator and the doors added."""
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])
        html = c.get("/servers").text
        assert seed["dual"] in html
        assert "Declared / observed" in html
        assert "declared: no tools" in html
        assert "anthropic: no embedding" in html
