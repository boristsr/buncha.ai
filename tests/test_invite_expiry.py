"""#240: an invite code is closed by Expire only, and no route claims a closure that did not happen.

Two halves of one lifecycle. The page's Expire used to look up nothing and flash
"Invite code expired." whatever it was handed, so a mistyped code read as a campaign that had been
stopped — bad precisely when an operator is expiring a code they posted somewhere and needs it to stop
admitting accounts. Meanwhile the API had `DELETE /invite-codes/{code}`, a destructive route the UI
never offered, which destroyed the redemption history Expire deliberately preserves and left no API way
to *close* a code at all. Expire is now the single off-switch on both surfaces, with an honest miss on
each (#229's rule, applied to this area).
"""
from __future__ import annotations

import asyncio
import html
import os
import uuid
from datetime import datetime

from fastapi.testclient import TestClient

from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import InviteCode, utcnow

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf")


def _sign_up(username: str, code: str) -> int:
    """One visitor signing up with `code`. Returns the status the page answered."""
    with TestClient(app) as c:
        c.get("/signup")
        r = c.post("/signup", data={"username": username, "password": "passw0rd123",
                                    "email": f"{username}@example.com", "code": code,
                                    "csrf_token": _csrf(c)}, follow_redirects=False)
        return r.status_code


def _row(admin: TestClient, code: str) -> dict:
    return next(r for r in admin.get("/admin/api/v1/invite-codes").json() if r["code"] == code)


def _still_present(code: str) -> bool:
    async def _go() -> bool:
        async with get_session_factory()() as s:
            return await s.get(InviteCode, code) is not None

    return asyncio.run(_go())


def test_expire_over_the_api_closes_a_code_and_keeps_its_history():
    """The REST mirror of the page action: `expires_at` becomes now, so the code stops admitting
    accounts, while `use_count` and the redeemed usernames survive — that trail is the campaign."""
    tag = uuid.uuid4().hex[:8]
    redeemer = f"camp-{tag}"
    with TestClient(app) as admin:
        _login(admin)
        created = admin.post("/admin/api/v1/invite-codes",
                             json={"name": f"leak-{tag}", "max_uses": 5, "expires_in_days": 30})
        assert created.status_code == 201
        code = created.json()["code"]

    assert _sign_up(redeemer, code) == 303

    with TestClient(app) as admin:
        _login(admin)
        assert _row(admin, code)["use_count"] == 1

        expired = admin.post(f"/admin/api/v1/invite-codes/{code}/expire")
        assert expired.status_code == 200, expired.text
        body = expired.json()
        assert body["code"] == code
        assert datetime.fromisoformat(body["expires_at"]) <= utcnow()
        assert body["use_count"] == 1
        assert body["used_by_usernames"] == [redeemer]

        # Listed as an expired row rather than vanished, and the accounts it made are untouched.
        assert _row(admin, code)["use_count"] == 1
        assert _still_present(code)

    assert _sign_up(f"camp-x-{tag}", code) == 422


def test_an_unknown_code_is_not_found_and_nothing_is_claimed():
    """404 with the same detail the old DELETE used: a client asking about a code that is not in the
    table gets a miss, not a response that reads like the code was closed."""
    bogus = f"NO{uuid.uuid4().hex[:6].upper()}"
    with TestClient(app) as admin:
        _login(admin)
        before = len(admin.get("/admin/api/v1/invite-codes").json())
        r = admin.post(f"/admin/api/v1/invite-codes/{bogus}/expire")
        assert r.status_code == 404
        assert r.json()["detail"] == "Invite code not found"
        assert len(admin.get("/admin/api/v1/invite-codes").json()) == before
        assert not _still_present(bogus)


def test_delete_is_gone_so_a_code_cannot_be_unwritten():
    """The destructive route is removed (#240): the schema no longer advertises it, calling it answers
    404, and a code survives the attempt with its history — Expire is the only off-switch."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as admin:
        _login(admin)
        code = admin.post("/admin/api/v1/invite-codes",
                          json={"name": f"keep-{tag}", "max_uses": 3,
                                "expires_in_days": 30}).json()["code"]

        removed = admin.delete(f"/admin/api/v1/invite-codes/{code}")
        assert removed.status_code == 404
        assert _still_present(code), "a code must not be writable out of existence"

        paths = app.openapi()["paths"]
        assert "delete" not in paths.get("/admin/api/v1/invite-codes/{code}", {})
        assert "post" in paths["/admin/api/v1/invite-codes/{code}/expire"]


def test_the_page_refuses_to_confirm_an_expiry_that_never_happened():
    """The bug this ticket was logged for: an unknown code used to flash "Invite code expired." Now an
    error flash and no write, while a real code still closes and still says so."""
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as admin:
        _login(admin)
        code = admin.post("/admin/api/v1/invite-codes",
                          json={"name": f"page-{tag}", "max_uses": 2,
                                "expires_in_days": 30}).json()["code"]

        bogus = admin.post(f"/users/invites/NO{uuid.uuid4().hex[:6].upper()}/expire",
                           data={"csrf_token": _csrf(admin)}, follow_redirects=True)
        assert bogus.status_code == 200
        page = html.unescape(bogus.text)
        assert "Invite code not found." in page
        assert "flash-error" in page
        assert "Invite code expired." not in page

        closed = admin.post(f"/users/invites/{code}/expire",
                            data={"csrf_token": _csrf(admin)}, follow_redirects=True)
        assert closed.status_code == 200
        page = html.unescape(closed.text)
        assert "Invite code expired." in page
        assert code in page          # the row is still listed, badged rather than deleted
        assert ">expired<" in page
