"""Signup UX and profile password-confirmation tests (§10.4, §10.1).

Signup has two coherent paths controlled by the ``allow_public_signup`` setting: with public
signup open (the default) a visitor submits a request an admin approves on the Users page and
an optional invite code pre-approves the account; with public signup closed a valid invite code
is required. Invite codes are mintable from the Users page. Changing a password requires the
new password twice to guard against typos.

#237 is the minimum-length rule: both minimums are single constants (``names.MIN_USERNAME_LEN``,
``security.MIN_PASSWORD_LEN``) that signup, the admin's create-user form and the REST schemas all
enforce, and which the pages render as ``minlength`` and hint text, so the browser cannot state a
rule the server does not share. There is no grandfathering path for a short stored username.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from llm_router import email_validation
from llm_router.config import get_settings
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import User
from llm_router.names import MIN_USERNAME_LEN
from llm_router.security import MIN_PASSWORD_LEN, hash_password
from llm_router.settings_runtime import reset_runtime_settings

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf")


# --------------------------------------------------------------------------- signup UX (§10.4)
def test_signup_page_offers_optional_invite_when_public_signup_open():
    """With public signup open (the default) the page requests an account, explains admin
    approval, and offers an *optional* invite code (a code is not required)."""
    with TestClient(app) as c:
        page = c.get("/signup")
        assert page.status_code == 200
        assert "Request an account" in page.text
        assert "reviewed by an admin" in page.text
        # An invite-code field is offered, but as an optional one.
        assert 'name="code"' in page.text
        assert "optional — skips approval" in page.text


def test_signup_form_without_code_creates_pending_request():
    """Submitting with no code (public signup open) creates a pending request, not an account."""
    username = "req-" + uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        c.get("/signup")
        token = c.cookies.get("lr_csrf")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123",
                  "email": f"{username}@example.com", "csrf_token": token},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert c.get("/admin/api/v1/me").status_code == 401  # not signed in until approved

    with TestClient(app) as admin:
        _login(admin)
        pending = admin.get("/admin/api/v1/users/pending").json()
        ids = [p["id"] for p in pending if p["username"] == username]
        assert ids, "signup request should appear for admin approval"
        admin.post(f"/admin/api/v1/users/pending/{ids[0]}/deny")  # clean up


def test_invite_only_signup_requires_a_code():
    """With public signup closed, submitting without a code is rejected; a valid code works."""
    try:
        with TestClient(app) as admin:
            _login(admin)
            saved = admin.post(
                "/settings",
                data={"csrf_token": _csrf(admin), "allow_public_signup": "false"},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            code = admin.post("/admin/api/v1/invite-codes", json={"max_uses": 1}).json()["code"]

        username = "closed-" + uuid.uuid4().hex[:8]
        with TestClient(app) as c:
            page = c.get("/signup")
            assert page.status_code == 200
            assert "invite-only" in page.text

            bad = c.post(
                "/signup",
                data={"username": username, "password": "passw0rd123",
                      "email": f"{username}@example.com", "csrf_token": _csrf(c)},
                follow_redirects=False,
            )
            assert bad.status_code == 422
            assert "invite-only" in bad.text

            ok = c.post(
                "/signup",
                data={"username": username, "password": "passw0rd123", "code": code,
                      "email": f"{username}@example.com", "csrf_token": _csrf(c)},
                follow_redirects=False,
            )
            assert ok.status_code == 303
    finally:
        asyncio.run(reset_runtime_settings())


def test_invite_code_web_ui_creates_a_working_code():
    """An admin can mint an invite code from the Users page and a visitor uses it to sign up
    instantly (pre-approved), without waiting for approval."""
    username = "invweb-" + uuid.uuid4().hex[:8]
    with TestClient(app) as admin:
        _login(admin)
        page = admin.get("/users")
        assert page.status_code == 200
        assert "Invite codes" in page.text
        # #160: the create-user form is collapsed by default — the details/summary reveal
        # pattern from the server page (#140), fields untouched.
        assert re.search(
            r'<details class="admin-create">\s*<summary>Create a user</summary>', page.text
        ), "create-user form must sit in a collapsed details (#160)"

        created = admin.post(
            "/users/invites",
            data={"csrf_token": _csrf(admin), "max_uses": 1, "expires_in_days": 7},
            follow_redirects=False,
        )
        assert created.status_code == 303

        listing = admin.get("/users").text
        m = re.search(r"<code>([A-Z0-9]{12})</code>", listing)
        assert m, "a minted invite code should be listed on the Users page"
        code = m.group(1)
        assert "_" not in code and "-" not in code  # friendly, purely alphanumeric

    with TestClient(app) as c:
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123", "code": code,
                  "email": f"{username}@example.com", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert c.get("/admin/api/v1/me").status_code == 200  # signed in immediately


def test_invite_name_status_redemptions_and_expire_persists():
    """A named, multi-use code shows its label, a status badge, and every account it created.
    Expiring a code early keeps the row (shown as 'expired') instead of deleting it."""
    u1 = "camp-" + uuid.uuid4().hex[:6]
    u2 = "camp-" + uuid.uuid4().hex[:6]
    name = "Summer Campaign"

    with TestClient(app) as admin:
        _login(admin)
        created = admin.post(
            "/users/invites",
            data={"csrf_token": _csrf(admin), "name": name, "max_uses": "2", "expires_in_days": "7"},
            follow_redirects=False,
        )
        assert created.status_code == 303
        rows = admin.get("/admin/api/v1/invite-codes").json()
        code = next(r["code"] for r in rows if r["name"] == name)
        assert re.fullmatch(r"[A-Z0-9]{12}", code), "codes are friendly alphanumeric"

    # Two accounts redeem the multi-use code.
    for uname in (u1, u2):
        with TestClient(app) as c:
            c.get("/signup")
            r = c.post("/signup", data={"username": uname, "password": "passw0rd123",
                                        "email": f"{uname}@example.com", "code": code,
                                        "csrf_token": _csrf(c)}, follow_redirects=False)
            assert r.status_code == 303

    with TestClient(app) as admin:
        _login(admin)
        listing = admin.get("/users").text
        assert name in listing                    # friendly label
        assert f"{u1}, {u2}" in listing           # both accounts shown under the code
        assert ">used<" in listing                # status badge (2/2 exhausted)

        row = next(r for r in admin.get("/admin/api/v1/invite-codes").json() if r["code"] == code)
        assert row["name"] == name
        assert sorted(row["used_by_usernames"]) == sorted([u1, u2])

    # A third redemption is rejected: the code is exhausted.
    with TestClient(app) as c:
        c.get("/signup")
        r = c.post("/signup", data={"username": "camp-x" + uuid.uuid4().hex[:6],
                                    "password": "passw0rd123", "code": code,
                                    "email": "camp-x" + uuid.uuid4().hex[:6] + "@example.com",
                                    "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 422

    # Expire an active code early: it persists as 'expired' and stops working.
    with TestClient(app) as admin:
        _login(admin)
        leaky = admin.post("/admin/api/v1/invite-codes",
                           json={"name": "Leaky", "max_uses": 5, "expires_in_days": 30}).json()["code"]
        expired = admin.post(f"/users/invites/{leaky}/expire",
                             data={"csrf_token": _csrf(admin)}, follow_redirects=False)
        assert expired.status_code == 303
        after = admin.get("/users").text
        assert leaky in after                     # NOT deleted
        assert ">expired<" in after               # shown as expired

    with TestClient(app) as c:
        c.get("/signup")
        r = c.post("/signup", data={"username": "camp-y" + uuid.uuid4().hex[:6],
                                    "password": "passw0rd123", "code": leaky,
                                    "email": "camp-y" + uuid.uuid4().hex[:6] + "@example.com",
                                    "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 422
        assert "expired" in r.text


# --------------------------------------------------------------------------- signup email + password hints (#28, #29)
def test_signup_page_shows_email_field_and_dynamic_password_hint():
    """The signup form collects an email and states the server's own minimum lengths inline."""
    with TestClient(app) as c:
        page = c.get("/signup")
        assert page.status_code == 200
        assert 'name="email"' in page.text
        assert 'type="email"' in page.text
        # Both hints reflect the enforced constants (#237), not a hardcoded guess: the browser
        # cannot block a submission the server would have accepted, or accept one it would reject.
        assert f"At least {MIN_PASSWORD_LEN} characters" in page.text
        assert f'minlength="{MIN_PASSWORD_LEN}"' in page.text
        assert f"At least {MIN_USERNAME_LEN} characters" in page.text
        assert f'minlength="{MIN_USERNAME_LEN}"' in page.text


def test_signup_requires_an_email():
    """Omitting the email is rejected with a clear inline message, not a silent failure."""
    username = "noemail-" + uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 422
        assert "valid email" in r.text
        assert 'name="email"' in r.text  # form re-rendered with the field intact


def test_signup_rejects_a_malformed_email():
    """A syntactically invalid email is rejected with an inline hint."""
    username = "bademail-" + uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123",
                  "email": "not-an-email", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 422
        assert "valid email" in r.text


def test_signup_rejects_duplicate_email():
    """An email already used by a live account cannot be reused at signup (active-scoped)."""
    email = f"dup-{uuid.uuid4().hex[:8]}@example.com"
    with TestClient(app) as admin:
        _login(admin)
        created = admin.post(
            "/admin/api/v1/users",
            json={"username": "dupowner-" + uuid.uuid4().hex[:6],
                  "password": "passw0rd123", "email": email},
        )
        assert created.status_code in (200, 201)

    username = "dupsignup-" + uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123",
                  "email": email, "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 422
        assert "already registered" in r.text


def test_signup_password_too_short_shows_inline_hint():
    """A too-short password is explained inline (not just blocked), naming the minimum length."""
    username = "shortpw-" + uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": username, "password": "short",
                  "email": f"{username}@example.com", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 422
        assert f"Password must be at least {MIN_PASSWORD_LEN} characters" in r.text
        assert 'class="field-error pw-live"' in r.text


# --------------------------------------------------------------------------- username minimum (#237)
def _signup(client: TestClient, username: str) -> int:
    """One signup submission with an otherwise valid payload; returns the status code."""
    client.get("/signup")
    return client.post(
        "/signup",
        data={"username": username, "password": "passw0rd123",
              "email": f"{username}@example.com", "csrf_token": _csrf(client)},
        follow_redirects=False,
    ).status_code


def _seed_user(username: str) -> None:
    """Insert an account directly (#237's stand-in for "created before the minimum existed"): no
    create path accepts a short name any more, so this is the only way to have one."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(User(username=username, password_hash=hash_password("passw0rd123"),
                             is_active=True))
            await session.commit()

    asyncio.run(_go())


def _drop_user(username: str) -> None:
    """Remove a seeded account, leaving the shared test database as it was found."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            await session.exec(delete(User).where(User.username == username))
            await session.commit()

    asyncio.run(_go())


def test_signup_rejects_a_username_below_the_minimum():
    """#237: a username under MIN_USERNAME_LEN is refused with an inline message that names the
    minimum, and the boundary itself (exactly MIN_USERNAME_LEN characters) is accepted."""
    too_short = "x" + uuid.uuid4().hex[:3]           # exactly MIN_USERNAME_LEN - 1 characters
    assert len(too_short) == MIN_USERNAME_LEN - 1
    fits = "x" + uuid.uuid4().hex[:MIN_USERNAME_LEN - 1]
    assert len(fits) == MIN_USERNAME_LEN

    with TestClient(app) as c:
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": too_short, "password": "passw0rd123",
                  "email": f"{too_short}@example.com", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 422
        assert f"Username must be at least {MIN_USERNAME_LEN} characters" in r.text
        assert 'aria-invalid="true"' in r.text       # the field itself is marked, not just flashed

    with TestClient(app) as c:
        assert _signup(c, fits) == 303               # the minimum is enough, no more than that

    with TestClient(app) as admin:
        _login(admin)  # clean up the pending request the boundary submit created
        ids = [p["id"] for p in admin.get("/admin/api/v1/users/pending").json()
               if p["username"] == fits]
        for pid in ids:
            admin.post(f"/admin/api/v1/users/pending/{pid}/deny")


def test_admin_create_user_page_states_and_enforces_both_minimums():
    """#237: the admin's create-user form renders both minimums from the constants and refuses a
    username under the minimum, so the page and the handler cannot disagree.

    #246 moved the check itself into `account_rules`, so the flash now carries the same per-field
    wording the sign-up form uses instead of this page's old combined sentence; both minimums are
    still refused, each with its own message.
    """
    with TestClient(app) as c:
        _login(c)
        page = c.get("/users")
        assert f'minlength="{MIN_USERNAME_LEN}"' in page.text
        assert f'minlength="{MIN_PASSWORD_LEN}"' in page.text
        assert f"At least {MIN_USERNAME_LEN} characters" in page.text

        short = "x" + uuid.uuid4().hex[:3]
        r = c.post("/users", data={"username": short, "password": "passw0rd123",
                                   "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        follow = c.get("/users")
        assert f"Username must be at least {MIN_USERNAME_LEN} characters" in follow.text
        assert short not in follow.text              # nothing was created

        weak = c.post("/users", data={"username": "adm" + uuid.uuid4().hex[:5], "password": "shortpw",
                                      "csrf_token": _csrf(c)}, follow_redirects=False)
        assert weak.status_code == 303
        assert f"Password must be at least {MIN_PASSWORD_LEN} characters" in c.get("/users").text

    with TestClient(app) as c:
        _login(c)
        ok = "adm" + uuid.uuid4().hex[:MIN_USERNAME_LEN - 3]
        r = c.post("/users", data={"username": ok, "password": "passw0rd123",
                                   "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert ok in c.get("/users").text            # the boundary length is accepted
        uid = next(u["id"] for u in c.get("/admin/api/v1/users").json()
                   if u["username"] == ok)
        c.delete(f"/admin/api/v1/users/{uid}")       # leave the shared test database as found


def test_the_users_api_refuses_a_short_username_or_password():
    """#237: the REST schemas carry the same minimums, so the API cannot create an account the
    web forms would reject — and the failure is a validation error, not a 409."""
    with TestClient(app) as c:
        _login(c)
        short = "x" + uuid.uuid4().hex[:3]
        r = c.post("/admin/api/v1/users", json={"username": short, "password": "passw0rd123"})
        assert r.status_code == 422
        r = c.post("/admin/api/v1/users",
                   json={"username": "api" + uuid.uuid4().hex[:5],
                         "password": "p" * (MIN_PASSWORD_LEN - 1)})
        assert r.status_code == 422


def test_an_account_stored_before_the_minimum_still_works():
    """No grandfathering code (#237): an account whose name is already shorter than the minimum is
    not migrated, deleted or made unusable — it keeps signing in until someone edits it. Only new
    accounts are gated, and the same short name can no longer be created."""
    short = "x" + uuid.uuid4().hex[:3]  # MIN_USERNAME_LEN - 1: no create path accepts it now
    _seed_user(short)  # inserted directly: stands in for an account created before the minimum
    try:
        with TestClient(app) as c:
            c.get("/login")
            r = c.post("/login", data={"username": short, "password": "passw0rd123",
                                       "csrf_token": c.cookies.get("lr_csrf")},
                       follow_redirects=False)
            assert r.status_code == 303              # still able to sign in
            assert short in c.get("/profile").text   # still readable

        with TestClient(app) as admin:
            _login(admin)
            rows = admin.get("/admin/api/v1/users").json()
            assert short in [u["username"] for u in rows]  # not migrated, not tombstoned
            # The same name cannot be created again: the minimum is enforced before anything else.
            assert admin.post("/admin/api/v1/users",
                              json={"username": short, "password": "passw0rd123"}).status_code == 422
    finally:
        _drop_user(short)


# --------------------------------------------------------------------------- email deliverability (MX)
# Signup enforces the domain can actually receive mail (MX / A-AAAA fallback). The suite
# runs with deliverability disabled (conftest) for hermeticity, so these tests flip the
# setting on and stub the resolver verdict to exercise each outcome without live DNS.
def _stub_deliverability(monkeypatch, verdict: str) -> None:
    monkeypatch.setattr(get_settings(), "email_check_deliverability", True)

    async def fake(email: str) -> str:
        return verdict

    monkeypatch.setattr(email_validation, "check_email_deliverability", fake)


def test_signup_rejects_undeliverable_email(monkeypatch):
    """With deliverability on, a domain that cannot receive mail is rejected inline."""
    _stub_deliverability(monkeypatch, email_validation.UNDELIVERABLE)
    username = "undeliv-" + uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123",
                  "email": f"{username}@example.com", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 422
        assert "no mail servers found" in r.text  # Jinja escapes the apostrophe in "can't"
        assert 'name="email"' in r.text  # form re-rendered, field intact


def test_signup_accepts_a_deliverable_email(monkeypatch):
    """A domain with a mail server passes the check and the signup proceeds as normal."""
    _stub_deliverability(monkeypatch, email_validation.DELIVERABLE)
    username = "deliv-" + uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123",
                  "email": f"{username}@example.com", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 303  # pending request created

    with TestClient(app) as admin:
        _login(admin)
        for p in admin.get("/admin/api/v1/users/pending").json():
            if p["username"] == username:
                admin.post(f"/admin/api/v1/users/pending/{p['id']}/deny")  # clean up


def test_signup_fails_open_when_dns_is_indeterminate(monkeypatch):
    """A DNS outage (indeterminate deliverability) must NOT block a genuine signup."""
    _stub_deliverability(monkeypatch, email_validation.UNKNOWN)
    username = "failopen-" + uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123",
                  "email": f"{username}@example.com", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 303  # accepted despite the unknown verdict

    with TestClient(app) as admin:
        _login(admin)
        for p in admin.get("/admin/api/v1/users/pending").json():
            if p["username"] == username:
                admin.post(f"/admin/api/v1/users/pending/{p['id']}/deny")  # clean up


def test_deliverability_verdict_classifies_library_outcomes(monkeypatch):
    """The verdict maps email-validator's outcomes onto DELIVERABLE / UNDELIVERABLE / UNKNOWN."""
    from email_validator import EmailUndeliverableError

    class _Info:
        def __init__(self, mx):
            self._mx = mx

        def __getattr__(self, name):
            if name in ("mx", "ascii_domain"):
                return self._mx if name == "mx" else "example.com"
            raise AttributeError(name)

    def fake_validate(email, *, check_deliverability, timeout):
        if email.endswith("@undeliverable.test"):
            raise EmailUndeliverableError("no mail servers")
        if email.endswith("@unknown.test"):
            return _Info(None)  # fail-open case: .mx left unset
        return _Info([(10, "mx.example.com")])  # a real MX

    monkeypatch.setattr(email_validation, "validate_email", fake_validate)
    assert email_validation._deliverability_verdict("a@mail.example") == email_validation.DELIVERABLE
    assert email_validation._deliverability_verdict("a@undeliverable.test") == email_validation.UNDELIVERABLE
    assert email_validation._deliverability_verdict("a@unknown.test") == email_validation.UNKNOWN


def test_deliverability_real_mx_smoke():
    """End-to-end MX check against a real domain; skipped when this environment has no DNS."""
    verdict = asyncio.run(email_validation.check_email_deliverability("someone@gmail.com"))
    if verdict == email_validation.UNKNOWN:
        pytest.skip("no DNS available in this environment")
    assert verdict == email_validation.DELIVERABLE


# --------------------------------------------------------------------------- profile password (§10.1)
def test_profile_password_requires_confirmation():
    """Changing a password must require the new password twice (typo guard)."""
    username = "pwtest-" + uuid.uuid4().hex[:8]
    initial = "initial-pass-123"
    changed = "changed-pass-123"

    with TestClient(app) as admin:
        _login(admin)
        created = admin.post(
            "/admin/api/v1/users", json={"username": username, "password": initial}
        )
        assert created.status_code in (200, 201)

    with TestClient(app) as c:
        c.get("/login")
        token = c.cookies.get("lr_csrf")
        assert c.post(
            "/login",
            data={"username": username, "password": initial, "csrf_token": token},
            follow_redirects=False,
        ).status_code == 303

        page = c.get("/profile")
        assert page.status_code == 200
        assert "Confirm new password" in page.text

        csrf = c.cookies.get("lr_csrf")
        # Mismatched confirmation is rejected and the password is left unchanged.
        bad = c.post(
            "/profile/password",
            data={
                "current_password": initial,
                "new_password": changed,
                "confirm_password": changed + "x",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert bad.status_code == 422
        assert "do not match" in bad.text

        # Matching confirmation succeeds.
        ok = c.post(
            "/profile/password",
            data={
                "current_password": initial,
                "new_password": changed,
                "confirm_password": changed,
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303

    # The new password now works and the old one no longer does.
    with TestClient(app) as c2:
        c2.get("/login")
        t = c2.cookies.get("lr_csrf")
        assert c2.post(
            "/login",
            data={"username": username, "password": changed, "csrf_token": t},
            follow_redirects=False,
        ).status_code == 303
    with TestClient(app) as c3:
        c3.get("/login")
        t = c3.cookies.get("lr_csrf")
        assert c3.post(
            "/login",
            data={"username": username, "password": initial, "csrf_token": t},
            follow_redirects=False,
        ).status_code == 401


# --------------------------------------------------------------------------- signup auto-approval (#39)
def test_signup_auto_approve_creates_active_account_immediately():
    """With signup_auto_approve on, a no-code public signup creates an ACTIVE account at once
    (signed in immediately) and no pending request is queued for an admin."""
    username = "auto-" + uuid.uuid4().hex[:8]
    try:
        with TestClient(app) as admin:
            _login(admin)
            saved = admin.post(
                "/settings",
                data={"csrf_token": _csrf(admin), "signup_auto_approve": "true"},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            assert get_settings().signup_auto_approve is True

        with TestClient(app) as c:
            page = c.get("/signup")
            assert page.status_code == 200
            assert "no admin approval needed" in page.text
            assert "Create account" in page.text

            r = c.post(
                "/signup",
                data={"username": username, "password": "passw0rd123",
                      "email": f"{username}@example.com", "csrf_token": _csrf(c)},
                follow_redirects=False,
            )
            assert r.status_code == 303
            assert c.get("/admin/api/v1/me").status_code == 200  # signed in immediately

        with TestClient(app) as admin:
            _login(admin)
            pending = admin.get("/admin/api/v1/users/pending").json()
            assert not any(p["username"] == username for p in pending)
    finally:
        asyncio.run(reset_runtime_settings())


def test_signup_auto_approve_off_by_default_still_needs_approval():
    """Default behaviour is unchanged: the setting defaults off and a no-code signup is reviewed."""
    from llm_router.config import Settings

    assert Settings().signup_auto_approve is False  # class default
    asyncio.run(reset_runtime_settings())  # runtime baseline matches the default
    with TestClient(app) as c:
        page = c.get("/signup")
        assert "reviewed by an admin" in page.text
        assert "no admin approval needed" not in page.text


def test_settings_page_surfaces_signup_auto_approve():
    """The new toggle is editable on the Settings page."""
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings")
        assert page.status_code == 200
        assert "signup_auto_approve" in page.text
