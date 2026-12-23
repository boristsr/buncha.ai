"""#960: the frame a tunnel link opens with is validated like every frame after it.

`_receive_loop` validates each frame before acting on it, and #265 says why: a raise on that loop
escapes into `tunnel_ws`'s `finally`, which is the cleanup a real disconnect runs — close the socket,
fail the multiplexed requests, fail the server's queue, drop its pins, mark the host offline.

The **first** read predates that loop and had no such check. It read:

```python
hello = decode(await asyncio.wait_for(websocket.receive_text(), timeout=10))
if hello.get("type") != "hello":
```

`decode` raises on text that is not JSON, and `.get` raises on JSON that is not an object — a list, a
bare string, `null`. Both propagated. This read sits *before* the `try/finally`, so nothing booked a
disconnect: what left the handler was an unhandled exception on an already-accepted socket, where the
handshake's own answer is a 1008 refusal (`tests/test_tunnel_revoked_token_registration.py` treats 1008
as "this link is refused", and that is what a peer can act on).

A peer that greeted with `hello there` — an operator pointing an agent at the wrong URL, a health
probe, a browser tab — got a protocol fault instead of a refusal, and the router logged a traceback
for it.

Harness reused from `tests/test_tunnel_cancelled_cleanup.py`: the same fake socket and the same
handler-in-a-cancel-scope shape, rather than a third copy of them.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from buncha_ai.models import ServerStatus
from buncha_ai.tunnel import endpoint
from buncha_ai.tunnel.registry import registry
from test_tunnel_cancelled_cleanup import (  # fixture reuse: same fake, same seeded row, same handler
    _FakeWS,
    _Handler,
    _seed_tunnel_server,
    _status_of,
)


class _RawFirstFrameWS(_FakeWS):
    """Feeds the peer's own bytes as the first frame.

    `_FakeWS` re-encodes whatever the test puts on its queue with `json.dumps`, so it cannot produce
    text that is not JSON — and text that is not JSON is one of the two shapes here.
    """

    def __init__(self, token: str, raw: str) -> None:
        super().__init__(token)
        self.raw = raw
        self.given = False

    async def receive_text(self) -> str:
        if not self.given:
            self.given = True
            return self.raw
        return await super().receive_text()


async def _greet(raw: str) -> tuple[int, _FakeWS, _Handler]:
    """A link that opened and sent `raw` as its first frame."""
    server_id, token = await _seed_tunnel_server()
    ws = _RawFirstFrameWS(token, raw)
    handler = _Handler(ws)
    handler.start()
    return server_id, ws, handler


async def _settled_sent(ws: _FakeWS, mtype: str, *, within: float = 5.0) -> bool:
    for _ in range(int(within / 0.01)):
        if any(m.get("type") == mtype for m in ws.sent):
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw,shape",
    [
        ("hello there", "text that is not JSON"),
        ("", "an empty frame"),
        ("{not json}", "text shaped like JSON that is not"),
        ("[1,2,3]", "JSON that is not an object"),
        ('"hello there"', "JSON that is not an object"),
        ("null", "JSON that is not an object"),
    ],
)
async def test_a_first_frame_the_router_cannot_read_is_refused_not_raised(
    raw: str, shape: str,
) -> None:
    """The handshake refuses an unreadable greeting; it does not fault (#960)."""
    server_id, ws, handler = await _greet(raw)
    await handler.settle()

    assert ws.close_code == 1008, (
        f"{shape} ({raw!r}) ended with {ws.close_code!r}, not the handshake's 1008 refusal"
    )
    assert registry.get(server_id) is None, "a refused greeting entered the registry"
    assert await _status_of(server_id) is ServerStatus.offline, (
        "a link that never greeted left its row online"
    )


@pytest.mark.asyncio
async def test_a_greeting_of_the_wrong_type_still_answers_on_the_wire() -> None:
    """The control: an object-shaped frame of the wrong type keeps its `expected_hello` refusal.

    The new branches must not swallow the case that already answered — a peer that sends
    `{"type": "req"}` without greeting has to be told what it should have sent, because that message
    is the only way a misconfigured agent finds its mistake.
    """
    server_id, ws, handler = await _greet(json.dumps({"type": "req", "id": 1}))
    await handler.settle()

    assert [m.get("type") for m in ws.sent] == ["error"], ws.sent
    assert ws.sent[0]["code"] == "expected_hello", ws.sent[0]
    assert ws.close_code == 1008
    assert registry.get(server_id) is None
    assert await _status_of(server_id) is ServerStatus.offline


@pytest.mark.asyncio
async def test_a_real_hello_still_welcomes_and_registers(monkeypatch) -> None:
    """The guard is a shape check, not a way to refuse the handshake.

    A correctly greeting agent is registered, welcomed, and its row reads `online` — the state every
    other tunnel suite starts from, asserted here so a later tightening of this check has something
    red to trip over.
    """
    async def _never(server_id: int, *, force_reprobe: bool = False) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(endpoint, "discover_server", _never)
    server_id, token = await _seed_tunnel_server()
    ws = _FakeWS(token)
    handler = _Handler(ws)
    handler.start()
    await ws.incoming.put({"type": "hello", "engine_url": "http://127.0.0.1:1"})

    try:
        assert await _settled_sent(ws, "welcome"), f"no welcome frame; sent {ws.sent}"
        assert registry.is_online(server_id)
        assert await _status_of(server_id) is ServerStatus.online
    finally:
        await handler.stop()
