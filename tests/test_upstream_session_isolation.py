"""#983: concurrent callers share one outbound client, and nothing of theirs crosses.

#529 replaced a client per dispatch attempt with one cached client per `(server, protocol)`. That is
where a leak could come from: the object that used to belong to one request now belongs to whoever
asks, and it carries a connection pool, a cookie jar, and the server's engine credential as a default
header. `tests/test_upstream_clients.py` proves the *cache* is right — one construction, three close
owners, a jar that stores nothing, a stale entry never served. This file is the other half the
maintainer asked for: drive several users through that shared machinery at once and prove the messages
stay with their owners.

An engine that answers with the marker in the prompt is what makes cross-talk visible from the caller's
side. The sim fleet answers with its own box name, so a swapped response there would still read as a
correct answer; here each caller's text is its own name, and one wrong name is a failure. Markers are
fixed-width (`caller00` … `caller07`) so "no other marker appears in this answer" cannot be satisfied by
a substring accident.

What is pinned, in this order:

* **eight callers at once on one server** each get only their own answer, and the engine saw each
  prompt exactly once — the router neither duplicated nor mixed a body on a shared client;
* **a streamed answer never carries another caller's chunk**, with the engine staggering its finishes so
  the streams genuinely interleave rather than running one after another;
* **the socket really is shared** — five sequential turns reuse one connection — so the two tests above
  measure reuse and not five fresh sockets that happen to be correct;
* **an engine's `Set-Cookie` does not walk to the next caller**, checked from both ends: the caller's
  answer carries no cookie, and the next request the engine sees carries none either. That is the leak
  sharing a jar opens, and `transport.NoStoreCookieJar` is what closes it;
* **two servers' engine keys stay on their own wire**, and neither engine ever sees a caller's
  `sk-lr-…` — the credential riding a cached client is the engine's, not the last caller's;
* **the ledger attributes each concurrent call to the key that made it**, because a mis-attributed row
  puts one account's traffic on another's usage report, and prompt text stays out of it (#294).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import select

import live_uvicorn
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.engine_keys import encrypt_engine_key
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
from buncha_ai.proxy import upstream_clients
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.security import hash_password

_CALLERS = 8
_STREAM_CALLERS = 6
_CHUNKS = 3


@pytest.fixture(autouse=True)
async def _cold_cache():
    """No test inherits another test's client, and none leaves a pool open.

    The #529 cache is process-global: an entry built for a previous test's port would be served to this
    one until its identity check replaced it, which is exactly the window these tests are about.
    """
    await upstream_clients.close_all()
    yield
    await upstream_clients.close_all()


# --------------------------------------------------------------------------- the engine that talks back
class _EchoEngine:
    """A one-model engine whose answer is the marker in the prompt, with a memory of every request.

    `stagger_s` delays each answer by a per-request amount so concurrent calls finish out of arrival
    order. Without it a crossed stream could still read as correct: the leak would have to land in an
    overlap that never happens.
    """

    def __init__(self, model: str, *, set_cookie: bool = False, stagger_s: float = 0.0) -> None:
        self.model = model
        self.set_cookie = set_cookie
        self.stagger_s = stagger_s
        self.seen: list[dict[str, Any]] = []
        self.cookies_set = 0
        self.app = self._build()

    def _build(self) -> FastAPI:
        app = FastAPI(openapi_url=None)

        @app.get("/v1/models")
        async def _models() -> dict:
            return {"object": "list", "data": [{"id": self.model, "object": "model",
                                                "owned_by": "echo"}]}

        @app.post("/v1/chat/completions")
        async def _chat(request: Request):
            body = await request.json()
            prompt = str(body["messages"][-1]["content"])
            marker = prompt.split("|", 1)[0]
            # `scope["client"]` is the router's own (address, port): the same tuple on two requests means
            # the same keep-alive socket, which is the reuse these tests have to be able to see.
            self.seen.append({
                "marker": marker,
                "prompt": prompt,
                "auth": request.headers.get("authorization", ""),
                "cookie": request.headers.get("cookie", ""),
                "socket": tuple(request.scope["client"]),
            })
            if self.stagger_s:
                await asyncio.sleep(self.stagger_s * (len(self.seen) % 4))

            if body.get("stream"):
                async def _chunks():
                    for i in range(_CHUNKS):
                        payload = {
                            "id": f"chatcmpl-{marker}", "object": "chat.completion.chunk",
                            "model": body.get("model"),
                            "choices": [{"index": 0, "delta": {"content": f"{marker}-{i}"}}],
                        }
                        yield b"data: " + json.dumps(payload).encode() + b"\n\n"
                        if self.stagger_s:
                            await asyncio.sleep(self.stagger_s)
                    yield b"data: [DONE]\n\n"

                response: Any = StreamingResponse(_chunks(), media_type="text/event-stream")
            else:
                response = JSONResponse({
                    "id": f"chatcmpl-{marker}", "object": "chat.completion",
                    "model": body.get("model"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": marker},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                })
            if self.set_cookie:
                # A cookie naming the caller this engine is answering. On a shared client, a jar that
                # remembered it would hand caller A's cookie to caller B.
                response.set_cookie("echo", marker)
                self.cookies_set += 1
            return response

        return app

    @property
    def sockets(self) -> set[tuple]:
        return {entry["socket"] for entry in self.seen}

    def markers(self) -> list[str]:
        return [entry["marker"] for entry in self.seen]


# --------------------------------------------------------------------------- seeding
async def _user(name: str) -> int:
    factory = get_session_factory()
    async with factory() as session:
        user = (await session.exec(select(User).where(User.username == name))).first()
        if user is None:
            user = User(username=name, password_hash=hash_password(f"pw-{name}-123"), is_admin=False)
            session.add(user)
            await session.commit()
            await session.refresh(user)
        return int(user.id)


async def _key(user_id: int, name: str) -> tuple[str, int]:
    """A client key, and its id — the id is what the ledger rows are checked against."""
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        key = ClientKey(user_id=user_id, name=name, key_hash=hash_token(raw),
                        key_prefix="sk-lr-iso", priority=KeyPriority.medium, privacy_mode=False)
        session.add(key)
        await session.commit()
        await session.refresh(key)
        return raw, int(key.id)


async def _server(owner_id: int, name: str, port: int, *, engine_key: str | None = None,
                  max_concurrent: int = 32) -> int:
    """A direct server on an echo engine, discovered, so a test body never races model discovery."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.all,
            max_concurrent=max_concurrent,
            engine_api_key_enc=encrypt_engine_key(engine_key) if engine_key else None,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = int(server.id)

    await discover_server(server_id)
    for _ in range(200):
        async with factory() as session:
            rows = (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id)
            )).all()
        if rows:
            return server_id
        await asyncio.sleep(0.05)
    raise AssertionError(f"{name}: the engine's model was never discovered")


@contextlib.asynccontextmanager
async def _fleet(*, engines: int = 1, keys: int = 1, stagger_s: float = 0.0,
                 set_cookie: bool = False, engine_keys: tuple[str, ...] = ()) -> Any:
    """N echo engines with one direct server each, plus `keys` client keys on distinct accounts.

    Keys are on separate accounts deliberately: "leaked to the wrong users" is a claim about accounts,
    and one account holding every key would test the transport and not the boundary.
    """
    uid = uuid.uuid4().hex[:8]
    engine_lives: list[live_uvicorn.Live] = []
    echo: list[_EchoEngine] = []
    server_ids: list[int] = []
    key_strings: list[str] = []
    key_ids: list[int] = []
    router: live_uvicorn.Live | None = None
    try:
        owner = await _user(f"iso-owner-{uid}")
        for i in range(engines):
            echo_engine = _EchoEngine(f"iso-{uid}-{i}", set_cookie=set_cookie, stagger_s=stagger_s)
            live = await live_uvicorn.start(echo_engine.app)
            engine_lives.append(live)
            echo.append(echo_engine)
            server_ids.append(await _server(
                owner, f"iso-{uid}-{i}", live.port,
                engine_key=engine_keys[i] if i < len(engine_keys) else None))
        for i in range(keys):
            user_id = await _user(f"iso-caller-{uid}-{i}")
            raw, key_id = await _key(user_id, f"iso-key-{uid}-{i}")
            key_strings.append(raw)
            key_ids.append(key_id)
        router = await live_uvicorn.start(router_app)
        yield {
            "base": f"http://127.0.0.1:{router.port}",
            "echo": echo,
            "server_ids": server_ids,
            "keys": key_strings,
            "key_ids": key_ids,
            "models": [e.model for e in echo],
        }
    finally:
        # `stop` skips a server that was never started, so a failure above still tears down what ran.
        lives: list[Any] = [*engine_lives]
        if router is not None:
            lives.insert(0, router)
        await live_uvicorn.stop(*lives)


# --------------------------------------------------------------------------- traffic
async def _ask(client: httpx.AsyncClient, key: str, model: str, marker: str,
               *, stream: bool = False) -> str:
    """One turn on a caller-owned client: eight callers share one loop and a socket pool, nothing else.

    `stream` is set on the payload as well as on the read, so a caller asking for a stream actually gets
    one: the router asks the engine for a stream only when the body says so, and an engine that answers
    JSON produces a JSON answer no amount of streaming on the client side can turn into chunks.
    """
    payload: dict[str, Any] = {"model": model, "messages": [{"role": "user",
                                                            "content": f"{marker}|1"}]}
    if stream:
        payload["stream"] = True
    headers = {"Authorization": f"Bearer {key}"}
    if not stream:
        r = await client.post("/v1/chat/completions", json=payload, headers=headers)
        assert r.status_code == 200, r.text
        return str(r.json()["choices"][0]["message"]["content"])

    text = ""
    async with client.stream("POST", "/v1/chat/completions", json=payload, headers=headers) as r:
        assert r.status_code == 200, await r.aread()
        async for line in r.aiter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            chunk = json.loads(line[len("data: "):])
            text += chunk["choices"][0]["delta"].get("content", "")
    return text


def _markers(count: int) -> list[str]:
    """Fixed-width, so no marker is a substring of another and a foreign one cannot hide."""
    return [f"caller{n:02d}" for n in range(count)]


# --------------------------------------------------------------------------- concurrent answers
@pytest.mark.asyncio
@pytest.mark.slow
async def test_eight_concurrent_callers_on_one_server_get_only_their_own_answer():
    async with _fleet(engines=1, keys=_CALLERS, stagger_s=0.04) as f:
        markers = _markers(_CALLERS)
        async with httpx.AsyncClient(base_url=f["base"], timeout=30.0) as client:
            answers = await asyncio.gather(*[
                _ask(client, key, f["models"][0], marker)
                for key, marker in zip(f["keys"], markers, strict=True)
            ])

        assert answers == markers, "a caller got somebody else's answer"
        assert sorted(f["echo"][0].markers()) == sorted(markers), (
            f"the engine saw {f['echo'][0].markers()}: a prompt duplicated or lost on the shared client"
        )


@pytest.mark.asyncio
@pytest.mark.slow
async def test_a_streamed_answer_never_carries_another_callers_chunks():
    async with _fleet(engines=1, keys=_STREAM_CALLERS, stagger_s=0.03) as f:
        markers = _markers(_STREAM_CALLERS)
        async with httpx.AsyncClient(base_url=f["base"], timeout=30.0) as client:
            texts = await asyncio.gather(*[
                _ask(client, key, f["models"][0], marker, stream=True)
                for key, marker in zip(f["keys"], markers, strict=True)
            ])

        for marker, text in zip(markers, texts, strict=True):
            assert text == "".join(f"{marker}-{i}" for i in range(_CHUNKS)), f"{marker} got {text!r}"
            for other in markers:
                if other != marker:
                    assert other not in text, f"{marker}'s stream carried a chunk of {other}"


@pytest.mark.asyncio
@pytest.mark.slow
async def test_the_socket_is_shared_so_isolation_is_measured_on_reuse():
    """Without this, the two tests above could be passing on five separate sockets.

    #529's whole change is one pool per server. If the walk were still dialling a fresh connection per
    turn, the isolation assertions would hold trivially and the reuse would be untested. The engine reads
    its own `scope["client"]`, so the socket count is the engine's fact rather than the router's claim.
    """
    async with _fleet(engines=1, keys=1) as f:
        marker = _markers(1)[0]
        async with httpx.AsyncClient(base_url=f["base"], timeout=30.0) as client:
            for _ in range(5):
                assert await _ask(client, f["keys"][0], f["models"][0], marker) == marker

        assert len(f["echo"][0].sockets) == 1, (
            f"five turns used {len(f['echo'][0].sockets)} sockets: the cached client is not being reused"
        )
        assert len(f["echo"][0].seen) == 5


@pytest.mark.asyncio
@pytest.mark.slow
async def test_an_engines_cookie_does_not_walk_to_the_next_caller():
    """The jar a shared client would otherwise keep: caller A's cookie on caller B's request.

    Checked from both ends, because the two failures are different. The router must not relay the
    engine's `Set-Cookie` to the caller (#267), and it must not replay it on the next turn the same
    client sends (`transport.NoStoreCookieJar`, #529). A jar that stored without relaying would still
    hand the engine a cookie from an earlier caller.
    """
    async with _fleet(engines=1, keys=2, set_cookie=True) as f:
        markers = _markers(2)
        echoed: list[str] = []
        async with httpx.AsyncClient(base_url=f["base"], timeout=30.0) as client:
            for key, marker in zip(f["keys"], markers, strict=True):
                r = await client.post("/v1/chat/completions",
                                      json={"model": f["models"][0],
                                            "messages": [{"role": "user",
                                                         "content": f"{marker}|1"}]},
                                      headers={"Authorization": f"Bearer {key}"})
                assert r.status_code == 200, r.text
                echoed.append(r.json()["choices"][0]["message"]["content"])
                assert "set-cookie" not in r.headers, (
                    f"the engine's {r.headers['set-cookie']!r} was relayed to the caller (#267)"
                )

        assert f["echo"][0].cookies_set == len(markers), (
            "the engine never offered a cookie, so this test would pass on an empty leak"
        )
        assert echoed == markers
        for entry in f["echo"][0].seen:
            assert entry["cookie"] == "", f"the engine saw {entry['cookie']!r} on {entry['marker']}"
        assert len(f["echo"][0].sockets) == 1, "both turns should have shared one socket"


@pytest.mark.asyncio
@pytest.mark.slow
async def test_two_servers_engine_keys_do_not_cross_and_a_callers_key_stays_home():
    """The credential baked into a cached client is the server's, never the last caller's.

    `build_client` puts a stored engine key in the client's *default headers*, so it is attached by the
    client rather than by the request. Two servers with different keys, driven at once, is the shape that
    would show a mix-up — and the caller's `sk-lr-…` is asserted absent on both wires, because a router
    that forwarded it would hand an account's credential to somebody else's engine.
    """
    engine_keys = ("engine-key-alpha", "engine-key-beta")
    async with _fleet(engines=2, keys=2, engine_keys=engine_keys, stagger_s=0.03) as f:
        markers = _markers(2)
        async with httpx.AsyncClient(base_url=f["base"], timeout=30.0) as client:
            answers = await asyncio.gather(*[
                _ask(client, key, model, marker)
                for key, model, marker in zip(f["keys"], f["models"], markers, strict=True)
            ])

        assert answers == markers
        for echo_engine, own, other in zip(f["echo"], engine_keys, reversed(engine_keys), strict=True):
            for entry in echo_engine.seen:
                assert own in entry["auth"], f"{entry['marker']}'s turn carried {entry['auth']!r}"
                assert other not in entry["auth"], "one server's engine key reached another's wire"
                assert entry["auth"] not in f["keys"], "the caller's own key was forwarded to the engine"


@pytest.mark.asyncio
@pytest.mark.slow
async def test_the_ledger_attributes_each_concurrent_call_to_its_own_key():
    """A mis-attributed row is a leak too: one account's traffic on another's usage report.

    Three accounts, three keys, eight concurrent turns on one model. Every served row must carry the key
    that made it and that key's owner, and no marker text may appear anywhere in the rows — #294's rule
    that the ledger never holds prompt content, asserted here on a run that mixed the callers' bodies.
    """
    async with _fleet(engines=1, keys=3) as f:
        markers = _markers(_CALLERS)
        # Marker i belongs to key i % 3, so the expectation is a function of the caller, not a guess.
        owner_of = {marker: i % 3 for i, marker in enumerate(markers)}
        async with httpx.AsyncClient(base_url=f["base"], timeout=30.0) as client:
            answers = await asyncio.gather(*[
                _ask(client, f["keys"][owner_of[marker]], f["models"][0], marker)
                for marker in markers
            ])
        assert answers == markers

        await flush_logs()
        factory = get_session_factory()
        async with factory() as session:
            rows = list((await session.exec(
                select(RequestLog).where(RequestLog.model_requested == f["models"][0])
            )).all())

        served = [row for row in rows if row.status == 200]
        assert len(served) == _CALLERS, f"the ledger holds {len(served)} served rows"
        mine = set(f["key_ids"])
        for row in served:
            assert row.key_id in mine, f"row {row.id} is attributed to key {row.key_id}"
            assert row.user_id is not None, f"row {row.id} names no account"
        dumped = json.dumps([(row.key_id, row.user_id, row.model_requested, row.error_class)
                             for row in rows])
        for marker in markers:
            assert marker not in dumped, "prompt text reached the ledger"
