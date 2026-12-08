"""Offline-server backoff (#32).

When a server is offline / degraded / disabled its last-known models stay cached in ServerModel
(discovery only rewrites them on a successful probe). A request that resolves to one of those
cached models — but whose only authorized hosts are unavailable — returns 503 with an exponentially
growing Retry-After (base → doubling → capped at ~5 min) instead of a 404, until the server recovers.

Covers: the backoff math (doubling + cap), the 503/Retry-After resolution for degraded and disabled
servers (bare and `server/`-prefixed forms), the 404 that still applies to a genuinely unknown
model, normal resolution for a live server, growth across successive probe failures, and the fact
that an offline model is cached (so it backs off) yet not advertised in /v1/models.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.keys import KeyPrincipal, clear_key_cache
from buncha_ai.auth.tokens import generate_client_key, hash_token, key_prefix
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.proxy.backoff import backoff_delay, record_probe_failure, retry_after_seconds
from buncha_ai.proxy.eligibility import resolve_candidates_full
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.tunnel.registry import TunnelConnection, registry

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
DEAD_ENGINE = "http://127.0.0.1:59999"


@pytest.fixture(autouse=True)
def _ensure_schema():
    with TestClient(app):
        yield


# --------------------------------------------------------------------------- helpers
def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _seed_server(name: str, owner_id: int, scope: ShareScope = ShareScope.all) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE, share_scope=scope)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerModel(server_id=server_id, model_id=model_id))
            await s.commit()

    asyncio.run(_go())


def _set_server_status(server_id: int, status: ServerStatus) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            srv.status = status
            s.add(srv)
            await s.commit()

    asyncio.run(_go())


def _set_enabled(server_id: int, enabled: bool) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            srv.enabled = enabled
            s.add(srv)
            await s.commit()

    asyncio.run(_go())


def _set_backoff(server_id: int, attempt: int, until=None) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            srv.backoff_attempt = attempt
            srv.backoff_until = until
            s.add(srv)
            await s.commit()

    asyncio.run(_go())


def _make_key(user_id: int) -> tuple[int, str]:
    raw = generate_client_key()

    async def _go() -> int:
        async with get_session_factory()() as s:
            k = ClientKey(user_id=user_id, name=f"k-{uuid.uuid4().hex[:6]}",
                          key_hash=hash_token(raw), key_prefix=key_prefix(raw),
                          priority=KeyPriority.medium)
            s.add(k)
            await s.commit()
            await s.refresh(k)
            return k.id

    kid = asyncio.run(_go())
    clear_key_cache()
    return kid, raw


def _auth(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


def _resolve_error(requested: str, user_id: int) -> tuple[int, dict | None, str | None]:
    """Return (status, headers, code) from resolve_candidates_full — 200 when it resolves."""
    async def _go():
        principal = KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                                 privacy_mode=False, is_admin=False)
        async with get_session_factory()() as s:
            try:
                await resolve_candidates_full(s, principal, requested)
            except OpenAIAPIError as exc:
                return exc.status, exc.headers, exc.code
            return 200, None, None

    return asyncio.run(_go())


def _cleanup(server_ids: list[int]) -> None:
    """Drop seeded servers/models. Keys are deliberately NOT deleted (#177): an end-to-end 503
    writes a RequestLog refusal row referencing the key (#133 shape) and requestlog.key_id ->
    clientkey.id is RESTRICT; per-module isolation (#148) wipes the schema at module end anyway,
    and keys never interfere between tests (raw keys are unique, resolution uses KeyPrincipal).
    """
    async def _go() -> None:
        async with get_session_factory()() as s:
            for sid in server_ids:
                for sm in (await s.exec(select(ServerModel).where(ServerModel.server_id == sid))).all():
                    await s.delete(sm)
                srv = await s.get(Server, sid)
                if srv:
                    await s.delete(srv)
            await s.commit()

    asyncio.run(_go())
    clear_key_cache()


class _StubSocket:
    """A WebSocket stand-in: `registry.is_online` only asks that a connection is present and open."""

    async def send_json(self, msg: dict) -> None:  # pragma: no cover - never sent in this test
        pass

    async def close(self, code: int = 1000, reason: str = "") -> None:  # pragma: no cover
        pass


def test_degraded_tunnel_server_with_a_live_agent_backs_off_too():
    """#556: an engine dead *inside* a live tunnel is unavailable, not merely unhealthy-looking.

    The health loop probes a tunnel server only while its agent is connected, and that is exactly how
    it catches an engine that stopped answering behind a working link (#121: "same threshold rule").
    So a tunnel machine does get marked `degraded` — and eligibility read only the tunnel connection,
    which made the mark a fact the router wrote and never consulted. On the live fleet that gap cost one
    tunnel host 204 dispatch attempts in 24 h, every one of them `transport_error` at ~100 ms, with no
    refusal row naming the machine and no `Retry-After` for the clients to honour.

    The control half is what makes this a test of the mark rather than of a missing agent: the same
    server, with the same live connection, resolves normally while its status is `online` and backs off
    with the #32 refusal as soon as the health loop's mark is on it.
    """
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"deadengine-{tag}", admin)
    _seed_model(sid, f"m-{tag}")

    async def _make_tunnel() -> None:
        """Same row, now a tunnel server: its `engine_url` is what the *agent* dials on its own
        machine (#283), so the dead address describes the engine behind the link, not a dial the
        router makes — which is precisely the shape this ticket is about."""
        async with get_session_factory()() as s:
            srv = await s.get(Server, sid)
            srv.connect_mode = ConnectMode.tunnel
            srv.status = ServerStatus.online
            s.add(srv)
            await s.commit()

    asyncio.run(_make_tunnel())
    conn = TunnelConnection(_StubSocket(), sid)
    asyncio.run(registry.register(conn))
    try:
        # Control: live agent, `online` status -> the cached model resolves, no refusal.
        status, _headers, _code = _resolve_error(f"m-{tag}", admin)
        assert status == 200, "the agent connection alone must not be what makes this host unusable"

        _set_server_status(sid, ServerStatus.degraded)          # what the health loop writes
        _set_backoff(sid, attempt=3)                            # deterministic base*2^2 = 4
        status, headers, code = _resolve_error(f"m-{tag}", admin)
        assert status == 503 and code == "model_unavailable"
        assert headers and int(headers["Retry-After"]) == 4
    finally:
        registry.unregister(sid, conn)


# --------------------------------------------------------------------------- backoff math
def test_backoff_delay_doubles_and_caps():
    s = get_settings()
    assert backoff_delay(1) == s.backoff_base_s
    assert backoff_delay(2) == s.backoff_base_s * 2
    assert backoff_delay(4) == s.backoff_base_s * 8
    assert backoff_delay(9) == s.backoff_base_s * 256          # still under the cap
    assert backoff_delay(10) == s.backoff_max_s                # 1 * 512 → capped at 300
    assert backoff_delay(50) == s.backoff_max_s                # stays capped


def test_retry_after_uses_future_window_else_attempt_tier():
    now = utcnow()
    srv = Server(owner_id=1, name="x", engine_url=DEAD_ENGINE)  # in-memory, not persisted
    srv.backoff_attempt = 3
    srv.backoff_until = now + timedelta(seconds=10)
    assert retry_after_seconds(srv) == 10                       # honours the scheduled window
    srv.backoff_until = now - timedelta(seconds=1)             # window already passed
    assert retry_after_seconds(srv) == 4                        # falls back to base*2^(3-1)
    srv.backoff_attempt = 0
    srv.backoff_until = None                                    # never probed (e.g. just disabled)
    assert retry_after_seconds(srv) == 1                        # base tier, clamped to >= 1


# --------------------------------------------------------------------------- 503 + Retry-After
def test_degraded_server_model_resolves_to_503_with_retry_after():
    """Both the bare id and the `server/`-prefixed id back off rather than 404."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"down-{tag}", admin)
    _seed_model(sid, f"m-{tag}")
    _set_server_status(sid, ServerStatus.degraded)
    _set_backoff(sid, attempt=3)                                # deterministic base*2^2 = 4
    try:
        for req in (f"m-{tag}", f"down-{tag}/m-{tag}"):
            status, headers, code = _resolve_error(req, admin)
            assert status == 503
            assert headers and "Retry-After" in headers
            assert int(headers["Retry-After"]) == 4
            assert code == "model_unavailable"
    finally:
        _cleanup([sid])


def test_disabled_server_model_resolves_to_503_with_retry_after():
    """A manually disabled server (#33) is unavailable too — its cached models back off."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"off-{tag}", admin)
    _seed_model(sid, f"m-{tag}")
    _set_enabled(sid, False)                                    # status stays online, but disabled
    try:
        status, headers, code = _resolve_error(f"m-{tag}", admin)
        assert status == 503 and code == "model_unavailable"
        assert headers and int(headers["Retry-After"]) >= 1
    finally:
        _cleanup([sid])


def test_unknown_model_still_404_not_503():
    """A model no authorized server hosts (live or dead) is genuinely unknown → 404."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"live-{tag}", admin)
    _seed_model(sid, f"known-{tag}")
    _set_server_status(sid, ServerStatus.degraded)             # degraded, but the requested id is absent
    try:
        status, _, code = _resolve_error(f"nope-{tag}", admin)
        assert status == 404 and code == "model_not_found"
    finally:
        _cleanup([sid])


def test_live_server_model_resolves_normally():
    """A live direct server (offline status is usable) resolves the model with no backoff."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"up-{tag}", admin)                     # default status offline → live direct
    _seed_model(sid, f"m-{tag}")
    try:
        status, _headers, _code = _resolve_error(f"m-{tag}", admin)
        assert status == 200
    finally:
        _cleanup([sid])


def test_retry_after_grows_across_probe_failures_and_caps():
    """Successive failed probes push Retry-After up exponentially, capped at backoff_max_s."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"grow-{tag}", admin)
    _seed_model(sid, f"m-{tag}")
    _set_server_status(sid, ServerStatus.degraded)
    try:
        waits = []
        for attempt in (1, 2, 3, 4):
            asyncio.run(record_probe_failure(sid, attempt))
            status, headers, _ = _resolve_error(f"m-{tag}", admin)
            assert status == 503
            waits.append(int(headers["Retry-After"]))
        assert waits == sorted(waits) and len(set(waits)) == len(waits)   # strictly increasing
        assert all(1 <= w <= get_settings().backoff_max_s for w in waits)

        asyncio.run(record_probe_failure(sid, 40))                        # far past the cap
        _, headers, _ = _resolve_error(f"m-{tag}", admin)
        assert int(headers["Retry-After"]) == int(get_settings().backoff_max_s)
    finally:
        _cleanup([sid])


def test_chat_completion_to_offline_model_returns_503_retry_after_header():
    """End-to-end: the Retry-After header actually reaches the client on a proxied request."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"e2e-{tag}", admin)
    _seed_model(sid, f"m-{tag}")
    _set_server_status(sid, ServerStatus.degraded)
    _set_backoff(sid, attempt=2)                                # base*2 = 2
    _, key = _make_key(admin)
    try:
        with TestClient(app) as c:
            r = c.post("/v1/chat/completions", headers=_auth(key),
                       json={"model": f"m-{tag}", "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 503
            assert "retry-after" in r.headers
            assert int(r.headers["retry-after"]) == 2
            assert r.json()["error"]["code"] == "model_unavailable"
    finally:
        _cleanup([sid])


def test_offline_model_is_cached_but_not_advertised_and_backs_off():
    """The cached list keeps the model known (so it backs off) while /v1/models hides it."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"cache-{tag}", admin)
    _seed_model(sid, f"m-{tag}")
    _, key = _make_key(admin)
    try:
        with TestClient(app) as c:
            ids = {m["id"] for m in c.get("/v1/models", headers=_auth(key)).json()["data"]}
        assert f"cache-{tag}/m-{tag}" in ids                    # live → advertised

        _set_server_status(sid, ServerStatus.degraded)
        with TestClient(app) as c:
            ids = {m["id"] for m in c.get("/v1/models", headers=_auth(key)).json()["data"]}
        assert f"cache-{tag}/m-{tag}" not in ids                # offline → hidden from the catalog

        # Yet the ServerModel row is retained, so a request backs off (503) instead of 404.
        status, _headers, code = _resolve_error(f"m-{tag}", admin)
        assert status == 503 and code == "model_unavailable"
    finally:
        _cleanup([sid])
