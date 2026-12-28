"""#529: one outbound client per inference server, and the three properties that buys back.

The gain is measured and real — 89.6 → 180.9 req/s, 11.59 → 5.94 ms of router CPU per request, with
the same shape on streaming (#529's ruling, quoting the corrected #447 numbers). The risk is
different: a client built per dispatch attempt was *accidentally* correct about three things, and a
cache has to be correct about them on purpose. So this file is organised around those three, plus the
one leak reuse opens that no test was ever written for, and a guard that keeps the fourth from rotting.

**Reuse (the point of the change).** One client per `(server, credential shape)`, and construction is
counted, not timed: a stopwatch on a loaded CI box is the wrong instrument, and #628 established the
counting pattern in `tests/test_upstream_ssl_context.py`.

**Freshness.** A cached client must never dial a fact that has stopped being true. Each of the three
ways a client's construction inputs move — the row's address, the row's credential, a Settings edit —
gets its own test, because they are invalidated by three different mechanisms (a per-acquisition
identity check, the same check, and a revision counter) and a change that breaks one of the three is
invisible to the other two.

**Closing.** A client that is reused cannot be closed by whoever was using it, so the owners are the
server going off, the tunnel link falling, and shutdown. The interesting case is the one the design
could easily get wrong: an entry retired *while a stream is holding it* must not be closed under that
stream, and must not be forgotten either.

**Cookies.** While each attempt had its own jar, an engine's `Set-Cookie` died with the attempt.
Sharing a client shares the jar, and the cookie would then travel from one caller to the next on the
router's own origin. `tests/test_response_headers.py` (#267) covers the other direction — an engine's
cookie reaching a caller — and neither test can catch the other's regression.

The two fleet tests at the bottom are the only ones that drive the real dispatch walk; everything
above works at the seam the walk uses, because cache semantics do not need uvicorn to be wrong about.

The first commit of #529 moved the dispatch walk and deliberately left the router's own probe traffic —
the health cycle, discovery, the warmth probe, the load-state read, a benchmark press, and the realtime
door — building a client per call, because giving a shared client back is a different obligation from
closing one you made, and #529's ruling did not settle which door owns that. The amendment (26583)
ruled it: the probe paths use the cache too, through `shared_client`, and the realtime door releases its
handle at every exit of its attempt. Those paths are what the first section of this file covers, and
section 8 is the matching source guard: nothing engine-facing may build a client again.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import update as sa_update

from buncha_ai.config import (
    TRANSPORT_CONSTRUCTION_SETTINGS,
    bump_runtime_revision,
    get_settings,
    runtime_revision,
)
from buncha_ai.db import get_session_factory
from buncha_ai.engine_keys import EngineKeyUnreadable, encrypt_engine_key
from buncha_ai.models import ConnectMode, Server, ServerStatus, utcnow
from buncha_ai.proxy import upstream_clients
from buncha_ai.proxy.protocols import ANTHROPIC, OPENAI
from buncha_ai.proxy.transport import (
    PROBE_HEADROOM,
    NoStoreCookieJar,
    ServerClient,
    upstream_limits,
)
from buncha_ai.proxy.upstream_clients import shared_client


@pytest.fixture(autouse=True)
async def _cold_cache():
    """No test inherits another test's clients, and none leaves a socket open.

    The cache is process-global, so without this the first test would decide how many constructions
    every later one sees, and a fleet test would inherit a client pointed at a previous test's port.
    """
    await upstream_clients.close_all()
    yield
    await upstream_clients.close_all()


def _server(**fields: Any) -> Server:
    """An unsaved `Server` row with an id.

    `client_for` reads the id (the cache key) and the four construction inputs, and nothing else;
    `build_client` never dials, so no test in this group needs a database or a socket.
    """
    fields.setdefault("id", 7001)
    fields.setdefault("owner_id", 1)
    fields.setdefault("name", "gpu1")
    fields.setdefault("connect_mode", ConnectMode.direct)
    fields.setdefault("engine_url", "http://127.0.0.1:1")
    return Server(**fields)


async def _count_builds(monkeypatch) -> list[tuple[int, str]]:
    """Count constructions through the cache's own seam, delegating to the real builder."""
    built: list[tuple[int, str]] = []
    real = upstream_clients.build_client

    def counting(server, protocol=OPENAI):  # type: ignore[no-untyped-def]
        built.append((int(server.id), protocol))
        return real(server, protocol)

    monkeypatch.setattr(upstream_clients, "build_client", counting)
    return built


# ------------------------------------------------------------------ 1. reuse is what happens
#
# `shared_client` is in this group too, and not by accident: it is the door the router's own unadmitted
# traffic — the health cycle, discovery, the warmth probe, the load-state read, a benchmark press — asks
# through, and those are the paths the first commit deliberately left building their own clients. Same
# cache, same identities, same rules; the only difference is that the helper owns the release because the
# job that asked is over when its block is.


async def test_the_shared_door_reuses_one_client_per_server(monkeypatch):
    """Every probe path, one construction: what #529's remaining half was for.

    The dispatch walk reusing its client proves nothing about the probe paths — they ask through
    `shared_client`, and the point of the amendment (26583) is that a health cycle and a dispatch
    attempt to the same engine are one machine's traffic over one pool. So the count is taken through
    the helper the probes use, across both wires.
    """
    built = await _count_builds(monkeypatch)
    server = _server()

    async with shared_client(server) as first:
        async with shared_client(server) as again:
            assert first is again, "the probe path was handed a client of its own"
        async with shared_client(server, ANTHROPIC) as other_wire:
            assert other_wire is not first

    assert built == [(7001, OPENAI), (7001, ANTHROPIC)]
    assert upstream_clients.stats()["holders"] == 0, "the helper did not give the handle back"


async def test_the_shared_door_gives_back_after_a_body_that_raised():
    """A probe that raises still leaves no holder — the paths that most often break a leak check.

    A cycle that dies is the common case, not the exception: discovery swallows a transport failure and
    `warmth` catches its own, so a holder left by an exception escaping the block would keep a retired
    entry open forever, and it would do it once per failed cycle.
    """
    server = _server()
    with pytest.raises(RuntimeError):
        async with shared_client(server) as client:
            raise RuntimeError("the probe blew up")

    assert upstream_clients.stats()["holders"] == 0
    handle = await upstream_clients.client_for(server)
    assert handle.client is client, "a failed probe lost the pool it was holding"
    assert not handle.client.is_closed, "a failed probe must not close the server's pool"
    await handle.release()


async def test_the_shared_door_leaves_no_holder_when_a_cancellation_hits():
    """Cancellation is the shape of a settings edit landing mid-cycle (#486).

    `close_all()` is called from a synchronous path and from shutdown, and a warm-up task is cancelled on
    reload. Whatever interrupts the block, the acquisition's own exit runs — the helper is
    `@asynccontextmanager`, so that is the mechanism this pins rather than any code at the call sites.
    """
    server = _server()
    task = asyncio.create_task(_hold_shared_until_cancelled(server))
    await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert upstream_clients.stats()["holders"] == 0


async def _hold_shared_until_cancelled(server: Server) -> None:
    async with shared_client(server):
        await asyncio.sleep(30)


async def test_a_settings_edit_reaches_a_probe_that_is_holding_the_old_entry():
    """The invalidation half, at the probe door: a held entry retires, the next block rebuilds.

    The first commit pinned this for the dispatch path. It has to be true at the other door too — a
    long-lived probe loop holding a client through an edit is the case where a stale pool would be read
    as an engine that had gone quiet.
    """
    from buncha_ai.config import bump_runtime_revision

    server = _server()
    async with shared_client(server) as before:
        bump_runtime_revision()
        async with shared_client(server) as after:
            assert after is not before, "the probe kept dialling through a client an edit had superseded"
        assert not before.is_closed, "the entry still being held was closed under its holder"

    assert upstream_clients.stats()["holders"] == 0


async def test_the_same_server_gets_the_same_client(monkeypatch):
    """The whole point, asserted as one construction across three acquisitions."""
    built = await _count_builds(monkeypatch)
    server = _server()

    first = await upstream_clients.client_for(server)
    second = await upstream_clients.client_for(server)
    third = await upstream_clients.client_for(server)
    try:
        assert first.client is second.client is third.client
    finally:
        await first.release()
        await second.release()
        await third.release()

    assert built == [(7001, OPENAI)], "the cache built a client per acquisition, which is #529 undone"
    assert upstream_clients.stats()["holders"] == 0, "a release did not give its hold back"


async def test_each_wire_gets_its_own_client(monkeypatch):
    """One entry per `(server, protocol)`, because the credential's *header name* differs (#163).

    A stored key rides the client as a default header. Folding the two doors onto one client would
    hand an Anthropic-shaped `x-api-key` to the OpenAI door, or the reverse, and an engine that
    ignores an unexpected header answers `401` — or serves unauthenticated work.
    """
    built = await _count_builds(monkeypatch)
    server = _server()

    openai = await upstream_clients.client_for(server, OPENAI)
    anthropic = await upstream_clients.client_for(server, ANTHROPIC)
    again = await upstream_clients.client_for(server, OPENAI)
    try:
        assert openai.client is again.client
        assert openai.client is not anthropic.client
    finally:
        for handle in (openai, anthropic, again):
            await handle.release()

    assert built == [(7001, OPENAI), (7001, ANTHROPIC)]
    assert upstream_clients.stats()["servers"] == 1, "two doors are still one machine"


async def test_release_is_idempotent():
    """The dispatch walk's failure arms are where a double release is one edit away.

    A second release must not decrement a stranger's count: that would close a client another
    request is still streaming on, which is the exact failure this module exists to prevent.
    """
    server = _server()
    handle = await upstream_clients.client_for(server)
    other = await upstream_clients.client_for(server)

    await handle.release()
    await handle.release()
    await handle.release()

    assert upstream_clients.stats()["holders"] == 1
    assert not handle.client.is_closed, "a double release closed a client another handle still holds"
    await other.release()
    # Releasing the last holder of a *live* entry keeps the client open: that is the reuse. Only a
    # retire turns a release into a close, which is what the next two tests pin down.
    assert not handle.client.is_closed


# ------------------------------------------------------------------ 2. a pool has a ceiling


async def test_the_ceiling_comes_from_the_number_the_operator_set():
    """`max_concurrent` plus headroom, so the router's own probes never queue behind inference.

    `httpx.Limits()` — what every per-attempt client had — is *unlimited*, so deriving a ceiling is a
    new bound, not a preserved one. It is derived from the only capacity number Settings has, and the
    headroom is what keeps a health probe on a saturated machine from timing out and being read as a
    sick engine. The assertion is on the pool the requests dial through, not on the object
    `upstream_limits` returned: the wiring is the part that could silently not happen.
    """
    handle = await upstream_clients.client_for(_server(max_concurrent=4))
    limits = upstream_limits(_server(max_concurrent=4))
    assert limits.max_connections == 4 + PROBE_HEADROOM
    assert limits.max_keepalive_connections == 4 + PROBE_HEADROOM
    assert handle.client._transport._pool._max_connections == 4 + PROBE_HEADROOM  # type: ignore[attr-defined]
    await handle.release()


async def test_an_unlimited_server_stays_unlimited():
    """`max_concurrent: 0` means the router does not count (#697) — so no pool ceiling either.

    This is the *no change* branch. A transport cap invented beside a deliberate "no limit" would be
    the hidden ceiling #697 refused to emulate, and the first caller to arrive on a busy machine
    would wait on a number no screen ever showed.
    """
    limits = upstream_limits(_server(max_concurrent=0))
    assert limits.max_connections is None
    assert limits.max_keepalive_connections is None

    handle = await upstream_clients.client_for(_server(max_concurrent=0))
    try:
        # `None` is httpx's unlimited, which httpcore spells `sys.maxsize` rather than enforcing.
        assert handle.client._transport._pool._max_connections == sys.maxsize  # type: ignore[attr-defined]
    finally:
        await handle.release()


async def test_a_tunnel_client_still_has_no_pool_to_bound():
    """The tunnel arm has no pool, so deriving a ceiling there would be a lie about a bound.

    `TunnelTransport` multiplexes onto the agent's one WebSocket (§5); `max_concurrent` is already the
    only ceiling such a machine has ever had. Asserting the shape keeps a future edit from wrapping
    the tunnel client in a pooled HTTP transport and giving the operator a number that does not bind.
    """
    handle = await upstream_clients.client_for(
        _server(connect_mode=ConnectMode.tunnel, engine_url="http://tunnel.invalid")
    )
    try:
        assert not hasattr(handle.client._transport, "_pool")  # type: ignore[attr-defined]
    finally:
        await handle.release()


# ------------------------------------------------------------------ 3. freshness, four ways


async def test_moving_the_engine_url_rebuilds_the_client(monkeypatch):
    """An address edit is seen at the next acquisition, with no hook watching for it.

    #432's ruling is the property, not the mechanism: a dispatch must not dial an engine the operator
    has already replaced. The mechanism here is a per-acquisition identity check rather than a new
    construction, and the retired client is closed on the way past.
    """
    built = await _count_builds(monkeypatch)
    held = await upstream_clients.client_for(_server(engine_url="http://127.0.0.1:5001"))
    old = held.client

    fresh = await upstream_clients.client_for(_server(engine_url="http://127.0.0.1:5002"))
    assert fresh.client is not old
    assert not old.is_closed, "the client was closed while its own dispatch was still holding it"

    await held.release()
    assert old.is_closed, "the retired client was dropped without being closed"
    await fresh.release()

    assert built == [(7001, OPENAI), (7001, OPENAI)]


async def test_replacing_the_stored_key_rebuilds_the_client(monkeypatch):
    """A restated credential must not keep riding the client it was encrypted for.

    The identity tuple compares the *ciphertext*, so three facts decide the behaviour and each is
    asserted here: a save that leaves the key field blank does not rewrite the ciphertext (the rule at
    `admin/web.py` "Engine key: the clear checkbox wipes it" and its twin in `admin/servers.py`), so an
    unrelated edit cannot churn the pool; a field that really is restated produces a new token, and rebuilding for it is right; and
    the rebuild closes the client that carried the old decryption.

    (`engine_key_migration` rewrites every ciphertext when `engine_secret` rotates, which rebuilds one
    client per server. That is a correct rebuild — the old client held the key decrypted under the old
    secret — and it happens once per rotation, not per save.)
    """
    built = await _count_builds(monkeypatch)
    key_one = encrypt_engine_key("sk-one")

    first = await upstream_clients.client_for(_server(engine_api_key_enc=key_one))
    unchanged = await upstream_clients.client_for(_server(engine_api_key_enc=key_one))
    assert unchanged.client is first.client, "an edit that did not move the key rebuilt the pool"

    restated = await upstream_clients.client_for(
        _server(engine_api_key_enc=encrypt_engine_key("sk-two"))
    )
    assert first.client is not restated.client, (
        "a restated key kept riding the client it was encrypted for"
    )

    for handle in (first, unchanged, restated):
        await handle.release()
    assert first.client.is_closed and not restated.client.is_closed

    assert len(built) == 2


async def test_an_unreadable_key_refuses_and_caches_nothing():
    """#247's answer still comes from the moment the caller asked, and nothing is remembered.

    Two properties in one: the error type the walk already catches (`EngineKeyUnreadable` → an
    OpenAI-shaped `server_misconfigured`), and no cached entry — a credential that became unreadable
    must refuse every attempt, not be remembered as the working client built before it broke.
    """
    server = _server(engine_api_key_enc="not-a-fernet-token")
    before = upstream_clients.stats()["entries"]

    with pytest.raises(EngineKeyUnreadable):
        await upstream_clients.client_for(server)

    assert upstream_clients.stats()["entries"] == before
    with pytest.raises(EngineKeyUnreadable):
        await upstream_clients.client_for(server)


async def test_a_construction_time_settings_edit_reaches_a_live_client():
    """Obstacle 3: a timeout baked into a client is stale the moment the page saves a new one.

    Per-attempt construction made this property invisible; the ruling's answer is to keep the property
    and drop the construction, so the invalidation is a counter. This is the test that makes the
    counter load-bearing rather than decorative.
    """
    held = await upstream_clients.client_for(_server())
    old = held.client

    bump_runtime_revision()
    fresh = await upstream_clients.client_for(_server())
    assert fresh.client is not old, "a settings edit did not reach the live client"

    await held.release()
    assert old.is_closed, "the client built under the old value was never closed"
    await fresh.release()


async def test_only_a_construction_time_edit_moves_the_generation():
    """The revision moves for the settings a transport reads at construction, and not otherwise.

    Bumping it on every save would throw away every pool in the process each time an operator touched
    anything — a slower router wearing the same clothes as #529. So the negative half matters as much
    as the positive one, and both go through the real write path rather than the counter itself.
    """
    from buncha_ai.settings_runtime import apply_runtime_settings, reset_runtime_settings

    before = runtime_revision()
    moved = await apply_runtime_settings({"queue_wait_timeout_s": 91})
    assert "queue_wait_timeout_s" in moved, "the control write did not move, so nothing was tested"
    assert runtime_revision() == before, "an unrelated edit retired every outbound client"

    moved = await apply_runtime_settings({"upstream_read_timeout": 42})
    assert "upstream_read_timeout" in moved
    assert runtime_revision() == before + 1

    await reset_runtime_settings()
    assert runtime_revision() == before + 2, "a Reset restores the environment's timeouts too"


async def test_the_per_key_write_doors_move_the_generation_too():
    """The two doors that write the live settings themselves are covered as well as the page.

    `set_runtime_setting` is how the config importer applies one key (`admin/config_io.py`, behind
    `POST /admin/api/v1/config` and the seed file: it acts per key and skips a refused one, #259), and
    `clear_runtime_setting` is how the Settings page's per-key Reset restores a field to the
    environment's value. Both update the cached `Settings` instance directly rather than going through
    `apply_runtime_settings`, so a revision bumped only in the document door would leave a live client
    holding a timeout an import has already replaced — the same regression the ruling names, arriving
    through a door nobody clicks. Both directions are asserted, and asserted on a live client rather
    than on the counter, so a bump that fired before the value moved would still fail.
    """
    from buncha_ai.settings_runtime import clear_runtime_setting, set_runtime_setting

    held = await upstream_clients.client_for(_server())
    old = held.client

    await set_runtime_setting("upstream_connect_timeout", 17)
    assert get_settings().upstream_connect_timeout == 17, "the write door did not apply the value"
    rebuilt = await upstream_clients.client_for(_server())
    assert rebuilt.client is not old, "an imported timeout never reached the live client"
    await held.release()
    await rebuilt.release()

    # Removing the override is as much a construction-time edit as writing one.
    await clear_runtime_setting("upstream_connect_timeout")
    third = await upstream_clients.client_for(_server())
    assert third.client is not rebuilt.client, "the client built under the removed override survived"
    await third.release()

    # And the negative half, through the same door: a setting no transport reads must churn nothing.
    before = third.client
    await set_runtime_setting("queue_wait_timeout_s", 97)
    same = await upstream_clients.client_for(_server())
    assert same.client is before, "an unrelated per-key edit retired the fleet's pools"
    await same.release()
    await clear_runtime_setting("queue_wait_timeout_s")


def test_a_client_built_on_one_event_loop_is_never_handed_to_another():
    """The fourth reason a cached client stops being current: the loop under it stopped being current.

    The amendment that put the probe paths on this cache is what made the loop a fact worth checking.
    While only the dispatch walk asked, every acquisition happened on the app's loop and the loop could be
    assumed. Discovery does not: it runs from wherever a server was created, which for a seeding helper,
    a script, or this repo's own `asyncio.run` harness is a loop that closes when the call is over. What
    that leaves behind is not a leak with a stack trace — it is a perfectly-shaped client in the cache
    whose connection pool belongs to a dead loop, and every later request on the real loop inherits it and
    fails in the transport with `Event loop is closed`. One poisoned entry per server, for the life of the
    process, with nothing in the panel to click.

    Measured across two real loops, because the bug is the loop's and not the code path's.
    """
    server = _server()

    async def acquire_and_let_go() -> ServerClient:
        handle = await upstream_clients.client_for(server)
        client = handle.client
        await handle.release()
        return client

    first = asyncio.run(acquire_and_let_go())  # loop A, closed by asyncio.run on the way out
    assert upstream_clients.stats()["holders"] == 0, "the first loop kept a holder"

    second = asyncio.run(acquire_and_let_go())  # loop B, the one that would serve

    assert second is not first, "a client whose pool belongs to a closed loop was handed to a live one"
    after = upstream_clients.stats()
    assert (after["entries"], after["held"], after["holders"], after["servers"]) == (1, 0, 0, 1)
    # The dead-loop entry is still in the reaper's queue: `_close_ready` pops it at the next acquisition
    # and `_close` declines to close across loops, because an anyio resource cannot be closed from outside
    # the loop that made it. What matters is that it left `_entries` — that dict is what decides what gets
    # served — and it never comes back as a holder, so `close_server` and `close_all` still see it.
    assert after["retired_awaiting_close"] == 1, after

    # And the same entry still answers twice on the loop that owns it — this is loop affinity, not
    # build-every-time.
    async def twice_on_one_loop() -> bool:
        a = await upstream_clients.client_for(server)
        b = await upstream_clients.client_for(server)
        same = a.client is b.client
        await a.release()
        await b.release()
        return same

    assert asyncio.run(twice_on_one_loop()), "one loop built twice for the same server"


# ------------------------------------------------------------------ 4. who closes it


async def test_a_retired_client_waits_for_the_request_holding_it():
    """The design's one hard case: a server switched off mid-stream.

    Closing under the stream would cut a caller's answer in half, so the entry is retired (nobody new
    gets it) and closed when its last holder gives it back. Both halves are asserted: that the client
    is still open while held, and that it *is* eventually closed — a retire that never closes is a
    socket parked at somebody's engine for the life of the process.
    """
    held = await upstream_clients.client_for(_server())
    victim = held.client

    await upstream_clients.close_server(7001)
    assert not victim.is_closed, "the client was closed under the request that was holding it"
    assert upstream_clients.stats()["retired_awaiting_close"] == 0, (
        "a client with a holder was queued for closing"
    )

    replacement = await upstream_clients.client_for(_server())
    assert replacement.client is not victim, "a retired entry was handed out again"

    await held.release()
    assert victim.is_closed, "the retire was never turned into a close"
    await replacement.release()


async def test_shutdown_closes_even_a_client_still_being_held():
    """The one place this module closes over a holder.

    By the time the lifespan calls `close_all`, uvicorn has drained; a handle still out is a stream
    that outlived the drain, and a process that is stopping has nothing better to do with the socket.
    """
    held = await upstream_clients.client_for(_server())

    await upstream_clients.close_all()

    assert held.client.is_closed
    assert upstream_clients.stats() == {
        "entries": 0, "held": 0, "holders": 0, "retired_awaiting_close": 0, "servers": 0,
    }


class _SlowEngine:
    """A local HTTP engine that composes for a moment before answering.

    Deliberately a socket listener rather than a `MockTransport`: the property under test is how
    httpcore's pool behaves when the task awaiting a response head is cancelled, and a transport with
    no pool cannot answer that question. It reads one request, waits `compose_s` — like an engine
    generating an answer — then answers with a two-byte body and closes.
    """

    def __init__(self, *, compose_s: float = 0.15) -> None:
        self.compose_s = compose_s
        self.base = ""
        self.answered = 0
        self._seen: asyncio.Event | None = None
        self._server: asyncio.AbstractServer | None = None

    async def request_seen(self) -> None:
        """Block until the next request has been read off the socket, then re-arm."""
        assert self._seen is not None
        self._seen.clear()
        await asyncio.wait_for(self._seen.wait(), timeout=5)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            assert self._seen is not None
            self._seen.set()
            await asyncio.sleep(self.compose_s)
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\nok")
            await writer.drain()
            self.answered += 1
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError, OSError):
            pass  # the caller hung up mid-compose, which is one of the two cases being tested
        finally:
            writer.close()

    @contextlib.asynccontextmanager
    async def serving(self):  # type: ignore[no-untyped-def]
        self._seen = asyncio.Event()
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        try:
            yield self._server
        finally:
            self._server.close()
            await self._server.wait_closed()


async def test_an_abandoned_attempt_gives_its_connection_back():
    """What replaces `client.aclose()` in the abandon arms has to be enough on its own.

    #264 and #616's abandon arms closed the client, and in direct mode that is what dragged the
    engine's connection down with it. Since #529 the client is shared, so the arms cancel the send and
    leave the pool alone. This asserts the cancellation is a complete abort of the *attempt* without
    being an abort of the *client*:

    * the connection comes back. Five attempts abandoned on a pool one connection wide is the shape
      that would otherwise shrink the derived ceiling to nothing: a slot that never returned would let
      the first abandonment through and block every caller behind it, forever, on a number that
      Settings still shows as `max_concurrent`.
    * the client itself is not closed, because another request is using it.

    The engine noticing the hang-up is not asserted here, only relied on: a connection httpcore has
    dropped *and* reports closed (`is_closed()`, which is why it left `_connections`) is a closed
    socket, and that EOF is what #169 and #322's direct-mode cancellation is made of. The tunnel half
    has always been explicit about it — `TunnelTransport` answers the cancellation with a `cancel`
    frame to the agent.
    """
    engine = _SlowEngine()
    async with engine.serving():
        client = ServerClient(
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            base_url=engine.base,
        )
        try:
            for _ in range(5):
                attempt = asyncio.ensure_future(
                    client.send(client.build_request("GET", "/v1/slow"), stream=True)
                )
                await engine.request_seen()
                attempt.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await attempt

            # One connection allowed, so a leaked slot means this never completes: the timeout is the
            # test failing, not a leniency someone adds later.
            answer = await asyncio.wait_for(
                client.send(client.build_request("GET", "/v1/next"), stream=True), timeout=5,
            )
            await answer.aclose()
            assert not client.is_closed, "an abandon arm closed a client other requests were sharing"
            pool = client._transport._pool  # type: ignore[attr-defined]
            assert pool._max_connections == 1, "the test stopped testing the narrow pool it asserts about"
        finally:
            await client.aclose()


# ------------------------------------------------------------------ 5. cookies do not travel


def _cookie_client(handler) -> ServerClient:  # type: ignore[no-untyped-def]
    return ServerClient(transport=httpx.MockTransport(handler), base_url="http://engine.test")


def _set_cookie_handler(seen: list[str | None]):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "engine_session=abc; Path=/"})

    return handler


async def test_an_engine_cookie_is_never_replayed_on_another_caller():
    """Reuse shares a cookie jar unless someone says otherwise (found while mapping #529).

    The engine is not a party to the callers' privacy: while the client was per-attempt, its
    `Set-Cookie` landed in a jar that died with the attempt. Shared, it would ride the next caller's
    request to the same machine — on the router's own origin, with the router's own credential in the
    default headers.
    """
    seen: list[str | None] = []
    client = _cookie_client(_set_cookie_handler(seen))
    try:
        for _ in range(3):
            response = await client.request("GET", "/v1/chat/completions")
            await response.aclose()
    finally:
        await client.aclose()

    assert seen == [None, None, None], f"an engine cookie travelled to a later caller: {seen}"


async def test_the_quarantine_is_the_jar_and_not_an_absence():
    """The control: a plain `AsyncClient` on the same transport does replay it.

    Without this the test above could be passing because `MockTransport` ignores cookies, and the
    quarantine could rot into a no-op that nothing notices until someone writes the two-caller test
    years later.
    """
    seen: list[str | None] = []
    control = httpx.AsyncClient(
        transport=httpx.MockTransport(_set_cookie_handler(seen)), base_url="http://engine.test",
    )
    try:
        for _ in range(2):
            response = await control.request("GET", "/v1/chat/completions")
            await response.aclose()
    finally:
        await control.aclose()

    assert seen == [None, "engine_session=abc"], (
        f"the control client did not replay the cookie, so nothing here is proven: saw {seen}"
    )


async def test_the_jar_passes_a_cookie_header_it_is_given():
    """The jar stores nothing; it does not strip. Only one of those is #529's job.

    A jar that dropped incoming `Cookie` headers would read the same as this one in the test above —
    nothing replayed — while quietly forwarding less than the transport is asked to carry. So the
    no-op jar is tested against an *incoming* header, not only a stored one.

    On a real request no caller header arrives here at all: #950 drops `cookie` at
    `_forward_headers`, because `lr_session` is set with `path="/"` and a signed-in browser therefore
    sends it on same-origin `/v1` traffic. That boundary is asserted at the far end of the hop in
    `tests/test_api_surface.py`. This test keeps the jar honest about why nothing arrives — the drop
    is upstream of it, not inside it — so a future change that moves the drop into the jar still has
    to say so here.
    """
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200)

    client = _cookie_client(handler)
    try:
        await client.request("GET", "/v1/chat/completions", headers={"cookie": "session=caller"})
    finally:
        await client.aclose()

    assert seen == ["session=caller"]


async def test_the_jar_is_installed_by_construction_not_by_argument():
    """Why `ServerClient` is a subclass: `httpx.Client.__init__` copies whatever jar it is given.

    `Cookies(cookies)` is built from the argument (`_client.py:211`), so passing a no-store jar to
    `cookies=` yields a real jar and a router that replays cookies again with no test failing.
    `isinstance` on a built client is the cheap tripwire for that.
    """
    handle = await upstream_clients.client_for(_server())
    try:
        assert isinstance(handle.client, ServerClient)
        assert isinstance(handle.client.cookies, NoStoreCookieJar)
    finally:
        await handle.release()


# ------------------------------------------------------------------ 6. the list stays true


def test_every_construction_time_setting_is_listed():
    """A fourth `get_settings()` read in a transport constructor must join the invalidation set.

    The set is what `settings_runtime` bumps on and what `client_for` stamps; a construction-time read
    that is not in it is a setting that silently stops reaching a live client — which is exactly the
    regression #529 could ship, and no behavioural test would notice, because the value is correct for
    every client built before the first edit and wrong forever after. So the source of both transport
    modules is parsed and compared with the list, in both directions.
    """
    here = Path(upstream_clients.__file__).parent
    read: set[str] = set()
    for rel in (("transport.py",), ("..", "tunnel", "transport.py")):
        source = here.joinpath(*rel).resolve().read_text(encoding="utf-8")
        read |= set(re.findall(r"\bsettings\.([a-z_][a-z0-9_]*)", source))
        read |= set(re.findall(r"get_settings\(\)\.([a-z_][a-z0-9_]*)", source))

    assert read, "the parse found no settings reads, so it proves nothing"
    unlisted = read - set(TRANSPORT_CONSTRUCTION_SETTINGS)
    assert not unlisted, (
        f"{sorted(unlisted)} are read while building a transport but are not in "
        "config.TRANSPORT_CONSTRUCTION_SETTINGS, so an edit to them would never reach a live client"
    )
    stale = set(TRANSPORT_CONSTRUCTION_SETTINGS) - read
    assert not stale, f"{sorted(stale)} are listed for invalidation but no transport reads them"


# ------------------------------------------------------------------ 7. the write hooks


async def _row(**fields: Any) -> Server:
    """A real `Server` row, because these hooks fire on flushes."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=1, name=f"u529-{uuid.uuid4().hex[:10]}",
            connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:1", **fields,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return server


async def _patch(server_id: int, **fields: Any) -> None:
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(Server, server_id)
        for key, value in fields.items():
            setattr(row, key, value)
        session.add(row)
        await session.commit()


async def test_switching_a_server_off_gives_its_client_back():
    """The close owner the ruling names first: a row going off is never dispatched again.

    Nothing acquires a switched-off server's client, so nothing would ever close it: this hook is the
    difference between "closed on the next request" and "closed when the router restarts".
    """
    server = await _row()
    handle = await upstream_clients.client_for(server)
    assert upstream_clients.stats()["entries"] == 1

    await _patch(int(server.id), enabled=False)

    assert upstream_clients.stats()["entries"] == 0, (
        "disabling a server left its client in the cache with nothing left to close it"
    )
    await handle.release()
    assert handle.client.is_closed, "the queued close never happened"


async def test_deleting_a_server_gives_its_client_back():
    """The row is gone; its pool has no owner but this hook."""
    server = await _row()
    handle = await upstream_clients.client_for(server)

    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(Server, int(server.id))
        await session.delete(row)
        await session.commit()

    assert upstream_clients.stats()["entries"] == 0
    await handle.release()
    assert handle.client.is_closed


async def test_a_bulk_statement_on_servers_retires_everything():
    """#630's measured hole, applied here: a bulk statement produces no `session.deleted` entry.

    Over-retiring costs a rebuild of clients that were fine. Under-retiring keeps a client open for a
    server some maintenance path has just rewritten. Of the two, the conservative side is the one that
    stays correct, and the rebuild is a millisecond.
    """
    one = await upstream_clients.client_for(await _row())
    two = await upstream_clients.client_for(await _row())
    assert upstream_clients.stats()["entries"] == 2

    factory = get_session_factory()
    async with factory() as session:
        await session.exec(sa_update(Server).values(max_concurrent=3))
        await session.commit()

    assert upstream_clients.stats()["entries"] == 0
    await one.release()
    await two.release()
    assert one.client.is_closed and two.client.is_closed


async def test_a_health_cycle_write_keeps_the_client():
    """Churn is not freshness: a write this client does not care about must not empty the cache.

    Discovery writes `status` and `last_seen_at` every cycle, for every server. A hook that watched
    the columns a client was *built from* — or every `Server` write — would rebuild a pool per health
    cycle and spend #529's gain back on bookkeeping, while looking like the safer choice.
    """
    server = await _row()
    handle = await upstream_clients.client_for(server)

    await _patch(int(server.id), status=ServerStatus.online, last_seen_at=utcnow())

    assert upstream_clients.stats()["entries"] == 1
    again = await upstream_clients.client_for(server)
    assert again.client is handle.client
    await handle.release()
    await again.release()


# ------------------------------------------------------------------ 8. nobody else builds one


def test_only_the_cache_builds_an_upstream_client():
    """#529's remaining half, guarded at the source: one builder, one owner of the lifetime.

    The rule this enforces is not stylistic. A call site that calls `transport.build_client` itself gets a
    client the cache cannot see, so it is *outside* every property this file tests: it is not reused, it is
    not retired when the server's address moves, and it is not closed when the server is switched off — it
    is closed only if that call site happens to remember, which is the arrangement #529 replaced. Per-attempt
    construction was never a leak because someone was careful; it was a leak that happened to be closed.

    So the engine-facing constructions allowed anywhere in this repository are: `proxy/transport.py`, which
    defines them; `proxy/upstream_clients.py`, which calls the builder once per (server, wire); and the
    bench that prices the difference, which has to build the old way to have a before-arm. `scripts/` is in
    the scan because a maintenance script that dials an engine is exactly the caller that would otherwise
    opt out of this module unnoticed — and unlike a request-path caller, it has no response to `aclose()`.
    """
    repo = Path(__file__).resolve().parents[1]
    root = Path(upstream_clients.__file__).parent.parent
    builders = {"build_client", "ServerClient"}
    allowed = {
        "packages/router/src/buncha_ai/proxy/transport.py": {"ServerClient"},
        "packages/router/src/buncha_ai/proxy/upstream_clients.py": {"build_client"},
        "scripts/bench_upstream_construction.py": {"build_client"},
    }
    offenders: list[str] = []
    scanned = 0
    for base in (root, repo / "scripts"):
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(repo).as_posix()
            scanned += 1
            for lineno, name in _client_constructions(path):
                if name in builders and name not in allowed.get(rel, set()):
                    offenders.append(f"{rel}:{lineno} calls {name}")

    assert scanned > 100, f"the scan covered {scanned} files, so it proves nothing"
    assert not offenders, (
        "an engine-facing client is built outside `proxy/upstream_clients.py`, so the cache cannot reuse, "
        f"refresh, or close it: {offenders}"
    )


def test_the_http_constructions_that_remain_are_named():
    """The other half of the guard: the `httpx.AsyncClient` calls that stay are listed, not tolerated.

    A notifier posting to a webhook is not inference traffic — it has no server row, no engine credential,
    and no pool worth sharing — so it is correct outside the cache, and the file is in this list to say so
    by name. Adding a *second* entry is the moment to ask which side of that line the new caller is on;
    silently allowing a pattern would leave the guard asserting nothing.

    #683 is that second entry, and the answer is the same side for the same three reasons:
    `notify/channels.py` dials an account's own Discord webhook or Gotify server, which is not a server row
    the router routes inference to and has no engine credential. It could not share a pool if it wanted to —
    the host differs per channel, and the address verdict is per target — and a cached client would keep a
    connection to a recipient an account has since deleted.

    #1160 is the third entry, on the same side for a blunter reason: `admin/mcp_endpoint.py`'s client has no
    socket at all. Its transport is `httpx.ASGITransport` back into this same app, so there is no engine to
    dial, no server row to key on (which is what #529's cache is keyed by), and no address verdict to honour
    — the caller's own Host is re-attached on the request instead. It is also already the sharing this module
    exists to provide: one client per process serves every MCP caller, with the bearer swapped per request in
    `InProcessTransport`, so caching it would add a registry entry for a connection that does not exist.

    #1177 stage 1's peering dial is the fourth, and it is on that same side for the same three reasons: a
    peer's router is not a server row this router routes inference to, it carries no engine credential, and
    the pool is per-peer anyway — the address is another organisation's host, and its verdict is re-run at
    dial time rather than inherited from the invite (#284). A cached client would also keep an open
    connection to a peer an operator has since deleted, which is the opposite of what a tombstone means.

    This scan is package-scoped, unlike the one above. `scripts/loadtest` and `scripts/queue_guard.py`
    dial engines with their own clients by design — they are inference *clients*, and #529's rule is about
    the router proxying to engines it routes to — and `packages/tunnel/src` is a separate deployed package
    whose one outbound WebSocket is its whole design. Constraining those would assert the wrong rule.
    """
    root = Path(upstream_clients.__file__).parent.parent
    http_builders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if any(name == "httpx.AsyncClient" for _, name in _client_constructions(path)):
            http_builders.append(path.relative_to(root).as_posix())

    assert http_builders == [
        "admin/mcp_endpoint.py",
        "notify/channels.py",
        "notify/providers.py",
        "peering/handshake.py",
    ], (
        "the list of non-engine-facing `httpx.AsyncClient` constructions moved; decide which side of "
        f"#529's line the new caller is on before updating it: {http_builders}"
    )


def _client_constructions(path: Path) -> list[tuple[int, str]]:
    """Every call in a file that could be a client being constructed, as `(line, spelled name)`."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            if func.id in {"build_client", "ServerClient", "AsyncClient"}:
                found.append((node.lineno, func.id))
        elif isinstance(func, ast.Attribute) and func.attr == "AsyncClient":
            found.append((node.lineno, ast.unparse(func)))
    return found


# ------------------------------------------------------------- the same properties, end to end
# The tests above work at the seam. These two drive the real dispatch walk through the simulated
# fleet, because the two failures #529 could ship that only the walk can show are a cache that never
# actually reuses on the request path, and a cache that reuses past the truth. They boot uvicorn and
# fake engines, so they are in the long set (`pytest.mark.slow`, #354).
@pytest.mark.slow
async def test_the_dispatch_walk_reuses_one_client_per_server(monkeypatch):
    """Five turns, one construction: the number #529's ruling was written for.

    The ruling's whole case is that `build_client` is per-request work being paid per request. If the
    walk acquired a client in some other way — a helper that still calls `build_client` directly, a
    route added later — the cache would be correct and the throughput win would be zero, and nothing in
    the unit group above would notice. So the count is taken here, at the seam, with the real walk
    driving it.
    """
    from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

    built: list[tuple[int, str]] = []
    real = upstream_clients.build_client

    def counting(server, protocol=OPENAI):  # type: ignore[no-untyped-def]
        built.append((int(server.id), protocol))
        return real(server, protocol)

    monkeypatch.setattr(upstream_clients, "build_client", counting)

    async with sim_fleet(
        engines=[EngineSpec(name="e1", models=("m1",))],
        servers=[ServerSpec(name="gpu", engine="e1", max_concurrent=2)],
        keys=[KeySpec(label="k")],
    ) as fleet:
        for turn in range(1, 6):
            answer = await fleet.chat("k", "m1", turn=turn)
            assert answer.status_code == 200, answer.text

        assert built == [(fleet.server_ids["gpu"], OPENAI)], (
            f"the walk caused {len(built)} client constructions for five turns on one server"
        )
        assert upstream_clients.stats()["entries"] == 1
        assert upstream_clients.stats()["holders"] == 0, (
            "a dispatch finished without giving its client back — the leak #529 must not add to #264"
        )


@pytest.mark.slow
async def test_moving_a_server_reaches_the_next_request():
    """The ruling's freshness property, measured at the engine rather than at the cache.

    The operator edits the address. The next turn must arrive at the new engine, and the old one must
    hear nothing more — which is #432's ruling stated as something an engine can confirm. Counted with
    `agent_turn_count()` throughout: the warm-up probe the router sends is its own traffic, not a
    served turn, and a rig that counted it would pass on the wrong evidence. The fleet's
    two boxes advertise the same model ids, so nothing but the row changes: a walk that kept dialling
    the retired address would be answering correctly and measuring nothing.
    """
    from buncha_ai.db import get_session_factory
    from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

    async with sim_fleet(
        engines=[EngineSpec(name="a", models=("m1",)), EngineSpec(name="b", models=("m1",))],
        servers=[ServerSpec(name="gpu", engine="a", max_concurrent=2)],
        keys=[KeySpec(label="k")],
    ) as fleet:
        first = await fleet.chat("k", "m1")
        assert first.status_code == 200, first.text
        assert fleet.engines["a"].agent_turn_count() == 1
        assert fleet.engines["b"].agent_turn_count() == 0

        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(Server, fleet.server_ids["gpu"])
            row.engine_url = fleet.engines["b"].base
            session.add(row)
            await session.commit()

        second = await fleet.chat("k", "m1", turn=2)
        assert second.status_code == 200, second.text
        assert fleet.engines["b"].agent_turn_count() == 1, (
            "the walk is still dialling the address the row no longer holds"
        )
        assert fleet.engines["a"].agent_turn_count() == 1, "the retired engine was asked again"
