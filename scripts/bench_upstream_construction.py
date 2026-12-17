"""#529: what one outbound-client construction actually costs, in router CPU.

Run it as `python -m scripts.bench_upstream_construction` from a checkout, with `PYTHONPATH` pointing at
the tree you want to price (see the BEFORE/AFTER pair below). It needs no router, no engine, and no
database: it asks `transport.build_client` and `proxy/upstream_clients.client_for` to do their work on an
unsaved server row, and times the difference.

Not a throughput ladder. The ladder is #447's rig — an otherwise-bored box, taskset-pinned router,
8,000-request rows, fresh database per row — and it is the only honest way to quote `req/s`. This
measures the one thing #529 removes, directly and with nothing else in the room: the CPU the router
spends constructing and closing a client for one dispatch attempt, against the CPU it spends acquiring
a cached one. #447 measured the *whole* unpatched request at 11.59 ms of router CPU, so this is the
share of that number which is this change, and nothing else. Quote it as such.

Three shapes, all of them the real code of whichever tree is on `PYTHONPATH`:

  per_attempt   `build_client(server)` … `await client.aclose()` — what every dispatch attempt did
                before #529, measured in the tree that still does it that way.
  cached_build  the first `client_for(server)` after a close — what remains: the same construction,
                once per (server, wire) instead of once per request.
  cached_lease  `client_for(server)` … `await handle.release()` on a warm cache — what replaces the
                construction on the request path: a dict lookup, a tuple compare, two integer updates.

Run it twice per tree, and quote the two runs rather than the mean:

  BEFORE  PYTHONPATH=<parent-tree>/packages/router/src  python bench_529_construction.py
  AFTER   PYTHONPATH=<this-commit>/packages/router/src  python bench_529_construction.py

`--mode tunnel` is the row a tunnel-only fleet needs: #530 measured the saving there as object plumbing
(~1 ms/request) rather than httpcore's pool, so a fleet that is all tunnel should be priced from that
row, not from this one.

**Why this file is allowed to call `build_client`.** Since #529's second commit nothing engine-facing may
construct a client except `proxy/upstream_clients.py`, and
`tests/test_upstream_clients.py::test_only_the_cache_builds_an_upstream_client` enforces that across the
package *and* `scripts/`. This file is in its allow-list on purpose: the thing it measures is the shape
the cache replaced, so it has to build the old way to have a before-arm at all. That is also why the
instrument is worth keeping rather than deleting once the ruling was priced — the next transport change
(#530's tunnel row, a fourth construction-time setting) is measured with it, and it is the only place in
the repository where calling `build_client` directly is the correct thing to do.
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import os
import time

import buncha_ai
from buncha_ai.logging_config import apply_log_level
from buncha_ai.models import ConnectMode, Server
from buncha_ai.proxy.transport import build_client

try:  # absent in the pre-#529 tree, which is the point of the before arm
    from buncha_ai.proxy import upstream_clients
except ImportError:
    upstream_clients = None


def _server(mode: str, max_concurrent: int) -> Server:
    return Server(
        id=900_001, owner_id=1, name=f"bench-{mode}",
        connect_mode=ConnectMode(mode), engine_url="http://127.0.0.1:1",
        max_concurrent=max_concurrent,
    )


async def _ms_per_call(label: str, iterations: int, once) -> float | None:
    """Milliseconds of **CPU** per call, first call excluded (imports, cold caches)."""
    gc.collect()
    gc.disable()
    try:
        await once()
        start = time.process_time()
        for _ in range(iterations):
            await once()
        spent = (time.process_time() - start) * 1000.0 / iterations
    finally:
        gc.enable()
    print(f"{label:<13} {spent:9.4f} ms CPU/attempt  ({iterations} iterations)")
    return spent


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iterations", type=int, default=400)
    ap.add_argument("--mode", choices=("direct", "tunnel"), default="direct")
    ap.add_argument("--max-concurrent", type=int, default=64)
    args = ap.parse_args()
    # The construction path logs one debug line per build. At 400 iterations that is four hundred lines
    # burying the four numbers this prints, so the bench asks for `warning` — through the same door-
    # validated setter the router uses (#463's rule that a bad level must not take logging down), and an
    # operator who exported BUNCHA_AI_LOG_LEVEL=debug asked for those lines, so that wins.
    apply_log_level(os.environ.get("BUNCHA_AI_LOG_LEVEL", "warning"))

    server = _server(args.mode, args.max_concurrent)
    print(f"#529 construction cost — connect_mode={args.mode} "
          f"max_concurrent={args.max_concurrent}")
    print(f"tree: {os.path.dirname(buncha_ai.__file__)}")
    print(f"cache module present: {upstream_clients is not None}\n")

    async def per_attempt() -> None:
        await build_client(server).aclose()

    built = await _ms_per_call("per_attempt", args.iterations, per_attempt)

    if upstream_clients is None:
        print("\n(pre-#529 tree: no cache to acquire from — per_attempt is the whole row)")
        return

    async def cold() -> None:
        await upstream_clients.close_server(int(server.id))
        handle = await upstream_clients.client_for(server)
        await handle.release()

    async def warm() -> None:
        handle = await upstream_clients.client_for(server)
        await handle.release()

    await _ms_per_call("cached_build", 40, cold)
    cached = await _ms_per_call("cached_lease", args.iterations, warm)
    stats = upstream_clients.stats()
    await upstream_clients.close_all()

    print(f"\nremoved per attempt: {built - cached:7.4f} ms CPU of the {built:7.4f} this replaces "
          f"({100.0 * (built - cached) / built:5.1f}%)")
    print(f"cache after the run: {stats}")
    print("\nThis is a construction cost, not a throughput figure. It does not replace #447's ladder, "
          "and it is not the request's whole CPU cost — say which of the two it is beside.")


if __name__ == "__main__":
    asyncio.run(main())
