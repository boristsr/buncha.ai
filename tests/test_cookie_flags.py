"""#278: all three cookies the router sets carry `Secure` when `cookie_secure` is on, none when it is off.

The router sets three cookies — the signed `lr_session` (`auth/sessions.py`) and `lr_flash`
(`auth/flash.py`), and the double-submit token `lr_csrf` (`auth/csrf.py`, which is random rather than
signed, #804). The flash one used to omit the `secure=` argument its two siblings pass, so a deployment
with `BUNCHA_AI_COOKIE_SECURE=true` got a cookie sent over the wire that the other two would not have
been. The flash payload is signed with the session secret and its text can quote what the router was
just told (`admin/web.py` echoes an unsafe engine URL into it), so the flag is not decoration.

The test pins the set rather than only the flash cookie: a fourth cookie added later has to be decided
about, and that is the point of asserting all three together. Whether a new cookie is signed or opaque is
a different question, and `auth/serializers.py` answers it for the signed ones.

Cookies are threaded through explicit `Cookie` headers instead of the client's jar on purpose: httpx
refuses to store or send a `Secure` cookie over plain http, and the test drives the app over http.
Asserting what the router *sent* is the subject of this ticket; what a jar decides to do with a
flagged cookie is httpx's behaviour, and letting it decide here would have made the secure case fail
for the wrong reason.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi.testclient import TestClient

from buncha_ai.main import app
from buncha_ai.settings_runtime import reset_runtime_settings, set_runtime_setting

ADMIN_USER = "admin"
ADMIN_PASS = "admin-pass-123"


def _set_cookies(response: Any) -> dict[str, str]:
    """`{name: raw Set-Cookie header}`. `get_list` because `items()` joins repeated headers."""
    out: dict[str, str] = {}
    for raw in response.headers.get_list("set-cookie"):
        name = raw.split("=", 1)[0].strip()
        out[name] = raw
    return out


def _value(raw: str) -> str:
    return raw.split("=", 1)[1].split(";", 1)[0]


def _sign_in(client: TestClient, csrf: str) -> dict[str, str]:
    headers = {"Cookie": f"lr_csrf={csrf}"} if csrf else {}
    # The form's token is the request's own cookie value (`get_csrf_token`), so the page must be
    # rendered *with* that header for the double-submit pair to match.
    token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', client.get("/login", headers=headers).text)
    assert token is not None, "the login form must carry a CSRF token"
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token.group(1)},
        headers=headers,
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed: {r.status_code} {r.text[:200]}"
    return _set_cookies(r)


def _signed_out(client: TestClient, session: str, csrf: str) -> dict[str, str]:
    """POST /logout, which redirects *with a flash*: the route that touches all three cookies."""
    r = client.post(
        "/logout",
        data={"csrf_token": csrf},
        headers={"Cookie": f"lr_session={session}; lr_csrf={csrf}"},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"logout failed: {r.status_code}"
    return _set_cookies(r)


def _rendered_flash(client: TestClient, flash: str, csrf: str) -> str:
    return client.get("/login", headers={"Cookie": f"lr_flash={flash}; lr_csrf={csrf}"}).text


def _run_flow(client: TestClient) -> tuple[dict[str, str], dict[str, str], str]:
    """Sign in, sign out, read the flash back. Returns the two responses' cookies and the page."""
    csrf0 = _value(_set_cookies(client.get("/login"))["lr_csrf"])
    login = _sign_in(client, csrf0)
    signed_out = _signed_out(client, _value(login["lr_session"]), csrf0)
    return login, signed_out, _rendered_flash(client, _value(signed_out["lr_flash"]), csrf0)


# `/logout` also *deletes* `lr_session`, which Starlette emits as `Max-Age=0` with no attributes to
# carry: an emptied cookie needs no `Secure`, so the assertions below name the cookies the router
# sets rather than sweeping every Set-Cookie header on the response.
SET_COOKIES_ON_SIGN_IN = ("lr_session", "lr_csrf")
SET_COOKIES_ON_SIGN_OUT = ("lr_csrf", "lr_flash")


def test_every_signed_cookie_is_secure_when_cookie_secure_is_on() -> None:
    asyncio.run(set_runtime_setting("cookie_secure", True))
    try:
        with TestClient(app) as client:
            login, signed_out, page = _run_flow(client)
            for name in SET_COOKIES_ON_SIGN_IN:
                assert "Secure" in login[name], f"{name} must carry Secure: {login[name]}"
            assert "lr_flash" in signed_out, f"the redirect must set a flash: {list(signed_out)}"
            for name in SET_COOKIES_ON_SIGN_OUT:
                assert "Secure" in signed_out[name], f"{name} must carry Secure: {signed_out[name]}"
            assert "Signed out." in page, "the flash must still render after the flag was added"
    finally:
        asyncio.run(reset_runtime_settings())


def test_no_signed_cookie_is_secure_when_cookie_secure_is_off() -> None:
    """The default posture, restated on purpose: a deployment behind no TLS gets no `Secure` flag, so
    the flag being present is a decision the operator made rather than something the app assumes."""
    with TestClient(app) as client:
        login, signed_out, page = _run_flow(client)
        assert "Secure" not in login["lr_session"], login["lr_session"]
        assert "Secure" not in signed_out["lr_flash"], signed_out["lr_flash"]
        # HttpOnly and SameSite are unconditional, unlike Secure.
        for raw in [login[n] for n in SET_COOKIES_ON_SIGN_IN] + [signed_out[n] for n in SET_COOKIES_ON_SIGN_OUT]:
            assert "HttpOnly" in raw and "SameSite" in raw, raw
        assert "Signed out." in page
