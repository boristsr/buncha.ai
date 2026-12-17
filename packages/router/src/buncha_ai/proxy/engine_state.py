"""Fresh engine-side load state for admission decisions (#103 Tier 1, #192 Seam A).

Discovery refreshes ``ServerModel.status`` on the health cadence, but a single-model
engine can swap models inside those seconds — a minutes-old status is too stale to gate
admission on. `load_state_map` reads the engine's native endpoint on demand (warmth.py
caches the result for a couple of seconds), and `load_state_from` is the same read
against a client the caller already holds — that is how the health cycle keeps the stored
verdict current (#227). The families that publish load state are adapters in the
engine-adapter registry (``proxy/engines/``, Seam A), and the set is derived from which
adapters define ``load_state`` — no hand-maintained set:

* LM Studio — ``/api/v0/models`` reports a per-model ``state`` (``loaded`` /
  ``loading`` / ``not-loaded``) that its OpenAI ``/v1/models`` list omits.
* Ollama    — ``/api/ps`` lists the models currently resident; anything advertised but
  absent is not loaded.
* everything else publishes nothing and yields None → warmth.py falls back to probe-based
  warming (Tier 2). llama-server always keeps its single model resident, so its
  apparent coldness is a probe away from being proven warm either way.
"""
from __future__ import annotations

import httpx
from sqlmodel import select

from ..db import get_session_factory
from ..engine_keys import EngineKeyUnreadable
from ..logging_config import get_logger
from ..models import Server, ServerModel
from .engines import LOADED, LOADING, NOT_LOADED, ProbeCache, state_adapter_for
from .upstream_clients import shared_client

# Re-exported from the registry base so existing imports (warmth.py) keep working.
__all__ = ["LOADED", "LOADING", "NOT_LOADED", "load_state_from", "load_state_map"]

log = get_logger("engine_state")


async def _advertised_model_ids(server_id: int) -> list[str]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id, ServerModel.deleted_at.is_(None)
                )
            )
        ).all()
    return [row.model_id for row in rows]


async def load_state_map(server: Server) -> dict[str, str] | None:
    """Normalized ``{model_id: loaded|loading|not-loaded}`` from the engine itself, or
    None when the engine family publishes no load state (Tier 2 probe handles those).
    A transport failure also yields None — the engine simply stays opaque this cycle."""
    if state_adapter_for(server.engine_type) is None:
        return None  # the family publishes nothing: don't even open a connection
    try:
        # #529: the load-state read rides the server's shared client rather than building its own, so a
        # warmth check costs one request over a pool the health cycle and the dispatch walk already hold
        # open. The context manager is what makes the job shape safe here: nothing this function does
        # outlives the call, so the handle is given back before it returns, on the error paths included.
        async with shared_client(server) as client:
            # The advertised-id read is lazy: Ollama needs the advertised set to mark unlisted
            # models cold; LM Studio's native endpoint covers everything without it. Transport
            # failures are swallowed and logged inside `load_state_from`, which is what keeps the
            # engine opaque rather than raising into the admission path.
            return await load_state_from(client, server.engine_type, server_id=server.id)
    except EngineKeyUnreadable:
        # #247: the credential is unreadable, so no load-state read can reach the engine and the
        # engine stays opaque this cycle. `decrypt_failed` is already logged naming the server —
        # the generic transport line below would have called a config fault "engine unresponsive".
        return None


async def load_state_from(
    client: httpx.AsyncClient,
    engine_type: str | None,
    *,
    server_id: int | None = None,
    advertised_ids: list[str] | None = None,
    probe: ProbeCache | None = None,
) -> dict[str, str] | None:
    """The same native read through a client the caller already holds (#227).

    Discovery calls this on every health cycle: it has a live engine client open, so keeping
    the verdict current costs one request per server per interval rather than a second
    connection. A family that publishes no load state returns None without touching the wire,
    which is why vLLM, oMLX and hosted OpenAI-compatible engines pay nothing for the step.

    ``advertised_ids`` is the set to judge when the caller already has it (discovery just read
    the engine's own list); otherwise the advertised set is read from the database, which is
    what Ollama's ``/api/ps`` needs to mark an advertised-but-unlisted model cold.

    ``probe`` shares the caller's native-GET cache: on a fingerprint cycle discovery has already
    read LM Studio's ``/api/v0/models`` for detection and enrichment, and that body is the answer
    here too. On an ordinary cycle the cache is empty, so this is the one fresh fetch.
    """
    adapter = state_adapter_for(engine_type)
    if adapter is None:
        return None

    async def advertised() -> list[str]:
        if advertised_ids is not None:
            return advertised_ids
        if server_id is None:
            return []
        return await _advertised_model_ids(server_id)

    try:
        return await adapter.load_state(
            probe if probe is not None else ProbeCache(client), advertised)
    except Exception as exc:  # transport offline / engine unresponsive
        log.debug("load_state_read_failed", server_id=server_id, engine=engine_type, error=str(exc))
        return None
