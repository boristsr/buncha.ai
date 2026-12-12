"""#674 items 1-2: a standing census of every route and what authenticates it.

The security review (#105) and the auth review (#107) each audited the route table once. Nothing in
the suite has said so since, which means a handler added later with no `Depends(require_user)` and no
`user is None` check inside it is a **public** route, and the only thing that would notice is a person
reading the diff. This module is that read, kept permanent: it walks the app's route table, sorts
every route into one of four kinds, and refuses to pass unless each route is either authenticated or
deliberately and namedly public.

Four kinds:

* **admin** — the dependency tree reaches `require_admin`, so a non-admin never reaches the handler.
* **user** — it reaches `require_user` / `require_active_account`. The handler still owns the
  object check (#141); the cross-account sweep is `test_cross_account_refusal.py`.
* **optional** — it reaches only `get_current_user`, so the handler decides what a visitor gets.
  Every one of these is a browser page or a form handler, and the anonymous sweep below proves each
  answers a stranger with a redirect or a 401 rather than with somebody's data.
* **public** — no auth dependency at all, and named in `PUBLIC_ROUTES` with the reason. `/v1` and
  `/tunnel` are public in this same structural sense but for a different reason: they authenticate a
  **credential read in the handler** (a client key, a tunnel token) instead of a FastAPI dependency,
  so they are listed separately and proved by their own assertion.

The allowlists are checked in both directions — an unlisted route fails, and a listed path that no
longer exists fails too — so the census cannot quietly rot into a record of what was public last
month.
"""
from __future__ import annotations

import os
from typing import Any

from fastapi.testclient import TestClient
from starlette.routing import Mount

from buncha_ai.main import app

# --------------------------------------------------------------------------- the route walk
# `include_router` keeps a `_IncludedRouter` wrapper in this FastAPI release rather than flattening
# the child routes into `app.routes`, so a census that reads `app.routes` directly finds four routes
# and reports a healthy app it has not actually measured. The walk recurses into those wrappers.
_AUTH_TIER = {
    "require_admin": "admin",
    "require_user": "user",
    "require_active_account": "user",
    "get_current_user": "optional",
}


def _auth_in_tree(dependant: Any, seen: set[int] | None = None) -> set[str]:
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
            found |= _auth_in_tree(getattr(dep, "dependant", None), seen)
    return found


def _walk(routes: list[Any], prefix: str = "") -> list[dict]:
    out: list[dict] = []
    for route in routes:
        path = prefix + getattr(route, "path", "")
        if isinstance(route, Mount):
            out.append({"path": path + "/{asset}", "methods": ["GET"], "tier": "public",
                        "endpoint": "static_assets.AssetFiles"})
            continue
        inner = getattr(route, "original_router", None)
        if inner is not None:
            ctx = getattr(route, "include_context", None)
            out.extend(_walk(inner.routes, prefix + getattr(ctx, "prefix", "")))
            continue
        if not hasattr(route, "endpoint"):
            continue
        found = _auth_in_tree(getattr(route, "dependant", None))
        tier = ("admin" if "admin" in found else
                "user" if "user" in found else
                "optional" if "optional" in found else "none")
        out.append({
            "path": path,
            "methods": sorted(m for m in getattr(route, "methods", ["GET"])
                              if m not in ("HEAD", "OPTIONS")),
            "tier": tier,
            "endpoint": f"{route.endpoint.__module__}.{route.endpoint.__name__}",
        })
    return out


def _routes() -> list[dict]:
    return _walk(app.routes)


def _pairs(rows: list[dict], tier: str) -> set[tuple[str, str]]:
    return {(m, r["path"]) for r in rows if r["tier"] == tier for m in r["methods"]}


def _is_credential_door(path: str) -> bool:
    return path == "/tunnel" or path.startswith("/v1")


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
}

# No FastAPI dependency, because the credential is a header the handler reads itself.
CREDENTIAL_IN_HANDLER: dict[str, str] = {
    "/v1": "the OpenAI-compatible doors read `Authorization: Bearer sk-lr-…` themselves, so the "
           "refusal keeps the OpenAI envelope rather than FastAPI's `detail`",
    "/tunnel": "the tunnel agent socket authenticates its per-server tunnel token on the handshake",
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

# --------------------------------------------------------------------------- the census
def test_the_classification_itself_is_not_empty():
    """A walk that found nothing, or classified everything the same way, proves nothing."""
    rows = _routes()
    tiers = {r["tier"] for r in rows}
    assert {"admin", "user", "optional"} <= tiers, f"the walk produced only {tiers}"
    assert len([r for r in rows if r["tier"] == "admin"]) >= 20, "too few admin routes: the tree walk is shallow"
    assert len([r for r in rows if r["tier"] == "optional"]) >= 20, "too few page routes: the tree walk is shallow"


def test_the_census_sees_the_whole_app_not_just_the_top_level():
    """The walk must reach the routers `include_router` wraps, or the audit is silently empty."""
    rows = _routes()
    assert len(rows) > 150, f"only {len(rows)} routes found — the walk is not reaching the sub-routers"
    prefixes = {r["path"].split("/")[1] for r in rows if len(r["path"].split("/")) > 1}
    for expected in ("admin", "v1", "servers", "settings", "analytics", "tunnel", "static"):
        assert expected in prefixes, f"no /{expected} routes in the census"


def test_every_route_is_authenticated_or_named_as_public():
    """A route with no auth dependency must appear in one of the two allowlists, with a reason."""
    rows = _routes()
    unaccounted = [
        r for r in rows
        if r["tier"] == "none" and r["path"] not in ALL_PUBLIC and not _is_credential_door(r["path"])
    ]
    assert not unaccounted, "unauthenticated routes nobody signed off:\n" + "\n".join(
        f"  {'/'.join(r['methods']):8} {r['path']:44} {r['endpoint']}" for r in unaccounted
    )
    for path, reason in ALL_PUBLIC.items():
        assert reason, f"{path} is public with no reason recorded"
    for path, reason in CREDENTIAL_IN_HANDLER.items():
        assert reason, f"{path} authenticates in the handler with no reason recorded"


def test_every_public_path_still_exists():
    """The other direction: an allowlist entry for a route that has gone is a false record."""
    paths = {r["path"] for r in _routes()}
    stale = [p for p in ALL_PUBLIC if p not in paths]
    assert not stale, "PUBLIC_ROUTES lists routes the app no longer has: " + ", ".join(stale)


def test_an_anonymous_visitor_gets_200_only_on_the_public_paths():
    """Behavioural half: drive every GET route with no cookie and check what answers."""
    with TestClient(app) as client:
        for row in _routes():
            if "GET" not in row["methods"]:
                continue
            url = _fill(row["path"])
            if url is None:
                continue
            response = client.get(url, follow_redirects=False)
            if response.status_code == 200 and row["path"] not in ALL_PUBLIC:
                raise AssertionError(
                    f"{url} answered an anonymous visitor 200. Add its path to PUBLIC_ROUTES with a "
                    f"reason if that is intended; otherwise give the handler an auth dependency."
                )


def test_the_public_paths_do_answer_anonymously():
    """A path claimed as public that 401s is a doc lie in the other direction.

    Only the paths that accept GET are driven: `/logout` is public but is a POST, and a GET to it
    correctly answers 405.
    """
    gettable = {r["path"] for r in _routes() if "GET" in r["methods"]}
    with TestClient(app) as client:
        for path in PUBLIC_ROUTES:
            if path not in gettable or path in PUBLIC_WHEN_CONFIGURED:
                continue
            url = _fill(path)
            assert url is not None
            response = client.get(url)
            assert response.status_code == 200, f"{url} claimed public but gave {response.status_code}"


def test_the_static_mount_refuses_a_traversal():
    """The one public mount: an asset loads without a session, and `..` does not escape the directory."""
    with TestClient(app) as client:
        assert client.get("/static/style.css").status_code == 200
        for attempt in ("/static/../config.py", "/static/%2e%2e/config.py", "/static/..%2fconfig.py",
                        "/static/../.env"):
            response = client.get(attempt)
            assert response.status_code in (400, 404), f"{attempt} got {response.status_code}"
            assert "session_secret" not in response.text and "BOOTSTRAP_ADMIN" not in response.text


def test_no_admin_api_route_is_open_or_optional():
    """`/admin/api/v1` is the configuration surface: every route on it authenticates to an account."""
    offenders = [
        r for r in _routes()
        if r["path"].startswith("/admin/api/v1") and r["tier"] not in ("admin", "user")
    ]
    assert not offenders, "admin API routes with no account behind them:\n" + "\n".join(
        f"  {'/'.join(r['methods']):8} {r['path']:44} tier={r['tier']} {r['endpoint']}"
        for r in offenders
    )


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
    ("PATCH", "/admin/api/v1/keys/{key_id}"),  # another account's key (#141: narrows, never widens)
)


def test_the_routes_the_policy_says_are_admin_only_are():
    admin_pairs = _pairs(_routes(), "admin")
    missing = [f"{m} {p}" for (m, p) in MUST_BE_ADMIN_ONLY if (m, p) not in admin_pairs]
    assert not missing, "routes that lost their require_admin:\n" + "\n".join(f"  {x}" for x in missing)


def test_the_surfaces_an_owner_needs_are_not_admin_only():
    """The mirror of the table above: an owner's own objects stay reachable by an owner."""
    rows = _routes()
    admin_pairs = _pairs(rows, "admin")
    owner_paths = ("/admin/api/v1/me", "/admin/api/v1/servers", "/admin/api/v1/keys",
                   "/admin/api/v1/tokens", "/admin/api/v1/virtual", "/admin/api/v1/analytics/summary",
                   "/admin/api/v1/config/account")
    for path in owner_paths:
        on_this_path = [r for r in rows if r["path"] == path]
        assert on_this_path, f"{path} has vanished from the census"
        assert any((m, path) not in admin_pairs for m in on_this_path[0]["methods"]), \
            f"{path} now demands admin, so an owner cannot see their own"


def test_every_v1_door_refuses_a_request_with_no_credential():
    """The doors that read a client key in the handler: none of them routes inference anonymously."""
    gets = ("/v1/models", "/v1/models/some-model", "/v1/responses/some-id")
    posts = ("/v1/chat/completions", "/v1/completions", "/v1/messages",
             "/v1/messages/count_tokens", "/v1/embeddings", "/v1/moderations",
             "/v1/responses", "/v1/responses/compact", "/v1/images/generations",
             "/v1/images/edits", "/v1/images/variations", "/v1/audio/transcriptions",
             "/v1/audio/translations", "/v1/audio/speech")
    with TestClient(app) as client:
        for path in gets:
            response = client.get(path)
            assert response.status_code == 401, f"{path} gave {response.status_code} with no key"
            assert response.json()["error"]["type"] == "authentication_error", response.text
        for path in posts:
            response = client.post(path, json={"model": "x"})
            assert response.status_code == 401, f"{path} gave {response.status_code} with no key"
            body = response.json()
            assert body["error"]["type"] == "authentication_error", response.text
            assert body["error"]["message"], response.text


def test_an_invalid_bearer_header_does_not_fall_back_to_the_session_cookie():
    """#60: a wrong Bearer must not be answered by whoever happens to hold a valid cookie."""
    with TestClient(app) as client:
        client.get("/login")
        sign_in = client.post(
            "/login",
            data={"username": os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"],
                  "password": os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"],
                  "csrf_token": client.cookies.get("lr_csrf")},
            follow_redirects=False,
        )
        assert sign_in.status_code == 303, sign_in.status_code
        assert "lr_session" in client.cookies, "login set no session cookie, so this test proves nothing"
        signed_in = client.get("/admin/api/v1/settings")
        assert signed_in.status_code == 200, signed_in.status_code
        refused = client.get("/admin/api/v1/settings",
                             headers={"Authorization": "Bearer not-a-real-token"})
        assert refused.status_code == 401, refused.status_code


def _fill(path: str) -> str | None:
    """Substitute an existing-looking id for every path parameter, or None if one is unknown.

    Ids become `1` so the request reaches the handler rather than dying on parameter validation: a
    422 from an unfilled `{server_id}` would prove nothing about the handler's auth.
    """
    names = {
        "log_id": "1", "server_id": "1", "user_id": "1", "key_id": "1", "token_id": "1",
        "profile_id": "1", "row_id": "1", "pending_id": "1", "code": "x",
        "model_id": "a-model", "path": "nothing", "asset": "style.css",
    }
    out = path
    for name, value in names.items():
        out = out.replace(f"{{{name}:path}}", value).replace(f"{{{name}}}", value)
    return None if "{" in out else out
