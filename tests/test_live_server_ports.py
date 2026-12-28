"""#935: a live test server is started on a socket the test holds, and the old way is guarded out.

`tests/live_uvicorn.py` exists because test modules picked a port by binding `0`, reading the number back,
**closing the socket**, and handing that number to uvicorn — 57 modules at filing. #939 converted all of them,
so `HANDS_A_GUESSED_PORT` below is empty and this file is a fence, not a work list: it exists so the pattern
does not come back, and its first test fails with the name of any module that reintroduces it. Another
process can take the number in that gap.
When it does, uvicorn's `Server.startup()` calls `sys.exit(3)`; the `SystemExit` is raised inside a task,
asyncio's handling of that cancels the sibling awaits on the loop, and the thing that reports the failure is
whatever was polling `server.started` — as `CancelledError`, with the real cause parked on an abandoned task.

Squatting on a port that `def _free_port` had just returned, then calling that helper's own starter, produced
exactly that pair on this box:

```text
squatted on port 35585 (the number `_free_port` just handed the test)
_start raised after 0.0s: CancelledError:
Task finished name='Task-2' coro=<Server.serve() ... exception=SystemExit(3)>
```

That is #226's confusing traceback — a `CancelledError` on an awaited getter *with* a `SystemExit` in the
chain, which that comment guessed were "two causes in one traceback": they are one cause seen from two places.
And it is why #932's failure named a test and no mechanism.

The conversion is done, but a new offender arrives in one of the four shapes below, and the shape decides the
fix, so they are recorded here:

1. **The port is read before its server is up.** The `engine_url` row, or a client base URL, is built from the
   number *before* the engine starts. Start, take `live.port`, then write the row. That is judgement, not
   substitution: in some tests "the row was registered while the engine was down" is the behaviour under test.
2. **uvicorn started inline**: the pick is inside `uvicorn.Config(...)` itself, or in a helper that is not
   named `_free_port`, or in a few lines with no helper at all. `tests/sim_fleet.py` named it `free_port`
   and a threaded mock-origin helper wrote it inline, and a guard keying on the name saw neither.
   There is no `_start` to alias: the block becomes `live = await live_uvicorn.start(app)`. A test whose
   surface is synchronous starts uvicorn in a `threading.Thread` instead, with
   `live_uvicorn.start_blocking` / `stop_blocking` (#939).
3. **Borrowers**: modules calling `x._free_port()` on a sibling. They convert with the host they borrow from,
   in the same commit; the borrower check below is what puts both names on a list, and its failure message
   names the pair.
4. The same defect reached another way: the port assigned inside a loop body, or several names unpacked from
   one generator expression.
"""
from __future__ import annotations

import ast
import functools
import signal
import socket
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

import live_uvicorn

TESTS = Path(__file__).resolve().parent

#: Empty since #939. Kept, in the same shape, because the guard below reads it as the whole offender list:
#: a module that pre-picks a port lands here and the test names it. The four shapes are described at the top of
#: this file, because the shape decides the fix — and because #932's flake was this pattern, so a new entry is
#: not style drift but the intermittent failure coming back.
HANDS_A_GUESSED_PORT: tuple[str, ...] = ()


def _answering_app() -> FastAPI:
    app = FastAPI()

    @app.get("/ping")
    async def _ping() -> dict:
        return {"ok": True}

    return app


# -------------------------------------------------------------------------------- the helper
async def test_the_port_returned_answers_on_that_port() -> None:
    """Two servers, two numbers, and each one serves what it was given.

    The old helper could promise none of this: it returned a number it had already released, so "the port the
    test thinks the server is on" and "the port the server got" were two facts that a stranger could separate.
    """
    first = await live_uvicorn.start(_answering_app())
    second = await live_uvicorn.start(_answering_app())
    try:
        assert first.port > 0 and second.port > 0
        assert first.port != second.port, "both servers were handed the same number"
        async with httpx.AsyncClient(timeout=5.0) as client:
            for live in (first, second):
                got = await client.get(f"http://127.0.0.1:{live.port}/ping")
                assert got.status_code == 200, f"nothing answers on the reported port {live.port}"
    finally:
        await live_uvicorn.stop(first, second)


async def test_the_caller_can_name_the_address_it_wants_bound() -> None:
    """Loopback is not one address. The MCP door's own test binds `127.0.0.2` — loopback, but not one of the
    three names that dependency trusts — so `host` is a parameter rather than a hard-coded string, and the
    port stays `0` either way.
    """
    live = await live_uvicorn.start(_answering_app(), host="127.0.0.2")
    try:
        sock = live.server.servers[0].sockets[0]
        assert sock.getsockname()[0] == "127.0.0.2", f"asked for 127.0.0.2, bound to {sock.getsockname()[0]}"
        assert live.port > 0, "naming the address must not cost the kernel-chosen port"
    finally:
        await live_uvicorn.stop(live)


def _port_taken(port: int) -> bool:
    """Can a stranger bind this port? For a running server the answer must be no."""
    probe = socket.socket()
    try:
        probe.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        probe.close()


async def test_the_port_is_held_for_the_server_lifetime() -> None:
    """The structural half of the fix, asserted: the port a test was given is a port someone holds.

    `def _free_port` could not pass this test — releasing the port is what it was designed to do, and every
    caller that then handed the number to a router row or a client URL was trusting a fact nothing
    guaranteed. This is the property a converted module depends on without saying so.
    """
    live = await live_uvicorn.start(_answering_app())
    try:
        assert live.server.started
        assert _port_taken(live.port), f"port {live.port} is free while its server is running"
    finally:
        await live_uvicorn.stop(live)


async def test_stop_is_quiet_about_a_server_that_will_not_stop() -> None:
    """A teardown that raises hides the failure that happened before it (#226 read as a probe bug)."""
    live = await live_uvicorn.start(_answering_app())
    live.task.cancel()  # simulate a server that will not come back cleanly
    await live_uvicorn.stop(live)  # must not raise


async def test_stop_also_takes_the_older_server_task_pair() -> None:
    """A `(server, task)` pair is accepted as well as a `Live`, and that is a documented part of the interface.

    A module converting off its own `_start` unpacks `server, task, port = await _start(app)` and hands its
    teardown the pair it already had, which is what keeps those diffs to the harness block. Accepting the
    pair is therefore deliberate rather than accidental duck typing — and `None` members are a module that
    failed partway through starting, which a teardown must survive as well.
    """
    live = await live_uvicorn.start(_answering_app())
    await live_uvicorn.stop((live.server, live.task))
    await live_uvicorn.stop((None, None))
    await live_uvicorn.stop(None)


async def test_stop_names_the_shape_it_wanted_rather_than_leaking_a_server() -> None:
    """`stop(server, task)` is the obvious mis-call, and a server nobody stops is the expensive failure.

    Both wrong shapes keep the server running: the suite has dozens of them, so an unpack error nobody reads
    or a silent skip costs a port and a task for the rest of the run. Naming the argument is cheap.
    """
    live = await live_uvicorn.start(_answering_app())
    with pytest.raises(TypeError, match="not Server"):
        await live_uvicorn.stop(live.server, live.task)
    await live_uvicorn.stop(live)


def test_a_synchronous_test_gets_a_port_that_answers_too() -> None:
    """The thread entry point carries the same guarantee as `start`, for tests that cannot await it.

    `test_model_availability`, `test_response_cap` and `test_stream_upstream_proxy` drive a live engine from
    synchronous code, and each had its own copy of the released-port race. `start_blocking` removes it there
    too: the number comes from the socket uvicorn bound, and it is held while the server runs.
    """
    live = live_uvicorn.start_blocking(_answering_app())
    try:
        assert live.server.started
        assert _port_taken(live.port), f"port {live.port} is free while its server is running"
        got = httpx.get(f"http://127.0.0.1:{live.port}/ping", timeout=5.0)
        assert got.status_code == 200, f"nothing answers on the reported port {live.port}"
    finally:
        live_uvicorn.stop_blocking(live)
    assert not live.task.is_alive(), "the engine thread outlived its stop: a leak the suite never sees"


def test_a_held_port_refuses_a_client_rather_than_answering() -> None:
    """The tests that want a dead engine need a port that *stays* nobody's, and a released number is not one.

    Two properties, both cheap to assert and neither offered by `_free_port`: nothing can bind the number
    while it is held, and a client that connects is refused. The second is the point — a stranger that had
    taken a released number would have answered, and the test's transport failure would have become a 200.
    """
    held = live_uvicorn.hold_unused_port()
    port = held.getsockname()[1]
    try:
        assert _port_taken(port), f"port {port} can be bound while its holder is open"
        with pytest.raises(ConnectionRefusedError):
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                pass
    finally:
        held.close()
    assert not _port_taken(port), "the port stayed taken after the socket closed"


async def test_stop_points_at_the_teardown_a_thread_needs() -> None:
    """A thread handed to `stop` fails inside that helper's own best-effort except clause, as an `AttributeError`.

    The quietness is deliberate for a server that will not come back, but it would also swallow the one
    mistake a converting module makes for real — handing a thread to the async teardown, where `wait_for`
    raises `TypeError`, the except swallows it, and `task.cancel()` on the thread is what actually surfaces.
    """
    live = live_uvicorn.start_blocking(_answering_app())
    with pytest.raises(TypeError, match="stop_blocking"):
        await live_uvicorn.stop(live)
    live_uvicorn.stop_blocking(live)


async def test_a_handler_left_on_a_stopped_server_is_taken_back() -> None:
    """The state a cancelled task leaves — the handler still the server's own — is cleaned at release.

    uvicorn restores the handlers it took when `serve()` returns, and `stop` cannot make a cancelled task
    run that `finally`. `sse_starlette` reads `signal.getsignal(SIGTERM).__self__` as "the uvicorn server"
    and, once that server says `should_exit`, cancels every streamed answer that follows — headers and an
    empty body, which is what failed five of `/mcp`'s tests only in full-suite order (#1165). The handler is
    written back after a clean stop to stand in for the task that never unwound: waiting for a real
    cancellation would test this machine's timing rather than the rule, and the overlap case below is the
    leak as it happens on its own.
    """
    live = await live_uvicorn.start(_answering_app())
    await live_uvicorn.stop(live)
    signal.signal(signal.SIGTERM, live.server.handle_exit)
    live_uvicorn._release_signals(live.server)
    assert getattr(signal.getsignal(signal.SIGTERM), "__self__", None) is not live.server, (
        "the stopped server is still SIGTERM's handler: every SSE answer after it is cancelled"
    )


async def test_two_overlapping_servers_leave_no_handler_for_a_gone_one() -> None:
    """The leak as it actually happens: uvicorn restores what it captured, and that can be a dead server.

    The second server installs over the first and captures the first's handler. Stopping the first restores
    a handler nobody owns any more, and stopping the second hands the first's back — a server whose
    `should_exit` is `True`, which is the value `sse_starlette` treats as "the process is shutting down"
    for every streamed response after it. Asserted for both signals uvicorn takes.
    """
    first = await live_uvicorn.start(_answering_app())
    second = await live_uvicorn.start(_answering_app())
    await live_uvicorn.stop(first)
    await live_uvicorn.stop(second)
    for sig in live_uvicorn.HANDLED_SIGNALS:
        handler = signal.getsignal(sig)
        # `__self__` is the module for a builtin handler, so the owner is read, not assumed.
        owner = getattr(handler, "__self__", None)
        assert not getattr(owner, "should_exit", False), (
            f"{sig.name} still points at a server that has stopped: {handler!r}"
        )


async def test_a_handler_a_live_server_owns_is_left_alone() -> None:
    """The restore must not mute a server that is still serving: it owns its own signals.

    Called through the helper rather than through `stop`, because a real `stop` lets uvicorn restore first
    and that already changes the answer — what is being pinned here is the guard, that a handler whose owner
    has not been told to exit is untouched.
    """
    first = await live_uvicorn.start(_answering_app())
    second = await live_uvicorn.start(_answering_app())
    try:
        live_uvicorn._release_signals(first.server)
        assert getattr(signal.getsignal(signal.SIGTERM), "__self__", None) is second.server, (
            "a release for one server replaced the handler a running server holds"
        )
    finally:
        await live_uvicorn.stop(second)
        await live_uvicorn.stop(first)


# -------------------------------------------------------------------------------- the guard
def _picks_its_own_port(tree: ast.AST) -> bool:
    """Does this module define the bind-0-read-close-and-forget helper? AST rather than text, because the
    alternative matches this file's own docstring, and a guard that fires on prose about the bug it prevents
    is a guard nobody keeps."""
    return any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_free_port"
               for node in ast.walk(tree))


def _uses_uvicorn(tree: ast.AST) -> bool:
    """Any `uvicorn.Config` / `uvicorn.Server` reference, read off the syntax tree for the same reason."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in {"Config", "Server"}:
            inner = node.value
            if isinstance(inner, ast.Name) and inner.id == "uvicorn":
                return True
    return False


def _binds_zero_then_closes(tree: ast.AST) -> bool:
    """Binds port `0` to learn a number, then **closes** that socket — a uvicorn server in the same module.

    This rule exists because the first version of the guard looked for `def _free_port`, and a name is not
    the defect. The two modules it missed picked the port in exactly the defective way and simply did not
    call it `_free_port`: the simulated-fleet harness named it `free_port`, and a threaded mock-origin
    helper wrote it inline with no helper at all. What makes the sequence a race is the close — the number
    returns to the pool while a server is still about to bind it — so `live_uvicorn.hold_unused_port`, which
    binds `0` and keeps the socket open, is not an offender and does not need to be excused.
    """
    bound: set[str] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "bind" and isinstance(node.func.value, ast.Name)):
            for arg in node.args:
                if isinstance(arg, ast.Tuple) and any(
                        isinstance(e, ast.Constant) and type(e.value) is int and e.value == 0
                        for e in arg.elts):
                    bound.add(node.func.value.id)
    if not bound:
        return False
    return any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == "close" and isinstance(node.func.value, ast.Name)
               and node.func.value.id in bound for node in ast.walk(tree))


def _borrows_the_helper(tree: ast.AST) -> bool:
    """Does this module reach into a sibling's helper — `ea._free_port()` — instead of owning one?

    A borrower executes the same defective sequence the definer wrote, so it is the same offender. This is
    not a hypothetical: converting `test_engine_adapters.py` removed its `def _free_port`, and
    `test_audio_engines.py`, which had been calling it from outside, failed nine tests. Seven modules borrowed
    the trio at filing and #939 converted each host with its borrowers in one commit; the rule stays because a
    new harness will borrow again, and converting a host without its borrowers still breaks a third file.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "_free_port":
            return True
        if isinstance(node, ast.ImportFrom) and any(a.name == "_free_port" for a in node.names):
            return True
    return False


def _offenders_in(directory: Path) -> list[str]:
    """Modules that hand a released port to uvicorn, whether they picked it here or borrowed the picker.

    The defect is the pair: a module that picks a port for a client URL while uvicorn binds its own is fine.

    Two ways in: the helper's name, and the sequence the name stands for. The second is what the guard
    needed after #939 found two modules picking a port the defective way under other names.

    The substring test in front of the parse is not laziness, it is the difference between this guard costing
    30 ms and 0.8 s: 376 files in `tests/`, and the overwhelming majority mention neither the helper nor a
    bind.
    """
    found = []
    for path in sorted(directory.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "_free_port" not in text and not ("bind" in text and "uvicorn" in text.lower()):
            continue
        tree = ast.parse(text)
        picks = _picks_its_own_port(tree) or _binds_zero_then_closes(tree)
        if _borrows_the_helper(tree) or (picks and _uses_uvicorn(tree)):
            found.append(path.name)
    return found


@functools.cache
def _offenders() -> tuple[str, ...]:
    """The repo-wide answer, computed once: the ledger is dozens of names long, and a guard that rescans the
    tree per entry turns this file into the slowest thing in the suite (#935 measured 75 s the first time)."""
    return tuple(_offenders_in(TESTS))


def test_no_test_module_hands_a_guessed_port_to_uvicorn() -> None:
    """Bind the socket and pass it. #226's comment 5773 ruled the fix; #932 is what it costs."""
    offenders = list(_offenders())
    assert offenders == sorted(HANDS_A_GUESSED_PORT), (
        f"{offenders} pick a port and pass it to uvicorn. Between the close and the bind another process can "
        f"take it, and the failure arrives as CancelledError in whoever is waiting for `server.started` "
        f"(#932, #226 comment 5773). Use `await live_uvicorn.start(app)` and connect to `live.port`."
    )


def test_the_guard_notices_the_pattern_it_exists_to_stop(tmp_path: Path) -> None:
    """A guard that matches nothing passes for the wrong reason.

    Written against a synthetic module rather than by deleting the fix from a real one: the rule is two
    substrings, and the thing worth proving is that it fires on the pair and not on either half alone.
    """
    (tmp_path / "guilty.py").write_text(
        "def _free_port():\n    return 0\n\nasync def go(app):\n    return uvicorn.Config(app)\n",
        encoding="utf-8")
    (tmp_path / "innocent_picker.py").write_text(
        "def _free_port():\n    return 0\n", encoding="utf-8")
    (tmp_path / "innocent_server.py").write_text(
        "async def go(app):\n    return uvicorn.Config(app)\n", encoding="utf-8")
    assert _offenders_in(tmp_path) == ["guilty.py"]


def test_the_guard_notices_the_sequence_rather_than_the_name(tmp_path: Path) -> None:
    """The name of the picker was never the defect, and two modules got past the first version of this guard.

    `tests/sim_fleet.py` called it `free_port` and threaded it through its own `start(app, port)`; a
    threaded mock-origin helper in `test_server_edit_reprobe` picked the port inline, with no function to
    name. Both are the same race. What makes it one is closing the socket the module just bound, so the two
    halves here are the pair to assert: a bind-`0`-and-hold (which is what `hold_unused_port` does, and is
    the fix) and a `close()` on a socket that was never bound to `0` are both innocent.
    """
    (tmp_path / "picked_inline.py").write_text(
        "import socket\nimport uvicorn\n\n\ndef serve(app):\n"
        "    sock = socket.socket()\n    sock.bind((\"127.0.0.1\", 0))\n"
        "    port = sock.getsockname()[1]\n    sock.close()\n"
        "    return uvicorn.Config(app, port=port)\n", encoding="utf-8")
    (tmp_path / "bound_and_held.py").write_text(
        "import socket\nimport uvicorn\n\n\ndef hold(app):\n"
        "    sock = socket.socket()\n    sock.bind((\"127.0.0.1\", 0))\n"
        "    return sock, uvicorn.Config(app)\n", encoding="utf-8")
    (tmp_path / "closes_a_socket_it_never_bound.py").write_text(
        "import uvicorn\n\n\ndef go(server):\n    server.close()\n    return uvicorn.Server\n",
        encoding="utf-8")
    assert _offenders_in(tmp_path) == ["picked_inline.py"]


def test_the_guard_notices_a_module_that_borrows_the_helper(tmp_path: Path) -> None:
    """`ea._free_port()` is the same race, reached through an import — so it is the same offender.

    Seven modules borrow the host module's `_free_port`/`_start`/`_shutdown` trio as a harness, which means
    converting a host silently breaks its borrowers (#935 found this by breaking nine tests in
    `test_audio_engines.py`). Listing the borrowers is what makes converting a host and its borrowers one
    piece of work instead of two.
    """
    (tmp_path / "borrower.py").write_text(
        "import host\n\n\ndef go():\n    return host._free_port()\n", encoding="utf-8")
    (tmp_path / "importer.py").write_text(
        "from host import _free_port\n\n\ndef go():\n    return _free_port()\n", encoding="utf-8")
    (tmp_path / "mentions_it_in_prose.py").write_text(
        '"""`_free_port` is the bug."""\n\n\ndef go():\n    return 0\n', encoding="utf-8")
    assert _offenders_in(tmp_path) == ["borrower.py", "importer.py"]


def test_the_ratchet_is_not_padded_with_an_entry_that_learns_nothing() -> None:
    """An allow-list entry for a file that no longer has the pattern is worse than no allow-list: it claims
    understood debt that has been paid, and the next reader stops trusting the list."""
    offenders = set(_offenders())
    stale = [name for name in HANDS_A_GUESSED_PORT if name not in offenders]
    assert not stale, f"listed as unconverted but no longer matching: {stale}"


def test_the_startup_ceiling_is_stated_rather_than_implied() -> None:
    """#932 saw one failure in four full-suite runs on an 8 vCPU box. Converting the files does not change how
    slow a busy machine can be, so the ceiling a start waits on is a number worth pinning."""
    assert live_uvicorn.STARTUP_TIMEOUT_S == 20.0
