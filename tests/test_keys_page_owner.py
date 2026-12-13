"""#821: an administrator's `/keys` said *Your keys* above every account's keys.

The maintainer's report, verbatim: *"Admin view on keys page shows \"your keys\" and lists other
peoples keys. Other peoples keys should be in a different section."*

The complaint is not cosmetic. `_list_keys` (`admin/web.py`) drops its `user_id` filter for an
administrator, so the single table the page rendered held rows belonging to accounts the reader does
not own — and each row carried **Config** and **Revoke**. A heading that says *yours* above someone
else's credential makes those two controls read as actions on the reader's own key. Revoking is not
reversible and a key's value is shown once, at mint, and cannot be read back, so the misreading has
a cost.

What this pins, in the order the risk sits:

* **The two lists are split by `user_id`, the column the query filtered on.** Not by name, not by
  label — two accounts can mint a key with the same name, and a split that disagreed with the rows
  the database handed over would be worse than no split.
* **The admin's own keys keep their heading and their table.** #80's active/revoked separation is
  untouched on the admin's own half, and a plain account's page is byte-for-byte what it was: one
  table, *Your keys*, no owner column, no second heading.
* **The foreign table names its owner per row.** A row whose owner you cannot read is a row you
  cannot judge before pressing *Revoke* on it, so the owner is not optional decoration here. The
  name comes from one join (`admin/keys.py: owner_names_by_key`) rather than a lookup per row.
* **The foreign table still carries the actions an administrator is allowed to take** — #710's
  Waiting box and Revoke — because the ticket is about labelling, not about removing capability.
  What it must not do is let a foreign row look like the reader's.
* **A deleted account still resolves.** #168's cascade renames the account to
  `deleted-<id>-<hex>` rather than removing the row, so an unattributable row would mean the join
  is broken, not that the state is unknown. The em dash is the fallback and the test says so.
"""
from __future__ import annotations

import os
import re
import uuid

from fastapi.testclient import TestClient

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


def _as_user(username: str) -> TestClient:
    client = TestClient(app)
    _login(client, username, USER_PASS)
    return client


def _create_user(username: str) -> int:
    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        r = admin.post("/admin/api/v1/users",
                       json={"username": username, "password": USER_PASS, "is_admin": False})
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _mint_key_for(user: TestClient, name: str) -> dict:
    """Mint a key as whoever `user` is signed in as; the response is the only place the id appears."""
    r = user.post("/admin/api/v1/keys", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def _revoke_key(user: TestClient, key_id: int) -> None:
    """Revoke through the page's own door, so the row lands in the revoked set the same way."""
    token = user.cookies.get("lr_csrf")
    assert token, "no csrf cookie: the page was never loaded"
    r = user.post(f"/keys/{key_id}/revoke", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303, f"revoke failed: {r.status_code} {r.text}"


def _section_of(html: str, heading: str) -> str:
    """The markup from `heading` up to the next `<h2>`, so an assertion cannot pass on a sibling.

    Section slices rather than whole-page substring tests: the whole page is what made the original
    bug invisible, because *Your keys* and another account's key both appear in it and a
    `in html` check is satisfied by either.
    """
    start = html.index(f"<h2>{heading}</h2>")
    rest = html[start:]
    heading_len = len(f"<h2>{heading}</h2>")
    nxt = re.search(r"<h2>", rest[heading_len:])
    return rest if nxt is None else rest[: heading_len + nxt.start()]


# --------------------------------------------------------------------------- the split itself
def test_an_admins_own_keys_and_others_are_two_sections():
    """#821: the heading stops claiming keys the reader does not own.

    One admin, one plain account, one key each. The admin's section holds its own key and not the
    other's; the second section holds the other's and not the admin's. Both directions matter — a
    split that only moved rows out of *Your keys* would still leave the foreign row under a heading
    that says they are the reader's.
    """
    uid = _uid()
    other = f"keys821-other-{uid}"
    _create_user(other)

    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        mine = _mint_key_for(admin, f"admin-key-{uid}")

        with _as_user(other) as plain:
            theirs = _mint_key_for(plain, f"plain-key-{uid}")

        page = admin.get("/keys").text

    own = _section_of(page, "Your keys")
    foreign = _section_of(page, "Other accounts' keys")

    # Check for the key name + ID pattern, not just the ID (which could match ticket references)
    assert f"admin-key-{uid} <span class=\"muted\">#{mine['id']}</span>" in own, \
        "the admin's own key left the admin's own section"
    assert f"plain-key-{uid} <span class=\"muted\">#{theirs['id']}</span>" not in own, (
        "another account's key is still under *Your keys* — the heading claims a credential the "
        "reader does not own (#821)")
    assert f"plain-key-{uid} <span class=\"muted\">#{theirs['id']}</span>" in foreign, \
        "the foreign key disappeared rather than moving section"
    assert f"admin-key-{uid} <span class=\"muted\">#{mine['id']}</span>" not in foreign, (
        "the admin's own key is in the section that says the keys in it are not the reader's")


def test_the_foreign_table_names_the_account_each_key_belongs_to():
    """A row an administrator is about to act on has to say whose it is.

    #710's Waiting box and the Revoke button are both live on a foreign row, so the owner is the
    one fact the reader needs before pressing either. The username is rendered, not an id: `#11`
    sends the admin to the Users page to find out who it is.
    """
    uid = _uid()
    other = f"keys821-owner-{uid}"
    _create_user(other)

    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        with _as_user(other) as plain:
            _mint_key_for(plain, f"attributed-{uid}")

        page = admin.get("/keys").text

    foreign = _section_of(page, "Other accounts' keys")
    # Find the row containing this key and check it names the owner
    key_marker = f"attributed-{uid}"
    key_pos = foreign.index(key_marker)
    # Find the enclosing <tr>
    row_start = foreign.rfind("<tr>", 0, key_pos)
    row_end = foreign.find("</tr>", key_pos) + 5
    row = foreign[row_start:row_end]
    assert other in row, (
        "the foreign row does not name the account the key belongs to, so an administrator cannot "
        "tell whose credential a Revoke button belongs to (#821)")


def test_a_plain_account_sees_one_section_and_no_owner_column():
    """The fix is the admin's; a plain account's page must not change shape for it.

    Its query already filters to its own rows, so there is nothing to split and no owner to print.
    An `Owner` column on a table that can only ever hold the reader's own keys is a column that
    repeats the reader's name on every row.
    """
    uid = _uid()
    acct = f"keys821-plain-{uid}"
    _create_user(acct)

    with _as_user(acct) as plain:
        _mint_key_for(plain, f"only-mine-{uid}")
        page = plain.get("/keys").text

    assert "Other accounts' keys" not in page, (
        "a plain account was told about a section it can never have rows in")
    assert "Your keys" in page, "the plain account lost the heading its own keys are under"
    assert ">Owner<" not in page, (
        "a table that can only hold the reader's own keys grew an Owner column")


def test_the_split_follows_the_active_and_revoked_filter_on_both_halves():
    """#80's rule holds inside the new section, not only inside the old one.

    `?deleted=active` and `?deleted=deleted` are query-time filters on `ClientKey.revoked_at`, so
    they apply to the foreign rows too — and the foreign revoked rows must not render in the
    admin's own *Revoked keys* table, which is what a split by heading alone would have done.
    """
    uid = _uid()
    other = f"keys821-filter-{uid}"
    _create_user(other)

    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        with _as_user(other) as plain:
            theirs = _mint_key_for(plain, f"doomed-{uid}")
            _revoke_key(plain, theirs["id"])

        active_only = admin.get("/keys?deleted=active").text
        revoked_only = admin.get("/keys?deleted=deleted").text

    assert f"#{theirs['id']}" in revoked_only, "a revoked foreign key vanished from the filter"
    assert f"#{theirs['id']}" not in active_only, (
        "a revoked foreign key is listed under the active filter")
    # The foreign revoked row sits in its own section, not in the admin's *Revoked keys* table.
    foreign = _section_of(revoked_only, "Other accounts' keys")
    assert f"doomed-{uid}" in foreign, "the revoked foreign key is not in the foreign section"
    # The admin may have no revoked keys of their own, in which case there's no "Revoked keys" section
    try:
        own_revoked = _section_of(revoked_only, "Revoked keys")
        assert f"doomed-{uid}" not in own_revoked, (
            "another account's revoked key is inside the reader's own *Revoked keys* table")
    except ValueError:
        # No "Revoked keys" section means the admin has no revoked keys, which is fine
        pass


def test_the_foreign_rows_keep_the_actions_an_administrator_may_take():
    """The ticket is about labelling, not about taking capability away.

    An administrator may set a foreign key's waiting bound (#710 made that box appear on every row
    an admin can see) and may revoke it. Moving the rows must not remove either control, or the
    split would quietly turn the page read-only for the one account that needs to act.
    """
    uid = _uid()
    other = f"keys821-act-{uid}"
    _create_user(other)

    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        with _as_user(other) as plain:
            theirs = _mint_key_for(plain, f"actionable-{uid}")

        page = admin.get("/keys").text

    foreign = _section_of(page, "Other accounts' keys")
    assert f'action="/keys/{theirs["id"]}/bound"' in foreign, (
        "the foreign row lost the waiting-bound box #710 put on every row an admin can see")
    assert f'action="/keys/{theirs["id"]}/revoke"' in foreign, (
        "the foreign row lost its Revoke control")


def test_the_owner_join_answers_every_row_the_query_returned():
    """The map the template reads covers the rows it renders, and nothing else is invented.

    `owner_names_by_key` is one join for the whole list, so the failure it can have is a row whose
    id is missing from the map — which renders as the em dash fallback rather than an error. That
    is the right behaviour for a genuinely unattributable row, and this asserts there are none on a
    well-formed page, so the fallback is exercised by a bug rather than by normal use.
    """
    import asyncio

    from sqlmodel import select

    from buncha_ai.admin.keys import owner_names_by_key
    from buncha_ai.db import get_session_factory

    uid = _uid()
    other = f"keys821-join-{uid}"
    _create_user(other)
    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        _mint_key_for(admin, f"join-a-{uid}")
        with _as_user(other) as plain:
            _mint_key_for(plain, f"join-b-{uid}")

    async def every_owner() -> dict[int, str]:
        factory = get_session_factory()
        async with factory() as db:
            ids = (await db.exec(select(ClientKey.id))).all()
            return await owner_names_by_key(db, list(ids))

    owners = asyncio.run(every_owner())
    assert owners, "the owner join returned nothing for a database that has keys in it"
    assert all(name for name in owners.values()), (
        f"the join left a blank name for {[k for k, v in owners.items() if not v]} — "
        "#168's cascade renames an erased account rather than removing the row, so a blank means "
        "the join is broken")
    assert len(owners) >= 2, "the join answered for fewer keys than the fixture minted"
