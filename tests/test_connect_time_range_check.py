"""#1037: public-tier direct rows re-resolve and range-check at connect time.

The save-time and health-cycle guard (#289) can be outrun by DNS rebinding between the cycle and
the next dial. A direct row whose health-cycle answer was public now re-resolves at each new TCP
connection and refuses a private/loopback/metadata answer before opening a socket; public rotation
is allowed, and private/LAN rows stay on #289's no-dispatch-lookup path.
"""
from __future__ import annotations

import asyncio
import socket
import uuid
from typing import Any

import httpcore
import pytest
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai.admin.engine_policy import enforce_engine_addresses
from buncha_ai.db import get_session_factory
from buncha_ai.models import ConnectMode, Server, User
from buncha_ai.proxy import ssrf
from buncha_ai.proxy.ssrf import engine_address_check
from buncha_ai.proxy.transport import _EngineAddressGuardedBackend, build_client
from buncha_ai.security import hash_password

ADMIN_USER = "admin"
HOST = "rebind-check.test"
PUBLIC_URL = f"https://{HOST}:8443"


@pytest.fixture
def dns(monkeypatch):
    answers: dict[str, list[str]] = {}

    def fake(host: str, port: int = 0, **kwargs: Any) -> list[Any]:
        addrs = answers.get(host)
        if addrs is None:
            raise socket.gaierror(f"no answer for {host}")
        family = socket.AF_INET6 if ":" in addrs[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, port)) for a in addrs]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake)
    return answers


def _server(url: str = PUBLIC_URL, *, public: bool = True) -> Server:
    return Server(owner_id=1, name=f"rebind-{uuid.uuid4().hex[:6]}",
                  connect_mode=ConnectMode.direct, engine_url=url,
                  engine_address_public=public)


def test_engine_address_check_reports_public_only_when_every_answer_is_public(dns):
    dns[HOST] = ["8.8.8.8", "1.1.1.1"]
    check = engine_address_check(PUBLIC_URL)
    assert check.verdict is None and check.public is True
    dns[HOST] = ["192.168.1.5"]
    check = engine_address_check(PUBLIC_URL)
    assert check.verdict is None and check.public is False
    dns[HOST] = ["8.8.8.8", "192.168.1.5"]
    assert engine_address_check(PUBLIC_URL).public is False
    dns[HOST] = ["169.254.169.254"]
    check = engine_address_check(PUBLIC_URL)
    assert check.public is False and check.verdict is not None
    assert check.verdict.tier == "blocked"


def test_public_row_refuses_a_rebound_private_answer_and_logs_it(dns):
    dns[HOST] = ["169.254.169.254"]

    class Inner:
        async def connect_tcp(self, **_kwargs):
            raise AssertionError("the guarded dial must not reach the inner backend")

    backend = _EngineAddressGuardedBackend(
        Inner(), server_id=7, server_name="box", engine_url=PUBLIC_URL)
    with capture_logs() as logs:
        with pytest.raises(httpcore.ConnectError) as got:
            asyncio.run(backend.connect_tcp(HOST, 8443))
    assert "blocked address" in str(got.value)
    refused = [e for e in logs if e.get("event") == "engine_address_rebind_refused"]
    assert len(refused) == 1 and refused[0]["server_id"] == 7
    assert refused[0]["tier"] == "blocked" and "169.254.169.254" in refused[0]["address"]


def test_public_rotation_is_allowed(dns):
    dns[HOST] = ["8.8.8.8", "1.1.1.1"]

    class Inner:
        async def connect_tcp(self, **kwargs):
            return ("connected", kwargs["host"], kwargs["port"])

    backend = _EngineAddressGuardedBackend(
        Inner(), server_id=7, server_name="box", engine_url=PUBLIC_URL)
    assert asyncio.run(backend.connect_tcp(HOST, 8443)) == ("connected", HOST, 8443)


def test_private_row_builds_no_guard_and_public_row_does(dns):
    # The guard is configured from the stored health-cycle marker; a private/LAN row stays unguarded.
    dns[HOST] = ["8.8.8.8"]
    public_client = build_client(_server(public=True))
    private_client = build_client(_server(public=False))
    assert isinstance(public_client._transport._pool._network_backend,
                      _EngineAddressGuardedBackend)
    assert not isinstance(private_client._transport._pool._network_backend,
                          _EngineAddressGuardedBackend)
    asyncio.run(public_client.aclose())
    asyncio.run(private_client.aclose())


def test_health_cycle_stores_public_flag_and_clears_it_when_answer_moves_private(dns):
    dns[HOST] = ["8.8.8.8"]

    async def _seed() -> int:
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password("pass-word-123"),
                             is_admin=True)
                s.add(admin)
                await s.commit()
                await s.refresh(admin)
            srv = Server(owner_id=admin.id, name=f"pub-{uuid.uuid4().hex[:8]}",
                         connect_mode=ConnectMode.direct, engine_url=PUBLIC_URL)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    sid = asyncio.run(_seed())
    asyncio.run(enforce_engine_addresses())
    async def _row():
        async with get_session_factory()() as s:
            return await s.get(Server, sid)
    assert asyncio.run(_row()).engine_address_public is True
    dns[HOST] = ["192.168.1.5"]
    asyncio.run(enforce_engine_addresses())
    assert asyncio.run(_row()).engine_address_public is False
