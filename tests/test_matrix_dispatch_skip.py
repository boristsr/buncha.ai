"""#327: a route the origin has proven absent takes that host out of candidacy.

#197's probe stores a durable verdict per server. #305 first decided that a route verdict is one of three
inputs (route support from the origin, capability of the model, load state of the model) and must not
remove a machine on its own, and #311 was built to that boundary: it left such a host in the candidate set
and only passed it over when dispatching would first pay for a model load or a warm-up probe. The
maintainer then reversed that (#327, comment 9028): unless the client named a specific machine, the request
goes to a server that supports the surface instead. So the verdict is now an **eligibility** filter —
`eligibility.candidates_for_model` drops the host before the walk, exactly as #64 drops a server that
answers `false` about a capability — and #311's cold-model condition is gone, which is why a resident model
on a host with no such route is excluded here too.

The fleet case that motivated both tickets: a chat-only host that `404`s a route with its control path
agreeing used to be admitted anyway, and on a single-model server #103's warm-handoff guard then **loaded
a model** before the `404` arrived — a load bought for a route that does not exist.

Everything here is asserted on the mock engine's own POST counters, because the acceptance is about what
the engine was *asked*, not about the status the client got: a 404 is easy to produce and says nothing
about whether a probe or a load was paid for it. The counters are reset after discovery, so what a
test reads is only the request it sent — discovery's battery (nine routes plus a control path) is the
traffic that *earned* the verdict and must not be counted as the hazard.

The route under test is `/v1/completions`: it is one of #103's warm-gate paths, so the load and the probe
this ticket prevents are both in front of it, and it has no capability door. That distinction is worth
stating, because it narrows what #311 can reach: #64's door probe already marks `embedding: false` on an
engine that `404`s `/v1/embeddings`, and a capability the model is *known* to lack is refused with a 400
before the candidate walk runs at all. A route with no door — completions, the audio surfaces, images,
moderations — is where dispatch still gets to the spend, which is why these tests do not use embeddings.

Five behaviours, and the negatives are the point:

* a proven-absent route takes that host out of the candidate set — zero engine requests, and the refusal
  names the excluded servers plus *Refresh models*;
* the walk still reaches a server that does mount the route;
* a matrix recorded **without** an engine key excludes exactly like a keyed one (#319, answered
  2026-11-04: the flag says which battery asked, and an engine reached with no credential is the engine
  the router routes to, so its agreeing `404` pair is about the surface in use);
* `unmeasured` reproduces today's behaviour exactly, refusal message included, and so does a request that
  **names the machine** — the one exemption #327 grants, with a profile pool's own pin deliberately
  outside it;
* a resident model is no longer an exemption (that was #311's condition, and #327 deletes it);
* a route that has answered on a real request outranks the stored verdict (#233 stays the authority,
  #305's surviving rule), and the chat floor is untouched because the battery has no row for it.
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
from fastapi.responses import JSONResponse, Response
from sqlmodel import select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_session_factory
from llm_router.engine_keys import encrypt_engine_key
from llm_router.main import app as router_app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
    VirtualProfile,
)
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.protocols import PROBE_CONTROL_PATH
from llm_router.proxy.route_gaps import route_gaps
from llm_router.proxy.route_matrix import (
    UNSUPPORTED,
    load_matrix,
    matrix_authenticated,
    stored_matrix,
)
from llm_router.routing.log_writer import flush_logs

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
# The route under test, and the two others these tests send. `completions` is #103's warm-gate path with
# no capability door in front of it; embeddings deliberately stays unmounted here so the #64 door probe
# cannot answer before the walk (#64 has no door for `completions`).
ABSENT = "/v1/completions"
CHAT = "/v1/chat/completions"
COUNT = "/v1/messages/count_tokens"
ENGINE_KEY = "sk-engine-key-for-the-probe"
NOT_FOUND = {"error": {"message": "Not Found", "type": "invalid_request_error"}}

# POST counts per mock engine, keyed by its tag. Reset once discovery has run, so a test measures only
# its own request: leaving the battery's nine probes in the counter would make every "nothing was paid
# for" assertion below a lie.
HITS: dict[str, dict[str, int]] = {}


def _advertise(model: str, *, resident: bool) -> dict:
    """The model list, stating the load state (#227: a statement on the entry always wins), so the
    candidate's row reads `unloaded` or `ready` without needing a family-specific native endpoint."""
    return {"object": "list", "data": [{
        "id": model, "object": "model", "owned_by": "mock",
        "status": "loaded" if resident else "not loaded",
    }]}


def _origin(tag: str, model: str, *, mounts: bool, control_agrees: bool,
            resident: bool = False, count_absent: bool = False) -> FastAPI:
    """A chat host that answers `/v1/completions` in one of the shapes #197 has to tell apart.

    * `mounts` — serves it, so its verdict is `supported` and nothing here excludes it;
    * `control_agrees` — `404`s the route **and** `404`s the origin's own control path: #197's proven
      negative pair (`route_absent_agreed_by_control`). Without that agreement the same `404` is only a
      maybe (`404_not_agreed_by_control`) and stays `unmeasured`;
    * every other path answers a 200 that quotes nothing, which proves nothing (#310's catch-all rule),
      and keeps chat working so the floor can be asserted.

    `resident` was #311's exemption — the load state the engine states about its own model — and #327
    removed it: the row is still advertised so a test can prove warmth no longer decides anything.

    `count_absent` additionally `404`s `/v1/messages/count_tokens` under the same agreeing control path,
    and the two handlers above it make the mock speak Anthropic (an `OPTIONS` 405 plus a validation
    refusal on an empty body), because the count door is an Anthropic-protocol route: without a claimed
    dialect it would never be a candidate at all, and the exclusion would not be what the test measured.
    """
    app = FastAPI()
    hits = HITS.setdefault(tag, {})

    def count(path: str) -> None:
        hits[path] = hits.get(path, 0) + 1

    @app.get("/v1/models")
    async def _models():
        return _advertise(model, resident=resident)

    @app.post(ABSENT)
    async def _completions():
        count(ABSENT)
        if mounts:
            return {"id": "cmpl-1", "object": "text_completion", "model": model,
                    "choices": [{"index": 0, "text": "ok", "finish_reason": "stop"}]}
        return JSONResponse(NOT_FOUND, status_code=404)

    # The two signals #192's protocol probe corroborates an Anthropic claim on. Registered before the
    # catch-all, which Starlette would otherwise match first.
    @app.options("/v1/messages")
    async def _messages_options():
        return Response(status_code=405)

    @app.post("/v1/messages")
    async def _messages(request: Request):
        count("/v1/messages")
        if not await request.json():
            return JSONResponse({"detail": "messages: field required"}, status_code=400)
        return {"type": "message", "id": "msg-1", "role": "assistant", "model": model,
                "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1}}

    if count_absent:
        @app.post(COUNT)
        async def _count_tokens():
            count(COUNT)
            return JSONResponse(NOT_FOUND, status_code=404)

    @app.post(PROBE_CONTROL_PATH)
    async def _control():
        if control_agrees:
            return JSONResponse(NOT_FOUND, status_code=404)
        return {"ok": True}

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
                   include_in_schema=False)
    async def _catch_all(request: Request):
        if request.method == "POST":
            count(request.url.path)
        return {"object": "chat.completion", "id": "chat-1", "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                             "finish_reason": "stop"}]}

    return app


# --------------------------------------------------------------------------- harness
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(app: FastAPI, port: int):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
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


async def _admin_id() -> int:
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int) -> str:
    """A fresh key: pins are keyed by (key, model), so a new key starts from the candidate walk."""
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name=f"matrix-key-{uuid.uuid4().hex[:6]}", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, tag: str, router_port: int, *,
                         engine_key: str | None = None) -> int:
    """A single-model server, discovered so its model rows *and* its route matrix exist.

    Single-model is the ticket's hazard: that is the shape whose warm-handoff guard (#103) loads a model
    before the engine's `404` can arrive. `engine_key` makes the stored matrix report *authenticated* —
    which battery asked it. Since #319 that is provenance and not a gate: the tests here pass a key where
    they want the keyed report and leave it out where they want the unkeyed one.
    """
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=f"{tag}-{router_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
            single_model_mode=True,
            engine_api_key_enc=encrypt_engine_key(engine_key) if engine_key else None,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)  # first health check doubles as discovery (§6.6), battery included
    _reset(tag)  # from here the counter measures only what this test asks for
    return server_id


def _reset(tag: str) -> None:
    """Zero one engine's counter. In place, because the mock's handlers hold this same dict — rebinding
    `HITS[tag]` would leave them writing to the old one and make every "nothing was paid for" below true
    for the wrong reason."""
    HITS.setdefault(tag, {}).clear()


async def _matrix(server_id: int) -> str:
    """One server's assembled matrix document (#332's read).

    Replaces the `Server.route_matrix_json` attribute these tests used to read: the walk now reads rows
    through `load_matrices`, and a premise check that read something else would be checking a shape that
    no longer exists.
    """
    async with get_session_factory()() as session:
        return await load_matrix(session, server_id)


async def _model_row(server_id: int) -> ServerModel:
    async with get_session_factory()() as session:
        row = (await session.exec(
            select(ServerModel).where(ServerModel.server_id == server_id)
        )).first()
    assert row is not None
    return row


async def _premise(server_id: int, *, authenticated: bool, resident: bool = False) -> None:
    """The test's premise checked rather than assumed: the durable verdict and the load state the walk
    reads are the ones this mock means to present. A premise that drifts must fail here rather than
    quietly turn a "nothing was paid for" assertion into a trivially true one.
    """
    # #332: the walk reads rows, so the premise check reads them the same way — assembled into the
    # document every reader of the matrix takes.
    document = await _matrix(server_id)
    assert stored_matrix(document).get("completions") == UNSUPPORTED, \
        "the battery must prove this route absent for the walk to have anything to read"
    assert matrix_authenticated(document) is authenticated
    assert (await _model_row(server_id)).status is (
        ModelStatus.ready if resident else ModelStatus.unloaded
    )


def _paid_for(tag: str, path: str) -> int:
    """How many POSTs this engine received on `path` since discovery — the load or warm-up being measured."""
    return HITS.get(tag, {}).get(path, 0)


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all())


async def _post(router_port: int, key: str, path: str, model: str) -> httpx.Response:
    body = ({"model": model, "prompt": "hello"} if path == ABSENT
            else {"model": model, "messages": [{"role": "user", "content": "hi"}]})
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                 headers={"Authorization": f"Bearer {key}"}, timeout=30.0) as c:
        return await c.post(path, json=body)


# --------------------------------------------------------------------------- the exclusion
async def test_a_proven_absent_route_costs_the_engine_nothing():
    """The acceptance, measured on the engine: the answer arrives with no warm-up probe and no model load,
    and the refusal says which servers the verdict had already ruled out."""
    tag, port, router_port = "absent-alone", _free_port(), _free_port()
    model = f"matrix-cold-{uuid.uuid4().hex[:6]}"
    engine = await _start(_origin(tag, model, mounts=False, control_agrees=True), port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, port, tag, router_port, engine_key=ENGINE_KEY)
        await _premise(server_id, authenticated=True)

        resp = await _post(router_port, key, ABSENT, model)
        assert resp.status_code == 404, resp.text
        body = resp.json()["error"]
        assert body["code"] == "endpoint_not_supported"
        assert tag in body["message"], "the verdict is stored on that row: say which server excluded itself"
        assert "Refresh models" in body["message"], "a stale verdict needs the action that fixes it"
        assert "#197" in body["message"]

        assert _paid_for(tag, ABSENT) == 0, \
            "#103's gate would have posted here on a cold model — the exclusion exists so it never does"
        # A candidate that was never a candidate logs no row, and a route refusal is not an engine
        # attempt (#133), so this request left nothing behind anywhere.
        assert await _rows(model) == []

        # Chat is unaffected: the battery has no row for it, because a model list that answered is what
        # proves the chat floor (#197's registry deliberately omits it).
        served = await _post(router_port, key, CHAT, model)
        assert served.status_code == 200, served.text
        assert _paid_for(tag, CHAT) >= 1
    finally:
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_the_walk_still_reaches_the_server_that_mounts_the_route():
    """A ruled-out candidate must not end the search: it costs no attempt, so the host that serves the
    route is still contacted and the client gets its answer."""
    cold, good, router_port = "ruled-out", "serves-it", _free_port()
    cold_port, good_port = _free_port(), _free_port()
    model = f"matrix-walk-{uuid.uuid4().hex[:6]}"
    engines = [
        await _start(_origin(cold, model, mounts=False, control_agrees=True), cold_port),
        await _start(_origin(good, model, mounts=True, control_agrees=False), good_port),
    ]
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        # The ruled-out host is created first, so it is the lower id and the first candidate.
        cold_id = await _create_server(admin_id, cold_port, cold, router_port, engine_key=ENGINE_KEY)
        good_id = await _create_server(admin_id, good_port, good, router_port, engine_key=ENGINE_KEY)
        await _premise(cold_id, authenticated=True)

        resp = await _post(router_port, key, ABSENT, model)
        assert resp.status_code == 200, resp.text
        assert resp.json()["choices"][0]["text"] == "ok"

        assert _paid_for(cold, ABSENT) == 0, "the excluded host was never asked"
        # Two, not one: #103's warm probe plus the real request. That is what a *non*-excluded cold
        # candidate pays today, and it is the contrast with the line above that the ticket is about.
        assert _paid_for(good, ABSENT) == 2
        assert [r.server_id for r in await _rows(model) if r.status == 200] == [good_id]
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)


# --------------------------------------------------------------------------- what must not skip
async def test_a_matrix_recorded_without_the_engine_key_skips_too():
    """#319, maintainer's answer of 2026-11-04: trust follows the server's configuration, not a credential
    that could be added. A battery with no stored key asked the engine exactly what routing would later
    ask it, so its agreeing `404` pair is a true statement about the surface in use — the same skip a keyed
    battery gets, and the same honest refusal naming the server it ruled out."""
    tag, port, router_port = "unkeyed", _free_port(), _free_port()
    model = f"matrix-no-key-{uuid.uuid4().hex[:6]}"
    engine = await _start(_origin(tag, model, mounts=False, control_agrees=True), port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, port, tag, router_port)  # no engine key stored
        await _premise(server_id, authenticated=False)

        resp = await _post(router_port, key, ABSENT, model)
        assert resp.status_code == 404, resp.text
        body = resp.json()["error"]
        assert body["code"] == "endpoint_not_supported"
        assert "route probe" in body["message"], "the verdict came from the probe, and says so"
        assert f"{tag}-{router_port}" in body["message"], "and names the server it excluded"
        assert "Refresh models" in body["message"]
        assert _paid_for(tag, ABSENT) == 0, \
            "a cold model would have paid a warm-up probe and a load — #319 is what makes an " \
            "unkeyed fleet stop paying it"
    finally:
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_an_unmeasured_verdict_reproduces_todays_behaviour_exactly():
    """The same `404` from an origin whose control path disagrees with it is a maybe, not a refusal
    (#197). Flipping the verdict from `unsupported` to `unmeasured` must change nothing a client sees —
    same status, same message, same traffic to the engine."""
    tag, port, router_port = "unmeasured", _free_port(), _free_port()
    model = f"matrix-unmeasured-{uuid.uuid4().hex[:6]}"
    engine = await _start(_origin(tag, model, mounts=False, control_agrees=False), port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, port, tag, router_port, engine_key=ENGINE_KEY)
        document = await _matrix(server_id)
        assert matrix_authenticated(document) is True
        assert stored_matrix(document)["completions"] != UNSUPPORTED, \
            "the control path did not agree, so this must still read as a maybe"

        resp = await _post(router_port, key, ABSENT, model)
        assert resp.status_code == 404, resp.text
        body = resp.json()["error"]
        assert body["code"] == "endpoint_not_supported"
        assert body["message"] == f"No authorized server implements {ABSENT} for model '{model}'", \
            "byte-for-byte #233's refusal: an unmeasured route is nothing routing may act on"
        assert _paid_for(tag, ABSENT) >= 1
    finally:
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_a_resident_model_on_a_host_with_no_such_route_is_excluded_too():
    """#327 removes #311's cold-model condition: the verdict decides *candidacy* now, so a model this
    router has proven resident is no longer dispatched onto a machine that cannot answer the surface.
    #311 kept it on the reasoning that its own `404` is one cheap round trip and feeds #233's memory;
    under the maintainer's rule the request belongs on a host that mounts the route, and when none does
    the answer is the named 404 rather than a machine's own refusal."""
    tag, port, router_port = "resident", _free_port(), _free_port()
    model = f"matrix-warm-{uuid.uuid4().hex[:6]}"
    engine = await _start(_origin(tag, model, mounts=False, control_agrees=True, resident=True), port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, port, tag, router_port, engine_key=ENGINE_KEY)
        await _premise(server_id, authenticated=True, resident=True)

        resp = await _post(router_port, key, ABSENT, model)
        assert resp.status_code == 404, resp.text
        body = resp.json()["error"]
        assert body["code"] == "endpoint_not_supported"
        assert "route probe" in body["message"] and f"{tag}-{router_port}" in body["message"], \
            "warmth is not an exemption: the exclusion is the verdict's, and it says so"
        assert _paid_for(tag, ABSENT) == 0, \
            "resident or not, nothing is paid for a route this origin cannot answer (#327)"
    finally:
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_a_request_that_names_the_machine_is_still_sent_to_it():
    """#327's exception, on the engine: `server/model` is the caller asking for *this* machine, not for a
    machine that supports the surface, so the verdict does not veto it. The engine gets the request and
    answers the client itself — the same exchange as before the route axis existed, refusal message
    included, because #327 must not change what a caller who named a host sees."""
    tag, port, router_port = "named-host", _free_port(), _free_port()
    model = f"matrix-named-{uuid.uuid4().hex[:6]}"
    engine = await _start(_origin(tag, model, mounts=False, control_agrees=True), port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, port, tag, router_port, engine_key=ENGINE_KEY)
        await _premise(server_id, authenticated=True)

        resp = await _post(router_port, key, ABSENT, f"{tag}-{router_port}/{model}")
        assert resp.status_code == 404, resp.text
        assert "route probe" not in resp.json()["error"]["message"], \
            "the named machine answered, so this is its refusal and not the router's exclusion"
        assert _paid_for(tag, ABSENT) >= 1, "the named machine is dispatched, verdict notwithstanding"
    finally:
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_a_profile_pool_pinned_to_a_route_absent_host_is_still_excluded():
    """A pool member written as `server/model` is the profile's *owner* pinning a machine; the client in
    front of this request asked for the alias and named nothing, so #327's exception does not apply and
    the pool's only host is excluded like any other."""
    tag, port, router_port = "pool-pin", _free_port(), _free_port()
    model = f"matrix-pool-{uuid.uuid4().hex[:6]}"
    alias = f"pool-{uuid.uuid4().hex[:6]}"
    engine = await _start(_origin(tag, model, mounts=False, control_agrees=True), port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, port, tag, router_port, engine_key=ENGINE_KEY)
        await _premise(server_id, authenticated=True)
        async with get_session_factory()() as session:
            session.add(VirtualProfile(
                owner_id=admin_id, name=alias, entries_json=json.dumps(
                    [{"model": f"{tag}-{router_port}/{model}"}]
                ),
            ))
            await session.commit()

        resp = await _post(router_port, key, ABSENT, alias)
        assert resp.status_code == 404, resp.text
        body = resp.json()["error"]
        assert body["code"] == "endpoint_not_supported"
        assert f"{tag}-{router_port}" in body["message"], \
            "the owner's pin is not the caller's choice, so the pool answers the named exclusion"
        assert _paid_for(tag, ABSENT) == 0
    finally:
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_the_count_tokens_estimate_survives_the_exclusion():
    """§9 outlives #327: when every host that could count has proven the count route absent, the
    context-budget UI still gets the router's own number marked as estimated, not the exclusion's 404.
    #311 kept that by accident — it passed such candidates over inside the walk, where the estimate is
    written — so this is the case that proves the exclusion did not quietly replace an answer."""
    tag, port, router_port = "count-absent", _free_port(), _free_port()
    model = f"matrix-count-{uuid.uuid4().hex[:6]}"
    engine = await _start(_origin(tag, model, mounts=False, control_agrees=True, count_absent=True), port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, port, tag, router_port, engine_key=ENGINE_KEY)
        document = await _matrix(server_id)
        assert stored_matrix(document).get("count_tokens") == UNSUPPORTED, \
            "the battery must prove the count door absent for the exclusion to have anything to read"

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                     headers={"Authorization": f"Bearer {key}"}, timeout=30.0) as c:
            resp = await c.post(COUNT, json={"model": model,
                                             "messages": [{"role": "user", "content": "hello there"}]})
        assert resp.status_code == 200, resp.text
        assert resp.json()["estimated"] is True, "the §9 answer, not a 404 about the excluded host"
        assert resp.json()["input_tokens"] > 0
        assert _paid_for(tag, COUNT) == 0, \
            "the estimate is the router's own arithmetic: an excluded host is not dialled for it"
    finally:
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_two_ruled_out_servers_are_both_named_and_neither_is_asked():
    """The refusal lists every candidate the verdict excluded, so the operator sees the whole picture and
    knows which rows to refresh — and neither host pays for a probe."""
    a, b, router_port = "ruled-a", "ruled-b", _free_port()
    port_a, port_b = _free_port(), _free_port()
    model = f"matrix-two-{uuid.uuid4().hex[:6]}"
    engines = [
        await _start(_origin(a, model, mounts=False, control_agrees=True), port_a),
        await _start(_origin(b, model, mounts=False, control_agrees=True), port_b),
    ]
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        for tag, port in ((a, port_a), (b, port_b)):
            server_id = await _create_server(admin_id, port, tag, router_port, engine_key=ENGINE_KEY)
            await _premise(server_id, authenticated=True)

        resp = await _post(router_port, key, ABSENT, model)
        assert resp.status_code == 404, resp.text
        message = resp.json()["error"]["message"]
        assert f"{a}-{router_port}, {b}-{router_port}" in message, \
            "both names, in one sorted list: a partial answer invites a partial refresh"
        assert _paid_for(a, ABSENT) == 0 and _paid_for(b, ABSENT) == 0
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)


async def test_a_route_that_answered_on_a_real_request_outranks_the_verdict():
    """#305's rule — a route verdict must not remove a machine on its own — enforced against #233's
    memory: once this engine has answered the route on a live request, the stored `unsupported` decides
    nothing."""
    tag, port, router_port = "outranked", _free_port(), _free_port()
    model = f"matrix-outrank-{uuid.uuid4().hex[:6]}"
    engine = await _start(_origin(tag, model, mounts=False, control_agrees=True), port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, port, tag, router_port, engine_key=ENGINE_KEY)
        await _premise(server_id, authenticated=True)

        first = await _post(router_port, key, ABSENT, model)
        assert first.status_code == 404 and _paid_for(tag, ABSENT) == 0

        # What a live answer leaves behind (#234 Part 2 records it as `route_answered`, and #311 reads
        # it): the engine took the route, which is a fact about the engine rather than about a probe.
        route_gaps.route_answered(server_id, ABSENT)
        _reset(tag)
        asked = await _post(router_port, key, ABSENT, model)
        assert asked.status_code == 404, asked.text
        assert _paid_for(tag, ABSENT) >= 1, "a real answer outranks the stored verdict"
        assert "route probe" not in asked.json()["error"]["message"]
    finally:
        route_gaps.clear()
        await _shutdown(engine, router)
