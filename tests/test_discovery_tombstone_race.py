"""#973: a discovery cycle that finishes after a deletion leaves the tombstone alone.

A live test on 2026-12-22 deleted a tunnel server while its agent's first discovery was in flight.
`GET /servers/26` afterwards answered:

```json
{"id": 26, "deleted": true, "status": "online", "online": false, "routable": false}
```

Every other tombstone on that fleet read `status: offline`. The row is not routable — eligibility
filters `deleted_at` — so nothing was served from a server that had been deleted. What was broken is
the answer the router gives about its own fleet: a listing with `deleted=all`, an export, or a person
reading the panel is told a machine that no longer exists is online.

Two writes let that happen, both in `proxy/discovery.py`, and both read the row *before* the probe:

* the cycle dials a deleted server at all, although the cascade has already cleared its `engine_url`,
  its tunnel token and its model rows;
* the cycle's write transaction then stamps `status = online`, `last_seen_at` and the engine
  fingerprint onto the tombstone — and, worse than the status, **inserts `ServerModel` rows** for the
  models the engine still advertises. The cascade deletes those rows, so the resurrected ones are live
  rows for a server that no longer exists.

The fix is to ask the tombstone question twice: before dialling, and again inside the write
transaction, where the deletion may have landed while the probe was in flight. `set_server_status`,
the one door that writes a status, keeps the same rule so a writer added later cannot slip past it.

`#88`'s rule is untouched: a *model* the engine re-advertises still clears its own tombstone, because
that row belongs to a server that exists.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai.admin.cascade import tombstone_server
from buncha_ai.db import get_session_factory
from buncha_ai.models import (
    ConnectMode,
    EngineType,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
)
from buncha_ai.proxy import upstream_clients
from buncha_ai.proxy.discovery import discover_server, set_server_status
from buncha_ai.proxy.protocols import OPENAI

MODELS_BODY = {"data": [{"id": "ghost-model", "owned_by": "operator"}]}


# ------------------------------------------------------------------ the fixtures
async def _server(*, deleted: bool = False) -> int:
    """A direct server with an owner who may route, and an engine family already learned.

    `engine_type` is set so the cycle is an ordinary one: with it unknown, discovery fingerprints the
    engine first and the test would spend probes on a question it is not asking.
    """
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as session:
        owner = User(username=f"own-{suffix}", password_hash="x")
        session.add(owner)
        await session.commit()
        await session.refresh(owner)
        srv = Server(
            owner_id=owner.id, name=f"tomb-{suffix}", connect_mode=ConnectMode.direct,
            engine_url="http://engine.test", share_scope=ShareScope.owner,
            engine_type=EngineType.vllm.value,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        server_id = int(srv.id)
    if deleted:
        await _tombstone(server_id)
    return server_id


async def _tombstone(server_id: int) -> None:
    """The operator's delete, through the door the REST API and the page both use."""
    factory = get_session_factory()
    async with factory() as session:
        await tombstone_server(session, server_id)
        await session.commit()


async def _row(server_id: int) -> Server:
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(Server, server_id)
        assert row is not None
        return row


async def _model_rows(server_id: int) -> list[str]:
    factory = get_session_factory()
    async with factory() as session:
        return [
            row.model_id
            for row in (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id)
            )).all()
        ]


def _engine(monkeypatch, *, on_models=None) -> list[str]:
    """A live engine answering `/v1/models`, and the paths it was asked for.

    Patched at `build_client`, the cache's own construction seam, so `client_for` and its handle
    bookkeeping are the real ones and only the socket is replaced.

    `on_models` runs *inside* the response to `/v1/models` — that is how the deletion lands during the
    probe rather than before or after it, which is the window the ticket measured.
    """
    dials: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        dials.append(f"{request.method} {request.url.path}")
        if request.method == "GET" and request.url.path == "/v1/models":
            if on_models is not None:
                await on_models()
            return httpx.Response(200, json=MODELS_BODY)
        return httpx.Response(404, json={"detail": "not here"})

    def build(server: Any, protocol: str = OPENAI) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://engine.test")

    monkeypatch.setattr(upstream_clients, "build_client", build)
    return dials


# ------------------------------------------------------------------ the finding
def test_discovery_does_not_dial_a_deleted_server(monkeypatch) -> None:
    """The cascade already emptied the row, so there is nothing left to ask it."""
    server_id = asyncio.run(_server(deleted=True))
    dials = _engine(monkeypatch)

    async def go() -> bool:
        with capture_logs() as logs:
            result = await discover_server(server_id)
        return result, [line["event"] for line in logs]

    result, events = asyncio.run(go())
    assert result is False, "a deleted server reported a successful probe"
    assert dials == [], f"discovery dialled a deleted server: {dials}"
    assert "discovery_tombstoned_skipped" in events, "the refusal said nothing about why"
    row = asyncio.run(_row(server_id))
    assert row.status is ServerStatus.offline, "the tombstone reads online"
    assert asyncio.run(_model_rows(server_id)) == []


def test_a_deletion_during_the_probe_writes_nothing(monkeypatch) -> None:
    """The race itself: the delete lands after the dial and before the write.

    The cycle read the row while it was live, so the pre-probe guard cannot help; what has to hold is
    that the write transaction re-asks. `last_seen_at` and `status` stay as the deletion left them, and
    the model rows the cascade deleted stay deleted — an upsert here would make live rows for a server
    that no longer exists.
    """
    server_id = asyncio.run(_server())
    dials = _engine(monkeypatch, on_models=lambda: _tombstone(server_id))

    async def go() -> bool:
        with capture_logs() as logs:
            result = await discover_server(server_id)
        return result, [line["event"] for line in logs]

    result, events = asyncio.run(go())
    assert dials, "the cycle never dialled, so this never measured the race"
    assert result is False, "a cycle that wrote nothing did not report writing nothing"
    assert "discovery_tombstoned_write_skipped" in events, (
        "the cycle wrote onto the tombstone without saying it refused to"
    )
    row = asyncio.run(_row(server_id))
    assert row.deleted_at is not None
    assert row.status is ServerStatus.offline, "the tombstone reads online"
    assert asyncio.run(_model_rows(server_id)) == [], "the deleted server was re-advertised"


def test_the_status_door_does_not_revive_a_tombstone() -> None:
    """The invariant, at the one door that writes a status.

    The health loop filters `deleted_at IS NULL`, so nothing reaches this from a normal cycle; the rule
    is here so a future writer cannot reach a tombstone through the door instead of around it. No write
    means no #110 event: a server that no longer exists is not a fleet event.
    """
    live = asyncio.run(_server())
    tombstoned = asyncio.run(_server(deleted=True))

    def flip(server_id: int) -> list[str]:
        async def go() -> list[str]:
            with capture_logs() as logs:
                await set_server_status(server_id, ServerStatus.online)
            return [str(line["event"]) for line in logs]

        return asyncio.run(go())

    # #739's record is the observable: a real flip writes one `server_health_changed` line. The live
    # run is what keeps the tombstone assertion from being vacuous — if a real flip recorded nothing,
    # "the tombstone recorded nothing" would prove nothing.
    flipped = [event for event in flip(live) if "server_health_changed" in event]
    assert flipped, f"a live flip recorded no health change: {flip(live)}"
    assert [event for event in flip(tombstoned) if "server_health_changed" in event] == [], (
        "a tombstone was recorded as a health change"
    )
    assert asyncio.run(_row(tombstoned)).status is ServerStatus.offline, "a tombstone moved to online"


# ------------------------------------------------------------------ the control
def test_a_live_server_still_settles_online(monkeypatch) -> None:
    """The guards are about tombstones: an ordinary cycle still writes status and models."""
    server_id = asyncio.run(_server())
    dials = _engine(monkeypatch)

    assert asyncio.run(discover_server(server_id)) is True
    assert "/v1/models" in [d.split(" ", 1)[1] for d in dials]
    row = asyncio.run(_row(server_id))
    assert row.status is ServerStatus.online
    assert asyncio.run(_model_rows(server_id)) == ["ghost-model"]
