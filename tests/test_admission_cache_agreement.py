"""#630: a cached admission answers exactly what a fresh one would.

Invalidation is the security half of a read-set cache; this is the correctness half. Both matter on
their own terms — a cache that invalidates everything is safe and worthless, and one that answers
quickly and differently is the worse bug — so the two are separate files rather than one suite that
happens to cover both.

The risk this file is really written against is `detach()`: the cache stores copies of rows with their
ORM state removed, because a cached row must not be flushable by a consumer. A plain-copy row that
silently lacks a column — one SQLAlchemy loads lazily, one a subclass adds — would not look wrong in a
test that only ever reads `id`, and would look like `AttributeError` on the first request that reads the
field that matters. So the first test compares **every** field, and the rest compare the answers the
rule layer gives from the copies against the answers it gives from loaded rows, across the share scopes
and privacy modes that decide eligibility.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    KeyPriority,
    ModelStatus,
    Server,
    ServerModel,
    ServerStatus,
    ServerUser,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.proxy import admission_cache
from buncha_ai.proxy.eligibility import authorized_servers, candidates_for_model

DEAD_ENGINE = "http://127.0.0.1:59999"


@pytest.fixture(autouse=True)
def _world():
    with TestClient(app):
        admission_cache.clear()
        yield
    admission_cache.clear()


def _rich_server(owner_id: int, name: str, *, scope: ShareScope, model_id: str,
                   enabled: bool = True) -> int:
    """A row with something in every column admission or a consumer might reach for.

    Deliberately awkward values: a free-text label with no rule of its own (#207), a `specific` scope,
    a degraded status, an explicit protocol list, a tombstone timestamp field left at None, and a model
    selection that is JSON — the shapes a copy could easily lose if the copy were shallow in the wrong
    place.
    """
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(
                owner_id=owner_id, name=name, display_name=f"{name} — the good one",
                connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE, share_scope=scope,
                enabled=enabled, status=ServerStatus.online, protocols_json='["openai", "anthropic"]',
                model_access_mode="allowlist",
                model_selection_json=json.dumps([model_id, "beta"]),
                max_concurrent=7, engine_type="strata", engine_version="1.2.3",
                engine_detected_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
                insecure_transport=True,
            )
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            sid = int(srv.id)
            s.add(ServerModel(
                server_id=sid, model_id=model_id,
                status=ModelStatus.ready, context_length=4096, meta_json='{"cycles": 1}',
                capabilities_json='{"tools": true}', capability_overlay_json='{"vision": false}',
                reasoning_levels_json='["low", "high"]',
            ))
            await s.commit()
            return sid

    return asyncio.run(_go())


def _user(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = User(username=username, password_hash="x", is_admin=False, is_active=True)
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return int(row.id)

    return asyncio.run(_go())


def _principal(user_id: int | None, *, privacy: bool = False) -> KeyPrincipal:
    return KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                        privacy_mode=privacy, is_admin=False)


# --------------------------------------------------------------------------- the copies are complete
def test_a_cached_row_carries_every_field_the_loaded_row_has():
    owner = _user("owner-fields")
    server = _rich_server(owner, "box-fields", scope=ShareScope.all, model_id="fields-alpha")

    async def _go() -> tuple[dict[str, Any], dict[str, Any]]:
        async with get_session_factory()() as s:
            fresh = await s.get(Server, server)
            await s.refresh(fresh)
            cached = (await authorized_servers(s, _principal(owner)))[0]
            return fresh.model_dump(), cached.model_dump()

    loaded, copy = asyncio.run(_go())
    assert copy == loaded, (
        "the detached copy differs from the loaded row — a column the copy never carried, which is "
        "an AttributeError on whichever request reads it"
    )
    # And on both directions of the field set, so a dropped key cannot hide in either.
    assert set(copy) == set(loaded)


def test_a_cached_model_row_carries_every_field_the_loaded_row_has():
    owner = _user("owner-model-fields")
    server = _rich_server(owner, "box-model-fields", scope=ShareScope.all,
                     model_id="modelfields-alpha")

    async def _go() -> tuple[dict[str, Any], dict[str, Any]]:
        async with get_session_factory()() as s:
            servers = await authorized_servers(s, _principal(owner))
            pairs = await candidates_for_model(s, servers, "modelfields-alpha")
            loaded = (await s.exec(select(ServerModel).where(ServerModel.server_id == server))).all()[0]
            await s.refresh(loaded)
            return loaded.model_dump(), dict(pairs[0][1].model_dump())

    loaded, copy = asyncio.run(_go())
    assert copy == loaded


def test_a_cached_row_is_still_readable_after_its_session_and_loop_are_gone():
    """The property that lets a cached row outlive a request: no ORM state to expire.

    A loaded row read after its session closed is a `DetachedInstanceError` or a silent re-query. The
    copy is neither, and each admission runs its own session, so this is not a hypothetical shape — it
    is what the next request does with the entry.
    """
    owner = _user("owner-loop")
    server = _rich_server(owner, "box-loop", scope=ShareScope.all, model_id="loop-alpha")

    async def _read() -> Any:
        async with get_session_factory()() as s:
            return (await authorized_servers(s, _principal(owner)))[0]

    row = asyncio.run(_read())
    # The session that produced it has closed; a loaded ORM row would now expire or re-query.
    assert row.id == server
    assert row.name == "box-loop"
    assert row.model_access_mode == "allowlist"
    assert row.max_concurrent == 7
    assert row.protocols_json == '["openai", "anthropic"]'
    # And a second, different loop reads the same cached entry without incident.
    second = asyncio.run(_read())
    assert second.name == "box-loop"
    assert second is not row


# --------------------------------------------------------------------------- the answers agree
def test_the_warm_answer_is_the_cold_answer_across_the_authorisation_matrix():
    """Same fleet, same callers: clearing the cache must not change who may route what.

    Matrix: a machine shared with everyone, one kept by its owner, one shared to a named account; and
    callers who are the owner, the grantee, an unrelated account, that account with a private key, and a
    keyless caller. Every cell is asked cold, then warm, then warm again — because a first warm read is
    what fills the entry, and a second is the one the fleet actually serves.
    """
    owner = _user("matrix-owner")
    grantee = _user("matrix-grantee")
    stranger = _user("matrix-stranger")

    async def _seed() -> tuple[int, int, int]:
        async with get_session_factory()() as s:
            everyone = Server(owner_id=owner, name="matrix-all", connect_mode=ConnectMode.direct,
                              engine_url=DEAD_ENGINE, share_scope=ShareScope.all)
            mine = Server(owner_id=owner, name="matrix-owner", connect_mode=ConnectMode.direct,
                          engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
            specific = Server(owner_id=owner, name="matrix-specific", connect_mode=ConnectMode.direct,
                              engine_url=DEAD_ENGINE, share_scope=ShareScope.specific)
            s.add_all([everyone, mine, specific])
            await s.commit()
            await s.refresh(specific)
            s.add(ServerUser(server_id=int(specific.id), user_id=grantee))
            for srv in (everyone, mine, specific):
                s.add(ServerModel(server_id=int(srv.id), model_id="alpha"))
            await s.commit()
            return int(everyone.id), int(mine.id), int(specific.id)

    everyone_id, mine_id, specific_id = asyncio.run(_seed())
    callers = {
        "owner": _principal(owner),
        "grantee": _principal(grantee),
        "stranger": _principal(stranger),
        "stranger-private": _principal(stranger, privacy=True),
        "keyless": KeyPrincipal(key_id=0, user_id=None, priority=KeyPriority.medium,
                                privacy_mode=False, is_admin=False),
    }

    async def _ask() -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        async with get_session_factory()() as s:
            for label, principal in callers.items():
                servers = await authorized_servers(s, principal)
                out[label] = sorted(int(x.id) for x in servers)
        return out

    async def _ask_candidates() -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        async with get_session_factory()() as s:
            for label, principal in callers.items():
                servers = await authorized_servers(s, principal)
                pairs = await candidates_for_model(s, servers, "alpha")
                out[label] = sorted({int(srv.id) for srv, _row in pairs})
        return out

    cold = asyncio.run(_ask())
    warm = asyncio.run(_ask())
    again = asyncio.run(_ask())
    assert cold == warm == again
    cold_models = asyncio.run(_ask_candidates())
    warm_models = asyncio.run(_ask_candidates())
    assert cold_models == warm_models

    # The matrix is not vacuous: if every caller saw the same set, the equality above would prove
    # nothing, and the shapes below are the ones #141 and #208 exist to keep apart.
    assert cold["owner"] == sorted([everyone_id, mine_id, specific_id])
    assert cold["grantee"] == sorted([everyone_id, specific_id])
    assert cold["stranger"] == [everyone_id]
    assert cold["stranger-private"] == []
    assert cold["keyless"] == [everyone_id]
    assert cold_models == cold, "a model list narrowed to nothing the caller may not use"


def test_a_warm_read_set_survives_a_model_row_being_tombstoned():
    """#88 through the cache: a tombstoned row stops being a candidate on the next admission."""
    owner = _user("owner-tomb-model")

    async def _seed() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner, name="box-tomb-model", connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE, share_scope=ShareScope.all)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            sid = int(srv.id)
            s.add(ServerModel(server_id=sid, model_id="tomb-alpha"))
            await s.commit()
            return sid

    server = asyncio.run(_seed())

    async def _ask() -> list[int]:
        async with get_session_factory()() as s:
            servers = await authorized_servers(s, _principal(owner))
            return [int(srv.id) for srv, _row in await candidates_for_model(s, servers, "tomb-alpha")]

    assert asyncio.run(_ask()) == [server]
    assert asyncio.run(_ask()) == [server], "warm, and still a candidate"

    async def _tombstone() -> None:
        async with get_session_factory()() as s:
            row = (await s.exec(select(ServerModel).where(
                ServerModel.server_id == server, ServerModel.model_id == "tomb-alpha"
            ))).first()
            row.deleted_at = utcnow()
            s.add(row)
            await s.commit()

    asyncio.run(_tombstone())
    assert asyncio.run(_ask()) == []
