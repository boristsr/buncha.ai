"""#964: a cross-site request cannot ride the session cookie into an admin API write.

`SameSite=Lax` was the documented protection for `/admin/api/v1`: the cookie is not sent on a
cross-site POST, so a foreign page cannot mutate the router with an administrator's session. Lax is a
browser's rule rather than the server's, its POST half has a two-minute grace window for a freshly
set cookie in Chrome, and the REST surface has no CSRF field to compare — its bodies are documents an
agent builds. So the server now answers the question itself, in `admin/origin_guard.py`, on one floor
above the whole `/admin/api/v1` prefix.

The floor refuses on evidence, not on absence: a signal that says *another site* (`Sec-Fetch-Site:
cross-site`, or an `Origin`/`Referer` naming a place that is neither this request's `Host` nor
`BUNCHA_AI_PUBLIC_URL`). curl, SDKs and scripted agents send none of those and keep working, and any
request carrying a `Bearer` credential is left alone — a token cannot be attached by another site's
page, because CORS grants no credentials (`docs/api.md` §9).
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from buncha_ai.admin.origin_guard import _authority, cross_site_write
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

REPO = Path(__file__).resolve().parents[1]
EVIL_ORIGIN = "https://evil.example"
BUMP = "/admin/api/v1/session-epoch"


# --------------------------------------------------------------------------- harness
def _ensure_admin() -> None:
    async def work() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            existing = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if existing is None:
                session.add(
                    User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                )
                await session.commit()

    asyncio.run(work())


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed: {r.status_code}"


def _epoch() -> int:
    """The stored epoch, read through a fresh signed-in client."""
    _ensure_admin()
    with TestClient(app) as client:
        _login(client)
        return client.get(BUMP).json()["epoch"]


# --------------------------------------------------------------------------- the refusal
def test_a_cross_site_post_with_a_session_cookie_is_refused_and_changes_nothing() -> None:
    """The finding itself: the REST surface had no token field, only Lax, to protect it.

    `POST /session-epoch` is the victim the review named — a bodyless mutation an administrator's
    cookie can carry — and it is the one whose effect is visible: bumping the epoch signs every
    browser out. So the check is not only the status code, it is that the number did not move.
    """
    _ensure_admin()
    before = _epoch()
    with TestClient(app) as client:
        _login(client)
        r = client.post(BUMP, headers={"Origin": EVIL_ORIGIN}, follow_redirects=False)
        assert r.status_code == 403, f"a cross-site write answered {r.status_code}"
        assert "detail" in r.json()
        assert "Bearer" in r.json()["detail"], "the refusal has to say what a scripted caller should use"
    assert _epoch() == before, "the epoch moved, so the refusal answered and the write happened anyway"


def test_sec_fetch_site_alone_is_enough_to_refuse() -> None:
    """A browser that sends no `Origin` still says where the request came from."""
    _ensure_admin()
    before = _epoch()
    with TestClient(app) as client:
        _login(client)
        r = client.post(BUMP, headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403
    assert _epoch() == before


def test_a_foreign_referer_with_no_origin_is_refused() -> None:
    _ensure_admin()
    before = _epoch()
    with TestClient(app) as client:
        _login(client)
        r = client.post(BUMP, headers={"Referer": f"{EVIL_ORIGIN}/attack"})
        assert r.status_code == 403
    assert _epoch() == before


def test_the_floor_sits_above_routing_so_a_new_route_cannot_escape_it() -> None:
    """Coverage is the prefix, not a list of routes: thirteen routers declare this surface (#600)."""
    _ensure_admin()
    with TestClient(app) as client:
        _login(client)
        r = client.post("/admin/api/v1/not-a-route-on-this-surface", headers={"Origin": EVIL_ORIGIN})
        assert r.status_code == 403, (
            f"answered {r.status_code}: the check is attached to known routes, so the next one added "
            "to any of the thirteen routers starts unprotected"
        )


def test_every_mutating_method_on_the_surface_is_covered() -> None:
    _ensure_admin()
    with TestClient(app) as client:
        _login(client)
        for method in ("post", "put", "patch", "delete"):
            r = getattr(client, method)(
                "/admin/api/v1/servers/1", headers={"Origin": EVIL_ORIGIN}
            )
            assert r.status_code == 403, f"{method.upper()} escaped the floor with {r.status_code}"


# --------------------------------------------------------------------------- what stays allowed
def test_a_same_origin_post_still_works() -> None:
    """The control: the panel's own fetches carry an `Origin` too, and must not be refused."""
    _ensure_admin()
    before = _epoch()
    with TestClient(app) as client:
        _login(client)
        r = client.post(BUMP, headers={"Origin": "http://testserver"})
        assert r.status_code == 200, r.text
        assert r.json()["browsers_signed_out"] is True
    assert _epoch() == before + 1


def test_a_cookie_post_with_no_origin_headers_at_all_is_allowed() -> None:
    """curl and a SDK send no `Origin`, no `Referer`, no `Sec-Fetch-Site`: absence is not evidence."""
    _ensure_admin()
    with TestClient(app) as client:
        _login(client)
        r = client.get(BUMP)
        assert r.status_code == 200
        assert r.json()["epoch"] == _epoch()


def test_a_bearer_call_with_a_hostile_origin_is_left_alone() -> None:
    """The other credential class is not the finding, and refusing it would break the scripted agents."""
    _ensure_admin()
    token = _mint_token()
    with TestClient(app) as client:
        r = client.get("/admin/api/v1/me",
                       headers={"Authorization": f"Bearer {token}", "Origin": EVIL_ORIGIN})
        assert r.status_code == 200, r.text
        assert r.json()["username"] == ADMIN_USER


def test_a_bearer_post_with_a_hostile_origin_is_allowed() -> None:
    token = _mint_token()
    with TestClient(app) as client:
        r = client.post(BUMP, headers={"Authorization": f"Bearer {token}",
                                       "Origin": EVIL_ORIGIN,
                                       "Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 200, r.text


def test_a_read_with_a_hostile_origin_is_not_refused() -> None:
    """This guards writes; a cross-site `GET` is not what the ticket is about."""
    _ensure_admin()
    with TestClient(app) as client:
        _login(client)
        assert client.get(BUMP, headers={"Origin": EVIL_ORIGIN}).status_code == 200


def test_a_proxy_rewriting_host_is_covered_by_public_url() -> None:
    """The realistic false positive: a front proxy passes the upstream `Host`, the browser's origin is
    the public one. `BUNCHA_AI_PUBLIC_URL` is what makes those match, so the guard has to read it."""
    _ensure_admin()
    settings = get_settings()
    original = settings.public_url
    try:
        settings.public_url = "https://router.example"
        with TestClient(app) as client:
            _login(client)
            allowed = client.post(BUMP, headers={"Origin": "https://router.example"})
            assert allowed.status_code == 200, (
                f"a same-origin write behind a host-rewriting proxy was refused: {allowed.text}"
            )
            hostile = client.post(BUMP, headers={"Origin": EVIL_ORIGIN})
            assert hostile.status_code == 403
    finally:
        settings.public_url = original


def test_the_inference_surface_is_outside_the_floor() -> None:
    """`/v1` authenticates with a client key; this check has no business in front of it."""
    _ensure_admin()
    with TestClient(app) as client:
        _login(client)
        r = client.post("/v1/chat/completions",
                        json={"model": "any-model", "messages": [{"role": "user", "content": "hi"}]},
                        headers={"Origin": EVIL_ORIGIN})
        assert r.status_code == 401, (
            f"/v1 answered {r.status_code}: the admin floor reached past its prefix"
        )


# --------------------------------------------------------------------------- the predicate
def test_authorities_are_folded_so_a_browser_and_a_host_header_match() -> None:
    assert _authority("https://router.example") == "router.example"
    assert _authority("https://router.example:443") == "router.example"
    assert _authority("http://router.example:80", scheme="http") == "router.example"
    assert _authority("http://router.example:8000") == "router.example:8000"
    # A sandboxed frame sends `Origin: null` — an opaque origin, so it is not this one. It is `None`
    # rather than the string `null`: a caller also controls `Host`, and a Host of `null` would put
    # "null" in the allowed set, letting a request that claims the opaque origin read as same-origin.
    # An empty value is `None` too, which the caller refuses the same way.
    assert _authority("null") is None
    assert _authority("") is None


def test_the_predicate_reads_the_scope_before_any_body() -> None:
    scope = {"type": "http", "method": "POST", "path": BUMP, "scheme": "http",
             "headers": [(b"host", b"router.local"),
                         (b"cookie", b"lr_session=abc"),
                         (b"origin", b"https://evil.example")]}
    assert cross_site_write(scope) is not None
    scope["headers"].append((b"authorization", b"Bearer lr-admin-xyz"))
    assert cross_site_write(scope) is None, "a bearer caller must not be judged on its Origin"
    scope["headers"] = [(b"host", b"router.local"), (b"cookie", b"lr_session=abc"),
                        (b"origin", b"null")]
    assert cross_site_write(scope) is not None, "an opaque origin is not this origin"
    scope["headers"] = [(b"host", b"router.local"), (b"origin", b"https://evil.example")]
    assert cross_site_write(scope) is None, "with no session cookie there is nothing to ride"


# --------------------------------------------------------------------------- the docs
def test_the_too_strong_claim_about_lax_is_corrected() -> None:
    auth = (REPO / "docs" / "authentication.md").read_text(encoding="utf-8")
    assert "#964" in auth
    assert "never sent on a cross-site POST" not in auth, (
        "the guide still says Lax alone protects the REST surface"
    )


def test_the_transport_section_says_the_server_checks_the_origin() -> None:
    security = (REPO / "docs" / "security.md").read_text(encoding="utf-8")
    assert "#964" in security


# --------------------------------------------------------------------------- fixtures
def _mint_token() -> str:
    """A live admin API token, minted through the REST door it is meant to be minted through."""
    _ensure_admin()
    with TestClient(app) as client:
        _login(client)
        created = client.post("/admin/api/v1/tokens", json={"name": "origin-guard-token",
                                                            "expires_in_days": 1})
        assert created.status_code == 201, created.text
        return created.json()["token"]


# --------------------------------------------------------------------------- #964's amendment
@pytest.mark.parametrize("header,value", [
    ("origin", "https://host:bad"),
    ("origin", "https://host:99999"),
    ("origin", "https://[::1"),
    ("referer", "https://host:bad"),
    ("referer", "https://[::1"),
])
def test_a_header_the_floor_cannot_parse_is_refused_rather_than_raising(
    header: str, value: str
) -> None:
    """The promise is `403`. `urlsplit` raises on these, and the raise was a 500.

    A port is cast to an int and an IPv6 literal needs its closing bracket, so
    `https://host:bad`, `https://host:99999` and `https://[::1` left `AdminOriginFloor` through
    `ValueError`: the panel answered 500 for a request whose only sin was a malformed header. A value
    the floor cannot read is the same answer as a value from elsewhere — refused, with nothing written.
    """
    with TestClient(app) as client:
        _login(client)
        before = _epoch()
        r = client.post("/admin/api/v1/session-epoch", headers={header: value})
        assert r.status_code == 403, f"{header}: {value!r} answered {r.status_code}: {r.text[:120]}"
        assert "not this router" in r.json()["detail"].lower()
        assert _epoch() == before, "the refusal answered and the write happened anyway"


@pytest.mark.parametrize("value", ["https://[::1", "host:bad", "host:99999"])
def test_a_malformed_host_header_does_not_raise(value: str) -> None:
    """`Host` is the comparison's other side, and a broken one is still no evidence of anything.

    Nothing cross-site was claimed here, so the write is allowed — the point is that the floor answers
    instead of failing: the malformed `Host` contributes no allowed authority, and the request carries
    neither `Origin` nor `Referer`.
    """
    with TestClient(app) as client:
        _login(client)
        r = client.post("/admin/api/v1/session-epoch", headers={"host": value})
        assert r.status_code == 200, f"host={value!r} answered {r.status_code}: {r.text[:120]}"


def test_an_unparseable_host_header_with_a_foreign_origin_is_still_refused() -> None:
    """The broken `Host` must not widen the allowed set into accepting a foreign origin."""
    with TestClient(app) as client:
        _login(client)
        before = _epoch()
        r = client.post("/admin/api/v1/session-epoch",
                        headers={"host": "host:bad", "origin": "https://evil.example"})
        assert r.status_code == 403, r.text
        assert _epoch() == before


@pytest.mark.parametrize("value", ["null", "", "   ", "//", "https://"])
def test_a_value_that_names_no_host_is_not_an_authority(value: str) -> None:
    """`null` is a sandboxed frame's origin, and `urlsplit("//null")` would read it as a host."""
    assert _authority(value) is None, value
