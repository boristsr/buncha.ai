"""One outbound client per inference server, reused across requests (#529).

Before this module, every dispatch attempt built its own `httpx.AsyncClient`: `build_client` on the way
to the engine, `aclose` on the way out of it, at some 50 places that were each responsible for not
forgetting. That construction is the largest single piece of per-request work measured on the path —
89.6 → 180.9 req/s and 11.59 → 5.94 ms of router CPU per request without it, on a four-engine
simulated fleet, with the same shape on streaming (82.7 → 144.6 req/s) and no dependence on fleet size
because it is per-request work (#529's ruling, measurement on #447's correction comment). So the client
is now built once per (server, credential shape) and handed out.

Per-attempt construction was not an oversight, though, and this module exists because the three things it
was quietly providing have to be given back on purpose.

**1. Who closes it.** Closing stays real and stops being the dispatcher's job. A call site asks with
:func:`client_for`, gets a :class:`ClientHandle`, and :meth:`ClientHandle.release` when it has finished
with the response — including the streaming case, where the answer outlives the dispatch function and
the handle travels into the generator exactly as the client did. What actually aborts an abandoned
upstream request is `resp.aclose()` (the tunnel transport turns that into the agent's `cancel` frame and
the HTTP transport drops the connection), and that stays at every one of those sites. The close itself
belongs to three owners: a server row going away or being switched off (:func:`close_server`, plus the
ORM hook below, which is what notices), a tunnel link falling (`tunnel/endpoint.py` says so — that one is
not a database write), and the process stopping (:func:`close_all`, in the lifespan). An entry whose last
holder has not released it yet is *retired*, not closed: the request in flight keeps the client it was
given, and the close happens when it hands it back. Nothing here makes a client unclosable, and nothing
here drops a close on the floor.

**2. What ceiling it implies.** A reused client owns a connection pool, and a pool has a maximum.
`proxy/transport.py::upstream_limits` derives it from the server's `max_concurrent` — the ceiling the
operator did configure — with headroom for the router's own unadmitted traffic, so the number an operator
set is the number that binds, and a health probe can never be told that a busy engine is a sick one.
`max_concurrent == 0` stays unlimited, because that is what #697 ruled that value means.

**3. How a Settings edit reaches a built object.** Some settings are read where they are used and need
nothing; three of them (`config.TRANSPORT_CONSTRUCTION_SETTINGS`) are read once, at construction, and are
then baked into a live client. Those bump a counter, and a cached entry stamped with an older value of it
is retired, so the next dispatch rebuilds it. `tests/test_upstream_clients.py` checks the list against
the source of the two transport modules, so a fourth construction-time read cannot join the build without
joining the invalidation.

What replaced per-attempt construction is therefore the same two properties, by different machinery: a
client never dials a fact that has stopped being true, and a settings edit reaches the next request.

**Why the cache needs no lock and no generation counter.** Building a client is synchronous, so no other
task can be between the lookup and the store of an entry. And an entry is validated against the row it
was built for on **every** acquisition (`_identity` plus the revision), rather than once when it was
stored — which is why this cache can retire entries from a flush hook without the two-generation dance
`proxy/admission_cache.py` needs: a stale entry is not *served* after a write, it is replaced at the next
use, and a request whose row was already stale would have dialed the old address under the old design
too. The loop a client was opened on is checked by the same look (`_serves_now`), because a connection
pool belongs to its loop and a probe path does not always run on the serving loop.

**What is not shared.** One entry per (server, protocol), because a stored engine key rides the client as
a default header and the header's *name* depends on which wire is being spoken (#163 Phase 2) — a
server's OpenAI door and its Messages door are two clients. Nothing else about a client varies by
request: the caller's headers are merged per request by `proxy/router.py`, the response belongs to the
caller, and the cookie jar deliberately remembers nothing (`transport.NoStoreCookieJar`). The engine key
is decrypted when the client is built and then lives in that client's default headers until the entry is
retired — one plaintext copy per keyed server in this process, where before it was one plaintext copy per
request in flight. `docs/security.md` §10 carries that boundary.

**Per-worker, like everything else in-process here** (`docs/routing.md` §13, `docs/security.md` on the
key cache). An entry built by this worker is retired by this worker's writes; another worker's entry for
a server that has just been deleted lives until that worker rebuilds it or stops. It can never *route* on
a stale fact — that is what the per-acquisition identity check is for — so what the window costs is an
idle pool of keepalive sockets, and closing it across workers would be #839's shared-epoch mechanism
extended to `Setting` rows, which #630 explicitly ruled out of that cache's watched set.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session as SyncSession
from sqlalchemy.orm.attributes import get_history

from ..config import runtime_revision
from ..logging_config import get_logger
from ..models import Server
from .protocols import OPENAI
from .transport import ServerClient, build_client, upstream_limits

log = get_logger("upstream_clients")

# The columns whose write means "nobody will ask for this server's client again".
#
# Deliberately **not** the columns a client was built from. `engine_url`, `connect_mode`,
# `engine_api_key_enc` and `max_concurrent` are re-checked against the row on every acquisition (that is
# `_identity` below), so an edit to one of those is noticed the moment anyone next needs the client — a
# hook would only close it a few microseconds earlier, and a hook that fired on every `Server` write
# would throw away a working pool on each health-cycle status flip for that no benefit. What a hook is
# needed for is the opposite case: a row that has gone away or been switched off is never dispatched
# again, so nothing ever acquires its client again, and without a notice its pool would sit open until
# this process stopped.
_GONE_OR_OFF = ("enabled", "deleted_at")

# ------------------------------------------------------------------ the cache
# Keyed by (server id, credential shape). `engine_api_key_enc` is never part of a key or a log line: it
# is secret material, and it appears in the identity tuple only for the comparison below.
_entries: dict[tuple[int, str], _Entry] = {}
# Retired entries that are already idle: closed by the next `_close_ready` (any acquisition, or
# shutdown). A list rather than an immediate close because the ORM hook that finds them is synchronous.
_ready: list[_Entry] = []


class _Entry:
    """One live client, what it was built from, and who is holding it."""

    __slots__ = ("client", "identity", "loop", "protocol", "retired", "revision", "users")

    def __init__(self, client: ServerClient, protocol: str, identity: tuple[Any, ...],
                 revision: int, loop: asyncio.AbstractEventLoop) -> None:
        self.client = client
        self.protocol = protocol
        self.identity = identity
        self.revision = revision
        # The loop this client's connection pool was opened on — the fourth thing a reused client has to
        # re-check, for the reason in `_serves_now`.
        self.loop = loop
        self.users = 0
        self.retired = False


class ClientHandle:
    """One caller's right to use a server's client (#529).

    Acquired by :func:`client_for`, given back by :meth:`release`. The handle is what lets a request hold
    a client across an await — a whole SSE stream, which is the case that matters — without anyone being
    able to close it out from under the stream. `.client` is the `httpx.AsyncClient` itself; the handle
    carries the bookkeeping so no call site has to.
    """

    __slots__ = ("_entry", "client")

    def __init__(self, entry: _Entry) -> None:
        self._entry: _Entry | None = entry
        self.client = entry.client

    async def release(self) -> None:
        """Give the client back, closing it if it was retired while this handle held it.

        Idempotent, because the dispatch loop's failure arms are a place where a double release is one
        edit away from happening, and a double release must not mean a closed client under someone else.
        """
        entry, self._entry = self._entry, None
        if entry is None:
            return
        entry.users -= 1
        if entry.retired and entry.users == 0:
            await _close(entry)

    async def __aenter__(self) -> ClientHandle:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.release()


def _identity(server: Server) -> tuple[Any, ...]:
    """What this client was built from, so a reused one can be proved still correct.

    Every input `proxy/transport.py::build_client` reads, and nothing else: the row may move for a
    hundred reasons this client does not care about (`last_seen_at`, a health verdict, a label), and
    replacing a working pool for those is churn, not freshness.

    `engine_api_key_enc` enters as the **ciphertext**, which is the right thing to compare because it is
    the thing `build_client` reads. A save that leaves the key field alone does not rewrite it (the
    blank-field rule the admin form and the config API both implement), so an unrelated edit cannot
    churn the pool; restating the field does produce a new token, and rebuilding for that is the point;
    and rotating `engine_secret` rewrites every ciphertext once (`engine_key_migration`), which rebuilds
    one client per server and is correct to do so, since the client it replaces decrypted under the
    retired secret.
    """
    return (
        server.connect_mode,
        server.engine_url,
        server.engine_api_key_enc,
        server.max_concurrent,
    )


def _serves_now(entry: _Entry, server: Server, identity: tuple[Any, ...], revision: int) -> bool:
    """May this cached entry answer a request from *here, now*?

    The first three tests are #529's freshness rule: an entry built for a different address, credential or
    ceiling, or under a retired settings generation, is not this server's client any more.

    The fourth is what the probe paths made load-bearing. An `httpx.AsyncClient` is not a factory — its
    pool holds live connections, and anyio binds those, and the locks around them, to the event loop that
    opened them. Handing that client to a coroutine running on a different loop raises
    `RuntimeError: Event loop is closed` (or `... bound to a different event loop`) from somewhere deep in
    the transport, which the dispatch walk records as an aborted attempt. While only the dispatch loop used
    the cache this could not happen, because the dispatch loop runs on the app's loop and the app's loop is
    the only one in a serving process. Now that discovery, the load-state read, the warmth probe and a
    benchmark run acquire through here too, a caller on a loop of its own — a `asyncio.run` in a seeding
    helper, a script, a thread that spins up a loop to reconcile something — would leave the cache holding
    a client that every later request on the real loop inherits. That is not a slow leak and not something
    an operator could fix from the panel: it is one poisoned entry per server until the process restarts, so
    the loop is checked, not assumed.
    """
    return (
        entry.identity == identity
        and entry.revision == revision
        and entry.loop is asyncio.get_running_loop()
    )


async def client_for(server: Server, protocol: str = OPENAI) -> ClientHandle:
    """The client for one server, building it if this process has no current one.

    Raises what `build_client` raises — `EngineKeyUnreadable` (#247) and `httpx.InvalidURL` (#260) — from
    exactly the moment the caller asked, which is where every call site already catches them. Nothing is
    cached for a server whose credential cannot be read, so a key that became unreadable still refuses on
    every attempt instead of being remembered as working.
    """
    await _close_ready()
    revision = runtime_revision()
    identity = _identity(server)
    key = (server.id, protocol)
    entry = _entries.get(key)
    if entry is not None and not _serves_now(entry, server, identity, revision):
        # Stale by construction: built for a different address, credential, ceiling, settings generation,
        # or event loop. Retired here, closed when its last holder lets go.
        _retire(key, entry)
        entry = None
    if entry is None:
        client = build_client(server, protocol)
        entry = _Entry(client, protocol, identity, revision, asyncio.get_running_loop())
        _entries[key] = entry
        # The operator-facing statement of #529's second obstacle: this is the ceiling the router will
        # actually hold against this engine, and it is one line to read beside the `max_concurrent` the
        # operator set. `max_connections=None` is httpx's unlimited, which is what `max_concurrent: 0`
        # means (#697). Neither the credential nor the engine URL is logged: `_identity` carries them for
        # comparison, and `engine_url` names a host an operator may consider private (#275).
        log.debug("upstream_client_built", server_id=server.id, protocol=protocol,
                  max_connections=upstream_limits(server).max_connections)
    entry.users += 1
    return ClientHandle(entry)


@asynccontextmanager
async def shared_client(server: Server, protocol: str = OPENAI) -> AsyncGenerator[ServerClient]:
    """`async with shared_client(server) as client:` — the shape for a caller that keeps it for one job.

    The probe paths (discovery, load state, a warm probe, a benchmark run) read this way: nothing they do
    outlives the call, so the block can give the handle back. The dispatch loop cannot use it, because
    its answer outlives the function: that one holds a :class:`ClientHandle` from :func:`client_for`.
    """
    handle = await client_for(server, protocol)
    try:
        yield handle.client
    finally:
        await handle.release()


async def close_server(server_id: int) -> None:
    """This server is gone, switched off, or its link is down: give its clients back.

    Idle entries close here; an entry a request is still holding closes when that request releases it.
    """
    for key in [k for k in _entries if k[0] == server_id]:
        _retire(key, _entries[key])
    await _close_ready()


async def close_all() -> None:
    """Shutdown: close every client this process opened, held or not.

    Called from the lifespan after the background loops are cancelled and the request log is flushed. By
    then uvicorn has drained, so a handle should already be released; an entry still held at this point
    is a stream that outlived the drain, and closing under it is the last thing a stopping process can
    usefully do with it. That is the one place this module closes over a holder, so it is done explicitly
    here rather than by the retire path: :func:`close_server` deliberately waits, and doing the same on
    shutdown would leave a socket open to somebody's engine in a process that has said goodbye.
    """
    held = [e for e in _entries.values() if e.users]
    for key in list(_entries):
        _retire(key, _entries[key])
    await _close_ready()
    for entry in held:
        await _close(entry)


def _note_server_write(server: Server) -> None:
    """Retire one server's clients because its row says it is gone or switched off.

    Synchronous: it marks the entry retired and queues the close, which happens on the next acquisition
    or at shutdown. The flush hook below is the only caller today — a bulk statement is caught by
    :func:`_do_orm_execute`, which is why no write path has to remember this — and it is a separate
    function because the two hooks describe different facts about the same row.
    """
    for key in [k for k in _entries if k[0] == server.id]:
        _retire(key, _entries[key])


def stats() -> dict[str, Any]:
    """What this process is holding, for a test or a diagnosis."""
    return {
        "entries": len(_entries),
        "held": sum(1 for e in _entries.values() if e.users),
        "holders": sum(e.users for e in _entries.values()),
        "retired_awaiting_close": len(_ready),
        "servers": len({k[0] for k in _entries}),
    }


# ------------------------------------------------------------------ internals
def _retire(key: tuple[int, str], entry: _Entry) -> None:
    """Take an entry out of service, and queue the close if it can be closed now.

    A retire is idempotent, and a later acquisition can never see a retired entry: it leaves `_entries`
    here, so the next `client_for` builds fresh, while whoever already holds it keeps the client it was
    given until it releases.
    """
    if _entries.get(key) is entry:
        del _entries[key]
    if entry.retired:
        return
    entry.retired = True
    if entry.users == 0:
        _ready.append(entry)


async def _close(entry: _Entry) -> None:
    """Close one entry's client, never raising into whoever triggered it."""
    if entry.loop is not asyncio.get_running_loop():
        # The client belongs to a loop that is not running this code, and an anyio resource cannot be
        # closed from outside the loop that created it — `aclose()` would raise exactly the error the
        # acquisition check exists to avoid. There is nothing to do about the sockets but stop holding the
        # object: the entry is already out of `_entries`, and when the last reference goes the interpreter
        # closes the transport with the loop it knows. Logged at debug because the honest statement is
        # "abandoned", not "failed": this is the loop-affinity rule in `_serves_now` being paid for.
        log.debug("upstream_client_close_skipped", protocol=entry.protocol,
                  reason="built on another event loop")
        return
    try:
        await entry.client.aclose()
    except Exception as exc:  # a failed close is not the caller's fault and not a reason to fail a request
        log.warning("upstream_client_close_failed", protocol=entry.protocol, error=repr(exc))


async def _close_ready() -> None:
    if not _ready:
        return
    pending = list(_ready)
    _ready.clear()
    for entry in pending:
        await _close(entry)


# ------------------------------------------------------------------ write hooks
def _moved(server: Server) -> bool:
    """Did this flush write one of the columns that means *gone* or *off*?

    `get_history` is the question SQLAlchemy asks itself before issuing the UPDATE, so "assigned but
    unchanged" and "not written" agree with the database by construction — the same discipline
    `proxy/admission_cache.py::_wrote` uses, for the same reason.
    """
    if server.__dict__.get("_sa_instance_state") is None:
        return False
    return any(get_history(server, key).has_changes() for key in _GONE_OR_OFF)


def _after_flush(session: SyncSession, _flush_context: Any) -> None:
    for obj in session.dirty:
        if isinstance(obj, Server) and _moved(obj):
            _note_server_write(obj)
    for obj in session.deleted:
        if isinstance(obj, Server):
            _note_server_write(obj)


def _do_orm_execute(state: Any) -> None:
    """A bulk `update()`/`delete()` on servers is not narrowed, so retire everything.

    The tombstone path writes `deleted_at` this way, and #630 measured that such a statement produces no
    `session.deleted` entry at flush — a hook watching only flushes would keep a client for a server that
    has just been erased. Guessing conservatively here costs a rebuild of clients that were still fine.
    """
    if not (state.is_update or state.is_delete):
        return
    table = getattr(state.statement, "table", None)
    if getattr(table, "name", None) != "server":
        return
    for key in list(_entries):
        _retire(key, _entries[key])


_registered = False


def register_write_hooks() -> None:
    """Watch every session in this process for a server going away (#529's close owner).

    Same mechanism as `proxy/admission_cache.py::register_write_hooks`: a class-level listener on the
    sync `Session` covers the request path, the background loops, and the async sessions (`sqlmodel`'s
    `AsyncSession` wraps a sync one and takes no ORM events itself). Idempotent.
    """
    global _registered
    if _registered:
        return
    event.listen(SyncSession, "after_flush", _after_flush)
    event.listen(SyncSession, "do_orm_execute", _do_orm_execute)
    _registered = True
