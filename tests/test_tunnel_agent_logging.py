"""#989: the tunnel agent never prints URL credentials in its logs.

The router side has redacted a tunnel agent's `engine_url` since #275. The agent itself is the
same rule's other half: an operator can start it with credentials in `--engine-url` (or a query
token in `--router-url`), and both the startup record and each reconnect's `connected` line used
to print the raw strings to stdout, where a log shipper picks them up.
"""
from __future__ import annotations

import asyncio
import contextlib
import json

from structlog.testing import capture_logs

from buncha_ai_tunnel import client as tunnel_client
from buncha_ai_tunnel import main as tunnel_main


def test_redact_url_drops_credentials_and_query_string() -> None:
    assert tunnel_client.redact_url(
        "http://agentuser:url-pass-7Gm2@127.0.0.1:1/v1/models?token=query-secret"
    ) == "http://127.0.0.1:1/v1/models"
    assert tunnel_client.redact_url("wss://router.example/tunnel") == "wss://router.example/tunnel"


def test_agent_start_logs_redacted_urls(monkeypatch) -> None:
    async def _noop(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(tunnel_main, "connect_and_run", _noop)
    with capture_logs() as events:
        tunnel_main.run(
            router_url="wss://routeruser:router-pass-3Kq9@router.example/tunnel?token=query-secret",
            tunnel_token="tunnel-token-not-logged",
            engine_url="http://agentuser:url-pass-7Gm2@127.0.0.1:1/v1?token=query-secret",
        )
    rendered = json.dumps(events)
    for secret in ("router-pass-3Kq9", "url-pass-7Gm2", "query-secret", "tunnel-token-not-logged"):
        assert secret not in rendered, rendered
    started = [event for event in events if event.get("event") == "agent_start"]
    assert len(started) == 1, [event.get("event") for event in events]
    assert started[0]["router_url"] == "wss://router.example/tunnel"
    assert started[0]["engine_url"] == "http://127.0.0.1:1/v1"


class _OnePassWebSocket:
    """Just enough of websockets.connect to let the agent log `connected` once."""

    async def send(self, _raw: str) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


def test_connected_logs_redacted_urls(monkeypatch) -> None:
    monkeypatch.setattr(
        tunnel_client.websockets, "connect", lambda *_args, **_kwargs: _OnePassWebSocket()
    )

    async def _run() -> list[dict]:
        with capture_logs() as events:
            task = asyncio.create_task(tunnel_client.connect_and_run(
                "wss://routeruser:router-pass-3Kq9@router.example/tunnel?token=query-secret",
                "tunnel-token-not-logged",
                "http://agentuser:url-pass-7Gm2@127.0.0.1:1/v1?token=query-secret",
            ))
            try:
                for _ in range(100):
                    await asyncio.sleep(0)
                    if any(event.get("event") == "connected" for event in events):
                        break
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        return list(events)

    events = asyncio.run(_run())
    rendered = json.dumps(events)
    for secret in ("router-pass-3Kq9", "url-pass-7Gm2", "query-secret", "tunnel-token-not-logged"):
        assert secret not in rendered, rendered
    connected = [event for event in events if event.get("event") == "connected"]
    assert len(connected) == 1, [event.get("event") for event in events]
    assert connected[0]["router_url"] == "wss://router.example/tunnel"
    assert connected[0]["engine_url"] == "http://127.0.0.1:1/v1"
