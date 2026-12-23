"""#913: the two structured-decision doors route, walk and remember like every other door.

A decision model is non-generative: the caller sends a `state` plus typed questions and gets typed answers
with calibrated probabilities back, so there is nothing to stream and nothing to parse. What the router has
to get right is therefore not translation but *routing*, and these eight tests are the evidence #913 asked
for:

* a decision request reaches an engine with its body forwarded as sent and its `model` rewritten to the
  concrete id, on **both** doors — vLLM validates these bodies itself (an unknown top-level field is its own
  400), so a router-side schema would only disagree with the engine about what the caller wrote;
* stored per-model generation defaults (#150) do not reach a decision body, because `gen_params` is off on
  this door and a decision model generates nothing;
* the engine's own 400 about a field the caller invented is relayed in the engine's words, and is *not*
  filed as a route gap — one caller's typo must not take the door away from the fleet;
* a model the operator has declared unable for a door is refused by the router *before* any engine is
  contacted (#64), and the two doors are declared separately, because a deployment can mount one shape and
  not the other;
* a chat-only host that answers the door with 404 is walked around rather than ending the search, because a
  capability gap spends no fault attempt (#233);
* the gap is then remembered, and the next caller is refused *before* that host is contacted — the skip
  writes no row, so the row count is the observation (#233 again, and #234 Part 2's `gap_reason`);
* a fleet that mounts the door nowhere says `endpoint_not_supported`, and a model no server offers is
  refused without any engine being asked at all.

Fleet shape follows `tests/test_endpoint_gap_walk.py`, including the #327 wrinkle: a mock that 404s the door
also answers the probe's control path with a plain 200, so the probe battery cannot corroborate the negative
and exclude the host at eligibility before the walk this file measures ever runs.
"""
from __future__ import annotations

import json
import os
import uuid

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

import live_uvicorn
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
)
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.protocols import PROBE_CONTROL_PATH
from buncha_ai.proxy.route_matrix import (
    SOURCE_NATIVE_READ,
    SUPPORTED,
    load_matrix,
    matrix_notes,
    matrix_sources,
    matrix_view,
    stored_matrix,
)
from buncha_ai.routing.log_writer import flush_logs

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
SYSTEMONE = "/v1/systemone"
DECISIONS = "/v1/decisions"

# Every mock advertises the same accumulated list, so candidate resolution really offers all of a test's
# servers: the difference between them is which doors they mount, not which models they carry. Each test
# adds its own id, so the rows it reads back are only its own.
ADVERTISED: list[str] = []


def _advertise() -> dict:
    return {"object": "list",
            "data": [{"id": m, "object": "model", "owned_by": "mock"} for m in ADVERTISED]}


def _model(tag: str) -> str:
    model = f"jev-{tag}-{uuid.uuid4().hex[:6]}"
    ADVERTISED.append(model)
    return model


# --------------------------------------------------------------------------- the bodies
# Both shapes, as a caller writes them. `choice` is TypeSafe's pick-from-described-options; `predicate` is
# OpenAI's name for the same yes/no read. Kept small enough that an assertion can compare them whole.
SYSTEMONE_BODY = {
    "model": "unused",  # replaced per test with the requested id
    "state": "a pull request adds a raw SQL query built from a request parameter",
    "questions": {
        "unsafe": {"type": "noul", "predicate": "the change introduces an injection risk"},
        "severity": {"type": "choice", "criteria": "how serious is it",
                     "options": [{"label": "low"}, {"label": "high"}]},
    },
}
DECISIONS_BODY = {
    "model": "unused",
    "state": "a pull request adds a raw SQL query built from a request parameter",
    "questions": [
        {"name": "unsafe", "predicate": "the change introduces an injection risk"},
        {"name": "severity", "choices": ["low", "high"]},
    ],
}


def _answer(body: dict) -> dict:
    """A decision answer shaped like the real thing: a probability per option, a confidence, diagnostics."""
    return {
        "model": body.get("model"),
        "state": body.get("state"),
        "questions": body.get("questions"),
        # What the engine saw, at the top level. This is the assertion the pass-through contract turns on:
        # the router may rewrite `model` and nothing else, because vLLM rejects a field it does not know.
        "fields": sorted(body),
        "answers": {
            "unsafe": {"probability": 0.93, "confidence": 0.81,
                       "diagnostics": {"label_mass": {"yes": 0.93, "no": 0.07},
                                       "argmax_is_label": "yes"}},
        },
    }


# --------------------------------------------------------------------------- engines
decision_app = FastAPI()


@decision_app.get("/v1/models")
async def _decision_models():
    return _advertise()


@decision_app.post(SYSTEMONE)
async def _systemone(request: Request):
    return _answer(await request.json())


@decision_app.post(DECISIONS)
async def _decisions(request: Request):
    return _answer(await request.json())


# Advertises the model, mounts neither door: Starlette answers 404, which is #233's gap answer.
chat_only_app = FastAPI()


@chat_only_app.get("/v1/models")
async def _bare_models():
    return _advertise()


@chat_only_app.post(PROBE_CONTROL_PATH)
async def _bare_control():
    """A plain 200 on a path nothing mounts, so the probe battery cannot corroborate this host's 404
    and exclude it at eligibility before the walk runs (#327)."""
    return {"ok": True}


# The strict one: answers the doors like vLLM, which rejects an unknown top-level field with its own 400.
# This is the mock that makes #913's "the body is not chat-shaped, so the router's forward-unknown-fields
# behaviour has to be *verified* rather than assumed harmless" an executable claim.
strict_app = FastAPI()


@strict_app.get("/v1/models")
async def _strict_models():
    return _advertise()


async def _strict_door(request: Request):
    body = await request.json()
    unknown = sorted(set(body) - {"model", "state", "questions"})
    if unknown:
        return JSONResponse(
            status_code=400,
            content={"object": "error", "message":
                     f"1 validation error: Extra inputs are not permitted: {unknown[0]}",
                     "type": "InvalidRequestError", "code": 400},
        )
    return _answer(body)


@strict_app.post(SYSTEMONE)
async def _strict_systemone(request: Request):
    return await _strict_door(request)


@strict_app.post(DECISIONS)
async def _strict_decisions(request: Request):
    return await _strict_door(request)


# The misconfigured engine: vLLM answers a decision door with its own complaint when the build cannot
# produce the logprobs a decision's probabilities come from. It says so and nothing else records it, which
# is the gap #913's ruling (comment 28358) closed: relay the sentence *and* leave it on the card.
LOGPROBS_REFUSAL = (
    "Current `logprobs_mode` `raw_logprobs` does not support decision outputs. "
    "Start the server with `--logprobs-mode processed_logprobs`."
)
plain_app = FastAPI()


@plain_app.get("/v1/models")
async def _plain_models():
    return _advertise()


@plain_app.post(SYSTEMONE)
async def _plain_systemone():
    return JSONResponse(
        status_code=400,
        content={"object": "error", "message": LOGPROBS_REFUSAL,
                 "type": "InvalidRequestError", "code": 400},
    )


@plain_app.post(DECISIONS)
async def _plain_decisions():
    """A refusal with no logprobs in it: the same shape of failure, and nothing to record (#913's match
    is on the engine's word, not on the status code)."""
    return JSONResponse(
        status_code=400,
        content={"object": "error", "message": "This model does not support the requested output",
                 "type": "InvalidRequestError", "code": 400},
    )


@plain_app.post("/v1/chat/completions")
async def _plain_chat():
    """A chat door that complains about logprobs: somebody's sampling parameter, not a fact about a
    routed surface, so it must not become a card note on the door beside it."""
    return JSONResponse(
        status_code=400,
        content={"object": "error", "message": "logprobs are not supported with best_of > 1",
                 "type": "InvalidRequestError", "code": 400},
    )


@plain_app.post(PROBE_CONTROL_PATH)
async def _plain_control():
    return {"ok": True}


# --------------------------------------------------------------------------- harness
# Aliased to the helper that reads the port back from the socket uvicorn bound (#939): the servers a test
# needs are still started by the test, it just stops picking numbers nothing held afterwards.
_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


async def _admin_id() -> int:
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int, priority: KeyPriority = KeyPriority.medium) -> str:
    """A fresh key: no pins, so a caller starts from the candidate walk."""
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name=f"jev-key-{uuid.uuid4().hex[:6]}", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=priority,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, name: str) -> int:
    """A direct server, discovered so its model rows exist. Created in call order, so ids encode the
    order the scoring falls back to when nothing else distinguishes the candidates."""
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _set_params(server_id: int, model: str, blob: str) -> None:
    """Stored per-model generation defaults (#150), written straight to the row.

    The admin write path validates the blob; this test is about what routing does with one, so it writes
    the shape the admin path would have produced and skips the form.
    """
    async with get_session_factory()() as session:
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == server_id, ServerModel.model_id == model
        ))).first()
        assert row is not None
        row.params_json = blob
        session.add(row)
        await session.commit()


async def _declare(server_id: int, model: str, declared: dict[str, bool]) -> None:
    """The operator's word about this model's capabilities (#64's `declared` scope), written to the row.

    Straight to storage because the admin route is tested where it lives; what matters here is how routing
    reads the overlay once it exists.
    """
    async with get_session_factory()() as session:
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == server_id, ServerModel.model_id == model
        ))).first()
        assert row is not None
        row.capability_overlay_json = json.dumps({"declared": declared})
        session.add(row)
        await session.commit()


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all())


def _gaps(rows: list[RequestLog]) -> list[RequestLog]:
    return sorted((r for r in rows if r.error_class == "unsupported_endpoint"), key=lambda r: r.id or 0)


async def _post(router_port: int, key: str, path: str, body: dict) -> httpx.Response:
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                 headers={"Authorization": f"Bearer {key}"}, timeout=30.0) as c:
        return await c.post(path, json=body)


# --------------------------------------------------------------------------- the doors
async def _matrix(server_id: int) -> str:
    """The stored route-matrix document, as the card and the REST payload read it."""
    factory = get_session_factory()
    async with factory() as session:
        return await load_matrix(session, server_id)



@pytest.mark.slow  # long set (#354): boots a router and two mock engines
async def test_a_decision_request_reaches_the_engine_with_its_body_forwarded():
    """Both doors proxy, and the router changes the one field it owns: `model`.

    The engine answers with what it received, so the assertions are about the wire: `state` and `questions`
    arrive exactly as the caller wrote them (vLLM's own 400 on an unknown top-level field is the contract
    this must not pre-empt), and `model` arrives as a name the engine actually has — rewritten when the
    caller sent the qualified public id, untouched when they sent the bare one.
    """
    dec = await _start(decision_app)
    dec_port = dec.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        model = _model("serve")
        name = f"jev-{dec_port}"
        await _create_server(admin_id, dec_port, name)

        # The qualified public id is the form a catalog reader sends, and `model` is the one field the
        # router owns on this door: the engine must receive the name it advertises.
        one = await _post(router_port, key, SYSTEMONE, {**SYSTEMONE_BODY, "model": f"{name}/{model}"})
        assert one.status_code == 200, one.text
        echoed = one.json()
        assert echoed["model"] == model, one.text  # rewritten to the concrete id
        assert echoed["state"] == SYSTEMONE_BODY["state"]
        assert echoed["questions"] == SYSTEMONE_BODY["questions"]
        assert echoed["answers"]["unsafe"]["probability"] == 0.93  # the answer is relayed, not reshaped

        # The bare id is the form a single-server caller sends. Same door, same forwarding.
        two = await _post(router_port, key, DECISIONS, {**DECISIONS_BODY, "model": model})
        assert two.status_code == 200, two.text
        assert two.json()["model"] == model
        assert two.json()["questions"] == DECISIONS_BODY["questions"]
        assert two.json()["answers"]["unsafe"]["confidence"] == 0.81

        # Exactly the caller's top-level fields, on both doors: the pass-through is whole, and the router
        # invents nothing.
        assert echoed["fields"] == ["model", "questions", "state"]
        assert two.json()["fields"] == ["model", "questions", "state"]

        # Each spelling is what the ledger records as `model_requested`, so both are read.
        rows = await _rows(model) + await _rows(f"{name}/{model}")
        assert sorted(r.status for r in rows) == [200, 200], [(r.status, r.error_class) for r in rows]
    finally:
        await _shutdown((dec), (router))


@pytest.mark.slow  # long set (#354): a server with stored defaults and a router on the wire
async def test_a_stored_generation_default_never_reaches_a_decision_body():
    """#150's defaults are a *generation* feature, and a decision request generates nothing (#913).

    An operator who set `max_tokens` and `temperature` on the model row for their chat traffic must not
    change what a decision model is asked. The endpoint table's `gen_params` flag is what keeps the two
    apart, and a flag is exactly the kind of thing a later reader flips by accident: the assertion is on
    the fields the engine sees, so flipping it goes red here rather than in someone's probabilities.
    """
    dec = await _start(decision_app)
    dec_port = dec.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        model = _model("params")
        server_id = await _create_server(admin_id, dec_port, f"jev-{dec_port}")
        await _set_params(server_id, model, '{"max_tokens": 64, "temperature": 0.9}')

        for path, body in ((SYSTEMONE, SYSTEMONE_BODY), (DECISIONS, DECISIONS_BODY)):
            got = await _post(router_port, key, path, {**body, "model": model})
            assert got.status_code == 200, got.text
            assert got.json()["fields"] == ["model", "questions", "state"], (
                f"{path} carried an injected generation field: {got.json()['fields']}")
    finally:
        await _shutdown((dec), (router))


@pytest.mark.slow  # long set (#354): a door that answers like vLLM does
async def test_the_engines_own_400_is_relayed_and_is_not_read_as_a_missing_door():
    """The body is not chat-shaped, and that cuts both ways (#913).

    vLLM rejects a top-level field it does not know with a 400, so the router's forward-what-you-were-given
    behaviour has to be checked against a real refusal rather than assumed harmless: the caller gets the
    engine's own words, which is the only text that says *which* field they wrote wrongly.

    The other half matters more. A 400 is a complaint about *this request*, so it must not be filed as a
    route gap — if it were, one caller's typo would stop the fleet answering the door for everybody, which
    is precisely the failure #927 was about.
    """
    strict = await _start(strict_app)
    strict_port = strict.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        model = _model("strict")
        await _create_server(admin_id, strict_port, f"jev-{strict_port}")

        body = {**SYSTEMONE_BODY, "model": model, "temperature": 0.0}
        got = await _post(router_port, key, SYSTEMONE, body)
        assert got.status_code == 400, got.text
        assert "Extra inputs are not permitted" in got.json()["message"], got.text

        rows = await _rows(model)
        assert [(r.status, r.error_class) for r in rows] == [(400, "upstream_4xx")], rows
        assert all(r.gap_reason is None for r in rows), "a caller's typo was remembered as a missing route"
    finally:
        await _shutdown((strict), (router))


@pytest.mark.slow  # long set (#354): a three-server walk with real HTTP 404s
async def test_a_chat_only_host_is_walked_around_on_the_decision_door():
    """A capability gap spends no fault attempt (#233), on this door as on the speech one.

    The incapable host is created first, so it is the one the walk meets. It 404s the door, the search
    walks on to the capable host and serves, and the incapable host's answer is recorded as a route gap —
    a discovery, not a fault.
    """
    chat = await _start(chat_only_app)
    chat_port = chat.port
    dec = await _start(decision_app)
    dec_port = dec.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        model = _model("walk")
        chat_id = await _create_server(admin_id, chat_port, f"jev-chat-{chat_port}")
        await _create_server(admin_id, dec_port, f"jev-dec-{dec_port}")
        key = await _create_key(admin_id)

        got = await _post(router_port, key, SYSTEMONE, {**SYSTEMONE_BODY, "model": model})
        assert got.status_code == 200, got.text

        rows = await _rows(model)
        gaps = _gaps(rows)
        assert len(gaps) == 1, [(r.server_id, r.status, r.error_class) for r in rows]
        assert gaps[0].server_id == chat_id
        assert [r.status for r in rows if r.server_id != chat_id] == [200]
    finally:
        await _shutdown((chat), (dec), (router))


@pytest.mark.slow  # long set (#354): the same walk, twice, to see the memory work
async def test_a_remembered_decision_gap_is_skipped_before_the_host_is_asked():
    """The point of remembering: the second caller never pays for the discovery the first one made.

    A skipped candidate dispatches nothing and logs nothing, so the observation is that the row count does
    not grow (#233). A fresh key is used, because a served request pins that key to its server and a
    pinned request would not walk at all — that would prove the pin instead.
    """
    chat = await _start(chat_only_app)
    chat_port = chat.port
    dec = await _start(decision_app)
    dec_port = dec.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        model = _model("skip")
        chat_id = await _create_server(admin_id, chat_port, f"jev-chat-{chat_port}")
        await _create_server(admin_id, dec_port, f"jev-dec-{dec_port}")

        first = await _post(router_port, await _create_key(admin_id), SYSTEMONE,
                            {**SYSTEMONE_BODY, "model": model})
        assert first.status_code == 200, first.text
        before = _gaps(await _rows(model))
        assert len(before) == 1 and before[0].server_id == chat_id

        again = await _post(router_port, await _create_key(admin_id), SYSTEMONE,
                            {**SYSTEMONE_BODY, "model": model})
        assert again.status_code == 200, again.text

        after = await _rows(model)
        assert len(_gaps(after)) == 1, (
            "the host that already said 'no such route' was asked again: "
            f"{[(r.server_id, r.status, r.error_class) for r in after]}")
    finally:
        await _shutdown((chat), (dec), (router))


@pytest.mark.slow  # long set (#354): a capable engine, declared unable
async def test_a_model_declared_unable_for_the_door_is_refused_before_the_engine_is_asked():
    """The engine here *does* mount the door. Declaring the model unable is what makes the router refuse.

    That is the point of #64's rule and the evidence #913 asked for: an explicit `false` excludes and an
    absent key only ranks last, so a declared fact lets the router decline without asking anybody — and it
    must, because a decision request that reaches a model with no decision head answers an engine's opaque
    501 *after* the machine has been admitted, queued and possibly pinned.

    Nothing here carries a `server_id`: a refusal the router reached from its own table is not that
    machine's error, and #133's per-server error rate must not move for traffic the fleet never saw.

    The `/v1/models` read at the end is the other half of #913's ask — the catalog has to say which doors
    a model answers — and this is the only shape in which it can say so honestly today: the operator's
    declared flag, not an inference from the model's name.
    """
    dec = await _start(decision_app)
    dec_port = dec.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        model = _model("declined")
        server_id = await _create_server(admin_id, dec_port, f"jev-{dec_port}")
        await _declare(server_id, model, {"systemone": False})

        got = await _post(router_port, key, SYSTEMONE, {**SYSTEMONE_BODY, "model": model})
        assert got.status_code == 400, got.text
        err = got.json()["error"]
        assert err["code"] == "capability_not_supported", got.text
        assert "systemone" in err["message"], got.text  # names the capability, not "unsupported task"

        rows = await _rows(model)
        assert all(r.server_id is None for r in rows), [(r.server_id, r.status) for r in rows]
        assert all(r.gap_reason is None for r in rows), "a capability refusal was remembered as a route gap"

        # And the caller can see the fact *before* asking: #913 asks `/v1/models` to say which doors a
        # model answers, and a declared flag is what makes that answer more than a guess.
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20,
                                     headers={"Authorization": f"Bearer {key}"}) as client:
            listing = (await client.get("/v1/models")).json()
        entry = next(m for m in listing["data"] if m["id"].endswith(f"/{model}"))
        assert entry["capabilities"]["systemone"] is False, entry["capabilities"]
    finally:
        await _shutdown((dec), (router))


@pytest.mark.slow  # long set (#354): the same model, able on one door and not the other
async def test_the_two_decision_doors_are_declared_separately():
    """Two flags, because a deployment can mount one door and not the other (#913).

    vLLM serves both shapes; a shim can serve OpenAI's Decisions without TypeSafe's System One, or the
    reverse. One shared flag would make the router either refuse a request it could have served or send one
    it knew would fail, and the refusal would name a capability the caller never mentioned.

    This is also the assertion that a refusal on one door leaves no residue on the other: the served door
    answers, records a normal attempt, and the refused one writes no gap the next caller could inherit.
    """
    dec = await _start(decision_app)
    dec_port = dec.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        model = _model("split")
        server_id = await _create_server(admin_id, dec_port, f"jev-{dec_port}")
        await _declare(server_id, model, {"systemone": True, "decisions": False})

        served = await _post(router_port, key, SYSTEMONE, {**SYSTEMONE_BODY, "model": model})
        assert served.status_code == 200, served.text

        refused = await _post(router_port, key, DECISIONS, {**DECISIONS_BODY, "model": model})
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"]["code"] == "capability_not_supported", refused.text
        assert "decisions" in refused.json()["error"]["message"], refused.text

        rows = await _rows(model)
        ok = [r for r in rows if r.status == 200]
        assert len(ok) == 1 and ok[0].server_id is not None, [(r.status, r.server_id) for r in rows]
        assert all(r.gap_reason is None for r in rows)
    finally:
        await _shutdown((dec), (router))


@pytest.mark.slow  # long set (#354): boots a router and an engine that cannot do the door
async def test_a_fleet_with_no_answer_says_so_without_inventing_one():
    """Two refusals, and neither is allowed to look like the other.

    A model the fleet offers but nowhere implements the door answers 404 `endpoint_not_supported` — the
    honest "this deployment does not offer that" an OpenAI SDK can report. A model no server offers at all
    is refused by the router without contacting an engine, so no attempt row carries a `server_id`: the
    difference between "nobody here has that" and "everybody here failed" is what a caller acts on.
    """
    chat = await _start(chat_only_app)
    chat_port = chat.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        model = _model("nowhere")
        await _create_server(admin_id, chat_port, f"jev-chat-{chat_port}")
        key = await _create_key(admin_id)

        got = await _post(router_port, key, DECISIONS, {**DECISIONS_BODY, "model": model})
        assert got.status_code == 404, got.text
        assert got.json()["error"]["code"] == "endpoint_not_supported", got.text

        absent = f"jev-absent-{uuid.uuid4().hex[:6]}"
        missing = await _post(router_port, key, SYSTEMONE, {**SYSTEMONE_BODY, "model": absent})
        assert missing.status_code == 404, missing.text
        assert missing.json()["error"]["code"] == "model_not_found", missing.text
        # §7: a caller-side 4xx writes no ledger row at all, so "nothing was asked" is observable rather
        # than merely asserted about a column.
        assert await _rows(absent) == []
    finally:
        await _shutdown((chat), (router))


@pytest.mark.slow  # long set (#354): a misconfigured engine, a router on the wire, and two callers
async def test_a_logprobs_refusal_on_a_decision_door_is_relayed_and_recorded():
    """#913, ruled A (comment 28358): relay the engine's sentence **and** leave it on the card.

    Three things are asserted, because the ruling has three parts and each one can break alone:
    the caller gets the engine's own words (§7's pass-through, unchanged); the machine's card says the
    door refused over its logprobs mode, so the next operator reads it without hunting the ledger for the
    one caller who saw it; and the refusal changes nothing about routing — the next caller is dispatched
    to this same host, observed as a second row with a `server_id`, because a note is `native-read` and
    #317's tier rule keeps that source out of candidacy.
    """
    eng = await _start(plain_app)
    eng_port = eng.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        model = _model("logprobs")
        server_id = await _create_server(admin_id, eng_port, f"jev-{eng_port}")

        first = await _post(router_port, key, SYSTEMONE, {**SYSTEMONE_BODY, "model": model})
        assert first.status_code == 400, first.text
        assert first.json()["message"] == LOGPROBS_REFUSAL, (
            "the engine's sentence was not relayed verbatim: " + first.text
        )

        # Recorded, on the card, as a sentence rather than as a verdict.
        raw = await _matrix(server_id)
        assert matrix_notes(raw) != {}, "the door's logprobs complaint was relayed and then forgotten"
        note = matrix_notes(raw)["systemone"]
        assert "logprobs_mode" in note, note
        # This origin mounts the door — the battery settled it from the OPTIONS/400 pair at registration —
        # and the note arriving afterwards must not rewrite that into a refusal or a `native-read` claim.
        assert stored_matrix(raw)["systemone"] == SUPPORTED, (
            "a caller's error sentence changed the verdict, which #317's tier rule forbids"
        )
        assert matrix_sources(raw).get("systemone") != SOURCE_NATIVE_READ, \
            "the note re-sourced a verdict the battery had already answered"
        assert [b["label"] for b in matrix_view(raw)["badges"]] == ["systemone"], (
            "the badge row is the battery's answer alone; a note adds a line, never a badge (#814)"
        )
        assert any("systemone" in line for line in matrix_view(raw)["notices"]), matrix_view(raw)

        # And a refusal this router now remembers is still not a reason to skip the host.
        second = await _post(router_port, key, SYSTEMONE, {**SYSTEMONE_BODY, "model": model})
        assert second.status_code == 400, second.text
        rows = await _rows(model)
        assert len(rows) == 2, [(r.status, r.error_class) for r in rows]
        assert all(r.server_id == server_id for r in rows), (
            "a note took the host out of the walk, which #317's tier rule forbids"
        )
        assert all(r.gap_reason is None for r in rows), "the complaint was filed as a route gap"
    finally:
        await _shutdown((eng), (router))


@pytest.mark.slow  # long set (#354): two refusals that are not this fact
async def test_a_refusal_that_is_not_about_logprobs_records_nothing():
    """The record is narrow on purpose: a door's other 400, and a chat door's logprobs 400, say nothing
    about whether a machine mounts a decision door (#913's note, #317's rule against inferring from text).

    Both refusals are still relayed — that half of §7 applies to every route — and neither leaves a
    sentence on the card, which is what keeps a card from claiming a misconfiguration an engine never
    reported.
    """
    eng = await _start(plain_app)
    eng_port = eng.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        model = _model("norecord")
        server_id = await _create_server(admin_id, eng_port, f"jev-{eng_port}")

        door = await _post(router_port, key, DECISIONS, {**DECISIONS_BODY, "model": model})
        assert door.status_code == 400, door.text
        assert door.json()["message"] == "This model does not support the requested output"

        chat = await _post(router_port, key, "/v1/chat/completions",
                           {"model": model, "messages": [{"role": "user", "content": "hi"}],
                            "logprobs": True})
        assert chat.status_code == 400, chat.text

        assert matrix_notes(await _matrix(server_id)) == {}, (
            "a door's ordinary 400, or a chat door's logprobs complaint, became a card note about a door"
        )
    finally:
        await _shutdown((eng), (router))
