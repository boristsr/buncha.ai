"""#1032: a llama-swap gateway is fingerprinted as a gateway, and its effort table is read per entry.

llama-swap fronts several single-model machines behind one endpoint. Everything in these tests exists
because that shape breaks the read #501 built for a llama.cpp server: ``/props`` describes whatever the
gateway has loaded, so a router that claimed the endpoint as llama.cpp would attach one member's
template facts to every model the gateway lists — a level that works for the resident model and raises
on the next one, advertised for both. The gateway forwards each model's table on its own listing entry
(``meta.llamaswap``), which is what pi-llama-cpp reads, and it is free: reading a listing loads nothing.

Five things these tests pin:

* **the family wins the claim.** A gateway that also answers ``/props`` in llama.cpp's shape is
  fingerprinted as ``llama-swap``, because its own namespace on the entry is a fact about this endpoint
  and ``/props`` is a fact about a member;
* **each model's menu is its own.** Two entries carrying two tables store two menus, and neither is the
  table on ``/props``;
* **an entry with no gateway namespace is not this family.** A real llama.cpp server still fingerprints
  as llama.cpp — the adapter must not swallow the family it was placed before;
* **#502's precedence survives a gateway.** An operator's declaration is never overwritten by a
  gateway's report, and a gateway that says nothing about levels clears nothing (#502's rule that
  absence is *nothing learned*, not *no levels*);
* **the family states a position.** No shipped route band, with a reason that says why: a gateway's
  route answers belong to whichever member is resident, and nothing has been measured on one.
"""
from __future__ import annotations

import asyncio
import uuid

from fastapi import FastAPI, Request
from sqlmodel import select

import test_engine_adapters as ea
from buncha_ai.db import get_session_factory
from buncha_ai.models import ConnectMode, EngineType, Server, ServerModel, ShareScope
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.engines import adapter_for, family_knowledge, routes_known_at
from buncha_ai.reasoning import levels_json, parse_levels

# Two members with two different effort tables, in llama.cpp's spellings. `only-a` is what the loaded
# member's `/props` claims; if it ever reaches a stored row, the gateway was read as a llama.cpp server.
RESIDENT_LEVELS = ["low", "medium", "high"]
COLD_LEVELS = ["none", "minimal"]
PROPS_LEVELS = ["only-a"]


def _gateway_app(*, props: bool = True, levels_on_both: bool = True) -> FastAPI:
    """A gateway listing two members, each with its own forwarded table.

    ``props`` adds the llama.cpp body a proxy of ``llama-server`` answers with — the loaded member's
    ``n_ctx``, its alias, and its template caps. It is what makes the priority ordering testable: the
    adapter that claims this endpoint decides which body every model is enriched from.
    """
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def models():
        entries = [{
            "id": "resident-a", "object": "model", "owned_by": "llama.cpp",
            "supports_reasoning": True,
            "meta": {"llamaswap": {"loaded": True,
                                   "reasoning_effort_levels": RESIDENT_LEVELS,
                                   "reasoning_effort_rejected": ["minimal"]}},
        }]
        cold = {"id": "cold-b", "object": "model", "owned_by": "llama.cpp",
                "meta": {"llamaswap": {"loaded": False}}}
        if levels_on_both:
            cold["meta"]["llamaswap"]["reasoning_effort_levels"] = COLD_LEVELS
        entries.append(cold)
        return {"object": "list", "data": entries}

    if props:
        @app.get("/props")
        async def props():
            return {"general": {"n_ctx": 4096, "version": "b1234"},
                    "model_alias": "resident-a",
                    "chat_template_caps": {"supports_reasoning_effort": True,
                                           "reasoning_effort_levels": PROPS_LEVELS,
                                           "reasoning_effort_rejected": []}}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        return {"id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}

    return app


async def _fingerprint(app: FastAPI, body=None) -> tuple[int, str | None]:
    """Point a fresh server at ``app``, run one discovery cycle, and return ``(server_id, engine_type)``.

    Shaped like ``test_engine_adapters._detect`` except that it hands back the id: the interesting
    measurement here is on the model rows the cycle wrote, not only on the fingerprint. ``body`` runs
    **while the mock is still up**, which is how a test gets a second cycle past the first — the
    engine is stopped on the way out, and a re-discovery after that is just a dead port.
    """
    server, task, port = await ea._start(app)
    try:
        owner_id = await ea._owner_id()
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner_id, name=f"lsw-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.direct, engine_url=f"http://127.0.0.1:{port}",
                share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
        assert await discover_server(sid), "the mock gateway must be discoverable"
        async with factory() as session:
            engine_type = (await session.get(Server, sid)).engine_type
        if body is not None:
            await body(sid)
        return sid, engine_type
    finally:
        await ea._shutdown((server, task))


async def _stored(server_id: int, model_id: str) -> str:
    factory = get_session_factory()
    async with factory() as session:
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == server_id, ServerModel.model_id == model_id))).first()
        assert row is not None, f"{model_id} has no row"
        return row.reasoning_levels_json


async def _set_stored(server_id: int, model_id: str, blob: str) -> None:
    """Put a blob on a row the way an operator's declaration or an earlier cycle would have."""
    factory = get_session_factory()
    async with factory() as session:
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == server_id, ServerModel.model_id == model_id))).first()
        assert row is not None, f"{model_id} has no row"
        row.reasoning_levels_json = blob
        session.add(row)
        await session.commit()


def test_a_gateway_is_fingerprinted_as_the_gateway_and_not_its_member():
    """The gateway's own namespace on the entry beats its member's ``/props`` claim.

    The mock answers ``/props`` in llama.cpp's shape on purpose: claiming it as llama.cpp would make
    discovery enrich both listed models from one body, which is #501's wrong-model risk with several
    models on it. Priority 45 versus llama.cpp's 50 is the whole mechanism, so this asserts the stored
    family and then that no stored menu came from ``/props``.
    """
    async def _run() -> None:
        sid, engine_type = await _fingerprint(_gateway_app())
        assert engine_type == EngineType.llama_swap.value, engine_type
        for model_id, expected in (("resident-a", RESIDENT_LEVELS), ("cold-b", COLD_LEVELS)):
            levels = parse_levels(await _stored(sid, model_id))
            assert levels.levels == expected, f"{model_id}: {levels.levels}"
            assert levels.source == "engine-read", f"{model_id}: {levels.source}"
            assert PROPS_LEVELS[0] not in levels.levels, (
                f"{model_id} was enriched from the loaded member's /props, not from its own entry"
            )
        # The refusal half of the table is the engine's evidence, kept with the menu (#502).
        assert parse_levels(await _stored(sid, "resident-a")).rejected == ["minimal"]

    asyncio.run(_run())


def test_an_entry_without_the_gateway_namespace_is_not_this_family():
    """A real llama.cpp server still fingerprints as llama.cpp.

    The adapter is placed *before* llama.cpp, so a claim invented from a body llama.cpp also answers
    would move every llama-server in the fleet onto a family whose enricher reads nothing but the
    listing. The namespace is the only thing this adapter recognizes, and its absence must defer.
    """
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "one-model", "object": "model", "owned_by": "llama.cpp"}]}

    @app.get("/props")
    async def props():
        return {"general": {"n_ctx": 8192, "version": "b99"}, "model_alias": "one-model",
                "chat_template_caps": {"supports_reasoning_effort": True,
                                       "reasoning_effort_levels": ["low", "high"]}}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        return {"id": "c1", "object": "chat.completion", "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}

    async def _run() -> None:
        sid, engine_type = await _fingerprint(app)
        assert engine_type == EngineType.llama_cpp.value, engine_type
        # And its own read still works: llama.cpp's props are not blocked by the adapter ahead of it.
        assert parse_levels(await _stored(sid, "one-model")).levels == ["low", "high"]

    asyncio.run(_run())


def test_an_operators_declaration_is_not_overwritten_by_a_gateways_report():
    """#502's precedence is unchanged by a new reader: declared > engine-read, whatever the gateway says.

    This is the failure mode a new enrichment path invents on its own — a health cycle quietly
    replacing what an operator wrote — and it is the one the fleet's operators would notice as their
    card changing by itself.
    """
    async def _run() -> None:
        declared = levels_json(["tiny"], "tiny", [], "declared")

        async def _after_cycle(sid: int) -> None:
            await _set_stored(sid, "resident-a", declared)
            assert await discover_server(sid)
            levels = parse_levels(await _stored(sid, "resident-a"))
            assert levels.levels == ["tiny"] and levels.source == "declared", levels

        _sid, engine_type = await _fingerprint(_gateway_app(), _after_cycle)
        assert engine_type == EngineType.llama_swap.value

    asyncio.run(_run())


def test_a_gateway_that_names_no_levels_for_a_model_clears_nothing():
    """A member listed without a table is *nothing learned*, not *this model takes none* (#502).

    The gateway lists both members and forwards a table for one. A cycle that treats the other's
    silence as an empty menu would take a working level away from a client on a cold model, and the
    row would read as an answer the engine never gave.
    """
    async def _run() -> None:
        known = levels_json(["low", "high"], None, [], "engine-read")

        async def _after_cycle(sid: int) -> None:
            await _set_stored(sid, "cold-b", known)
            assert await discover_server(sid)
            assert parse_levels(await _stored(sid, "cold-b")).levels == ["low", "high"], (
                "a cycle that read nothing about this model replaced its menu with an empty one"
            )

        _sid, engine_type = await _fingerprint(_gateway_app(levels_on_both=False), _after_cycle)
        assert engine_type == EngineType.llama_swap.value

    asyncio.run(_run())


def test_the_gateway_ships_no_route_band_and_says_why():
    """#329's completeness rule applies to a new family: no band, and a reason another person can check.

    A gateway's answer about a route is an answer about this endpoint and whichever member is resident,
    so nothing here is a family fact — and #333's residency guard stays off for the same reason. The
    battery therefore still asks a gateway everything, which is the expensive direction and the safe one.
    """
    value = EngineType.llama_swap.value
    assert routes_known_at(value, "1.0") is None, "a band was shipped for a gateway nobody measured"
    reason = family_knowledge(value).reason
    assert reason and "member" in reason and "#329" in reason, reason
    adapter = adapter_for(value)
    assert adapter.infers_residency is False, (
        "residency was inferred for an endpoint that cannot say what its member holds"
    )
