"""#937: what a disabled machine is asked for — nothing, and the row stops moving.

The ticket is a contradiction between two documents and one gate. `docs/authentication.md` and
`docs/security.md` promised that a disabled server's agent "keeps reporting the engine's health, and
keeps refreshing its model rows", so a card reading `online` while disabled was said to be current
information. `monitor/health.py` does the opposite: `probeable` requires `enabled`, and
`health_check_cycle` is the router's **only** periodic discovery caller — `run_discovery_cycle()` has no
caller at all, and the tunnel agent proxies frames without ever asking its engine anything. Discovery for
a disabled row therefore happens at two moments only: the agent's connect (`tunnel/endpoint.py`) and an
explicit *Refresh models*.

#937 ruled the behaviour (A: a disabled server receives nothing from the router at all — no request, no
probe, no model refresh) and the documents were corrected to say so. What this file pins is the gate that
makes the ruling true, in the two shapes that are easy to get wrong:

* a disabled row is not discovered, and what the last probe left on it stays — its `status`, its
  `last_seen_at` and its model rows stop moving rather than being refreshed to a fresh `online`;
* a socket does not reopen the door. #245 keeps a tunnel agent connected while its row is disabled, so a
  test that only checked a direct row could pass while a tunnel row with its agent up got probed anyway;
* the silence is not read as health. The cycle grows the row's offline backoff (#32) instead of recording
  a probe failure, so clients get a growing `Retry-After` for its cached models without the machine being
  marked degraded for a switch its owner made on purpose.

`discover_server` is stubbed here: the question is *who is asked*, not what an engine answers. The
request side of the same ruling — that no inference request reaches a disabled engine either — is
measured on the wire by `tests/test_disable_gate_on_wire.py` (#826).
"""
from __future__ import annotations

import os
import uuid

from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import ConnectMode, Server, ServerStatus, ShareScope, User, utcnow
from buncha_ai.monitor.health import health_check_cycle


async def _admin_id() -> int:
    async with get_session_factory()() as session:
        admin = (await session.exec(
            select(User).where(
                User.username == os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"])
        )).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _server(owner_id: int, *, connect_mode: ConnectMode, enabled: bool) -> Server:
    """A row with a stamp and a status, so "it stopped moving" is measurable rather than null."""
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=f"asked-{uuid.uuid4().hex[:8]}", connect_mode=connect_mode,
            engine_url="http://127.0.0.1:1", share_scope=ShareScope.owner, enabled=enabled,
            status=ServerStatus.online, last_seen_at=utcnow(),
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return server


async def _row(server_id: int) -> Server:
    async with get_session_factory()() as session:
        server = await session.get(Server, server_id)
        assert server is not None
        return server


class _StubRegistry:
    """The tunnel registry seen from the health loop: every server answers as online, or as offline."""

    def __init__(self, *, online: bool) -> None:
        self.online = online

    def is_online(self, server_id: int) -> bool:
        return self.online


def _stub_discovery(monkeypatch, health):
    """Record every probe the cycle starts, and answer as if the engine replied."""
    asked: list[int] = []

    async def fake_discover(server_id: int, force_reprobe: bool = False) -> bool:
        asked.append(server_id)
        return True

    monkeypatch.setattr(health, "discover_server", fake_discover)
    return asked


async def test_a_disabled_server_is_never_probed_and_its_row_stops_moving(monkeypatch) -> None:
    """The ruling's two halves in one cycle: nobody is dialed, and nothing on the row is refreshed."""
    import buncha_ai.monitor.health as health

    asked = _stub_discovery(monkeypatch, health)
    admin = await _admin_id()
    off = await _server(admin, connect_mode=ConnectMode.direct, enabled=False)
    on = await _server(admin, connect_mode=ConnectMode.direct, enabled=True)
    stamp, status = off.last_seen_at, off.status

    await health_check_cycle()
    await health_check_cycle()

    assert asked == [on.id, on.id], "a disabled machine was discovered, or an enabled one was skipped"
    after = await _row(off.id)
    assert after.last_seen_at == stamp, "a disabled row's last-seen time kept moving"
    assert after.status is status, "a disabled row's health status was rewritten"
    # The silence is a switch, not a fault: the offline backoff grows so a caller asking for one of this
    # machine's cached models gets a growing Retry-After, while the probe-failure counter — the thing
    # that would mark it degraded — is not fed (#32's rule, kept by #937's ruling).
    assert after.backoff_attempt > 0, "a disabled row answers Retry-After for nothing"


async def test_a_live_tunnel_socket_does_not_make_a_disabled_row_probeable(monkeypatch) -> None:
    """#245 keeps the socket up while #937 keeps the engine quiet: one does not reopen the other.

    Without the stub registry this file would only prove the direct case. A tunnel row whose agent is
    connected is exactly the machine the old documents described as "still reporting health", so this is
    the position that had to be refused by hand.
    """
    import buncha_ai.monitor.health as health

    asked = _stub_discovery(monkeypatch, health)
    monkeypatch.setattr(health, "registry", _StubRegistry(online=True))
    admin = await _admin_id()
    off = await _server(admin, connect_mode=ConnectMode.tunnel, enabled=False)
    on = await _server(admin, connect_mode=ConnectMode.tunnel, enabled=True)

    await health_check_cycle()

    assert asked == [on.id], "a disabled tunnel row was probed while its agent sat connected"
    assert off.id not in asked


async def test_the_same_row_is_probed_again_once_its_switch_is_on(monkeypatch) -> None:
    """The gate reads the switch each cycle, so a disable is a pause and not a removal (#406).

    This stops the first test being satisfied by a machine the cycle never visits at all.
    """
    import buncha_ai.monitor.health as health

    asked = _stub_discovery(monkeypatch, health)
    admin = await _admin_id()
    row = await _server(admin, connect_mode=ConnectMode.direct, enabled=False)

    await health_check_cycle()
    assert asked == []

    async with get_session_factory()() as session:
        server = await session.get(Server, row.id)
        assert server is not None
        server.enabled = True
        session.add(server)
        await session.commit()

    await health_check_cycle()
    assert asked == [row.id], "re-enabling did not put the machine back in the health cycle"
