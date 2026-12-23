"""#1061: /tunnel upgrade guards — address bucket before lookup and per-row pre-hello cap.

Both refuse before the 10 s hello wait can be used as a resource: the unauthenticated bucket charges
anonymous upgrade floods before `_lookup_server`, refunding a valid token, and a server row may hold
at most two sockets waiting for `hello` at once.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from buncha_ai.config import get_settings
from buncha_ai.proxy import ratelimit
from buncha_ai.tunnel import endpoint
from buncha_ai.tunnel.registry import registry
from test_tunnel_cancelled_cleanup import _FakeWS, _Handler, _seed_tunnel_server


class _ClientWS(_FakeWS):
    def __init__(self, token: str, ip: str = "203.0.113.9") -> None:
        super().__init__(token)
        self.client = SimpleNamespace(host=ip)
        self.close_reason: str = ""

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code
        self.close_reason = reason or ""


async def _wait(predicate, within: float = 3.0) -> bool:
    for _ in range(int(within / 0.01)):
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.fixture(autouse=True)
def _clean_guards():
    endpoint.reset_pre_hello_counts()
    ratelimit.reset_rate_limiter()
    yield
    endpoint.reset_pre_hello_counts()
    ratelimit.reset_rate_limiter()


@pytest.mark.asyncio
async def test_anonymous_upgrade_flood_is_rate_limited_before_lookup():
    settings = get_settings()
    prev = settings.rate_limit_per_ip_unauth_per_min
    settings.rate_limit_per_ip_unauth_per_min = 1
    try:
        first = _ClientWS("not-a-valid-token")
        h1 = _Handler(first)
        h1.start()
        await h1.settle()
        assert first.close_code == 1008

        second = _ClientWS("not-a-valid-token")
        h2 = _Handler(second)
        h2.start()
        await h2.settle()
        assert second.close_code == 1013
        assert "retry after" in second.close_reason
    finally:
        settings.rate_limit_per_ip_unauth_per_min = prev


@pytest.mark.asyncio
async def test_pre_hello_sockets_are_capped_per_row_and_a_valid_reconnect_passes(monkeypatch):
    async def _never(server_id: int, *, force_reprobe: bool = False) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(endpoint, "discover_server", _never)
    server_id, token = await _seed_tunnel_server()
    held = []
    try:
        for _ in range(endpoint.MAX_PRE_HELLO_PER_SERVER):
            ws = _ClientWS(token)
            handler = _Handler(ws)
            handler.start()
            assert await _wait(lambda w=ws: w.accepted)
            held.append((ws, handler))
        assert endpoint.pre_hello_count(server_id) == endpoint.MAX_PRE_HELLO_PER_SERVER

        refused = _ClientWS(token)
        h3 = _Handler(refused)
        h3.start()
        await h3.settle()
        assert refused.close_code == 1013
        assert "retry after" in refused.close_reason
        assert not refused.accepted

        # A real hello frees a slot, and the next valid reconnect is accepted.
        ws, _ = held.pop(0)
        await ws.incoming.put({"type": "hello", "engine_url": "http://127.0.0.1:1"})
        assert await _wait(lambda: endpoint.pre_hello_count(server_id) == 1)
        reconnect = _ClientWS(token)
        hr = _Handler(reconnect)
        hr.start()
        assert await _wait(lambda: reconnect.accepted)
        await reconnect.incoming.put({"type": "hello", "engine_url": "http://127.0.0.1:1"})
        assert await _wait(lambda: registry.is_online(server_id))
        held.append((reconnect, hr))
    finally:
        for _ws, handler in held:
            await handler.stop()
