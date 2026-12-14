"""#347: an admin API token minted, listed and revoked from the web panel.

Before this ticket the credential an agent needs to drive `/admin/api/v1` existed only on the REST
side: `docs/admin-api.md` said so out loud ("the web panel has no dedicated token page"), and the
workflow for a normal account was to know the endpoint exists and drive it through Swagger or a curl
cookie jar. The maintainer asked for the UI instead, so the panel is now the primary path and the REST
recipe is the headless fallback.

What this file pins, in the order the page presents it:

* **The shown-once contract** (#123/#247): the value appears in the mint's response and in no later
  listing, because only its SHA-256 hash is stored — re-minting is the only recovery, and the page says
  so rather than leaving the operator hunting for a reveal.
* **#60's expiry, pre-filled with 30 days** and enforced at auth: a blank field is the deliberate
  "no expiry", a value outside 1–3650 refuses with the *same sentence* the JSON body gets, and a row
  past its expiry lists as expired while answering 401.
* **The #292 asymmetry** (#356 documents it for the REST route): a suspended account cannot mint — that
  is a create — but keeps the right to revoke what it already holds.
* **#822's containment**: no surface mints a token as another account — the rule's sentence answers
  both doors for any caller — while an administrator gains see-and-revoke over every account's rows.
  The operator pattern is the replacement shape: the operator account mints its **own** time-boxed
  token here and hands it over out of band.
* **The browser-session path stays usable** (`POST /admin/api/v1/tokens` with the cookie alone), because
  that is what documenting `/docs` rests on; `validate_csrf` guards the SSR forms and `SameSite=Lax` is
  what protects the API path, so the two postures do not leak into each other.

Revoking deletes the row — unlike a client key, which keeps `revoked_at` so request history stays
attributed (#80). There is no token column for a revocation, so this page has no "revoked" section and
the test asserts the row is gone rather than reading as revoked.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.admin.api import TOKEN_MINT_REFUSAL
from buncha_ai.auth.account_state import DISABLED_ACCOUNT_REFUSAL
from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import AdminApiToken, User, utcnow

# Long set (#354): 5.6 s measured — each test pays real argon2 hashing for accounts and sign-ins.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"

_SECRET_RE = re.compile(r'<pre class="cmd">([^<]+)</pre>')
_BEARER = "Bearer "  # the header's *value*; the name is added at each call site


# --------------------------------------------------------------------------- helpers
def _login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS) -> None:
    client.get("/login")
    assert client.post(
        "/login", data={"username": username, "password": password,
                        "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    ).status_code == 303


def _csrf(client: TestClient) -> str:
    """Refresh the double-submit cookie without changing which page the client is on."""
    client.get("/tokens")
    return client.cookies.get("lr_csrf")


def _create_user(username: str, *, is_admin: bool = False) -> int:
    with TestClient(app) as admin:
        _login(admin)
        r = admin.post(
            "/admin/api/v1/users",
            json={"username": username, "password": USER_PASS, "is_admin": is_admin},
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _user_id(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _set_active(user_id: int, active: bool) -> None:
    with TestClient(app) as admin:
        _login(admin)
        r = admin.patch(f"/admin/api/v1/users/{user_id}", json={"is_active": active})
        assert r.status_code == 200, r.text


def _flash(page: str) -> str:
    """The redirect's flash banner, tags stripped.

    `base.html` renders a *second* `.flash.flash-warn` on every page of a suspended account (#292's
    "your account is deactivated, so nothing you own routes"), and that one carries `role="status"`.
    Skipping it is what keeps an assertion about a refusal from being satisfied by the standing banner
    — which is exactly the confusion this page has to avoid, because both say the account is parked.
    """
    for match in re.finditer(r'class="flash flash-(?:error|success|warn)"([^>]*)>(.*?)</div>',
                             page, re.S):
        if 'role="status"' in match.group(1):
            continue
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", match.group(2))).strip()
    return ""


def _secret(page: str) -> str:
    match = _SECRET_RE.search(page)
    assert match, "the mint's response must print the value once, and only there"
    return match.group(1)


def _mint(client: TestClient, name: str, days: str = "30") -> str:
    """Mint through the form and return the value the page printed."""
    r = client.post("/tokens", data={"name": name, "expires_in_days": days,
                                     "csrf_token": _csrf(client)}, follow_redirects=True)
    assert r.status_code == 200, r.text
    return _secret(r.text)


def _row_cells(page: str, name: str) -> list[str]:
    """The cells of one token row, tags stripped and whitespace flattened.

    Anchored on the row's own name cell (`<td>name <span class="muted">#id</span>`) rather than on the
    first occurrence of the name, and cut at the `</tr>` that follows. Scoping to the row, and then to
    its cells, is what makes an assertion mean something here: the page's tooltips use the word "never"
    four times, a name also appears in the mint flash above the tables and in each row's `data-confirm`,
    and "never" is a legitimate answer for two *different* columns — a token that has never been used
    and a token that never expires. Column position is the only thing that tells them apart.
    """
    start = page.index(f"<td>{name} <span")
    row = page[start:page.index("</tr>", start)]
    cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip()
             for cell in row.split("</td>")[:-1]]
    return cells


def _tokens_of(user_id: int) -> list[AdminApiToken]:
    async def _go() -> list[AdminApiToken]:
        async with get_session_factory()() as session:
            return list((await session.exec(
                select(AdminApiToken).where(AdminApiToken.user_id == user_id)
                .order_by(AdminApiToken.id)
            )).all())

    return asyncio.run(_go())


def _token_by_secret(secret: str) -> AdminApiToken:
    async def _go() -> AdminApiToken:
        async with get_session_factory()() as session:
            row = (await session.exec(
                select(AdminApiToken).where(AdminApiToken.token_hash == hash_token(secret))
            )).first()
        assert row is not None and row.id is not None
        return row

    return asyncio.run(_go())


def _expire(token_id: int, hours_ago: int = 2) -> None:
    """Push a token's expiry into the past — #60's enforced state, without waiting for it."""

    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(AdminApiToken, token_id)
            assert row is not None
            row.expires_at = utcnow() - timedelta(hours=hours_ago)
            session.add(row)
            await session.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- the account's own page
def test_an_account_mints_lists_uses_and_revokes_its_own_token():
    """The whole workflow from a browser: mint, see it listed, use it, revoke it, watch it fail."""
    uid = uuid.uuid4().hex[:8]
    username = f"op347-{uid}"
    user_id = _create_user(username)
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        assert "No tokens" in c.get("/tokens").text

        secret = _mint(c, f"agent-{uid}")
        assert secret.startswith("lr-admin-"), secret[:16]

        # The value authenticates, and the use is what stamps `last_used_at` (#60's bookkeeping).
        me = c.get("/admin/api/v1/me", headers={"Authorization": _BEARER + secret})
        assert me.status_code == 200, me.text
        assert me.json()["username"] == username and me.json()["is_admin"] is False

        page = c.get("/tokens").text
        cells = _row_cells(page, f"agent-{uid}")
        assert cells[2] != "never", cells  # the call above stamped `last_used_at`
        assert cells[3] != "never", cells  # and the row carries #60's expiry, not a blank
        assert cells[5] == "active", cells
        assert _SECRET_RE.search(page) is None, "a listing must never print a secret (#123)"

        token = _token_by_secret(secret)
        assert token.user_id == user_id and token.created_by == user_id
        assert token.last_used_at is not None

        r = c.post(f"/tokens/{token.id}/revoke", data={"csrf_token": _csrf(c)},
                   follow_redirects=True)
        assert r.status_code == 200 and "Token revoked" in _flash(r.text)
        assert _tokens_of(user_id) == []  # the row is deleted, not flagged
        assert c.get("/admin/api/v1/me",
                     headers={"Authorization": _BEARER + secret}).status_code == 401


def test_the_value_never_appears_in_a_later_listing():
    """Two mints and one page afterwards: only a mint's own response carries a value; every row is
    metadata. This is the #247 hash-only rule asserted where a reader could otherwise be shown a
    second chance to copy a secret."""
    uid = uuid.uuid4().hex[:8]
    username = f"op347b-{uid}"
    _create_user(username)
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        first = _mint(c, f"first-{uid}")
        second = _mint(c, f"second-{uid}")
        assert first != second
        page = c.get("/tokens").text
        assert first not in page and second not in page
        assert f"first-{uid}" in page and f"second-{uid}" in page


def test_the_default_expiry_is_thirty_days_and_blank_means_none():
    """#347 pre-fills 30 days, because an agent credential that outlives the agent is the common
    accident; clearing the box is the deliberate way to ask for one you retire yourself (#60)."""
    uid = uuid.uuid4().hex[:8]
    username = f"op347c-{uid}"
    user_id = _create_user(username)
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        prefilled = re.search(r'name="expires_in_days"[^>]*value="(\d+)"', c.get("/tokens").text)
        assert prefilled and prefilled.group(1) == "30", "the form must arrive time-boxed"

        _mint(c, f"timed-{uid}")  # the form's own default
        _mint(c, f"open-{uid}", days="")
        rows = {r.name: r for r in _tokens_of(user_id)}
        timed = rows[f"timed-{uid}"]
        assert timed.expires_at is not None
        remaining = (timed.expires_at - utcnow()).days
        assert 29 <= remaining <= 30, timed.expires_at
        assert rows[f"open-{uid}"].expires_at is None

        listed = c.get("/tokens").text
        timed_cells = _row_cells(listed, f"timed-{uid}")
        open_cells = _row_cells(listed, f"open-{uid}")
        assert timed_cells[2] == "never", timed_cells  # never used — a different "never"
        assert timed_cells[3] != "never", timed_cells  # the 30-day box is shown as a date
        assert open_cells[3] == "never", open_cells  # no expiry says so, rather than an em dash


def test_a_value_outside_the_range_refuses_with_the_rest_sentence():
    """One field, two doors, one wording: the form's refusal quotes pydantic's own sentence, read from
    the REST answer rather than retyped (#60's 1–3650), and a refusal writes no row."""
    uid = uuid.uuid4().hex[:8]
    username = f"op347d-{uid}"
    user_id = _create_user(username)
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        rest = c.post("/admin/api/v1/tokens", json={"name": "x", "expires_in_days": 0})
        assert rest.status_code == 422
        too_small = rest.json()["detail"][0]["msg"]

        for bad, expect in (("0", too_small),
                            ("3651", "Input should be less than or equal to 3650"),
                            ("not-a-number", "Input should be a valid integer")):
            page = c.post("/tokens", data={"name": f"no-{uid}", "expires_in_days": bad,
                                           "csrf_token": _csrf(c)},
                          follow_redirects=True).text
            assert f"expires_in_days: {expect}" in _flash(page), (bad, _flash(page))
        assert _tokens_of(user_id) == []


def test_a_suspended_account_can_revoke_but_not_mint():
    """#292's asymmetry on the panel, as #356 documents it for the REST route: a parked account keeps
    the recourse it needs to cut a credential and loses the act that would produce a new one."""
    uid = uuid.uuid4().hex[:8]
    username = f"op347e-{uid}"
    user_id = _create_user(username)
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        secret = _mint(c, f"live-{uid}")
        token_id = _token_by_secret(secret).id
        _set_active(user_id, False)  # the session survives a suspension (#292)

        refused = c.post("/tokens", data={"name": f"new-{uid}", "expires_in_days": "30",
                                          "csrf_token": _csrf(c)}, follow_redirects=True).text
        assert DISABLED_ACCOUNT_REFUSAL in _flash(refused)
        assert len(_tokens_of(user_id)) == 1

        cut = c.post(f"/tokens/{token_id}/revoke", data={"csrf_token": _csrf(c)},
                     follow_redirects=True).text
        assert "Token revoked" in _flash(cut), _flash(cut)
        assert _tokens_of(user_id) == []


def test_an_expired_token_lists_as_expired_and_authenticates_nothing():
    """#60's expiry is enforced at auth, so a stale credential an agent is still sending has to read as
    expired here rather than look live and answer 401 somewhere else. Revoking clears the row."""
    uid = uuid.uuid4().hex[:8]
    username = f"op347f-{uid}"
    user_id = _create_user(username)
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        secret = _mint(c, f"stale-{uid}", days="1")
        token_id = _token_by_secret(secret).id
        _expire(token_id)

        page = c.get("/tokens").text
        assert "Expired tokens" in page
        assert "Your tokens" in page  # the live table is a separate section, not a mixed one (#80)
        assert _row_cells(page, f"stale-{uid}")[5] == "expired"
        assert c.get("/admin/api/v1/me",
                     headers={"Authorization": _BEARER + secret}).status_code == 401

        c.post(f"/tokens/{token_id}/revoke", data={"csrf_token": _csrf(c)}, follow_redirects=True)
        assert _tokens_of(user_id) == []


# --------------------------------------------------------------------------- minting for somebody else
def test_a_normal_account_cannot_mint_for_another_one():
    """Both doors refuse, and #822 makes the rule one sentence on either side: the REST body answers
    the containment sentence for *any* caller — a non-admin was never able to do it and an admin never
    may — while the form door still bounces a non-admin by role before it could reach a mint. Neither
    leaves a credential behind."""
    uid = uuid.uuid4().hex[:8]
    caller, target = f"op347g-{uid}", f"op347h-{uid}"
    target_id = _create_user(target)
    _create_user(caller)
    with TestClient(app) as c:
        _login(c, caller, USER_PASS)
        refused = c.post(f"/users/{target_id}/mint-token",
                         data={"name": "taken", "expires_in_days": "30", "csrf_token": _csrf(c)},
                         follow_redirects=True).text
        assert "Admin access required" in _flash(refused)
        assert _tokens_of(target_id) == []
        rest = c.post("/admin/api/v1/tokens",
                      json={"name": "taken", "user_id": target_id})
        assert rest.status_code == 403 and rest.json()["detail"] == TOKEN_MINT_REFUSAL


def test_an_admin_cannot_mint_for_another_account_on_either_door():
    """#822's containment, the ruling's own words: an admin never holds a credential that speaks as
    another account. Both doors answer the rule's sentence, no row is left for the target, and the
    Users page's mint card is gone with the act — a form that cannot succeed must not be offered."""
    uid = uuid.uuid4().hex[:8]
    operator = f"op347i-{uid}"
    operator_id = _create_user(operator)
    with TestClient(app) as admin:
        _login(admin)
        rest = admin.post("/admin/api/v1/tokens",
                          json={"name": f"gpu-agent-{uid}", "user_id": operator_id,
                                "expires_in_days": 30})
        assert rest.status_code == 403 and rest.json()["detail"] == TOKEN_MINT_REFUSAL

        page = admin.post(f"/users/{operator_id}/mint-token",
                          data={"name": f"gpu-agent-{uid}", "expires_in_days": "30",
                                "csrf_token": _csrf(admin)}, follow_redirects=True).text
        assert TOKEN_MINT_REFUSAL in _flash(page)
        assert _tokens_of(operator_id) == []
        assert f'action="/users/{operator_id}/mint-token"' not in admin.get("/users").text

        # A `user_id` that is the caller's own is the rule's only exception — it is the ordinary
        # mint, so it still answers 201 rather than refusing the caller's own identity.
        own = admin.post("/admin/api/v1/tokens",
                         json={"name": f"own-{uid}", "user_id": _user_id(ADMIN_USER)})
        assert own.status_code == 201, own.text


def test_the_operator_pattern_is_minting_your_own():
    """#822's replacement shape, end to end: the operator account signs in, mints its own time-boxed
    token and hands it over out of band. It authenticates as the operator with operator rights, and
    the admin's list shows the row under the operator's name — containment, not proxy."""
    uid = uuid.uuid4().hex[:8]
    operator = f"op347q-{uid}"
    operator_id = _create_user(operator)
    with TestClient(app) as op:
        _login(op, operator, USER_PASS)
        secret = _mint(op, f"gpu-agent-{uid}")
        me = op.get("/admin/api/v1/me", headers={"Authorization": _BEARER + secret})
        assert me.status_code == 200 and me.json()["username"] == operator
        assert me.json()["is_admin"] is False

    token = _token_by_secret(secret)
    assert token.user_id == operator_id and token.created_by == operator_id

    with TestClient(app) as admin:
        _login(admin)
        rows = admin.get("/admin/api/v1/tokens").json()
        row = next(t for t in rows if t["id"] == token.id)
        assert row["owner_username"] == operator and row["owner_id"] == operator_id
        page = admin.get("/tokens").text
        assert f"gpu-agent-{uid}" in page
        # The Owner column (#822's visibility half) names the account the credential speaks as.
        assert _row_cells(page, f"gpu-agent-{uid}")[1] == operator


def test_only_an_admin_sees_the_whole_list():
    """#822's visibility half against #206's filter, kept for everyone else: the admin's list is
    every account's rows with their owners named; an ordinary account's list — page and REST alike —
    stays its own."""
    uid = uuid.uuid4().hex[:8]
    first, second = f"op347r-{uid}", f"op347s-{uid}"
    _create_user(first)
    _create_user(second)
    with TestClient(app) as c:
        _login(c, first, USER_PASS)
        first_secret = _mint(c, f"tok-{uid}-a")
    with TestClient(app) as c:
        _login(c, second, USER_PASS)
        second_secret = _mint(c, f"tok-{uid}-b")
    first_token_id = _token_by_secret(first_secret).id
    second_token_id = _token_by_secret(second_secret).id

    with TestClient(app) as admin:
        _login(admin)
        rows = {t["id"]: t for t in admin.get("/admin/api/v1/tokens").json()}
        assert rows[first_token_id]["owner_username"] == first
        assert rows[second_token_id]["owner_username"] == second
        page = admin.get("/tokens").text
        assert f"tok-{uid}-a" in page and f"tok-{uid}-b" in page

    with TestClient(app) as c:
        _login(c, first, USER_PASS)
        own = {t["id"] for t in c.get("/admin/api/v1/tokens").json()}
        assert own == {first_token_id}, "an ordinary account's list grew somebody else's row"
        page = c.get("/tokens").text
        assert f"tok-{uid}-a" in page and f"tok-{uid}-b" not in page


def test_the_refusal_is_not_state_aware():
    """#822's rule covers the two state sentences this door used to answer (#292's parked target,
    #60's 404-for-deleted) with one sentence, because no target is reached at all: a deactivated or
    deleted account does not earn a different refusal — every other-account mint gets the rule's."""
    uid = uuid.uuid4().hex[:8]
    parked, gone = f"op347k-{uid}", f"op347p-{uid}"
    parked_id = _create_user(parked)
    gone_id = _create_user(gone)
    _set_active(parked_id, False)
    with TestClient(app) as admin:
        _login(admin)
        assert admin.delete(f"/admin/api/v1/users/{gone_id}").status_code == 204

        for target_id in (parked_id, gone_id):
            rest = admin.post("/admin/api/v1/tokens",
                              json={"name": "x", "user_id": target_id})
            assert rest.status_code == 403 and rest.json()["detail"] == TOKEN_MINT_REFUSAL
            page = admin.post(f"/users/{target_id}/mint-token",
                              data={"name": "x", "expires_in_days": "30",
                                    "csrf_token": _csrf(admin)}, follow_redirects=True).text
            flash = _flash(page)
            assert TOKEN_MINT_REFUSAL in flash, flash
            assert "deactivated" not in flash and "not found" not in flash.lower()
        assert _tokens_of(parked_id) == [] and _tokens_of(gone_id) == []


def test_a_normal_account_cannot_revoke_another_accounts_token():
    """Owner-or-admin, in REST's shape: somebody else's row answers the not-found sentence and
    survives the attempt."""
    uid = uuid.uuid4().hex[:8]
    owner, nosy = f"op347l-{uid}", f"op347m-{uid}"
    owner_id = _create_user(owner)
    _create_user(nosy)
    with TestClient(app) as o:
        _login(o, owner, USER_PASS)
        secret = _mint(o, f"owned-{uid}")
        token_id = _token_by_secret(secret).id
    with TestClient(app) as c:
        _login(c, nosy, USER_PASS)
        page = c.post(f"/tokens/{token_id}/revoke", data={"csrf_token": _csrf(c)},
                      follow_redirects=True).text
        assert "Token not found" in _flash(page)
        assert len(_tokens_of(owner_id)) == 1


def test_an_admin_can_revoke_another_accounts_token():
    """The administrative half of owner-or-admin, mirroring `DELETE /tokens/{id}` (#356: revoking is
    never gated on account state, and here it is not gated on ownership either)."""
    uid = uuid.uuid4().hex[:8]
    owner = f"op347n-{uid}"
    owner_id = _create_user(owner)
    with TestClient(app) as o:
        _login(o, owner, USER_PASS)
        secret = _mint(o, f"retire-{uid}")
        token_id = _token_by_secret(secret).id
    with TestClient(app) as admin:
        _login(admin)
        page = admin.post(f"/tokens/{token_id}/revoke", data={"csrf_token": _csrf(admin)},
                          follow_redirects=True).text
        assert "Token revoked" in _flash(page)
        assert _tokens_of(owner_id) == []


def test_an_admin_can_revoke_another_accounts_token_over_rest():
    """The same containment lever over REST: `DELETE /tokens/{id}` reaches another account's row and
    the row is gone, so a leaked credential under any account can be stopped from a script."""
    uid = uuid.uuid4().hex[:8]
    owner = f"op347t-{uid}"
    owner_id = _create_user(owner)
    with TestClient(app) as o:
        _login(o, owner, USER_PASS)
        secret = _mint(o, f"leaked-{uid}")
        token_id = _token_by_secret(secret).id
    with TestClient(app) as admin:
        _login(admin)
        assert admin.delete(f"/admin/api/v1/tokens/{token_id}").status_code == 204
        assert _tokens_of(owner_id) == []
    with TestClient(app) as c:
        assert c.get("/admin/api/v1/me",
                     headers={"Authorization": _BEARER + secret}).status_code == 401


def test_retired_follows_the_owner_in_an_admin_list():
    """#288's stamp is the owner's, and #822's admin list must not tell a different story from the
    owner's own: when the owner's password change retires a token, the row reads retired on the
    admin's page too — the list and the 401 agree for whichever reader is holding it."""
    uid = uuid.uuid4().hex[:8]
    owner = f"op347u-{uid}"
    owner_id = _create_user(owner)
    with TestClient(app) as o:
        _login(o, owner, USER_PASS)
        secret = _mint(o, f"before-{uid}")

    with TestClient(app) as admin:
        _login(admin)
        changed = admin.patch(f"/admin/api/v1/users/{owner_id}",
                              json={"password": "newpassw0rd123",
                                    "require_reauthentication": True})
        assert changed.status_code == 200 and changed.json()["tokens_invalidated"] == 1
        # Admin's list: Owner column first, status reads retired from the owner's stamp.
        cells = _row_cells(admin.get("/tokens").text, f"before-{uid}")
        assert cells[1] == owner and cells[6] == "retired", cells
        assert admin.get("/admin/api/v1/me",
                         headers={"Authorization": _BEARER + secret}).status_code == 401

    with TestClient(app) as o:
        _login(o, owner, "newpassw0rd123")
        cells = _row_cells(o.get("/tokens").text, f"before-{uid}")
        assert cells[5] == "retired", cells  # the owner's own list says the same thing


# --------------------------------------------------------------------------- what the panel points at
def test_the_page_is_reachable_and_named_where_credentials_are_already_mentioned():
    """#347's findability half: the nav, plus the two pages a reader is already standing on when they
    ask for "an API key for my agent" — which is the confusion the ticket exists to end."""
    with TestClient(app) as c:
        _login(c)
        assert 'href="/tokens"' in c.get("/").text
        keys = c.get("/keys").text
        assert 'href="/tokens"' in keys and "/admin/api/v1" in keys
        assert 'href="/tokens"' in c.get("/profile").text


def test_a_session_cookie_mints_without_a_bearer_header():
    """Documenting Swagger rests on this: the browser's session cookie alone is enough for the mint
    route, and the CSRF guard that protects SSR forms does not pretend to cover this path (#247's
    split — `SameSite=Lax` is what protects the API)."""
    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/tokens", json={"name": "via-cookie", "expires_in_days": 7})
        assert r.status_code == 201, r.text
        assert r.json()["token"].startswith("lr-admin-")
        assert r.json()["created_by_username"] == ADMIN_USER


def test_a_retired_token_says_where_to_mint_the_replacement():
    """#288's 401 already named the REST route — right for a script, useless for a human reading it in
    a browser — so the sentence now names the page as well."""
    uid = uuid.uuid4().hex[:8]
    username = f"op347o-{uid}"
    _create_user(username)
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        secret = _mint(c, f"retire-{uid}")
        c.get("/profile")
        c.post("/profile/password",
               data={"current_password": USER_PASS, "new_password": "newpassw0rd123",
                     "confirm_password": "newpassw0rd123", "require_reauthentication": "on",
                     "csrf_token": c.cookies.get("lr_csrf")}, follow_redirects=False)
        refused = c.get("/admin/api/v1/me", headers={"Authorization": _BEARER + secret})
        assert refused.status_code == 401
        assert "Tokens page" in refused.json()["detail"]


def test_a_retired_token_reads_retired_on_the_page_not_active():
    """#288's other half, on the panel: an administrator's `require_reauthentication` stops an
    operator's tokens, and the operator's own list must say so.

    Without this the row reads **active** while every call with that value answers 401 — a list and a
    call disagreeing about the same credential, which is the part of #288 an operator has to act on
    (mint the replacement, hand it out over their own channel). The flag is the same comparison
    `auth/deps.py` makes, off the same stamp.
    """
    uid = uuid.uuid4().hex[:8]
    username = f"op347p-{uid}"
    user_id = _create_user(username)
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        secret = _mint(c, f"before-{uid}")

    with TestClient(app) as admin:
        _login(admin)
        changed = admin.patch(f"/admin/api/v1/users/{user_id}",
                              json={"password": "newpassw0rd123",
                                    "require_reauthentication": True})
        assert changed.status_code == 200, changed.text
        assert changed.json()["tokens_invalidated"] == 1

    with TestClient(app) as c:
        _login(c, username, "newpassw0rd123")  # the old session is gone too (#276's stamp)
        cells = _row_cells(c.get("/tokens").text, f"before-{uid}")
        assert cells[5] == "retired", cells
        assert cells[3] != "never", cells  # its expiry still shows: retirement is not an expiry
        assert c.get("/admin/api/v1/me",
                     headers={"Authorization": _BEARER + secret}).status_code == 401
        # Minting the replacement is the fix, and the new value authenticates.
        fresh = _mint(c, f"after-{uid}")
        assert c.get("/admin/api/v1/me",
                     headers={"Authorization": _BEARER + fresh}).status_code == 200
