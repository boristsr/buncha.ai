"""#674 items 1-2: a standing census of every route and what authenticates it.

The security review (#105) and the auth review (#107) each read the route table once. Nothing in the
suite has said so since, which means a handler added later with no `Depends(require_user)` and no
`user is None` check inside it is a **public** route, and the only thing that would notice is a person
reading the diff. This module is that read, kept permanent: it sorts every route into one of four
kinds (see `route_census.py`, which the cross-account sweep shares) and refuses to pass unless each
route is either authenticated or deliberately and namedly public.

The allowlists are checked in both directions — an unlisted route fails, and a listed path that no
longer exists fails too — so the census cannot quietly rot into a record of what was public last
month. The behavioural half drives every GET route with no cookie and checks what answers.
"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

from buncha_ai.main import app
from route_census import (
    ADMIN_ONLY_SSR_PAGES,
    ALL_PUBLIC,
    CREDENTIAL_IN_HANDLER,
    MUST_BE_ADMIN_ONLY,
    PUBLIC_ROUTES,
    PUBLIC_WHEN_CONFIGURED,
    fill_ids,
    is_credential_door,
    pairs,
    routes,
)


def test_the_census_sees_the_whole_app_not_just_the_top_level():
    """The walk must reach the routers `include_router` wraps, or the audit is silently empty."""
    rows = routes()
    assert len(rows) > 150, f"only {len(rows)} routes found — the walk is not reaching the sub-routers"
    prefixes = {r["path"].split("/")[1] for r in rows if len(r["path"].split("/")) > 1}
    for expected in ("admin", "v1", "servers", "settings", "analytics", "tunnel", "static", "mcp"):
        assert expected in prefixes, f"no /{expected} routes in the census"


def test_the_classification_itself_is_not_empty():
    """A walk that found nothing, or classified everything the same way, proves nothing."""
    rows = routes()
    tiers = {r["tier"] for r in rows}
    assert {"admin", "user", "optional", "none"} <= tiers, f"the walk produced only {tiers}"
    assert len([r for r in rows if r["tier"] == "admin"]) >= 20, "too few admin routes: the tree walk is shallow"
    assert len([r for r in rows if r["tier"] == "optional"]) >= 20, "too few page routes: the tree walk is shallow"


def test_every_route_is_authenticated_or_named_as_public():
    """A route with no auth dependency must appear in one of the two allowlists, with a reason."""
    rows = routes()
    unaccounted = [
        r for r in rows
        if r["tier"] == "none" and r["path"] not in ALL_PUBLIC and not is_credential_door(r["path"])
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
    paths = {r["path"] for r in routes()}
    stale = [p for p in ALL_PUBLIC if p not in paths]
    assert not stale, "the public allowlist lists routes the app no longer has: " + ", ".join(stale)


def test_an_anonymous_visitor_gets_200_only_on_the_public_paths():
    """Behavioural half: drive every GET route with no cookie and check what answers."""
    with TestClient(app) as client:
        for row in routes():
            if "GET" not in row["methods"]:
                continue
            url = fill_ids(row["path"])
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
    gettable = {r["path"] for r in routes() if "GET" in r["methods"]}
    with TestClient(app) as client:
        for path in PUBLIC_ROUTES:
            if path not in gettable or path in PUBLIC_WHEN_CONFIGURED:
                continue
            url = fill_ids(path)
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
        r for r in routes()
        if r["path"].startswith("/admin/api/v1") and r["tier"] not in ("admin", "user")
    ]
    assert not offenders, "admin API routes with no account behind them:\n" + "\n".join(
        f"  {'/'.join(r['methods']):8} {r['path']:44} tier={r['tier']} {r['endpoint']}"
        for r in offenders
    )


def test_the_routes_the_policy_says_are_admin_only_are():
    admin_pairs = pairs(routes(), "admin")
    missing = [f"{m} {p}" for (m, p) in MUST_BE_ADMIN_ONLY if (m, p) not in admin_pairs]
    assert not missing, "routes that lost their require_admin:\n" + "\n".join(f"  {x}" for x in missing)


def test_the_surfaces_an_owner_needs_are_not_admin_only():
    """The mirror of the table above: an owner's own objects stay reachable by an owner."""
    rows = routes()
    admin_pairs = pairs(rows, "admin")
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


def test_the_role_checked_pages_are_still_pages_the_handler_checks():
    """The eight admin pages that take `get_current_user` and refuse a non-admin inside it (#674).

    The census alone cannot tell one of these from an owner-only page — its tier is `optional` either
    way — so this asserts the table of them still matches the app in both directions, and that the
    cross-account sweep drives each and expects the role sentence rather than an ownership one.
    """
    rows = routes()
    known = {r["path"] for r in rows}
    optional = pairs(rows, "optional")
    stale = [p for (_m, p) in ADMIN_ONLY_SSR_PAGES if p not in known]
    assert not stale, "the admin-page list names pages the app no longer has: " + ", ".join(stale)
    wrong = [f"{m} {p}" for (m, p) in ADMIN_ONLY_SSR_PAGES if (m, p) not in optional]
    assert not wrong, ("these pages are no longer `optional` tier, so their role check moved or the "
                       "page gained a dependency:\n" + "\n".join(f"  {x}" for x in wrong))

    from cross_account_sweep import SWEEP

    swept_role = {e["path"] for e in SWEEP if e.get("owner_role_refusal")}
    missing = [p for (_m, p) in ADMIN_ONLY_SSR_PAGES if p not in swept_role]
    assert not missing, "the sweep does not drive these admin pages: " + ", ".join(missing)


def test_the_sweep_and_the_census_agree_on_what_has_an_object_id():
    """The completeness rule for the cross-account sweep, kept here where the route table is.

    Every route that addresses an object by id and is not admin-only must be driven by
    `test_cross_account_refusal.py`. A new `{id}` route that nobody adds to that sweep is exactly the
    kind of handler that can forget its owner check, so it fails here instead.
    """
    from cross_account_sweep import sweep_keys

    admin_pairs = pairs(routes(), "admin")
    id_paths = {(m, r["path"]) for r in routes() if "{" in r["path"] and not is_credential_door(r["path"])
                for m in r["methods"]}
    # Admin-only routes are covered by the table above; a path parameter that is not an object id
    # (a locale, an asset name) is covered by the public-page checks.
    object_ids = {(m, p) for (m, p) in id_paths
                  if (m, p) not in admin_pairs and not p.startswith("/locale")
                  and not p.startswith("/static")}
    swept = sweep_keys()
    missing = sorted(object_ids - swept)
    assert not missing, "object-id routes the cross-account sweep does not drive:\n" + "\n".join(
        f"  {m} {p}" for m, p in missing)
    stale = sorted(swept - object_ids)
    assert not stale, "the sweep drives routes that no longer exist or are now admin-only:\n" + \
        "\n".join(f"  {m} {p}" for m, p in stale)
