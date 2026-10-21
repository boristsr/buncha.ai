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
from ..notify import ServerStatusChanged, emit
from ..routing.warmth import invalidate_server
from ..tunnel.registry import registry
from .engine_enrich import enrich_models, normalize_capabilities
from .engine_fingerprint import fingerprint_engine
from .transport import build_client

_READY = {"ready", "loaded", "running", "online"}
_LOADING = {"loading", "warming", "starting", "partial"}
_UNLOADED = {"unloaded", "evicted", "not loaded", "not-loaded", "cold", "offloaded"}

# Engine families whose native endpoint carries context length and capabilities (#84, #85).
_ENRICH_ENGINES = {
    EngineType.lmstudio.value, EngineType.llama_cpp.value, EngineType.ollama.value, EngineType.strata.value,
}


def _normalize_load_state(entry: dict) -> ModelStatus:
    raw = entry.get("status") or entry.get("state") or entry.get("load_state")
    # Some engines (Strata) report a dict like ``{"value": "loaded"}`` instead of a bare string.
    if isinstance(raw, dict):
        raw = raw.get("value") or raw.get("state")
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in _READY:
            return ModelStatus.ready
        if s in _LOADING:
            return ModelStatus.loading
        if s in _UNLOADED:
            return ModelStatus.unloaded
    return ModelStatus.ready  # best-effort default (§6.9)


def _reports_load_state(entry: dict) -> bool:
    """True when an OpenAI ``/v1/models`` entry itself carries a load-state field.

    Used to decide whether a native-endpoint state (engine_enrich) may override the
    OpenAI-list status: an explicit engine statement always wins over the enrichment
    (#103).
    """
    raw = entry.get("status") or entry.get("state") or entry.get("load_state")
    if isinstance(raw, dict):
        raw = raw.get("value") or raw.get("state")
    return isinstance(raw, str) and bool(raw.strip())


def _context_length(entry: dict) -> int | None:
    """Best-effort context length from an OpenAI ``/v1/models`` entry (#84).

    Engines spell it many ways and sometimes nest it, so scan the common top-level keys, a few
    nested objects, and the Ollama-style ``<arch>.context_length`` model_info map. Engines that
    expose nothing here are enriched from their native endpoint instead (see engine_enrich).
    """
    for key in ("context_length", "max_context", "max_context_length", "n_ctx", "max_model_len", "max_position_embeddings", "context"):
        val = entry.get(key)
        if isinstance(val, int):
            return val
    # Strata nests the window under ``meta.n_ctx``; LM Studio/others nest it under properties/
    # parameters/details. Scan each nested object for the same spellings.
    for nested_key in ("properties", "parameters", "details", "meta"):
        nested = entry.get(nested_key)
        if isinstance(nested, dict):
            for key in ("context_length", "max_context", "max_context_length", "n_ctx", "num_ctx"):
                val = nested.get(key)
                if isinstance(val, int):
                    return val
    model_info = entry.get("model_info")
    if isinstance(model_info, dict):
        for key, val in model_info.items():
            if key.endswith(".context_length") and isinstance(val, int):
                return val
    return None


async def set_server_status(server_id: int, status: ServerStatus) -> None:
    factory = get_session_factory()
    change: ServerStatusChanged | None = None
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is not None:
            old_status = server.status
            server.status = status
            if status == ServerStatus.online:
                server.last_seen_at = utcnow()
            session.add(server)
            await session.commit()
            if old_status != status:
                change = ServerStatusChanged(
                    server_id=server_id, server_name=server.name,
                    old_status=old_status.value, new_status=status.value,
                )
    if change is not None:  # #110: a real status flip is a notification event (emit outside the session)
        emit(change)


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
        cached_engine = server.engine_type
        need_fingerprint = force_reprobe or cached_engine in (None, EngineType.unknown.value)
        known_ids = {
            sm.model_id
            for sm in (
                await session.exec(select(ServerModel).where(ServerModel.server_id == server_id))
            ).all()
        }
        # #132: a server that was not online has a possibly restarted engine behind it.
        # Whatever it now advertises is unproven until the engine's native load state (or
        # a warm probe) says otherwise — recovery must not manufacture `ready` from the
        # mere fact that the model list answered.
        recovering = server.status != ServerStatus.online

    client = build_client(server)
    engine_type: str | None = None
    engine_version: str | None = None
    enrichment: dict[str, dict] = {}
    try:
        resp = await client.get("/v1/models")
        if resp.status_code != 200:
            log.warning("discovery_bad_status", server_id=server_id, status=resp.status_code)
            return False
        entries = resp.json().get("data", [])
        if need_fingerprint:
            engine_type, engine_version = await fingerprint_engine(client, entries)
        # Enrich context length + capabilities (#84, #85) from the engine's native endpoint, but
        # only for models we have not already cached (or all of them on a forced reprobe), so a
        # steady server is not re-probed every health cycle. On a recovery (#132) every model
        # is re-read: the native state is the only proof a rediscovered model is actually
        # loaded, and a rebooted engine advertises everything as available while hosting nothing.
        effective_engine = engine_type if engine_type is not None else cached_engine
        advertised_ids = [str(e["id"]) for e in entries if isinstance(e, dict) and e.get("id")]
        if force_reprobe or recovering:
            to_enrich = advertised_ids
        else:
            to_enrich = [m for m in advertised_ids if m not in known_ids]
        if to_enrich and effective_engine in _ENRICH_ENGINES:
            # Ollama fans out one /api/show per model, so bound it to the new models; the other
            # families answer everything in a single call and use the full advertised set.
            ids_for_engine = to_enrich if effective_engine == EngineType.ollama.value else advertised_ids
            enrichment = await enrich_models(client, effective_engine, ids_for_engine)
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
            caps = normalize_capabilities(entry.get("capabilities"))
            enrich = enrichment.get(model_id)
            if enrich:
                if enrich.get("context_length") is not None:
                    ctx = enrich["context_length"]
                if enrich.get("capabilities"):
                    caps = enrich["capabilities"]
                # #103: LM Studio reports per-model load state on its native endpoint but
                # omits it from the OpenAI /v1/models list. Take the native state whenever
                # the OpenAI entry says nothing, so a periodic discovery cycle cannot
                # clobber a loading / not-loaded verdict back to "ready" behind the warm
                # guard's back.
                if enrich.get("state") and not _reports_load_state(entry):
                    status = _normalize_load_state({"status": enrich["state"]})
            meta = json.dumps(entry)
            row = existing.get(model_id)
            if row is None:
                session.add(ServerModel(
                    server_id=server_id, model_id=model_id, meta_json=meta,
                    context_length=ctx, capabilities_json=json.dumps(caps),
                    status=status, updated_at=utcnow(),
                ))
            else:
                row.meta_json = meta
                row.context_length = ctx
                row.status = status
                if caps:  # only overwrite when we actually learned something
                    row.capabilities_json = json.dumps(caps)
                row.deleted_at = None  # reappeared after a tombstone (#88): live again
                row.updated_at = utcnow()
                session.add(row)

        # A model the engine no longer advertises is tombstoned, not deleted (#88): the row is
        # kept for analytics and its stored context/cost/capabilities, but it stops being routed
        # or presented. Already-tombstoned rows are left alone.
        for model_id, row in existing.items():
            if model_id not in seen and row.deleted_at is None:
                row.deleted_at = utcnow()
                session.add(row)

        server = await session.get(Server, server_id)
        recovery: ServerStatusChanged | None = None
        if server is not None:
            if server.status != ServerStatus.online:  # #110: a recovery to online is a status event
                recovery = ServerStatusChanged(
                    server_id=server_id, server_name=server.name,
                    old_status=server.status.value, new_status=ServerStatus.online.value,
                )
            server.status = ServerStatus.online
            server.last_seen_at = utcnow()
            if engine_type is not None:
                server.engine_type = engine_type
                server.engine_version = engine_version
                server.engine_detected_at = utcnow()
            session.add(server)
        await session.commit()

    if recovery is not None:
        # #132: a server back online may have a restarted engine behind it. Drop every
        # learned warmth verdict for it before the next arrival can trust a pre-outage
        # "proven warm" flag and dispatch into a cold engine past the guard (#103).
        invalidate_server(server_id)
        emit(recovery)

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
