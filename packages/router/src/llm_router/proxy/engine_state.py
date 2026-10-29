"""Fresh engine-side load state for admission decisions (#103 Tier 1, #192 Seam A).

Discovery refreshes ``ServerModel.status`` on the health cadence, but a single-model
engine can swap models inside those seconds — a minutes-old status is too stale to gate
admission on. `load_state_map` reads the engine's native endpoint on demand (warmth.py
caches the result for a couple of seconds). The families that publish load state are
adapters in the engine-adapter registry (``proxy/engines/``, Seam A), and the set is
derived from which adapters define ``load_state`` — no hand-maintained set:

* LM Studio — ``/api/v0/models`` reports a per-model ``state`` (``loaded`` /
  ``loading`` / ``not-loaded``) that its OpenAI ``/v1/models`` list omits.
* Ollama    — ``/api/ps`` lists the models currently resident; anything advertised but
  absent is not loaded.
* everything else publishes nothing and yields None → warmth.py falls back to probe-based
  warming (Tier 2). llama-server always keeps its single model resident, so its
  apparent coldness is a probe away from being proven warm either way.
"""
from __future__ import annotations

from sqlmodel import select

from ..db import get_session_factory
from ..engine_keys import EngineKeyUnreadable
from ..logging_config import get_logger
from ..models import Server, ServerModel
from .engines import LOADED, LOADING, NOT_LOADED, ProbeCache, state_adapter_for
from .transport import build_client

# Re-exported from the registry base so existing imports (warmth.py) keep working.
__all__ = ["LOADED", "LOADING", "NOT_LOADED", "load_state_map"]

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
    adapter = state_adapter_for(server.engine_type)
    if adapter is None:
        return None
    try:
        client = build_client(server)
    except EngineKeyUnreadable:
        # #247: the credential is unreadable, so no load-state read can reach the engine and the
        # engine stays opaque this cycle. `decrypt_failed` is already logged naming the server —
        # the generic transport line below would have called a config fault "engine unresponsive".
        return None
    try:
        probe = ProbeCache(client)
        # The advertised-id read is lazy: Ollama needs the advertised set to mark unlisted
        # models cold; LM Studio's native endpoint covers everything without it.
        return await adapter.load_state(probe, lambda: _advertised_model_ids(server.id))
    except Exception as exc:  # transport offline / engine unresponsive
        log.debug("load_state_read_failed", server_id=server.id, error=str(exc))
        return None
    finally:
        await client.aclose()
