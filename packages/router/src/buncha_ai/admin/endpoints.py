"""The client surface as the router itself serves it (#1150).

The Dashboard's endpoint listing is **derived from the app's own route tree** — the technique
`tests/test_docs_currency.py` uses to pin the guides to the routes — so the page cannot drift from
what the router serves: a route added tomorrow appears in the table without anyone remembering this
section. The door labels read off the same endpoint table the exception handler reads
(`proxy.router.protocol_for_path`), not off a second classification kept beside it.

The base URLs are not here: they are the snippets page's derivation (`snippets.client_base_url`),
composed in the dashboard handler, so one address wording serves both surfaces.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from fastapi.routing import APIRoute, APIWebSocketRoute

from ..proxy.protocols import ANTHROPIC, OPENAI
from ..proxy.router import protocol_for_path

# The proxy's catch-all door (docs/api.md §1): it answers every unmatched `/v1/...` with the
# OpenAI 404 envelope, so it is a refusal rather than an endpoint. The shape is the collapsed form
# `tests/test_docs_currency.py` excludes by the same name — `{path:path}` folds to `{}`.
_CATCH_ALL = "/v1/{}"
_CONVERTER = re.compile(r"\{([^}:]+):[^}]+\}")

# The one path that speaks **both** doors (#192 comment 5017's gap 2, docs/anthropic.md §1): the
# listing and its retrieve answer both shapes from a single path, and the `anthropic-version`
# header selects which. `protocol_for_path` says OPENAI for it — the header is the Anthropic half
# of the same path — so the both-doors rule stands beside that table rather than inside it.
_MODELS_DOOR = "/v1/models"

# The transport a WebSocket upgrade route prints in the Method column. Not an HTTP method, and
# inside a `<code>` element the page's locale rules read it as the router's own wire spelling.
_WEBSOCKET = "WebSocket"


@dataclass(frozen=True)
class EndpointRow:
    """One `/v1` route as the Dashboard's table prints it."""

    method: str  # GET / POST / … as the route declares it, or WebSocket for the upgrade route
    path: str    # the route's path, its converter collapsed to `{name}`
    door: str    # OPENAI, ANTHROPIC, or "both" for the path the header selects


def _flatten(node: Any, prefix: str = "") -> list[tuple[str, Any]]:
    """Every route under `node`, unwrapping FastAPI's include wrappers.

    #242's technique, the same walk `tests/test_docs_currency.py` does: a router included with a
    prefix keeps its children on `original_router` and its prefix on `include_context`, so a walk
    over `app.routes` alone sees wrappers and none of the app's actual paths.
    """
    out: list[tuple[str, Any]] = []
    for route in getattr(node, "routes", []):
        included = getattr(route, "original_router", None)
        if included is not None:
            context = getattr(route, "include_context", None)
            out.extend(_flatten(included, prefix + getattr(context, "prefix", "")))
        else:
            out.append((prefix + route.path, route))
    return out


def _display_path(path: str) -> str:
    """The path as the table prints it: the converter's type off, its name on.

    `/v1/models/{model_id:path}` is `/v1/models/{model_id}` to a reader — the `:path` part is how
    FastAPI captures slashes, not part of what a client writes.
    """
    return _CONVERTER.sub(r"{\1}", path.rstrip("/"))


def _door_for(path: str) -> str:
    """Which door the path answers on, from the router's own endpoint table.

    Everything but the models path reads off `proxy.router._ENDPOINTS` through
    :func:`~buncha_ai.proxy.router.protocol_for_path` — the same answer the exception handler gives
    a router-raised error at that path — so a new Anthropic-door route added to that table lands
    here labelled without anyone editing this module.
    """
    if path == _MODELS_DOOR or path.startswith(_MODELS_DOOR + "/"):
        return "both"
    return protocol_for_path(path)


def client_endpoint_rows(app: Any) -> list[EndpointRow]:
    """Every `/v1` route the app serves, as table rows in path order.

    Derived rather than kept, which is the whole point: the docs-currency guard proves the guides
    cannot drift from the routes, and this proves the page cannot either. The catch-all refusal is
    excluded (docs/api.md §1: "anything else under `/v1` returns a 404"), as is everything outside
    `/v1` — this is the client surface, not the admin one.
    """
    rows: list[EndpointRow] = []
    for path, route in _flatten(app):
        if not path.startswith("/v1"):
            continue
        if re.sub(r"\{[^}]*\}", "{}", _CONVERTER.sub(r"{\1}", path.rstrip("/"))) == _CATCH_ALL:
            continue  # the refusal door, not an endpoint
        if isinstance(route, APIWebSocketRoute):
            method = _WEBSOCKET
        elif isinstance(route, APIRoute):
            # Every real route declares one method today; a route that declares several prints them
            # joined, so a future multi-method route still lands here whole rather than halved.
            method = "/".join(sorted(getattr(route, "methods", None) or set()))
        else:
            continue
        rows.append(EndpointRow(method=method, path=_display_path(path), door=_door_for(path)))
    return sorted(rows, key=lambda row: (row.path, row.method))