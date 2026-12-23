"""#960: a tunnel link replaced by a newer one must not take a live machine out of rotation.

`tunnel_ws`'s `finally` is where a machine's disappearance is booked: fail its queue, drop its
conversation pins, close its outbound client, write the row `offline`. #692 ruled that a second tunnel
presenting the same token **replaces** the first — `registry.register` marks the older connection
closed, fails its pending requests with *"replaced by a newer connection"*, and closes its socket. That
older handler then runs its own `finally`, and nothing in it knew it had been replaced:

* `_set_status(..., offline)` wrote `offline` for a row a live link was serving, so the machine left
  rotation while its agent was connected;
* `scheduler_registry.fail_server` answered every caller parked in that machine's queue with
  *"tunnel closed"*, work a live connection could still have run;
* `pin_table.invalidate_server` dropped the conversation residency the new link was holding;
* `close_server_clients` closed the outbound client **the new connection is using**.

An agent restarting — the ordinary thing that happens when someone updates their engine — therefore
cost that machine its queue. #692 accepted the older connection's *own* requests failing; it did not
accept the fleet paying for the teardown.

`registry.unregister(server_id, conn)` deletes the entry only when `conn` is the one held, so the entry
that remains after it answers the question exactly: a holder that is not this connection means the row
is live and this handler has no verdict to make. The normal disconnect leaves no holder and still runs
every step, which is the second case below — the guard is a supersession check, not a way to skip
cleanup.

Harness reused from `tests/test_tunnel_cancelled_cleanup.py`: the same fake socket and the same
handler-in-a-cancel-scope shape, rather than a second copy of them.
"""
from __future__ import annotations

import pytest

from buncha_ai.models import ServerStatus
from buncha_ai.tunnel import endpoint
from buncha_ai.tunnel.registry import TunnelConnection, registry
from test_tunnel_cancelled_cleanup import (  # fixture reuse: same fake, same seeded row
    _DISCONNECT,
    _connected,
    _FakeWS,
    _status_of,
)


class _Spies:
    """The three machine-level teardown steps, recorded instead of run.

    The status write is not spied: it is the fleet's read of the row, so the assertion goes to the
    database rather than to a call list.
    """

    def __init__(self, monkeypatch) -> None:
        self.failed: list[int] = []
        self.pins: list[int] = []
        self.closed: list[int] = []
        monkeypatch.setattr(endpoint.scheduler_registry, "fail_server",
                            lambda server_id, exc: self.failed.append(server_id))
        monkeypatch.setattr(endpoint.pin_table, "invalidate_server",
                            lambda server_id: self.pins.append(server_id))

        async def _spy_close(server_id: int) -> None:
            self.closed.append(server_id)

        monkeypatch.setattr(endpoint, "close_server_clients", _spy_close)

    def untouched(self) -> list[int]:
        return self.failed + self.pins + self.closed


@pytest.mark.asyncio
async def test_a_link_replaced_by_a_newer_one_leaves_the_machine_serving(monkeypatch):
    """The replacement case: row stays online, queue stays, pins stay, client stays."""
    server_id, ws, handler = await _connected(monkeypatch)
    spies = _Spies(monkeypatch)

    newer = TunnelConnection(_FakeWS("not-looked-at"), server_id=server_id)
    await registry.register(newer)
    # What `register` did to the old socket is what ends its handler in production: the peer's link is
    # closed, so its receive raises and the `finally` runs.
    await ws.incoming.put(_DISCONNECT)
    await handler.settle()

    try:
        assert registry.get(server_id) is newer, "the newer link did not keep the slot"
        assert await _status_of(server_id) is ServerStatus.online, (
            "a replaced link wrote the row offline for a machine that is still connected"
        )
        assert spies.untouched() == [], (
            f"a superseded handler took a live machine out of rotation: "
            f"queue={spies.failed} pins={spies.pins} clients={spies.closed}"
        )
    finally:
        registry.unregister(server_id, newer)


@pytest.mark.asyncio
async def test_the_link_that_owns_the_row_still_clears_everything(monkeypatch):
    """The control, so the branch above is a supersession check and not a way to skip cleanup.

    The connection that is still held on its own way out must fail the queue, drop the pins, close the
    outbound client, and write `offline` — #999's guarantees, unchanged.
    """
    server_id, ws, handler = await _connected(monkeypatch)
    spies = _Spies(monkeypatch)

    await ws.incoming.put(_DISCONNECT)
    await handler.settle()

    assert registry.get(server_id) is None
    assert await _status_of(server_id) is ServerStatus.offline
    assert spies.failed == [server_id], spies.failed
    assert spies.pins == [server_id], spies.pins
    assert spies.closed == [server_id], spies.closed


@pytest.mark.asyncio
async def test_a_replaced_link_still_fails_its_own_in_flight_request(monkeypatch):
    """#692's accepted cost survives the fix: the replaced connection's work fails, and only that work.

    `register` fails the older connection's pending requests. This asserts the same thing through the
    handler, so a later "cleanup guard" cannot quietly widen the exemption to the requests too.
    """
    server_id, ws, handler = await _connected(monkeypatch)
    spies = _Spies(monkeypatch)

    conn = registry.get(server_id)
    assert conn is not None
    pr = conn.new_pending()

    newer = TunnelConnection(_FakeWS("not-looked-at"), server_id=server_id)
    await registry.register(newer)
    assert "replaced by a newer connection" in str(pr.error), pr.error

    await ws.incoming.put(_DISCONNECT)
    await handler.settle()

    try:
        assert pr.head.done() and isinstance(pr.head.exception(), ConnectionError), pr.head
        assert spies.untouched() == [], spies.untouched()
        assert await _status_of(server_id) is ServerStatus.online
    finally:
        registry.unregister(server_id, newer)
