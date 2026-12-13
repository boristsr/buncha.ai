"""Shared harness for the tests that have to arrive **through** a proxy (#443).

`trust_forwarded_for` used to be a switch, so a test could flip it and read the header from
Starlette's fixed `testclient` peer. #443 replaced it with a list of proxy addresses, and
`testclient` is not one — it is not even an address — so the only way to exercise the path where a
forwarded chain is believed is to rewrite the TCP peer the ASGI scope reports.

Two suites need that: `test_trusted_proxies.py` proves the address the allow list decides on, and
`test_security.py` proves the per-address rate-limit bucket follows the same resolution. Both are
the same question seen from two sides, so the wrapper lives here rather than twice.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any


def behind_proxy(app: Any, peer: str) -> Callable[..., Any]:
    """Wrap ``app`` so every HTTP/WebSocket connection arrives from ``peer``.

    Only the ``client`` tuple changes. The lifespan — which is where this app's state, settings
    overrides, and queues come up — passes through untouched, so a test using this still gets a
    fully started app and can still read or set `get_settings()` around it.
    """

    async def wrapped(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket") and scope.get("client"):
            scope = {**scope, "client": (peer, 50000)}
        await app(scope, receive, send)

    return wrapped
