"""#674 item 5: a session cookie that was not issued by this router buys nothing.

The three cookies are the router's only browser-side credential, so what matters is not that they
carry the right flags (`test_cookie_flags.py`, #278) or that the epoch and the password cut-off refuse
an honest cookie at the right moment (#247, #276) — it is that a value an attacker **writes** is
refused. Before this module the suite checked the `Secure` flag and the epoch, and nothing checked the
signature itself: a handler that accepted a cookie with a payload of the attacker's choosing would have
been green.

Six ways a forged cookie can be wrong, each asserted on both surfaces it would be used on — the admin
REST door (which must answer `401`, not `403`: an unauthenticated caller is not somebody who lacks a
permission) and a page (which must bounce to `/login`, not render as that account):

* signed with another deployment's secret;
* the payload of one valid cookie spliced onto the signature of another;
* signed with the **real** secret but carrying a privilege field of its own invention;
* another cookie's value — the flash, which shares the secret and differs only in salt — presented as
  a session;
* structurally junk, including a real cookie truncated at its separator;
* and a real cookie used after its 12-hour window, which is the one refusal no other test can reach
  without back-dating the signature.

What the cookie *does* carry is deliberately narrow: an account id, the epoch and an issue stamp. Roles
come from the user row, so a payload that claims `is_admin` is refused as an administrator by the same
line that reads the id — asserted here because the payload is attacker-writable by construction and
`dict.get` on it is exactly where such a claim would take effect.
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlmodel import select

from buncha_ai.auth.flash import FLASH_COOKIE
from buncha_ai.auth.serializers import SESSION_SALT, flash_serializer, session_serializer
from buncha_ai.auth.session_epoch import current_epoch
from buncha_ai.auth.sessions import SESSION_COOKIE, SESSION_MAX_AGE, create_session_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User, utcnow
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
OTHER_PASSWORD = "forgery-pass-1"


# --------------------------------------------------------------------------- harness
def _epoch() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            return await current_epoch(s)

    return asyncio.run(_go())


def _user_ids() -> dict[str, int]:
    """The administrator the bootstrap created, and a fresh ordinary account to forge as."""
    async def _go() -> dict[str, int]:
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            name = f"forged{uuid.uuid4().hex[:8]}"
            user = User(username=name, password_hash=hash_password(OTHER_PASSWORD))
            s.add(user)
            await s.commit()
            return {"admin": admin.id, "other": user.id, "admin_id": admin.id}

    return asyncio.run(_go())


def _set_deleted(user_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            user = await s.get(User, user_id)
            assert user is not None
            user.deleted_at = utcnow()
            s.add(user)
            await s.commit()

    asyncio.run(_go())


def _payload(uid: int, **extra: object) -> dict:
    """A payload in the shape the router issues, plus whatever a forgery adds."""
    return {"uid": uid, "ep": _epoch(), "iat": time.time(), **extra}


def _sign_with_another_secret(payload: dict) -> str:
    """A cookie signed the way this router signs, under a secret the attacker guessed."""
    foreign = URLSafeTimedSerializer("not-the-session-secret", salt=SESSION_SALT)
    return foreign.dumps(payload)


def _splice(first: str, second: str) -> str:
    """`first`'s signature over `second`'s payload — the edit an attacker can make without the secret.

    itsdangerous writes `payload.signature`; swapping the payload half is the classic way to move a
    valid signature onto different claims.
    """
    return f"{second.split('.', 1)[0]}.{first.split('.', 1)[1]}"


def _back_dated(payload: dict, seconds_ago: float) -> str:
    """A genuinely signed cookie whose signature timestamp is `seconds_ago` in the past.

    ItsDangerous 2.2 writes the stamp inside `sign()` from `get_timestamp()`, so the clock is moved on
    the signer rather than passed in — the signature itself is the router's own, which is the point:
    this cookie could only have come from this deployment, twelve hours ago.
    """
    serializer = session_serializer()
    signer = serializer.make_signer()
    past = int(time.time()) - int(seconds_ago)
    signer.get_timestamp = lambda: past  # type: ignore[method-assign]
    return signer.sign(serializer.dump_payload(payload)).decode()


def _anonymous(value: str) -> TestClient:
    """A client that presents this cookie value and nothing else — no login, no jar entries of its own."""
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, value)
    return client


# --------------------------------------------------------------------------- another secret
def test_a_cookie_signed_with_another_secret_is_refused_on_both_surfaces():
    ids = _user_ids()
    forged = _sign_with_another_secret(_payload(ids["admin"]))
    client = _anonymous(forged)
    assert client.get("/admin/api/v1/settings").status_code == 401
    assert client.get("/admin/api/v1/me").status_code == 401
    page = client.get("/servers", follow_redirects=False)
    assert page.status_code == 303 and "/login" in page.headers["location"]
    # And it is not merely "not admin": the caller is nobody.
    assert client.get("/admin/api/v1/servers").status_code == 401


def test_a_payload_spliced_onto_another_cookie_s_signature_is_refused():
    ids = _user_ids()
    theirs = create_session_token(ids["other"], _epoch())
    admin = create_session_token(ids["admin"], _epoch())
    # The attacker's edit: keep the administrator's signature, put their own account's payload under it
    # (or the reverse) — either way the pair no longer matches.
    for tampered in (_splice(admin, theirs), _splice(theirs, admin)):
        client = _anonymous(tampered)
        refused = client.get("/admin/api/v1/me")
        assert refused.status_code == 401, f"a spliced cookie authenticated: {refused.text[:120]}"
        page = client.get("/servers", follow_redirects=False)
        assert page.status_code == 303 and "/login" in page.headers["location"]


def test_a_cookie_signed_with_the_real_secret_still_buys_no_invented_role():
    """Identity comes from the user row, never from the payload (#141's authority model).

    Signing a payload is something whoever holds `session_secret` can do; the question is what that
    payload is allowed to *say*. It carries an id, the epoch and an issue stamp, so a claim of
    administration inside it must be inert.
    """
    ids = _user_ids()
    forged = session_serializer().dumps(
        _payload(ids["other"], is_admin=True, role="admin", admin=True, scope="admin"))
    client = _anonymous(forged)
    who = client.get("/admin/api/v1/me")
    assert who.status_code == 200, who.text
    assert who.json()["id"] == ids["other"], "a payload claim changed which account the caller is"
    assert who.json()["is_admin"] is False, "the cookie was read as an administrator"
    assert client.get("/admin/api/v1/settings").status_code == 403
    assert client.get("/admin/api/v1/users").status_code == 403
    assert client.get("/users", follow_redirects=False).status_code in (303, 403)


# --------------------------------------------------------------------------- salt separation
def test_the_flash_cookie_is_not_a_session_cookie():
    """`lr_flash` shares the session secret and differs only in salt, so it is the nearest forgery."""
    flash_value = flash_serializer().dumps({"category": "success", "text": "Session ready."})
    with pytest.raises(BadSignature):
        session_serializer().loads(flash_value)
    client = _anonymous(flash_value)
    assert client.get("/admin/api/v1/me").status_code == 401
    assert client.get("/admin/api/v1/settings").status_code == 401
    page = client.get("/servers", follow_redirects=False)
    assert page.status_code == 303 and "/login" in page.headers["location"]


def test_a_session_cookie_is_not_read_as_a_flash_message():
    """The other direction: `peek_flash` must not render an attacker-chosen banner on the page.

    A page renders whatever the flash cookie decodes to, so a session value presented as `lr_flash`
    must fail its salt check rather than print `{'uid': …}` as a success banner.
    """
    ids = _user_ids()
    session_value = create_session_token(ids["admin"], _epoch())
    client = TestClient(app)
    client.cookies.set(FLASH_COOKIE, session_value)
    page = client.get("/login")
    assert page.status_code == 200
    assert "flash-" not in page.text, "a session cookie was rendered as a flash message"
    with pytest.raises(BadSignature):
        flash_serializer().loads(session_value)


def test_the_csrf_token_is_an_opaque_token_and_not_a_third_credential():
    """#804: `lr_csrf` is random, not signed — so it cannot be presented as a session.

    Two-sided on purpose. A CSRF value must fail both real serializers, because nothing signs it; and
    `auth/serializers.py` must expose exactly the two serializers it documents, so a third cannot appear
    without somebody deciding what it signs and which salt it carries. If a future design does sign the
    CSRF cookie, this is the test to change, and #586's ruling on salt renames applies to whatever salt
    it picks.
    """
    from buncha_ai.auth import csrf as csrf_module
    from buncha_ai.auth import serializers as serializer_module

    client = TestClient(app)
    client.get("/login")
    token = client.cookies.get(csrf_module.CSRF_COOKIE)
    assert token, "the sign-in page issued no CSRF cookie, so this proves nothing"
    for serializer in (session_serializer(), flash_serializer()):
        with pytest.raises(BadSignature):
            serializer.loads(token)
    refused = TestClient(app)
    refused.cookies.set(SESSION_COOKIE, token)
    assert refused.get("/admin/api/v1/me").status_code == 401
    assert refused.get("/servers", follow_redirects=False).status_code == 303

    signed = sorted(n for n in dir(serializer_module) if n.endswith("_serializer"))
    assert signed == ["flash_serializer", "session_serializer"], (
        f"auth/serializers.py now exposes {signed}: decide what a third serializer signs, then update "
        f"this test and §10 of docs/security.md with it")
    assert not hasattr(serializer_module, "CSRF_SALT"), (
        "a CSRF salt came back, and nothing signs the CSRF cookie (#804)")

# --------------------------------------------------------------------------- malformed values
def test_a_structurally_broken_session_cookie_is_refused_and_not_a_server_error():
    ids = _user_ids()
    real = create_session_token(ids["admin"], _epoch())
    junk = [
        "",
        "   ",
        "not-a-signed-value",
        real.split(".")[0],                # payload with no signature
        ".".join(real.split(".")[:-1]),    # signature dropped
        real[:-2],                         # signature corrupted
        "eyJ1aWQiOiAxLCAiZXAiOiAwfQ.x",     # a hand-written JSON blob, base64'd
        "%7B%22uid%22%3A%201%7D",
        "e30.",
        "lr_session",
        "~~~",
    ]
    for value in junk:
        client = TestClient(app)
        if value:
            client.cookies.set(SESSION_COOKIE, value)
        refused = client.get("/admin/api/v1/me")
        assert refused.status_code == 401, f"{value!r} gave {refused.status_code}: {refused.text[:120]}"
        # The admin API's refusals are FastAPI's `{"detail": …}`, not the `/v1` envelope; what matters
        # here is that the answer is a refusal rather than a 500 from a half-parsed cookie.
        assert refused.json().get("detail"), refused.text
        page = client.get("/servers", follow_redirects=False)
        assert page.status_code == 303, f"{value!r} rendered a page: {page.status_code}"
        assert "/login" in page.headers["location"]


def test_a_signed_cookie_for_an_account_that_does_not_exist_is_refused():
    """A valid signature over a row that is not there must not become a session for anybody."""
    forged = session_serializer().dumps(_payload(999_999))
    client = _anonymous(forged)
    assert client.get("/admin/api/v1/me").status_code == 401
    assert client.get("/servers", follow_redirects=False).status_code == 303


def test_a_deleted_account_s_cookie_is_refused():
    """Deletion is the one account state the cookie path still refuses outright (#292, #294)."""
    ids = _user_ids()
    working = session_serializer().dumps(_payload(ids["other"]))
    assert _anonymous(working).get("/admin/api/v1/me").status_code == 200
    _set_deleted(ids["other"])
    assert _anonymous(working).get("/admin/api/v1/me").status_code == 401
    assert _anonymous(working).get("/servers", follow_redirects=False).status_code == 303


# --------------------------------------------------------------------------- the 12-hour window
def test_a_cookie_past_its_twelve_hours_is_refused():
    """`SESSION_MAX_AGE` is only enforced by `unsign`, so this is where it is checked (#10.1).

    The signature is back-dated rather than the clock waited on: the cookie is exactly what the router
    would have issued twelve hours ago, and no secret is involved, so this is the one refusal that
    needs no forgery at all — which is why it is the one no other module reaches.
    """
    ids = _user_ids()
    fresh = create_session_token(ids["admin"], _epoch())
    assert _anonymous(fresh).get("/admin/api/v1/me").status_code == 200, \
        "a plain cookie stopped authenticating, so the expired case below proves nothing"
    stale = _back_dated(_payload(ids["admin"]), SESSION_MAX_AGE + 60)
    client = _anonymous(stale)
    assert client.get("/admin/api/v1/me").status_code == 401
    assert client.get("/admin/api/v1/settings").status_code == 401
    page = client.get("/servers", follow_redirects=False)
    assert page.status_code == 303 and "/login" in page.headers["location"]


def test_a_cookie_just_inside_the_window_still_works():
    """Non-vacuity for the assertion above: the boundary is the window, not a broken signer."""
    ids = _user_ids()
    almost = _back_dated(_payload(ids["admin"]), SESSION_MAX_AGE - 60)
    assert _anonymous(almost).get("/admin/api/v1/me").status_code == 200


def test_read_session_cookie_returns_the_issue_stamp_the_cut_off_needs():
    """#276 compares `iat` against the account's cut-off, so the reader must hand back a real time."""
    ids = _user_ids()
    from buncha_ai.auth.sessions import read_session_cookie

    epoch = _epoch()

    async def _go() -> None:
        resolved = await read_session_cookie(create_session_token(ids["admin"], epoch), epoch)
        assert resolved is not None, "a plain cookie did not resolve"
        uid, issued_at = resolved
        assert uid == ids["admin"]
        assert abs(time.time() - issued_at.timestamp()) < 60, "the issue stamp is not now"
        # A cookie on another epoch resolves to nothing, signature intact (#247) — asserted here as
        # well because the forgery tests depend on the reader's refusal, not on the endpoint's.
        assert await read_session_cookie(create_session_token(ids["admin"], epoch + 1), epoch) is None

    asyncio.run(_go())
