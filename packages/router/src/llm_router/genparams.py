"""Per-model generation defaults: the shared rules for storing them (#150).

A model's defaults are a free-form JSON object of top-level request fields — sampling values
like ``temperature`` or ``top_k``, and engine-specific extras like ``reasoning_effort`` or
``chat_template_kwargs``. Three surfaces touch the blob and must agree on it:

- the Model params page and the admin REST router store it through :func:`parse_params_json`;
- the proxy dispatch reads it with :func:`stored_params` and injects it *fill-missing-only*:
  a field the requester sent is never overwritten;
- discovery never rewrites the column (the cost-column precedent), so a stored default
  survives health-check refreshes.
"""
from __future__ import annotations

import json

from .models import ServerModel

# A stored blob is small config, not payload: cap what a form or a REST update may write.
MAX_PARAMS_JSON_CHARS = 8192

# Fields that define *what* a request asks for. Generation defaults fill gaps in *how* the
# model generates; they must never replace the prompt content, the stream switch, the routing
# model, or a response chain — so a submitted blob naming one of these is refused, and an old
# blob that still contains one never injects it.
RESERVED_PARAM_KEYS = frozenset(
    {"model", "messages", "input", "prompt", "stream", "previous_response_id"}
)


class ParamsError(ValueError):
    """The submitted blob cannot be stored; the message is user-facing."""


def parse_params_json(raw: str) -> str:
    """Validate a submitted blob and return the canonical JSON text to store.

    Empty input clears the defaults (``"{}"``). Anything else must be a JSON object of at
    most ``MAX_PARAMS_JSON_CHARS`` characters and may not name a reserved request field.
    """
    raw = (raw or "").strip()
    if not raw:
        return "{}"
    if len(raw) > MAX_PARAMS_JSON_CHARS:
        raise ParamsError(
            f"Params JSON is too large ({len(raw)} characters; the limit is "
            f"{MAX_PARAMS_JSON_CHARS})."
        )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ParamsError(f"Params must be a valid JSON object: {exc.msg}.") from exc
    if not isinstance(parsed, dict):
        raise ParamsError("Params must be a JSON object of field names to values.")
    reserved = sorted(k for k in parsed if k in RESERVED_PARAM_KEYS)
    if reserved:
        raise ParamsError(
            "These request fields cannot carry a default: " + ", ".join(reserved) + "."
        )
    return json.dumps(parsed)


def stored_params(sm: ServerModel | None) -> dict:
    """Read a candidate row's stored defaults defensively.

    Routing must survive a broken blob (a hand-edited row, older data): a malformed or
    non-object value behaves as "no defaults", and reserved keys are dropped even if an old
    blob still holds them. A config error must never take a model off the road.
    """
    if sm is None:
        return {}
    try:
        parsed = json.loads(sm.params_json or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {k: v for k, v in parsed.items() if k not in RESERVED_PARAM_KEYS}
