"""Model discovery (§6.6, §6.9) — GET /v1/models per server, cached in ServerModel.

Triggered on tunnel connect / direct-server creation and on the health-check cadence
(§11). Load-state is best-effort normalized to ready/loading/unloaded (decision D3);
engines that do not report it are treated as ready.
"""
from __future__ import annotations

import json

from sqlmodel import select

from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import ConnectMode, EngineType, ModelStatus, Server, ServerModel, ServerStatus, utcnow
from ..tunnel.registry import registry
from .engine_fingerprint import fingerprint_engine
from .transport import build_client

_READY = {"ready", "loaded", "running", "online"}
_LOADING = {"loading", "warming", "starting", "partial"}
_UNLOADED = {"unloaded", "evicted", "not loaded", "cold", "offloaded"}


def _normalize_load_state(entry: dict) -> ModelStatus:
    raw = entry.get("status") or entry.get("state") or entry.get("load_state")
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in _READY:
            return ModelStatus.ready
        if s in _LOADING:
            return ModelStatus.loading
        if s in _UNLOADED:
            return ModelStatus.unloaded
    return ModelStatus.ready  # best-effort default (§6.9)


def _context_length(entry: dict) -> int | None:
    for key in ("context_length", "max_context", "n_ctx", "max_position_embeddings", "context"):
        val = entry.get(key)
        if isinstance(val, int):
            return val
    props = entry.get("properties")
    if isinstance(props, dict):
        for key in ("context_length", "max_context"):
            val = props.get(key)
            if isinstance(val, int):
                return val
    return None


async def set_server_status(server_id: int, status: ServerStatus) -> None:
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is not None:
            server.status = status
            if status == ServerStatus.online:
                server.last_seen_at = utcnow()
            session.add(server)
            await session.commit()


async def discover_server(server_id: int, *, force_reprobe: bool = False) -> bool:
    """Fetch and cache a server's models. Returns True on a successful probe (even if
    the engine advertises zero models), False on transport failure or a non-200.

    Success → server marked online. A failed probe does NOT change status here; the
    health loop owns the degraded transition after `health_failure_threshold`
    consecutive failures (§11), so a single blip does not flap a server out of routing.

    On the first successful probe (or when ``force_reprobe`` is set) the engine is also
    fingerprinted (#87) and cached on the server, so later cycles skip the extra probes.
    """
    log = get_logger("discovery")
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is None:
            return False
        need_fingerprint = force_reprobe or server.engine_type in (None, EngineType.unknown.value)

    client = build_client(server)
    engine_type: str | None = None
    engine_version: str | None = None
    try:
        resp = await client.get("/v1/models")
        if resp.status_code != 200:
            log.warning("discovery_bad_status", server_id=server_id, status=resp.status_code)
            return False
        entries = resp.json().get("data", [])
        if need_fingerprint:
            engine_type, engine_version = await fingerprint_engine(client, entries)
    except Exception as exc:  # transport offline / engine unreachable
        log.warning("discovery_failed", server_id=server_id, error=str(exc))
        return False
    finally:
        await client.aclose()

    async with factory() as session:
        existing = {
            sm.model_id: sm
            for sm in (
                await session.exec(select(ServerModel).where(ServerModel.server_id == server_id))
            ).all()
        }
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            model_id = entry.get("id")
            if not model_id:
                continue
            model_id = str(model_id)
            seen.add(model_id)
            status = _normalize_load_state(entry)
            ctx = _context_length(entry)
            meta = json.dumps(entry)
            row = existing.get(model_id)
            if row is None:
                session.add(ServerModel(
                    server_id=server_id, model_id=model_id, meta_json=meta,
                    context_length=ctx, status=status, updated_at=utcnow(),
                ))
            else:
                row.meta_json = meta
                row.context_length = ctx
                row.status = status
                row.updated_at = utcnow()
                session.add(row)

        for model_id, row in existing.items():
            if model_id not in seen:
                await session.delete(row)

        server = await session.get(Server, server_id)
        if server is not None:
            server.status = ServerStatus.online
            server.last_seen_at = utcnow()
            if engine_type is not None:
                server.engine_type = engine_type
                server.engine_version = engine_version
                server.engine_detected_at = utcnow()
            session.add(server)
        await session.commit()

    log.info(
        "discovery_ok", server_id=server_id, models=len(seen),
        engine=engine_type or (server.engine_type if server else None),
    )
    return True


async def run_discovery_cycle() -> int:
    """Discover every reachable server once (tunnel: only if online; direct: always).
    Returns the number of servers probed successfully."""
    log = get_logger("discovery")
    factory = get_session_factory()
    async with factory() as session:
        servers = (await session.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
    total = 0
    for server in servers:
        if server.connect_mode == ConnectMode.tunnel and not registry.is_online(server.id):
            continue
        try:
            if await discover_server(server.id):
                total += 1
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("discovery_cycle_error", server_id=server.id, error=str(exc))
    return total
