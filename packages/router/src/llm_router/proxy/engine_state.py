"""Fresh engine-side load state for admission decisions (#103 Tier 1).

Discovery refreshes ``ServerModel.status`` on the health cadence, but a single-model
engine can swap models inside those seconds — a minutes-old status is too stale to gate
admission on. `load_state_map` reads the engine's native endpoint on demand (warmth.py
caches the result for a couple of seconds):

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
from ..logging_config import get_logger
from ..models import EngineType, Server, ServerModel
from .engine_enrich import _get_json
from .transport import build_client

LOADED = "loaded"
LOADING = "loading"
NOT_LOADED = "not-loaded"

log = get_logger("engine_state")

_ENGINES_WITH_STATE = {EngineType.lmstudio.value, EngineType.ollama.value}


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


def _lmstudio_states(data: object) -> dict[str, str] | None:
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        return None
    out: dict[str, str] = {}
    for obj in data["data"]:
        if not isinstance(obj, dict) or not obj.get("id"):
            continue
        raw = str(obj.get("state", "")).strip().lower()
        if raw in ("loaded", "ready"):
            out[str(obj["id"])] = LOADED
        elif raw in ("loading", "warming"):
            out[str(obj["id"])] = LOADING
        elif raw:  # "not-loaded" and any future spelling: the engine says it is cold
            out[str(obj["id"])] = NOT_LOADED
    return out or None


def _ollama_states(data: object, model_ids: list[str]) -> dict[str, str] | None:
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return None
    resident = {
        str(obj["model"]) for obj in data["models"] if isinstance(obj, dict) and obj.get("model")
    }
    # /api/ps lists only the loaded models; every advertised model absent from it is cold.
    return {mid: (LOADED if mid in resident else NOT_LOADED) for mid in model_ids}


async def load_state_map(server: Server) -> dict[str, str] | None:
    """Normalized ``{model_id: loaded|loading|not-loaded}`` from the engine itself, or
    None when the engine family publishes no load state (Tier 2 probe handles those).
    A transport failure also yields None — the engine simply stays opaque this cycle."""
    engine = server.engine_type
    if engine not in _ENGINES_WITH_STATE:
        return None
    client = build_client(server)
    try:
        if engine == EngineType.lmstudio.value:
            return _lmstudio_states(await _get_json(client, "/api/v0/models"))
        ids = await _advertised_model_ids(server.id)
        if not ids:
            return None
        return _ollama_states(await _get_json(client, "/api/ps"), ids)
    except Exception as exc:  # transport offline / engine unresponsive
        log.debug("load_state_read_failed", server_id=server.id, error=str(exc))
        return None
    finally:
        await client.aclose()
