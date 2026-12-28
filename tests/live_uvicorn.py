"""Live uvicorn servers on a port the kernel chose, so a lost port cannot cancel a test (#935).

**Why this exists.** The pattern in 57 test modules was: bind port `0`, read the number back, **close the
socket**, then hand that number to `uvicorn.Config`. Between the close and the bind any other process can take
the number — the suite runs dozens of these at once, and other things run on the machine. When that happens
the failure is not a clean "address in use": `uvicorn.Server.startup()` calls `sys.exit(STARTUP_FAILURE)`, a
`SystemExit` raised *inside a task*, and asyncio's treatment of `SystemExit` cancels the sibling awaits on
that loop. So the code waiting for `server.started` is the thing that dies, and it dies with
`CancelledError`.

Measured on this box by squatting on a port that `def _free_port` had just returned and calling that helper's
own starter:

```text
squatted on port 35585 (the number `_free_port` just handed the test)
_start raised after 0.0s: CancelledError:
Task finished name='Task-2' coro=<Server.serve() ... exception=SystemExit(3)>
```

That is #226's traceback — "a `CancelledError` on an awaited getter, and a `SystemExit` in the chain… the two
signatures may be two causes in one traceback" — from one cause seen from two places. It is also why #932's
failure named a test rather than a mechanism: the mechanism was parked on an abandoned task.

**What this module does about it.** Ask uvicorn for port `0`. The kernel picks the number at bind time,
atomically, so there is no interval to lose a port in: the race is not made rare, it is removed. The number
is read back from the socket uvicorn bound, which is why `start` returns the port instead of taking one, and
why callers start their servers before they build the URLs that point at them.

**Why it does not bind the socket itself and hand it over.** `Server.serve(sockets=[sock])` skips uvicorn's
bind entirely, so the port is known before startup and the race is equally gone. It was the first version of
this module, and it is slow: a server started on a handed-in socket answers the first request in 38 ms
instead of 7 ms, and a probe chain that reuses one client takes **0.299 s where the same chain against a
server that bound its own socket takes 0.007 s** (measured on `fingerprint_engine`, the request sequence
`discover_server` runs per server). Converted files pay that on every registration, so the suite would have
bought reliability with a 3× wall-clock cost on the discovery path. uvicorn's own bind is the fast one, so
this module lets uvicorn bind and reads the number afterwards.

**What this does not fix.** An app whose lifespan raises also reaches `sys.exit(3)`, and that `SystemExit`
still escapes the loop — uvicorn raises it, not this helper, and intercepting it reliably is not possible
because whether the polling loop or the loop-stopping `SystemExit` wins is a race. A dying app should stop
the test. The failure being removed here is the machine refusing a port nobody else wanted.

**What this also restores.** uvicorn puts `server.handle_exit` on SIGINT and SIGTERM for the lifetime of a
server and puts back whatever it captured when it installed (`capture_signals`'s `finally`, `server.py:341`).
Two live servers overlap often in this suite, so the second captures the first's handler and stopping the
second hands a handler for a gone server back; and a task that `stop` cancels after its join window can miss
that `finally` entirely, leaving the stopped server itself as the handler. Either way the process ends up with
SIGTERM pointing at a server whose `should_exit` is `True`, and `sse_starlette` decides "the server is
shutting down" partly from `signal.getsignal(SIGTERM).__self__`, so every streamed answer after that is
cancelled on its first poll: headers, then an empty body (#1165). `_record_signals` and `_release_signals`
close it here because this helper is where a server's lifetime begins and ends — and several modules hand
`stop` a `(server, task)` pair rather than the `Live` they were given, so the backup is keyed on the server,
not carried on the tuple.
"""
from __future__ import annotations

import asyncio
import signal
import socket
import threading
import time
from typing import Any, NamedTuple

import uvicorn
from fastapi import FastAPI

#: How the suite launches uvicorn, so a test server behaves like `main.serve()` (#982).
#:
#: uvicorn ships `proxy_headers=True`, and its middleware rewrites `scope["client"]` from
#: `X-Forwarded-For` whenever the TCP peer is in `forwarded_allow_ips` (default `127.0.0.1,::1`). Every
#: test server here binds loopback, so leaving that on would let a test name the client address with a
#: header while the router's own rule (#443, `net.client_ip`) says an empty `trusted_proxy_cidrs` trusts
#: none — the suite would pass on a behaviour the shipped launch does not have. `main.serve()` passes the
#: same flag; `tests/test_trusted_proxies.py` asserts the two agree.
UVICORN_LAUNCH = {"proxy_headers": False}

#: How long to wait for uvicorn to report `started`. 20 s rather than the 10 s the first version of this
#: helper allowed: #932 saw one failure in four full-suite runs on an 8 vCPU box, and a ceiling a saturated
#: box can reach is not worth keeping whatever else is fixed.
STARTUP_TIMEOUT_S = 20.0

#: The signals uvicorn takes for the lifetime of a server (`uvicorn/server.py:HANDLED_SIGNALS`).
HANDLED_SIGNALS = (signal.SIGINT, signal.SIGTERM)

#: What each signal was before a started server took it, keyed by `id(server)`.
_signal_backups: dict[int, dict[int, Any]] = {}


def _record_signals(server: uvicorn.Server) -> None:
    """Remember the handlers this server is about to replace. Main thread only, as uvicorn is."""
    if threading.current_thread() is not threading.main_thread():
        return
    _signal_backups[id(server)] = {sig: signal.getsignal(sig) for sig in HANDLED_SIGNALS}


def _release_signals(server: uvicorn.Server) -> None:
    """Leave no handler in the process pointing at a server that has been told to exit.

    Two leaks, both measured (#1165). uvicorn restores whatever it captured when it installed
    (`capture_signals`'s `finally`, `server.py:341`), and two live servers overlap often in this suite: the
    second captures the first's handler, so stopping the second hands back a handler for a server that has
    gone. And a task that `stop` cancels after its join window can miss that `finally` entirely, leaving the
    stopped server itself as the handler. `sse_starlette` reads `signal.getsignal(SIGTERM).__self__` as "the
    uvicorn server" and cancels every streamed answer once that server says `should_exit`, so a leftover
    makes later SSE responses headers with an empty body.

    A handler whose owner has not been told to exit is left alone, so this cannot mute a server that is
    still serving. This helper is where a server's lifetime begins and ends, which is why the bookkeeping is
    here rather than in each of the 66 modules that start one.
    """
    backup = _signal_backups.pop(id(server), None) or {}
    for sig in HANDLED_SIGNALS:
        owner = getattr(signal.getsignal(sig), "__self__", None)
        if owner is None or not getattr(owner, "should_exit", False):
            continue
        previous = backup.get(sig)
        previous_owner = getattr(previous, "__self__", None)
        if previous_owner is not None and getattr(previous_owner, "should_exit", False):
            # Handing this back would move the same poison one step earlier: an older server that was
            # already told to exit. The platform default is the honest answer in that case.
            previous = signal.default_int_handler if sig == signal.SIGINT else signal.SIG_DFL
        signal.signal(sig, previous if previous is not None else signal.SIG_DFL)


class Live(NamedTuple):
    """A running server, the task serving it, and **the port it was actually given**."""

    server: uvicorn.Server
    task: asyncio.Task
    port: int


def bound_port(server: uvicorn.Server) -> int:
    """The port a started server holds, read from its own listening socket."""
    try:
        sockets = server.servers[0].sockets
    except (AttributeError, IndexError):
        raise RuntimeError("uvicorn reported `started` with no listening socket to read a port from") from None
    if not sockets:
        raise RuntimeError("uvicorn reported `started` with no listening socket to read a port from")
    return int(sockets[0].getsockname()[1])


async def start(
    app: FastAPI,
    *,
    host: str = "127.0.0.1",
    lifespan: str = "on",
    log_level: str = "warning",
    ssl_certfile: str | None = None,
    ssl_keyfile: str | None = None,
) -> Live:
    """Serve `app` on a kernel-chosen port, and return it with that port (#935).

    `host` defaults to loopback. One test needs a second loopback address (`127.0.0.2`, which is loopback
    but not one of the three names a dependency trusts), so the address is the caller's, not hard-coded —
    the port is still `0`, which is the whole point.

    Pass `lifespan="off"` for a bare app with no startup/shutdown events, exactly as uvicorn means it, and
    `log_level` when the test reads uvicorn's own access log and needs it turned up to see the line.

    `ssl_certfile` / `ssl_keyfile` serve the same port over TLS. They exist for #1212: a peer's address is
    HTTPS-only (`docs/peering.md` §5), so a federation between two routers cannot be observed on plain
    HTTP, and a test that skips TLS is not testing the dial the deployment makes — the certificate
    handshake, the hostname check and the trust store are all inside it.
    """
    config = uvicorn.Config(app, host=host, port=0, log_level=log_level, lifespan=lifespan,
                            ssl_certfile=ssl_certfile, ssl_keyfile=ssl_keyfile,
                            **UVICORN_LAUNCH)
    server = uvicorn.Server(config)
    _record_signals(server)
    task = asyncio.create_task(server.serve())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STARTUP_TIMEOUT_S
    while True:
        if server.started:
            return Live(server, task, bound_port(server))
        if task.done():
            reason = task.exception() if not task.cancelled() else asyncio.CancelledError()
            _release_signals(server)
            raise RuntimeError(
                f"uvicorn finished without starting: {reason!r}. `SystemExit(3)` is uvicorn's "
                f"STARTUP_FAILURE: it raises that when the listen socket cannot be opened or the app's "
                f"lifespan startup fails. Raising inside a task cancels the loop's other awaits, which is "
                f"why this pattern historically surfaced as CancelledError in an unrelated getter "
                f"(#226, #932)."
            )
        if loop.time() > deadline:
            server.should_exit = True
            _release_signals(server)
            raise RuntimeError(
                f"uvicorn had not started within {STARTUP_TIMEOUT_S:.0f}s while its task is still alive: "
                f"a box too slow to bring a server up, not a refused bind"
            )
        await asyncio.sleep(0.05)


def start_blocking(app: FastAPI, *, lifespan: str = "on") -> Live:
    """Serve `app` in a daemon thread, for a **synchronous** test (#939), and return it with its port.

    Some modules run their whole test synchronously — a `TestClient` against the router, or a plain
    `httpx.Client` — and need the mock engine answering on real HTTP from another thread, so that
    per-step `asyncio.run()` calls cannot deadlock against the loop serving it. Those modules cannot use
    `start`, which needs a running loop, so they built the same race by hand: pick a number, release it,
    hand it to `uvicorn.Config`, and start `server.run()` in a thread.

    Same fix, same shape: uvicorn binds port `0` itself, and the number comes back from the socket it
    bound. `.task` is the `threading.Thread` here rather than an `asyncio.Task`, so the teardown is
    `stop_blocking`, not `stop`.
    """
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan=lifespan,
                            **UVICORN_LAUNCH)
    server = uvicorn.Server(config)
    _record_signals(server)
    thread = threading.Thread(target=server.run, daemon=True, name="live-uvicorn")
    thread.start()
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while True:
        if server.started:
            return Live(server, thread, bound_port(server))
        if not thread.is_alive():
            raise RuntimeError(
                "uvicorn's thread exited before the server reported `started`: `SystemExit(3)` is "
                "uvicorn's STARTUP_FAILURE — a listen socket it could not open, or a lifespan startup "
                "that raised (#226, #932)."
            )
        if time.monotonic() > deadline:
            server.should_exit = True
            _release_signals(server)
            raise RuntimeError(
                f"uvicorn had not started within {STARTUP_TIMEOUT_S:.0f}s while its thread is still alive: "
                f"a box too slow to bring a server up, not a refused bind"
            )
        time.sleep(0.05)


def hold_unused_port() -> socket.socket:
    """Bind a TCP port and **keep it bound**, returning the socket; the number is `sock.getsockname()[1]`.

    Some tests need the absence of a server rather than a running one: a row pointing at a port where the
    connection is refused, so a transport failure is what the router sees. Picking a number and releasing it
    does not give that — a stranger can answer there, and the test's transport failure becomes someone else's
    200. Holding the bind is the whole trick: the kernel cannot hand the number to anybody else while this
    socket is open, and a client connecting to it is refused, because nothing ever called `listen`.

    Call `close()` when the test is done, in the same `finally` that stops the servers.
    """
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    return sock


def stop_blocking(*lives: Live | tuple) -> None:
    """Stop servers started by `start_blocking`, and never fail a test over one that would not stop.

    The best-effort rule is the same as `stop`'s: a teardown that raises hides the real failure that
    happened before it. `join` is bounded, because a server stuck in a request must not hang the suite.
    """
    for item in lives:
        if item is None:
            continue
        if isinstance(item, Live):
            server, thread = item.server, item.task
        elif isinstance(item, tuple) and len(item) == 2:
            server, thread = item
        else:
            raise TypeError(
                f"stop_blocking takes a `Live` or a `(server, thread)` pair, not {type(item).__name__}"
            )
        if server is not None:
            server.should_exit = True
        if thread is None:
            continue
        if not isinstance(thread, threading.Thread):
            raise TypeError(
                "stop_blocking takes a thread; an `asyncio.Task` belongs to `stop`, which awaits it"
            )
        thread.join(timeout=5)
        _release_signals(server)


async def stop(*lives: Live | tuple) -> None:
    """Ask each server to exit, and never fail a test over a server that would not be stopped.

    Accepts the `(server, task)` pair as well as a `Live`, because a module converting off its own `_start`
    keeps the shape its teardown already passed (#935), and a helper that rejects it fails tests for the
    wrong reason. `None`, and a pair with `None` in it, is a module that failed before it had a server:
    skipping it is the point. A teardown that raises hides the real failure that happened before it — which
    is how #226's probe leak read as a probe bug. Best-effort is the right shape here.
    """
    for item in lives:
        if item is None:
            continue
        if isinstance(item, Live):
            server, task = item.server, item.task
        elif isinstance(item, tuple) and len(item) == 2:
            server, task = item
        else:
            raise TypeError(
                f"stop takes a `Live` or a `(server, task)` pair, not {type(item).__name__}: passing the "
                f"two handles as separate arguments means `stop(a, b)`, and neither one is a pair"
            )
        if server is not None:
            server.should_exit = True
        if task is None:
            _release_signals(server)
            continue
        if isinstance(task, threading.Thread):
            raise TypeError(
                "stop takes an `asyncio.Task`; a server started by `start_blocking` is stopped by "
                "`stop_blocking`, which joins the thread instead of awaiting it"
            )
        try:
            await asyncio.wait_for(task, timeout=5)
        except (TimeoutError, asyncio.CancelledError, Exception):
            task.cancel()
        if server is not None:
            # After the wait, not before: a server still serving must keep the handler it installed, and
            # this is the point where one that had to be cancelled could have left it behind (#1165).
            _release_signals(server)
