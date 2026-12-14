"""#823: the owner edits their own key's queue priority in place, without reminting.

The ask, verbatim: *"Keys and tokens should be editable by the owner, to change priority, and
'private' setting on the keys. To avoid having to remint and carry secrets around."* The ruling
(2026-12-14, comment 24435) re-screened the ticket and removed the `decision` label: the ask is
already clean — the key's **attributes** become editable in place, its **secret value** stays
un-editable and un-re-readable per #675's rule. The private half shipped with #748/#832; this is
the priority half, built as described: the owner sets their own key's tier, an administrator may
not change another account's key (#748's revised owner-only rule, the axis the sibling answer on
#748 settled), and the edit produces no new secret.

The token half of the ask names a setting tokens do not have: `AdminApiToken` authenticates admin
API calls and carries no queue priority — priority is `ClientKey`'s. There is nothing to edit on a
token row; who can see and revoke another account's token is #822's scope, not this ticket's.

The shape mirrors #832's privacy edit exactly, because that is the pattern this repo settled on for
editable key properties: an owner-only inline form per row, the server applying the mint-time rule
rather than trusting the form, the cached principal evicted so the next call sees the change
(#342's 60 s TTL would otherwise read as a save that did not happen), and a read-back that names
what moved rather than a quiet success (#660's rule).
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient

from buncha_ai.auth.keys import authenticate_client_key
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"


def _uid() -> str:
    return uuid.uuid4().hex[:8]


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {username}: {r.status_code}"


def _login_admin(client: TestClient) -> None:
    _login(client, ADMIN_USER, ADMIN_PASS)


def _create_user(username: str) -> int:
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post("/admin/api/v1/users",
                       json={"username": username, "password": USER_PASS, "is_admin": False})
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _mint_key_as_admin(name: str, **body) -> dict:
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post("/admin/api/v1/keys", json={"name": name, **body})
        assert r.status_code == 201, r.text
        return r.json()


def _mint_key_as(username: str, name: str, **body) -> dict:
    with TestClient(app) as user:
        _login(user, username, USER_PASS)
        r = user.post("/admin/api/v1/keys", json={"name": name, **body})
        assert r.status_code == 201, r.text
        return r.json()


def _landed_page(client: TestClient, response) -> str:
    assert response.status_code == 303, (response.status_code, response.text)
    return client.get(response.headers["location"]).text


def _row(key_id: int, column: str):
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(ClientKey, key_id)
            assert row is not None, "the key row vanished"
            return getattr(row, column)

    return asyncio.run(_go())


def _principal_priority(raw: str):
    """What a client's *next* call would see: the tier on the cached principal."""
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            principal = await authenticate_client_key(raw, session)
            assert principal is not None, "the minted key does not authenticate"
            return principal.priority

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the route changes the row
def test_the_owner_changes_the_priority_in_place_and_the_secret_does_not_move():
    """The ticket's core distinction: the attribute is edited, the value is untouched.

    Minting a replacement would produce a new `sk-lr-…` every client must carry — the cost the
    maintainer asked to remove. So the edit writes the tier on the existing row and the key hash
    (the secret's only trace) is byte-identical before and after.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"prio-{uid}", priority="medium")
    key_id = minted["id"]
    hash_before = _row(key_id, "key_hash")

    with TestClient(app) as admin:
        _login_admin(admin)
        csrf = admin.cookies.get("lr_csrf")
        r = admin.post(f"/keys/{key_id}/priority",
                       data={"priority": "high", "csrf_token": csrf},
                       follow_redirects=False)
        landed = _landed_page(admin, r)

    assert _row(key_id, "priority") == "high"
    assert _row(key_id, "key_hash") == hash_before, (
        "the priority edit produced a new secret, which is the remint cost the ticket removes")
    assert "high" in landed and "raised" in landed, (
        "the read-back does not name the new tier and the direction it moved, so the save reads "
        "like any other save (#660's rule)")


def test_the_cached_principal_sees_the_new_tier_on_the_next_call():
    """#342's rule: the route that changes the tier evicts the cached principal.

    `KeyPrincipal.priority` is cached for 60 s, and the auth module's own comment says so is why
    the route that changes it flushes the cache. Without the eviction the change would look like
    it had not worked for a minute after the save.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"prio-cache-{uid}", priority="low")
    key_id, raw = minted["id"], minted["key"]
    assert _principal_priority(raw).value == "low"

    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post(f"/keys/{key_id}/priority",
                       data={"priority": "high", "csrf_token": admin.cookies.get("lr_csrf")},
                       follow_redirects=False)
        assert r.status_code == 303

    assert _principal_priority(raw).value == "high", (
        "the next call still sees the old tier: the cached principal was not evicted (#342)")


def test_lowering_is_writable_and_read_back_as_a_lowering():
    uid = _uid()
    minted = _mint_key_as_admin(f"prio-lower-{uid}", priority="high")
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post(f"/keys/{key_id}/priority",
                       data={"priority": "low", "csrf_token": admin.cookies.get("lr_csrf")},
                       follow_redirects=False)
        landed = _landed_page(admin, r)

    assert _row(key_id, "priority") == "low"
    assert "lowered" in landed, "the read-back does not name the direction the key moved"


def test_a_no_change_is_said_rather_than_flashed_as_a_save():
    uid = _uid()
    minted = _mint_key_as_admin(f"prio-same-{uid}", priority="medium")
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post(f"/keys/{key_id}/priority",
                       data={"priority": "medium", "csrf_token": admin.cookies.get("lr_csrf")},
                       follow_redirects=False)
        landed = _landed_page(admin, r)

    assert _row(key_id, "priority") == "medium"
    assert "already" in landed, (
        "a save that changed nothing reads like a save that did, so the operator cannot tell "
        "whether the row moved")


def test_the_server_applies_the_mint_time_rule_rather_than_trusting_the_form():
    """The select offers three values; a crafted post can name a fourth or the keyless tier.

    Same rule as the mint door (#292-era validation, #208): three mintable priorities, and
    `anonymous` is the keyless tier no write path can mint.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"prio-bad-{uid}", priority="medium")
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post(f"/keys/{key_id}/priority",
                       data={"priority": "critical", "csrf_token": admin.cookies.get("lr_csrf")},
                       follow_redirects=False)
        landed = _landed_page(admin, r)
        assert "high, medium or low" in landed
        assert _row(key_id, "priority") == "medium"

        r = admin.post(f"/keys/{key_id}/priority",
                       data={"priority": "anonymous", "csrf_token": admin.cookies.get("lr_csrf")},
                       follow_redirects=False)
        landed = _landed_page(admin, r)
        assert "keyless" in landed, "the keyless tier is offered as a writable priority"
        assert _row(key_id, "priority") == "medium"


def test_a_revoked_key_refuses_rather_than_flashing_a_save():
    uid = _uid()
    minted = _mint_key_as_admin(f"prio-revoked-{uid}", priority="medium")
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post(f"/keys/{key_id}/revoke",
                       data={"csrf_token": admin.cookies.get("lr_csrf")}, follow_redirects=False)
        assert r.status_code == 303
        r = admin.post(f"/keys/{key_id}/priority",
                       data={"priority": "high", "csrf_token": admin.cookies.get("lr_csrf")},
                       follow_redirects=False)
        landed = _landed_page(admin, r)

    assert _row(key_id, "priority") == "medium", "a revoked key's tier moved anyway"
    assert "revoked" in landed, (
        "a revoked key answers as if the edit landed, and #660's rule is that a quiet success "
        "reads to the operator as a save that happened")


# --------------------------------------------------------------------------- the owner-only axis
def test_an_administrator_cannot_change_another_accounts_key():
    """#748's revised owner-only rule is the axis for editable key properties.

    The privacy edit shipped owner-only because a confinement edited by anyone but its owner is
    edited by someone the setting does not bind; priority's analogue is the queue: a tier changed
    by someone other than the account it ranks is a tier nobody agreed to. The admin sees the
    foreign row (#821's table) and may revoke it, but the tier is the owner's to set.
    """
    uid = _uid()
    username = f"prioowner{uid}"
    _create_user(username)
    minted = _mint_key_as(username, f"prio-foreign-{uid}", priority="medium")
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post(f"/keys/{key_id}/priority",
                       data={"priority": "high", "csrf_token": admin.cookies.get("lr_csrf")},
                       follow_redirects=False)
        landed = _landed_page(admin, r)

    assert _row(key_id, "priority") == "medium", "an administrator moved another account's tier"
    assert "owner" in landed, "the refusal does not name whose key it is to change"


# --------------------------------------------------------------------------- the page
def test_the_page_offers_the_priority_box_on_the_own_rows_and_state_only_elsewhere():
    uid = _uid()
    username = f"prioview{uid}"
    _create_user(username)
    own = _mint_key_as(username, f"prio-page-{uid}", priority="medium")

    with TestClient(app) as user:
        _login(user, username, USER_PASS)
        page = user.get("/keys").text

    assert f'action="/keys/{own["id"]}/priority"' in page, (
        "the owner's view of the row offers no way to change its tier without reminting")
    form = page.split(f'/keys/{own["id"]}/priority', 1)[1][:900]
    for tier in ("high", "medium", "low"):
        assert f'value="{tier}"' in form, f"the tier select does not offer {tier}"
    assert 'id="key-priority-' + str(own["id"]) + '"' in page
    assert "medium" in page.split(f'id="key-priority-{own["id"]}"', 1)[1][:400], (
        "the select does not render the row's current tier selected")

    # The admin's view of the same row carries the box too — it is the owner's row only when the
    # admin *is* the owner; here the admin is not, so the foreign table shows state and no control.
    with TestClient(app) as admin:
        _login_admin(admin)
        page = admin.get("/keys").text
    assert f'>{own["name"]}' in page or own["name"] in page, "the admin no longer sees the row"
    foreign_form = page.split(f'/keys/{own["id"]}/priority', 1)
    assert len(foreign_form) == 1, (
        "the foreign table carries the owner's control, so an administrator edits a tier that "
        "ranks somebody else's requests")