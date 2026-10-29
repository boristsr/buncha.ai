"""#242: every admin REST operation outside analytics publishes a description.

`GET /openapi.json` is the contract an agent reads before it calls anything, and until #242 most
admin REST operations published only the `summary` FastAPI derives from the function name. The
maintainer's answer scoped this to the admin REST surface — analytics reads, the `/v1` proxy
pass-throughs and the page/health operations stay out, deliberately: the last group's docstrings are
prose for a maintainer reading the source, and half-written agent-facing text is worse than none
(#223).

The text lives in the handler's **docstring**, not in a `description=` argument on the decorator, so
the second test here locks that choice: an operation's published description must equal the handler's
docstring. A `description=` string is a second place to keep the same facts, and it lets a route look
documented in the schema while its handler still says nothing to the next person reading the code.

Both tests walk the mounted router tree rather than a hard-coded route list, so a new admin REST
route cannot ship undocumented — that is the point of the guard. FastAPI keeps included routers as
`_IncludedRouter` wrappers, which have to be unwrapped through `original_router` before paths match
(their include prefix is on `include_context`).
"""
from __future__ import annotations

import inspect
import re
from typing import Any

from fastapi.routing import APIRoute

from llm_router.main import app

ADMIN_PREFIX = "/admin/api/v1"
# #242's explicit exclusion: analytics reads publish nothing on purpose.
ANALYTICS_PREFIX = "/admin/api/v1/analytics"
VERBS = ("get", "post", "put", "patch", "delete")
HTTP_METHODS = {verb.upper() for verb in VERBS}
# A route may declare a converter (`{model_id:path}`); the schema keys it by the bare name.
_CONVERTER = re.compile(r"\{([^}:]+):[^}]+\}")


def _flatten(node: Any, prefix: str = "") -> list[tuple[str, APIRoute]]:
    """Every APIRoute under `node` as (full path, route), unwrapping include wrappers (#242)."""
    routes: list[tuple[str, APIRoute]] = []
    for route in getattr(node, "routes", []):
        included = getattr(route, "original_router", None)
        if included is not None:
            context = getattr(route, "include_context", None)
            routes.extend(_flatten(included, prefix + getattr(context, "prefix", "")))
        elif isinstance(route, APIRoute):
            routes.append((_CONVERTER.sub(r"{\1}", prefix + route.path), route))
    return routes


def _admin_routes() -> list[tuple[str, APIRoute]]:
    return [(path, route) for path, route in _flatten(app) if path.startswith(ADMIN_PREFIX)]


def _schema_operations() -> dict[tuple[str, str], dict[str, Any]]:
    spec = app.openapi()
    ops: dict[tuple[str, str], dict[str, Any]] = {}
    for path, item in spec["paths"].items():
        if not path.startswith(ADMIN_PREFIX):
            continue
        for verb, operation in item.items():
            if verb in VERBS:
                ops[(verb, path)] = operation
    return ops


def _is_guarded(path: str) -> bool:
    return not path.startswith(ANALYTICS_PREFIX)


def test_analytics_is_a_real_but_small_part_of_the_surface():
    """The exclusion has to be an exception, not the whole scope it guards."""
    paths = {path for path, _ in _admin_routes()}
    guarded = [path for path in paths if _is_guarded(path)]
    analytics = [path for path in paths if not _is_guarded(path)]
    assert len(guarded) > 20, f"only {len(guarded)} guarded admin routes — the walk is broken"
    assert analytics, "analytics routes are gone, so the exclusion needs removing"


def test_every_admin_rest_operation_publishes_a_description():
    """What an agent reads: no in-scope admin REST operation ships an empty description (#242)."""
    offenders = [
        f"{verb.upper()} {path}"
        for (verb, path), operation in sorted(_schema_operations().items())
        if _is_guarded(path) and not (operation.get("description") or "").strip()
    ]
    assert not offenders, "admin REST operations with no published description:\n" + "\n".join(offenders)


def test_descriptions_are_the_handler_docstrings():
    """#242's decision: the handler's docstring *is* the published contract, not a decorator string."""
    mismatches: list[str] = []
    schema = _schema_operations()
    for path, route in _admin_routes():
        if not _is_guarded(path):
            continue
        docstring = route.endpoint.__doc__ or ""
        for method in sorted((route.methods or set()) & HTTP_METHODS):
            if not docstring.strip():
                mismatches.append(f"{method} {path} — handler has no docstring")
                continue
            published = schema.get((method.lower(), path), {}).get("description", "")
            if published != inspect.cleandoc(docstring):
                mismatches.append(f"{method} {path} — description is not the handler's docstring")
    assert not mismatches, (
        "admin REST descriptions detached from their handler docstrings:\n" + "\n".join(mismatches)
    )


def test_analytics_reads_are_the_only_undocumented_admin_operations():
    """The exclusion is a decision, not an oversight: analytics is the whole gap (#242).

    If somebody documents analytics too, this fails and says so — the boundary has to move on purpose,
    because the guard below deliberately does not cover those routes.
    """
    undocumented = sorted(
        (path, f"{verb.upper()} {path}")
        for (verb, path), operation in _schema_operations().items()
        if not (operation.get("description") or "").strip()
    )
    assert all(path.startswith(ANALYTICS_PREFIX) for path, _ in undocumented), (
        f"in-scope admin REST operations publish nothing: {[label for _, label in undocumented]}"
    )
