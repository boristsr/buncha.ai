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

# ------------------------------------------------------- the same property, over the API door as well
#
# #823 shipped the page half, and the review of it asked the obvious question: why does
# `PATCH /admin/api/v1/keys/{id}` write a key's confinement but not its tier? The honest answer was that
# it *had* been deliberate — `tests/test_key_privacy_edit.py` carried a guard asserting the tier must not
# grow a setter, because #748's ruling named the confinement and nothing else. #823's ruling then made the
# tier editable in place, and the page door opened without anyone revisiting that guard. So the two doors
# disagreed about what an owner may do to their own credential, which is the state these tests close: the
# page and the API take the same tier, from the same owner, under the mint door's same validation.
#
# Where they still differ, they differ on purpose and the difference is in the response rather than the
# permission: the page refuses to touch a revoked key because a green flash would read as a save that
# mattered (#660), and the API answers with the row — `revoked_at` included — so it cannot say anything
# that needs unsaying.


def test_the_api_door_moves_the_tier_on_the_row_and_leaves_the_secret_alone():
    """The ticket's distinction, proved at the second door: attribute edited, value untouched."""
    uid = _uid()
    minted = _mint_key_as_admin(f"api-tier-{uid}", priority="medium")
    key_id = minted["id"]
    hash_before = _row(key_id, "key_hash")

    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"priority": "high"})
        assert r.status_code == 200, r.text
        assert r.json()["priority"] == "high", "the answer does not read back the tier it wrote"

    assert _row(key_id, "priority") == "high"
    assert _row(key_id, "key_hash") == hash_before, (
        "the PATCH rewrote the credential's identity, which is the remint this ruling removed")


def test_the_api_door_takes_effect_on_the_keys_next_call_not_after_the_cache_ages():
    """Same eviction requirement as the page: `KeyPrincipal.priority` is read from the cached row."""
    uid = _uid()
    minted = _mint_key_as_admin(f"api-tier-principal-{uid}", priority="medium")
    key_id, raw = minted["id"], minted["key"]
    assert _principal_priority(raw) == "medium"

    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.patch(f"/admin/api/v1/keys/{key_id}",
                           json={"priority": "low"}).status_code == 200

    assert _principal_priority(raw) == "low", (
        "the row moved but the cached principal did not, so the next call queues where the last one did")


def test_a_plain_account_writes_its_own_tier_and_still_cannot_write_its_own_bound():
    """The owner-only half of the rule, and the field that stayed admin-only beside it.

    Both in one patch, because that is the shape a client will send: `priority` is the owner's and
    `waiting_bound` is not, so the request must be refused for the bound rather than quietly applying the
    tier and reporting the refusal (#342's rule that a client naming a field it may not write hears
    about it).
    """
    uid = _uid()
    username = f"apitier{uid}"[:30]
    _create_user(username)
    minted = _mint_key_as(username, f"api-owner-{uid}", priority="medium")
    key_id = minted["id"]

    with TestClient(app) as user:
        _login(user, username, USER_PASS)
        moved = user.patch(f"/admin/api/v1/keys/{key_id}", json={"priority": "high"})
        assert moved.status_code == 200, moved.text
        refused = user.patch(f"/admin/api/v1/keys/{key_id}",
                             json={"priority": "low", "waiting_bound": 3})
        assert refused.status_code == 403, refused.text

    assert _row(key_id, "priority") == "high", (
        "the refused patch still moved the tier, so a 403 that also wrote half the body is a write")


def test_an_admin_may_not_write_another_accounts_tier_over_the_api():
    """#748's owner-only rule at this door: an admin ranking a stranger's traffic is not their own."""
    uid = _uid()
    username = f"apitierx{uid}"[:30]
    _create_user(username)
    minted = _mint_key_as(username, f"api-foreign-{uid}", priority="medium")
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        refused = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"priority": "high"})
        assert refused.status_code == 403, refused.text
        # The same admin on their own key: the refusal is about ownership, not about the route.
        own = _mint_key_as_admin(f"api-own-{uid}", priority="medium")
        assert admin.patch(f"/admin/api/v1/keys/{own['id']}",
                           json={"priority": "high"}).status_code == 200

    assert _row(key_id, "priority") == "medium", "an administrator moved another account's tier"


def test_the_api_door_applies_the_mint_rules_rather_than_a_second_set():
    """#208's keyless tier and a null tier are both refused, and neither half-writes the row."""
    uid = _uid()
    minted = _mint_key_as_admin(f"api-tier-rules-{uid}", priority="medium")
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        keyless = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"priority": "anonymous"})
        assert keyless.status_code == 422, keyless.text
        assert "keyless" in keyless.text, "the refusal should say why, in the mint door's words"
        nulled = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"priority": None})
        assert nulled.status_code == 422, nulled.text
        assert "no cleared state" in nulled.text
        nonsense = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"priority": "urgent"})
        assert nonsense.status_code == 422, nonsense.text

    assert _row(key_id, "priority") == "medium", "a refused tier reached the row"


def test_a_revoked_key_is_written_by_the_api_and_the_answer_says_what_that_means():
    """The one deliberate difference between the doors, recorded so it does not look like an oversight.

    The page refuses (#660: a flash would read as a save that mattered). This surface cannot flash — it
    returns the row, and the row says `revoked_at`. Refusing here would leave the two doors disagreeing
    about what is *legal*, which is a different and worse disagreement than differing about how to say it.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"api-tier-revoked-{uid}", priority="medium")
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.delete(f"/admin/api/v1/keys/{key_id}").status_code == 204
        answered = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"priority": "high"})
        assert answered.status_code == 200, answered.text
        assert answered.json()["revoked_at"] is not None, (
            "the answer writes the tier without saying the key that carries it authenticates nothing")

    assert _row(key_id, "priority") == "high"
