"""#935: a live test server is started on a socket the test holds, and the old way is guarded out.

`tests/live_uvicorn.py` exists because 57 test modules picked a port by binding `0`, reading the number back,
**closing the socket**, and handing that number to uvicorn. Another process can take the number in that gap.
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
"""
from __future__ import annotations

import ast
import functools
import socket
from pathlib import Path

import httpx
from fastapi import FastAPI

import live_uvicorn

TESTS = Path(__file__).resolve().parent

#: The offender list lives in the guard so that reading the test says what is still owed.
HANDS_A_GUESSED_PORT: tuple[str, ...] = (
    "test_anthropic_passthrough.py",
    "test_api_surface.py",
    "test_capability_probe.py",
    "test_capability_routing.py",
    "test_capability_surfacing.py",
    "test_client_cancel.py",
    "test_conversation_telemetry.py",
    "test_decision_doors.py",
    "test_discovery_enrichment.py",
    "test_endpoint_gap_walk.py",
    "test_engine_adapters.py",
    "test_engine_fingerprint.py",
    "test_engine_guard_revocation.py",
    "test_failover_backoff.py",
    "test_fake_engine.py",
    "test_gap_invalidation_events.py",
    "test_health_event_log.py",
    "test_loadtest_fair_lanes.py",
    "test_loadtest_id_forms.py",
    "test_loadtest_stream_mix.py",
    "test_matrix_dispatch_skip.py",
    "test_mcp_http_auth.py",
    "test_model_availability.py",
    "test_model_capabilities.py",
    "test_model_params.py",
    "test_model_status_verdicts.py",
    "test_model_tombstone.py",
    "test_monitor.py",
    "test_nested_router.py",
    "test_pin_capacity.py",
    "test_pin_displacement.py",
    "test_protocol_discovery.py",
    "test_proxy.py",
    "test_realtime.py",
    "test_reasoning_effort_authority.py",
    "test_recovery_revalidation.py",
    "test_refresh_models.py",
    "test_refusal_log.py",
    "test_request_patience.py",
    "test_residency_enforcement.py",
    "test_residency_shadow.py",
    "test_residency_stateless_endpoints.py",
    "test_response_cap.py",
    "test_responses_stream_usage.py",
    "test_route_matrix.py",
    "test_routing_integration.py",
    "test_server_enabled.py",
    "test_single_model_inference.py",
    "test_start_now_admission.py",
    "test_stream_upstream_proxy.py",
    "test_streaming.py",
    "test_tunnel.py",
    "test_usage_capture.py",
    "test_virtual_last_used.py",
    "test_virtual_model_params.py",
    "test_warm_guard.py",
)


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


def _offenders_in(directory: Path) -> list[str]:
    """Modules that define the port-picking helper *and* start a uvicorn server.

    The defect is the pair: a module that picks a port for a client URL while uvicorn binds its own is fine.

    The substring test in front of the parse is not laziness, it is the difference between this guard costing
    30 ms and 0.8 s: 376 files in `tests/`, and the overwhelming majority mention neither name.
    """
    found = []
    for path in sorted(directory.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "_free_port" not in text or "uvicorn" not in text:
            continue
        tree = ast.parse(text)
        if _picks_its_own_port(tree) and _uses_uvicorn(tree):
            found.append(path.name)
    return found


@functools.cache
def _offenders() -> tuple[str, ...]:
    """The repo-wide answer, computed once: the ledger has 56 names in it and a guard that rescans the tree
    per entry turns this file into the slowest thing in the suite (#935 measured 75 s the first time)."""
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
