"""#504: a thinking level is the engine's to accept or refuse, never the router's to judge.

Design test (#522): the ruling is the specification, and a red test here means the router does not do
what was ruled, not that a test got stale.

Ruled in `docs/routing-principles.md` under "Also binding", and written out in `docs/routing.md` §11:

    **A thinking level is the engine's to accept or refuse, never the router's to judge**: the router stores
    the level an operator pinned, injects it where the request left the field unset, and relays the engine's
    own `unknown reasoning effort` when the engine gives one — it checks that a machine has the `reasoning`
    channel, never how a level is spelled, because a level list is a snapshot of a chat template that gets
    rewritten afterwards, and the measured box's own error sentence omits the level its template defaults
    to.

**Decides:** a pinned level the engine has never been told about costs the requests that carry it, and
that refusal is the engine's to make, not a validation for the router to add. — #504

Maintainer ruling 23312 (2026-12-13) chose Option 1 — *"I think 1 for now as it is safest. We may
revisit this later."* — and parked Options 2 (validate the value when the form saves it) and 3 (refuse
at dispatch on engine-read evidence) rather than rejecting them. The measured shape it leaves standing
is this ticket's rig: on `apoc` (Strata 0.1.65, `qwen3.8-flash-next-unsloth-ud-iq2_xs`) a pinned
`reasoning_effort: "default"` made **every** request through the router fail with the engine's own
`unknown reasoning effort 'default': use none, low, medium or high`. `default` is a natural thing to
type into the Reasoning effort box, the model's own chat template defaults to a fifth level (`xhigh`)
that sentence does not even name, and nothing between the form and the engine objects. The fake engine
below objects in exactly that sentence, which is what makes these tests a witness to the ruling rather
than to a plausible error shape.

**The three claims**, each with the mutation that reddens it (all run against the shipped code before
being written down):

1. **A pinned level the engine refuses still reaches that engine, and the caller reads the engine's
   answer.** Rig: one row whose pinned default is `default`, its #502 blob declaring the four levels
   the box accepts. Mutation: refuse at dispatch when a pinned level is absent from the declared
   blob — the minimal shape of Options 2 and 3 — and the claim goes red twice over: the value never
   arrives at the engine, and the caller reads a router-authored error where the engine's sentence
   was. The row's `error_class="upstream_4xx"` and its `server_id` are asserted in the same test,
   because ¶1 of the ruling calls the honest engine refusal acceptable only while it is countable:
   that pair is what a revisit counts, and it is the same instrument #573's ruling names.
2. **A caller asking for a level the model does not declare is answered by the engine, not by the
   router.** Rig: the row declares `none / low / medium / high`; one request asks for `xhigh`, which
   the engine refuses, and the next asks for `medium`, which it serves. The pair is the point — the
   declared list changes what the *engine* says and nothing that the router does — and `xhigh` is the
   measured value, a level the template itself defaults to that the engine's own error message omits,
   which is the template-drift argument against Option 2 in one request. Mutation: the same check
   applied to the caller's own field, which reddens this test alone.
3. **Declaring levels changes nothing about what leaves the router.** Rig: two rows on one engine with
   the same pinned `default`, one carrying #502's level list and one carrying no list at all; the
   bodies the engine records are identical apart from the model name. This is the quieter reversal,
   and the reason this third test exists: a router that *sanitises* a level the list disagrees with — drops
   it, or rewrites it to the blob's `default` — answers 200 and never shows a refusal anywhere, so no
   claim about refusals can see it. Measured against the shipped code, which is green at `3 passed`:
   a dispatch check against the declared blob reddens all three claims (`3 failed`); the narrower
   version that judges only the caller's own field reddens claim 2 alone (`1 failed, 2 passed`); and
   the sanitising rewrite, judged on the pinned value only, reddens claims 1 and 3 (`2 failed,
   1 passed`) — which is the asymmetry that makes three tests worth having rather than one.

What is deliberately **not** claimed, because it is ruled the other way and already tested. The router
does gate on the `reasoning` **capability**: a request carrying `reasoning_effort` requires it, so a
machine that has answered `reasoning: false` refuses the request (#64's door refuses on an explicit
`false`, passes on an unknown, and never guesses) — `tests/test_client_config.py::
test_a_model_this_router_would_refuse_for_thinking_offers_no_menu` holds that boundary, and it is why
#503's picker hides the menu on such a row. And any upstream 4xx is relayed verbatim with no pin and no
verdict against the machine — `tests/test_api_surface.py::
test_upstream_rejection_is_forwarded_without_pin_or_verdict`. #504 rules on the *value* of a level,
where #64 rules on whether the channel exists at all, and it leaves both of those untouched.

See `tests/test_model_params.py` for the rig pattern: a mock engine that records every body it
receives, because "what the engine actually got" is the only witness an injection feature has.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, ConnectMode, KeyPriority, RequestLog, Server, ServerModel, User
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing.log_writer import flush_logs

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# The vocabulary the measured box publishes in its own error sentence. Everything else it answers 400.
ENGINE_LEVELS = ("none", "low", "medium", "high")

# The value the ticket measured on `apoc`, kept over an obviously-bogus string on purpose: this is the
# spelling an operator reaches for, and the reason the ruling is about a real failure and not a
# hypothetical one.
PINNED = "default"

# The caller-supplied value of claim 2: real in the template, missing from the engine's own list.
TEMPLATE_DEFAULT = "xhigh"

ENGINE_MESSAGE = f"unknown reasoning effort {PINNED!r}: use none, low, medium or high"

# #502's stored blob, in the shape `reasoning.parse_levels` reads. `source: declared` is what the
# model card writes, and precedence for this ticket's question is irrelevant — the point of claim 3 is
# that no source of this blob is a gate.
DECLARED_BLOB = json.dumps({"levels": list(ENGINE_LEVELS), "default": "medium",
                            "rejected": [], "source": "declared"})


# --------------------------------------------------------------------------- the engine that refuses
# Records every body it receives, refusals included: an engine that says "unknown reasoning effort"
# still saw the request, and "did the value arrive" is the claim under test.
engine_app = FastAPI()
_SEEN: dict[int | None, list[dict]] = {}


def _refuse_or_answer(body: dict):
    """The engine's own answer, in the engine's own words, exactly as #504 found it on `apoc`."""
    effort = body.get("reasoning_effort")
    if isinstance(effort, str) and effort not in ENGINE_LEVELS:
        return JSONResponse(
            {"error": {
                "message": f"unknown reasoning effort {effort!r}: use none, low, medium or high",
                "type": "invalid_request_error", "param": "reasoning_effort", "code": None,
            }},
            status_code=400,
        )
    return {
        "id": "chatcmpl-r504", "object": "chat.completion", "model": body.get("model"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@engine_app.get("/v1/models")
async def _models(request: Request):
    port = request.url.port
    # Two ids so one test can compare a row that declares levels with a row that declares nothing;
    # port-unique so one test's catalog never routes another test's request.
    return {"object": "list", "data": [
        {"id": f"lvl-{port}", "object": "model", "owned_by": "mock", "context_length": 4096},
        {"id": f"bare-{port}", "object": "model", "owned_by": "mock", "context_length": 4096},
    ]}


@engine_app.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    if not body.get("messages"):
        return JSONResponse({"error": "'messages' field is required"}, status_code=400)
    _SEEN.setdefault(request.url.port, []).append(body)
    return _refuse_or_answer(body)


# --------------------------------------------------------------------------- harness
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(server_app: FastAPI, port: int):
    config = uvicorn.Config(server_app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"server on port {port} failed to start")


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _fleet(engine_port: int) -> tuple[int, str]:
    """The engine as a direct server this router has just discovered, and its public name prefix."""
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        owner = admin.id
    async with factory() as session:
        server = Server(
            owner_id=owner, name=f"r504-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}",
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        sid, name = server.id, server.name
    assert sid is not None
    await discover_server(sid)  # the first health check doubles as discovery (§6.6)
    return sid, name


async def _client_key() -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        session.add(ClientKey(
            user_id=admin.id, name="r504-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _row(server_id: int, model_id: str, *, params: str | None, levels: str | None) -> None:
    """Pin generation defaults and, separately, #502's level blob on a discovered row."""
    factory = get_session_factory()
    async with factory() as session:
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == server_id, ServerModel.model_id == model_id
        ))).first()
        assert row is not None
        if params is not None:
            row.params_json = params
        if levels is not None:
            row.reasoning_levels_json = levels
        session.add(row)
        await session.commit()


def _client(router_port: int, key: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                             headers={"Authorization": f"Bearer {key}"}, timeout=30.0)


async def _ask(client: httpx.AsyncClient, model: str, **fields) -> httpx.Response:
    return await client.post("/v1/chat/completions",
                             json={"model": model, "messages": [{"role": "user", "content": "hi"}],
                                   **fields})


async def _log_rows(model_requested: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model_requested)
        )).all())


# --------------------------------------------------------------------------- the ruling, on traffic
async def test_a_pinned_level_the_engine_has_never_heard_of_still_reaches_the_engine():
    """The `apoc` shape, reproduced rather than fixed: the engine's refusal, the engine's words."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        key = await _client_key()
        sid, name = await _fleet(engine_port)
        model = f"lvl-{engine_port}"
        await _row(sid, model, params=json.dumps({"reasoning_effort": PINNED}),
                   levels=DECLARED_BLOB)
        before = len(_SEEN.get(engine_port, []))

        async with _client(router_port, key) as client:
            resp = await _ask(client, f"{name}/{model}")

        # Not a router refusal: the status, the sentence, and the `param` are the engine's own, and the
        # engine's record proves the value arrived intact rather than rewritten to something valid.
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["message"] == ENGINE_MESSAGE
        assert resp.json()["error"]["param"] == "reasoning_effort"
        seen = _SEEN[engine_port][before:]
        assert len(seen) == 1 and seen[0]["reasoning_effort"] == PINNED, seen
        # ...and the cost of the stance is countable, which is what makes it a ruling rather than an
        # oversight: the row carries the engine's status, the machine that answered it, and nothing else.
        rows = await _log_rows(f"{name}/{model}")
        assert len(rows) == 1, rows
        assert rows[0].status == 400 and rows[0].error_class == "upstream_4xx"
        assert rows[0].server_id == sid
    finally:
        await _shutdown(engine, router)


async def test_a_caller_asking_for_an_undeclared_level_is_answered_by_the_engine_not_the_router():
    """The declared list changes what the engine says, and never what the router does."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        key = await _client_key()
        sid, name = await _fleet(engine_port)
        model = f"lvl-{engine_port}"
        await _row(sid, model, params="{}", levels=DECLARED_BLOB)
        before = len(_SEEN.get(engine_port, []))

        async with _client(router_port, key) as client:
            undeclared = await _ask(client, f"{name}/{model}", reasoning_effort=TEMPLATE_DEFAULT)
            declared = await _ask(client, f"{name}/{model}", reasoning_effort="medium")

        # `xhigh` is in the row's engine's template and not in the row's declared blob, so a router
        # that trusted the blob would have answered this one and never asked the machine — the
        # template-drift case Option 2 was proposed against, held open on purpose.
        assert undeclared.status_code == 400, undeclared.text
        assert "unknown reasoning effort" in undeclared.json()["error"]["message"]
        assert declared.status_code == 200, declared.text
        seen = _SEEN[engine_port][before:]
        assert [b.get("reasoning_effort") for b in seen] == [TEMPLATE_DEFAULT, "medium"], seen
    finally:
        await _shutdown(engine, router)


async def test_declaring_levels_changes_nothing_about_what_the_router_sends():
    """#502's blob is a menu for the client. Two rows, one blob, one identical wire."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        key = await _client_key()
        sid, name = await _fleet(engine_port)
        pinned = json.dumps({"reasoning_effort": PINNED})
        await _row(sid, f"lvl-{engine_port}", params=pinned, levels=DECLARED_BLOB)
        await _row(sid, f"bare-{engine_port}", params=pinned, levels=None)
        before = len(_SEEN.get(engine_port, []))

        async with _client(router_port, key) as client:
            with_blob = await _ask(client, f"{name}/lvl-{engine_port}")
            without = await _ask(client, f"{name}/bare-{engine_port}")

        # Same answer, because the same body reached the same engine: the blob the first row carries
        # did not earn a check, a drop, or a rewrite.
        assert with_blob.status_code == without.status_code == 400
        assert with_blob.json() == without.json()
        first, second = _SEEN[engine_port][before:]
        first_body = {k: v for k, v in first.items() if k != "model"}
        second_body = {k: v for k, v in second.items() if k != "model"}
        assert first_body == second_body, (first_body, second_body)
        assert first_body["reasoning_effort"] == PINNED
    finally:
        await _shutdown(engine, router)
