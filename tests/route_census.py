"""Shared route-table walk for the two #674 security guards, used by three test modules.

`test_route_authz_census.py` needs this to classify every route and check the public allowlists;
`test_cross_account_refusal.py` needs the same table to prove its sweep covers every route that
addresses an object by id. Both would otherwise carry their own copy of a walk that depends on one
non-obvious detail of this FastAPI release: `include_router` keeps a `_IncludedRouter` wrapper
instead of flattening the child routes into `app.routes`, so a walk of `app.routes` alone finds four
routes and reports a healthy app it has not measured.

Tiers, from the dependency tree of each endpoint:

* `admin` — the tree reaches `require_admin`.
* `user` — it reaches `require_user` or `require_active_account` (the handler still owns the
  object check, #141).
* `optional` — it reaches only `get_current_user`, so the handler decides what a visitor gets.
* `none` — nothing from `auth/deps.py` is in the tree: public, or a credential read in the handler.
"""
from __future__ import annotations

from typing import Any

from starlette.routing import Mount

from buncha_ai.main import app

_AUTH_TIER = {
    "require_admin": "admin",
    "require_user": "user",
    "require_active_account": "user",
    "get_current_user": "optional",
}


def auth_in_tree(dependant: Any, seen: set[int] | None = None) -> set[str]:
    """Every auth dependency reachable from this endpoint's dependency tree."""
    found: set[str] = set()
    seen = seen if seen is not None else set()
    for dep in getattr(dependant, "dependencies", []) or []:
        call = getattr(dep, "call", None)
        if getattr(call, "__module__", "") == "buncha_ai.auth.deps":
            tier = _AUTH_TIER.get(getattr(call, "__name__", ""))
            if tier:
                found.add(tier)
        if id(dep) not in seen:
            seen.add(id(dep))
            found |= auth_in_tree(getattr(dep, "dependant", None), seen)
    return found


def walk(routes: list[Any], prefix: str = "") -> list[dict]:
    out: list[dict] = []
    for route in routes:
        path = prefix + getattr(route, "path", "")
        if isinstance(route, Mount):
            out.append({"path": path + "/{asset}", "methods": ["GET"], "tier": "none",
                        "endpoint": "static_assets.AssetFiles"})
            continue
        inner = getattr(route, "original_router", None)
        if inner is not None:
            ctx = getattr(route, "include_context", None)
            out.extend(walk(inner.routes, prefix + getattr(ctx, "prefix", "")))
            continue
        if not hasattr(route, "endpoint"):
            continue
        found = auth_in_tree(getattr(route, "dependant", None))
        tier = ("admin" if "admin" in found else
                "user" if "user" in found else
                "optional" if "optional" in found else "none")
        # `__name__` for a function endpoint; the class name for an ASGI-object endpoint, which is how
        # `/mcp` is registered (#1160 passes an `McpEndpoint` instance, and an instance has no `__name__`).
        endpoint_name = getattr(route.endpoint, "__name__", None) or type(route.endpoint).__name__
        out.append({
            "path": path,
            "methods": sorted(m for m in getattr(route, "methods", ["GET"])
                              if m not in ("HEAD", "OPTIONS")),
            "tier": tier,
            "endpoint": f"{route.endpoint.__module__}.{endpoint_name}",
        })
    return out


def routes() -> list[dict]:
    return walk(app.routes)


def pairs(rows: list[dict], tier: str) -> set[tuple[str, str]]:
    """(method, path) for every route in `rows` classified as `tier`."""
    return {(m, r["path"]) for r in rows if r["tier"] == tier for m in r["methods"]}


def is_credential_door(path: str) -> bool:
    """`/v1`, `/tunnel`, `/mcp` and `/peering/v1` authenticate in the handler, not through a dependency.

    The peering door belongs here rather than in the public allowlist (#1190): its three routes do
    answer machine-to-machine, but none of them answers a stranger. The handshake routes carry the
    peering code in the body and the catalog read carries the caller's instance signature in headers,
    so in both cases there is a credential the handler reads itself and no FastAPI dependency to walk.
    """
    return (path == "/tunnel" or path.startswith("/v1") or path.startswith("/mcp")
            or path.startswith("/peering/v1"))


# --------------------------------------------------------------------------- what may be anonymous
# Every route with no auth dependency, with the reason it is allowed to answer a stranger.
PUBLIC_ROUTES: dict[str, str] = {
    "/": "the landing page (#45): a visitor with no session sees the pitch and the sign-in link, "
         "not a bounce to the login form",
    "/login": "the sign-in form and its submit handler",
    "/logout": "clears a cookie; there is nothing to authorise and nothing to write",
    "/signup": "the sign-up form and its submit handler (#290 caps it per address)",
    "/openapi.json": "the machine-readable contract, which advertises its own bearer scheme (#58)",
    "/docs": "Swagger UI — the token is sent by the browser, the page itself carries no data",
    "/docs/oauth2-redirect": "Swagger UI's redirect target",
    "/redoc": "ReDoc, same reasoning",
    "/healthz": "the liveness probe a load balancer or Coolify calls with no credential",
    "/readyz": "the readiness probe, public on purpose (#105); it reports draining, not data",
    "/.well-known/security.txt": "the contact file RFC 9116 asks for",
    "/static/{asset}": "CSS, JS and fonts — no user data in them, and no page renders without them",
    # #1177 stage 1's peering door, machine-to-machine. The credential is the peering code in the body,
    # not a bearer token, and the door is deliberately **not** under `/admin/api/v1`: an admin token must
    # not be able to complete a handshake as whoever holds it (#822's objection in another form). Neither
    # route reads anything beyond the one peer row its code belongs to, and neither routes inference.
    "/peering/v1/challenge": "a peer's router asks for a nonce; answering needs the peering code this "
                             "router minted and showed once (#1177 stage 1)",
    "/peering/v1/handshake": "a peer's router answers that nonce; the same code gates it, and the row "
                             "moves to `active` only when the signature verifies (#129 §2.1)",
}

# No FastAPI dependency, because the credential is a header the handler reads itself.
CREDENTIAL_IN_HANDLER: dict[str, str] = {
    "/v1": "the OpenAI-compatible doors read `Authorization: Bearer sk-lr-…` themselves, so the "
           "refusal keeps the OpenAI envelope rather than FastAPI's `detail`",
    "/tunnel": "the tunnel agent socket authenticates its per-server tunnel token on the handshake",
    # #1160: `/mcp` is a Starlette `Route` whose endpoint is an ASGI object, so no FastAPI dependency
    # tree exists to walk. `CallerAuth` reads the bearer and asks this router's own `get_current_user`
    # whether it accepts it — the same check the REST routes run — before any MCP method is handled.
    "/mcp": "the MCP endpoint reads `Authorization: Bearer lr-admin-…` in its own ASGI wrapper and "
            "validates it through `auth.deps.get_current_user`; every tool then calls the admin API as "
            "that account, so this surface grants nothing the token does not already grant",
    # #1190: the catalog half of the peering door. The credential is a signature over the caller's own
    # instance id and a timestamp, verified against the key that peer's handshake proved, because the
    # peering code is spent on the handshake and expires while a catalog is read every health cycle.
    "/peering/v1": "the peering door authenticates its own credential in the handler — the peering code "
                   "in the handshake body (#1177 stage 1), the caller's instance signature in headers "
                   "for the catalog read (#1190) — and answers 401 for a stranger either way",
}

# Public in structure, but only published when an operator has configured the thing behind it.
# `security_txt` answers 404 with no `security_contact` set, which is its own deliberate answer
# (`test_security_txt.py::test_no_contact_publishes_nothing`); asserting a 200 here would be
# asserting the router publishes a disclosure nobody wrote.
PUBLIC_WHEN_CONFIGURED: dict[str, str] = {
    "/.well-known/security.txt": "the disclosure file RFC 8252 asks for, published only while "
                                 "`security_contact` is set, and public when it is",
}

# Everything an anonymous visitor may reach at all, for the checks below.
ALL_PUBLIC: dict[str, str] = {**PUBLIC_ROUTES, **PUBLIC_WHEN_CONFIGURED}

# Routes the router's policy says are **admin-only**: the settings, another account's rows, the
# secrets, the config export and import, the global sign-out. Relaxing one to `require_user` is a
# policy change rather than a refactor, so they are named here method by method.
MUST_BE_ADMIN_ONLY: tuple[tuple[str, str], ...] = (
    ("GET", "/admin/api/v1/settings"),
    ("PUT", "/admin/api/v1/settings"),
    ("GET", "/admin/api/v1/config"),
    ("POST", "/admin/api/v1/config"),
    ("GET", "/admin/api/v1/users"),
    ("POST", "/admin/api/v1/users"),
    ("GET", "/admin/api/v1/users/{user_id}"),
    ("PATCH", "/admin/api/v1/users/{user_id}"),
    ("DELETE", "/admin/api/v1/users/{user_id}"),
    ("GET", "/admin/api/v1/users/{user_id}/edits"),
    ("GET", "/admin/api/v1/users/{user_id}/pii-vault"),
    ("POST", "/admin/api/v1/users/{user_id}/pii-vault/hold"),
    ("DELETE", "/admin/api/v1/users/{user_id}/pii-vault/hold"),
    ("GET", "/admin/api/v1/users/{user_id}/pii-vault/identity"),
    ("GET", "/admin/api/v1/users/pending"),
    ("DELETE", "/admin/api/v1/users/pending/{pending_id}"),
    ("POST", "/admin/api/v1/users/pending/{pending_id}/approve"),
    ("GET", "/admin/api/v1/engine-keys"),
    ("POST", "/admin/api/v1/engine-keys/re-encrypt"),
    ("GET", "/admin/api/v1/session-epoch"),
    ("POST", "/admin/api/v1/session-epoch"),
    ("GET", "/admin/api/v1/invite-codes"),
    ("POST", "/admin/api/v1/invite-codes"),
    ("POST", "/admin/api/v1/invite-codes/{code}/expire"),
    ("GET", "/admin/api/v1/pins"),
    ("POST", "/admin/api/v1/pins/clear"),
    ("GET", "/admin/api/v1/analytics/history"),  # #716: fleet-wide day sums, nothing to scope a non-admin by
    ("POST", "/admin/api/v1/database/compact"),  # #716: rewrites the whole database file
    # #464: which build is answering. Admin-only is the ruling, not the convenience — a public build
    # string names the known-vulnerable build an unauthenticated caller is talking to.
    ("GET", "/admin/api/v1/build"),
    # `PATCH /admin/api/v1/keys/{key_id}` is deliberately absent: #748's revised ruling (2026-12-14)
    # made a key's privacy confinement owner-editable, so the route authenticates with
    # `require_user` and enforces the two fields in the handler — `privacy_mode` owner-only,
    # `waiting_bound` admin-only. It is driven by the cross-account sweep instead, which is what
    # proves a stranger cannot reach another account's key.
)

# The SSR routes that are admin-only by the handler's own check rather than by a dependency: they
# take `get_current_user` and refuse a non-admin inside. The cross-account sweep needs them listed
# as "refused because of the role", so it can assert a different reason from "not yours".
ADMIN_ONLY_SSR_PAGES: tuple[tuple[str, str], ...] = (
    ("POST", "/settings/reset/{key}"),
    ("POST", "/users/{user_id}/delete"),
    ("POST", "/users/{user_id}/mint-token"),
    ("POST", "/users/{user_id}/toggle-active"),
    ("POST", "/users/{user_id}/toggle-admin"),
    ("POST", "/users/pending/{pending_id}/approve"),
    ("POST", "/users/pending/{pending_id}/deny"),
    ("POST", "/users/invites/{code}/expire"),
    ("POST", "/keys/{key_id}/bound"),  # #710: the waiting-bound exception, admin-only in the handler
)


def fill_ids(path: str, ids: dict[str, str] | None = None) -> str | None:
    """Substitute an id for every path parameter, or None if this module has nothing for it.

    Ids come from `ids` when given (the cross-account sweep's own rows), otherwise a value that
    looks like an existing row. A parameter left unfilled would be answered by the framework's
    validation error, which proves nothing about the handler's authorisation.
    """
    defaults = {
        "log_id": "1", "server_id": "1", "user_id": "1", "key_id": "1", "token_id": "1",
        "profile_id": "1", "row_id": "1", "pending_id": "1", "code": "x",
        "model_id": "a-model", "path": "nothing", "asset": "style.css",
    }
    merged = {**defaults, **(ids or {})}
    out = path
    for name, value in merged.items():
        out = out.replace(f"{{{name}:path}}", value).replace(f"{{{name}}}", value)
    return None if "{" in out else out
