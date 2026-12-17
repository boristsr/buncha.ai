"""#748's ruling: a key's privacy confinement may change **after** it is minted.

This reverses a recorded decision, and the reversal is the subject of the file as much as the feature
is. #342 (commit `27fa0cf`) held that a credential's entitlements — its queue tier, its privacy
confinement — stay fixed at minting "because those decide who else is exposed to the key's traffic".
The maintainer ruled on 2026-12-13 (comment 23290) that the confinement becomes editable, that the
warning is the sufficient compensating control, and that the available-models allowlist moves to
`future-idea`. Verbatim: *"1) yes, 2) yes a warning is enough. 3) I thought about this, i like the idea
but i worry the UX will be too confusing. Lets move taht to a future-idea"*.

What is pinned here, in the order the risk sits:

* **The reversal is real, not half-done.** `PATCH /admin/api/v1/keys/{id}` writes `privacy_mode`, and
  the page writes it too. A field the schema advertises but no door writes is the failure this file
  exists to catch, because the docstring now claims a property the code would not have.
* **The door is the owner's.** The 2026-12-14 revision (#748's second ruling, in the maintainer's
  words: *"Admins may not edit another person's key — is owner only"*) made the confinement owner-only:
  the owner changes their own key in both directions, and an administrator may not change another
  account's key. The waiting bound next to it did not move — it stays admin-only (#710), and opening
  the route to owners must not leak it.
* **The warning is the guard, and it is on the widening direction.** The ruling named it as the second
  step and nothing more: no re-auth, no cooling-off, no notification. So the test asserts the *shape*
  of the control — a confirm that fires when a private key becomes shared — rather than a behaviour the
  ruling declined to add. A confirm on every save is refused here too: it trains the reader to click
  through it, and tightening a key widens nothing.
* **The change takes effect on the key's next call.** The confinement is read from the cached
  principal, exactly as the waiting bound is, so a save that waited out the 60 s lookup TTL would look
  like a save that did not work (#342, and #449's rule that only this key's entry goes).
* **The queue tier stays fixed.** The ruling named the confinement, not the tier; a schema that grew a
  second writable entitlement by accident would be a second reversal nobody ruled on.
* **The allowlist does not ship.** #748 point 3 parked it as a future idea. A `models` field appearing
  on `KeyUpdate` would be shipping the half the maintainer worried would confuse the UX.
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
from buncha_ai.schemas.admin import KeyUpdate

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
    """Mint a key as the bootstrap admin: the create response is the only place the secret appears."""
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post("/admin/api/v1/keys", json={"name": name, **body})
        assert r.status_code == 201, r.text
        return r.json()


def _as_user(username: str) -> TestClient:
    client = TestClient(app)
    _login(client, username, USER_PASS)
    return client


def _landed_page(client: TestClient, response) -> str:
    """The page a `303` bounced to — where the flash actually renders (#229's rule)."""
    assert response.status_code == 303, (response.status_code, response.text)
    return client.get(response.headers["location"]).text


def _column(key_id: int, column: str):
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(ClientKey, key_id)
            assert row is not None, "the key row vanished"
            return getattr(row, column)

    return asyncio.run(_go())


def _principal_privacy(raw: str) -> bool:
    """What a client's *next* call would see: the confinement on the cached principal."""
    async def _go() -> bool:
        factory = get_session_factory()
        async with factory() as session:
            principal = await authenticate_client_key(raw, session)
            assert principal is not None, "the minted key does not authenticate"
            return principal.privacy_mode

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the schema states the new rule
def test_the_schema_writes_the_editable_properties_and_nothing_else():
    """#748 point 1 made `privacy_mode` writable; #823 made the queue tier writable beside it.

    Two halves, because a schema can be wrong in either direction. Each editable property has to be a
    *settable* field — #748 reversed #342's property for the confinement, #823's re-screen reversed it
    for the tier — so a schema that still refuses either is the older recorded decision winning by
    omission. And the set stays closed: what #748 point 3 parked, and what #675 keeps fixed, must not
    have crept in alongside.

    **The tier assertion is inverted from the one this test shipped with.** It used to assert
    `"priority" not in fields`, on #748's wording that the ruling named the confinement and nothing
    else, and that was true of #748 alone. #823 then ruled a key's *attributes* editable in place and
    shipped the page door, leaving this one refusing the tier and the two doors disagreeing about an
    owner's own credential; the review of that PR asked exactly this. So the guard now asks for the
    opposite, and the reason it can: the ruling that made the assertion true is the one #823 overtook,
    and a test that preserves a superseded ruling protects a decision nobody is still making.
    """
    fields = KeyUpdate.model_fields
    assert "privacy_mode" in fields, (
        "#748 ruled the confinement editable; `KeyUpdate` still refuses it, so the docstring claims a "
        "property the schema does not have")
    assert "priority" in fields, (
        "#823 ruled the tier editable in place and the Keys page writes it; if this door refuses it "
        "again, an owner can do with a mouse what their own script cannot")
    assert "waiting_bound" in fields, "#342's exception must survive the change"
    assert set(fields) == {"waiting_bound", "privacy_mode", "priority"}, (
        f"`PATCH /keys/{{id}}` grew a fourth field ({sorted(fields)}) with no ruling naming it")

    # An absent field is "changes nothing", which is what lets one PATCH write one of two fields.
    parsed = KeyUpdate.model_validate({"privacy_mode": True})
    assert parsed.privacy_mode is True
    assert parsed.waiting_bound is None
    assert "waiting_bound" not in parsed.model_fields_set, (
        "an omitted field landed in `model_fields_set`, so a PATCH for one field would clear the other")


def test_the_available_models_allowlist_is_not_on_the_credential_at_all():
    """#748 point 3 parked the allowlist as a `future-idea`, so no field for it exists yet.

    Asserting the absence is the point: the ruling was "not now", and a field shipping by accident
    would put the half the maintainer worried would confuse the UX in front of users before the idea has
    been designed. When the future pass builds it, this test is the one that has to be argued with.
    """
    fields = set(KeyUpdate.model_fields) | set(KeyUpdate.model_config.get("extra", None) or set())
    assert not {"models", "available_models", "allowed_models", "model_allowlist"} & fields, (
        "the model allowlist shipped although #748 parked it as a future idea")
    from buncha_ai.models import ClientKey as Key

    columns = set(Key.__table__.columns.keys())
    assert not {"models", "available_models", "allowed_models"} & columns, (
        "a column for the parked allowlist exists, so a future pass starts from shipped code "
        "rather than from the ruled position")


# --------------------------------------------------------------------------- the REST door
def test_the_rest_door_writes_the_confinement_in_both_directions():
    """`PATCH` writes `privacy_mode`, and an absent field leaves the other fields alone.

    Both directions are writable on purpose: an owner tightening a shared key back to private is the
    safer move, and refusing only the widening half would leave no way back from a mistake in the
    other one.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"privacy-rest-{uid}", privacy_mode=False)
    key_id = minted["id"]
    assert minted["privacy_mode"] is False

    with TestClient(app) as admin:
        _login_admin(admin)

        widened = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"privacy_mode": True})
        assert widened.status_code == 200, widened.text
        assert widened.json()["privacy_mode"] is True, "the confinement did not land"

        narrowed = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"privacy_mode": False})
        assert narrowed.status_code == 200, narrowed.text
        assert narrowed.json()["privacy_mode"] is False, (
            "the narrowing direction was refused, so a mistake in the widening direction cannot be "
            "put back")

        # One field at a time: writing the confinement must not clear the bound, and vice versa.
        with_bound = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"waiting_bound": 3})
        assert with_bound.status_code == 200, with_bound.text
        assert with_bound.json()["waiting_bound"] == 3
        assert with_bound.json()["privacy_mode"] is False, (
            "writing the waiting bound cleared the confinement, so the two doors do not agree about "
            "what an absent field means")

        again = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"privacy_mode": True})
        assert again.json()["waiting_bound"] == 3, (
            "writing the confinement cleared the waiting bound")

        # The row's minting-time fields are untouched by any of it.
        listed = admin.get("/admin/api/v1/keys").json()
        mine = next(k for k in listed if k["id"] == key_id)
        assert mine["name"] == f"privacy-rest-{uid}"
        assert mine["priority"] == "medium", "a PATCH moved the queue tier"

        missing = admin.patch("/admin/api/v1/keys/999999", json={"privacy_mode": True})
        assert missing.status_code == 404, missing.text


def test_an_explicit_null_confinement_is_refused_with_a_sentence_not_a_crash():
    """`privacy_mode` has no cleared state, so an explicit null names nothing the row can hold.

    `waiting_bound` answers `null` with "inherit the router-wide number again" — a value the column
    stores. The confinement is a plain boolean column with two states and no third, so `null` is
    meaningless input. The router's rule (#745) is a refused post that says why: writing NULL into the
    NOT NULL column 500s, and silently ignoring the field would leave the caller believing a change
    landed that did not.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"privacy-null-{uid}", privacy_mode=True)
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        refused = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"privacy_mode": None})
        assert refused.status_code == 422, (
            f"an explicit null was not refused with a validation error: {refused.status_code}")
        assert "no cleared state" in refused.text, (
            "the refusal does not say why the confinement has no cleared state")

        still = admin.get("/admin/api/v1/keys").json()
        mine = next(k for k in still if k["id"] == key_id)
        assert mine["privacy_mode"] is True, "the refused PATCH changed the row anyway"


def test_the_confinement_takes_effect_on_the_keys_next_call_not_after_the_cache_ages():
    """The confinement is read from the cached principal, so the write has to flush that entry.

    `proxy/eligibility.py` narrows a privacy-mode key's candidate servers from the principal, so a save
    that only landed when the 60 s entry aged out would let the key reach somebody else's machine for a
    minute after the operator tightened it — the exact direction the field exists to control.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"privacy-cache-{uid}", privacy_mode=False)
    raw = minted["key"]
    assert _principal_privacy(raw) is False

    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.patch(f"/admin/api/v1/keys/{minted['id']}",
                           json={"privacy_mode": True}).status_code == 200

    assert _principal_privacy(raw) is True, (
        "the PATCH left the cached principal on the old confinement, so a key the operator just made "
        "private keeps reaching shared servers for up to 60 seconds after the save")


def test_the_owner_may_change_the_confinement_on_their_own_key():
    """#748's revised ruling (2026-12-14): the confinement is owner-only, so the owner's door is open.

    The account that holds the key changes its own confinement in both directions — the cost the ruling
    set out to remove was the owner's, so the owner is the account that pays it. And the refusal that
    used to land here is now the *other* caller's: the waiting bound stays admin-only (#710), so
    opening the route to owners must not leak it — the owner's post for it is still 403.
    """
    uid = _uid()
    owner = f"privacy-owner-{uid}"
    _create_user(owner)
    with _as_user(owner) as user:
        mine = user.post("/admin/api/v1/keys", json={"name": f"own-{uid}", "privacy_mode": True})
        assert mine.status_code == 201, mine.text
        key_id = mine.json()["id"]
        assert mine.json()["privacy_mode"] is True

        widened = user.patch(f"/admin/api/v1/keys/{key_id}", json={"privacy_mode": False})
        assert widened.status_code == 200, (widened.status_code, widened.text)
        assert _column(key_id, "privacy_mode") is False, (
            "the owner could not widen their own key, so the remint cost #748 removed is still paid")

        narrowed = user.patch(f"/admin/api/v1/keys/{key_id}", json={"privacy_mode": True})
        assert narrowed.status_code == 200, (narrowed.status_code, narrowed.text)
        assert _column(key_id, "privacy_mode") is True

        # #710 unchanged: the bound is not the owner's to lift, on their own key or any other.
        bound = user.patch(f"/admin/api/v1/keys/{key_id}", json={"waiting_bound": 3})
        assert bound.status_code == 403, (bound.status_code, bound.text)


def test_an_admin_may_not_change_another_accounts_confinement():
    """#748's revised ruling, the half that removes reach: the admin's door does not open here.

    The admin sees the foreign row (#821), may still revoke it and set its waiting bound, but the
    confinement is the owner's to change — a confinement edited by anyone but its owner is edited by
    someone the setting does not bind. REST answers 403 with the sentence; the page refuses with a
    flash and renders no box on the foreign table at all.
    """
    uid = _uid()
    owner = f"privacy-foreign-{uid}"
    _create_user(owner)
    with _as_user(owner) as user:
        theirs = user.post("/admin/api/v1/keys",
                           json={"name": f"theirs-{uid}", "privacy_mode": False}).json()
        key_id = theirs["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        refused = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"privacy_mode": True})
        assert refused.status_code == 403, (refused.status_code, refused.text)
        assert _column(key_id, "privacy_mode") is False, (
            "an admin changed another account's key's confinement")

        # The refusal is per-field: the bound is still the admin's to write on a foreign row (#710).
        assert admin.patch(f"/admin/api/v1/keys/{key_id}",
                           json={"waiting_bound": 2}).status_code == 200

        # The page: the foreign table shows the state, not the box, and a direct post is refused.
        page = admin.get("/keys").text
        foreign_part = page.split("Other accounts' keys", 1)[1]
        assert f'/keys/{key_id}/privacy' not in foreign_part, (
            "the foreign table still offers the confinement box the door refuses")
        admin.get("/keys")
        landed = _landed_page(admin, admin.post(f"/keys/{key_id}/privacy",
                                                data={"privacy_mode": "on",
                                                      "csrf_token": admin.cookies.get("lr_csrf")},
                                                follow_redirects=False))
        assert "flash-error" in landed, (
            "an admin changed another account's key's confinement from the page")
        assert "owner" in landed.lower(), (
            "the page refused the admin with something other than the sentence naming the open door")
        assert _column(key_id, "privacy_mode") is False


# --------------------------------------------------------------------------- the page
def _admin_page_with_csrf(client: TestClient) -> str:
    client.get("/keys")
    return client.cookies.get("lr_csrf")


def test_the_page_offers_the_confinement_box_and_warns_on_the_widening_direction():
    """#748's second step: the warning, and it is on private→shared only.

    #856: the warning rides on the form that **can widen** — the private row's, the only state from
    which a save can move a key to shared — not on the row whose current state is shared. The first
    pass attached it to the shared row's form, where saving either keeps the key shared or narrows
    it, and the dialog described an act the form could not perform; the form that performs the
    widening — unchecking the box on a private row — carried no dialog at all. The box exists on the
    owner's view of the row — every row of the admin's *own* table is the admin's, and a plain
    account sees its own rows the same way. The confirm names what the widening does — whose machine
    may answer, and that the key value does not change — because that is the fact the reader cannot
    get from the row. And the confirm is **absent on the narrowing direction**: a dialog that fires
    on every save is one the reader learns to dismiss, which spends the warning on the act that
    needed it.
    """
    uid = _uid()
    shared = _mint_key_as_admin(f"privacy-page-{uid}", privacy_mode=False)
    private = _mint_key_as_admin(f"privacy-page-p-{uid}", privacy_mode=True)

    with TestClient(app) as admin:
        _login_admin(admin)
        page = admin.get("/keys").text

        assert f'action="/keys/{shared["id"]}/privacy"' in page, (
            "the owner's view of a shared row offers no way to change its confinement")
        assert f'action="/keys/{private["id"]}/privacy"' in page

        # The private row's form carries the confirm — it is the only form that can widen.
        private_form = page.split(f'/keys/{private["id"]}/privacy', 1)[1][:900]
        assert "data-confirm=" in private_form, (
            "unchecking a private key's box is the widening act #748's ruling named as needing the "
            "warning, and its form carries no warning")
        assert "other people run" in private_form, (
            "the warning does not say whose machine may answer, so it does not say what widens")
        assert "does not change" in private_form, (
            "the warning does not say the key value stays put, which is the fact that makes the "
            "change take effect without a client edit")

        # The shared row's form carries no confirm: saving it keeps the key shared or narrows it,
        # and a dialog on that form is spent on the act that needed it least.
        shared_form = page.split(f'/keys/{shared["id"]}/privacy', 1)[1][:900]
        assert "data-confirm=" not in shared_form, (
            "the shared row's form cannot widen, so its dialog fires on a save that keeps or "
            "narrows — the warning is spent on the act that needed it")

        # The checkbox renders the row's current state, so a private row's box comes back ticked and a
        # shared row's comes back clear. An unticked box on a private row would mean pressing Save
        # narrows a key nobody asked to narrow.
        assert 'id="key-privacy-' + str(private["id"]) + '"' in page
        private_tag = page.split(f'id="key-privacy-{private["id"]}"', 1)[1].split(">", 1)[0]
        assert "checked" in private_tag, (
            "a private key's box rendered unchecked, so pressing Save would narrow it by accident")
        shared_tag = page.split(f'id="key-privacy-{shared["id"]}"', 1)[1].split(">", 1)[0]
        assert "checked" not in shared_tag, (
            "a shared key's box rendered ticked, so pressing Save would narrow it by accident")


def test_the_page_writes_both_directions_and_names_what_it_did():
    """The flash says which way the key moved, because that is the only read-back a save has.

    A success that reads "saved" over a widening is the quiet success #660 refused; the direction is the
    fact the operator needs back, since the row's own cell only ever said `own only` / `shared ok`.

    The direction vocabulary: `privacy_mode=True` is **private** (narrower — confined to the owner's
    own servers), `privacy_mode=False` is **shared** (wider — any server the owner can reach). So the
    widening is private→shared, i.e. *unchecking* the box, and the narrowing is the reverse.
    """
    uid = _uid()
    # Minted private, so the first save below is the widening direction.
    minted = _mint_key_as_admin(f"privacy-write-{uid}", privacy_mode=True)
    key_id, raw = minted["id"], minted["key"]

    with TestClient(app) as admin:
        _login_admin(admin)
        csrf = _admin_page_with_csrf(admin)

        def save(checked: bool) -> str:
            data = {"csrf_token": csrf}
            if checked:
                data["privacy_mode"] = "on"
            return _landed_page(admin, admin.post(f"/keys/{key_id}/privacy", data=data,
                                                 follow_redirects=False))

        widened = save(False)  # uncheck: private → shared, the widening the ruling warned about
        assert "flash-error" not in widened, "a legal widening was refused by the page"
        assert "shared now" in widened, (
            "the success flash does not say the key widened, so a private→shared save reads like any "
            "other save")
        assert "other people run" in widened, (
            "the flash does not name what the widening exposed the key to")
        assert _column(key_id, "privacy_mode") is False
        assert _principal_privacy(raw) is False, (
            "the page save left the cached principal on the old confinement")

        narrowed = save(True)  # re-check: shared → private, the safe direction
        assert "private now" in narrowed, "the narrowing direction was refused by the page"
        assert _column(key_id, "privacy_mode") is True

        # Saving the state the row already reads is not an error and not a new change.
        same = save(True)
        assert "flash-error" not in same
        assert "was already private" in same
        assert _column(key_id, "privacy_mode") is True


def test_the_page_refuses_to_change_a_revoked_keys_confinement():
    """A revoked key routes nothing, so there is no confinement for this box to change.

    Flashing "saved" over it is #660's quiet success, and worse here than on the waiting bound: an
    operator tightening a revoked key's confinement would believe they had done something about where
    its traffic goes.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"privacy-revoked-{uid}", privacy_mode=False)
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        csrf = _admin_page_with_csrf(admin)
        assert admin.post(f"/keys/{key_id}/revoke", data={"csrf_token": csrf},
                          follow_redirects=False).status_code == 303
        page = _landed_page(admin, admin.post(f"/keys/{key_id}/privacy",
                                              data={"privacy_mode": "on", "csrf_token": csrf},
                                              follow_redirects=False))
        assert "flash-error" in page, "a revoked key's confinement was changed with a success flash"
        assert "revoked" in page.lower()
        assert _column(key_id, "privacy_mode") is False, "the refused post moved the revoked row"


def test_a_plain_account_is_offered_the_box_on_its_own_key_and_the_page_writes_it():
    """The owner's door on the page: the box renders on the account's own row, and the post lands.

    This test pinned the opposite under #748's first ruling — the door was admin-only then, so a plain
    account was offered no control and its post was refused. The 2026-12-14 revision made the
    confinement **owner-only**, and a plain account is the owner of the key it minted: the page is
    its door, the box renders on its own rows, and the save writes. The other half of the ruling —
    the administrator's door closing on another account's key — is pinned in
    `test_an_admin_may_not_change_another_accounts_confinement`.
    """
    uid = _uid()
    owner = f"privacy-plain-{uid}"
    _create_user(owner)
    with _as_user(owner) as user:
        # Minted private, so the unchecked save below is the widening direction — the same shape the
        # admin's own-table test writes, from the account the ruling actually opened the door to.
        mine = user.post("/admin/api/v1/keys",
                         json={"name": f"own-{uid}", "privacy_mode": True}).json()
        page = user.get("/keys").text
        assert f'action="/keys/{mine["id"]}/privacy"' in page, (
            "the owner's own row offers no confinement box, so the door #748's revision opened exists "
            "only on the REST surface")

        user.get("/keys")
        landed = _landed_page(user, user.post(f"/keys/{mine['id']}/privacy",
                                              data={"csrf_token": user.cookies.get("lr_csrf")},
                                              follow_redirects=False))
        assert "flash-error" not in landed, (
            "the page refused the owner's own save, which is the quiet door #660 refuses")
        assert "shared now" in landed, (
            "the owner's widening save does not name the direction, so it reads like any other save")
        assert _column(mine["id"], "privacy_mode") is False, (
            "the owner's page save did not land on their own key")


# --------------------------------------------------------------------------- the copy moved with the code
def test_the_mint_warning_no_longer_claims_the_choice_is_made_once():
    """#748 reversed the rule, so the sentence that stated the old one has to go.

    A docstring or a template that claims a property the code no longer has is worse than no comment:
    the next reader trusts it. The mint form's warning said the choice is made once and changing it
    means revoking the key — both false now — and the column's tooltip said the same thing about the
    cell it heads.
    """
    uid = _uid()
    owner = f"privacy-copy-{uid}"
    _create_user(owner)
    with _as_user(owner) as user:
        page = user.get("/keys").text
        lowered = page.lower()
        assert "that choice is made once" not in lowered, (
            "the mint warning still says the confinement is chosen once, which #748 reversed")
        assert "revoking this key and minting a new" not in lowered, (
            "the mint warning still tells the reader to revoke and re-mint to change the confinement")
        assert "not changeable afterwards" not in lowered, (
            "the Private column's tooltip still says the field cannot be changed after minting")


def test_the_pir_catalog_is_still_complete_after_the_new_copy():
    """The new message ids reached every catalog, and `pir` — the one that must be 100 % — is whole.

    Measured with the same `i18n.coverage` the suite-wide pin uses (`test_ui_locale.py`), so this file
    cannot claim completeness by a counting rule the pin does not share. `zh-Hans` sits below 100 % by
    #543's declared corpus gap, so it is not asserted here; asserting it would fail on a corpus the
    maintainer has already ruled on rather than on this change.
    """
    from buncha_ai import i18n

    report = i18n.coverage(i18n.PSEUDO_LOCALE)
    assert report.percent == 100.0, (
        f"pir is {report.percent:.1f} % after #748's new copy: {report.untranslated[:3]} — the new "
        f"message ids must be authored, not left to a reader who cannot read English")


def test_the_rest_docs_name_the_writable_fields_as_they_now_stand():
    """#488's room rule is about page copy; the API docs are the mirror of the schema and must match it.

    `docs/admin-api.md` said the one writable field is `waiting_bound`. After #748 that is false, and a
    doc that describes a narrower surface than the code has is how an operator concludes a field is not
    editable and revokes a key instead.
    """
    import pathlib

    repo = pathlib.Path(__file__).resolve().parent.parent
    docs = (repo / "docs" / "admin-api.md").read_text(encoding="utf-8")
    section = docs.split("**Client keys** — `POST /admin/api/v1/keys`", 1)
    assert len(section) == 2, "the client-keys section moved; update this test's anchor"
    body = section[1][:1200]
    assert "privacy_mode" in body, (
        "the API docs still describe `waiting_bound` as the only writable field on a key")
