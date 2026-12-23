"""**#755: a cleared mandatory box on the admin forms is the page's refusal, not the framework's JSON.**

FastAPI 0.165 reports an **empty form value as `missing`** (the same fact #745 measured for a number,
and re-measured here for a string). A field bound `Form(...)` therefore never shows its handler a box
the operator cleared: the framework answers first, and what it answers is a JSON body, which a browser
renders as a page of JSON — the card gone, the other edits on that card gone with it, and no sentence
naming the box that caused it. The server card's Name box had no `required` attribute, so that page was
reachable by an ordinary Save.

A value of only spaces is not blank to the framework, and it used to be swallowed:
`servers_update` had `name_form = name.strip() or server.name`, so a name of `"   "` flashed
**"Server updated."** over a name that had not changed — #660's quiet success, in the same handler that
#745 had just made loud about the cap.

The fix is `_form_word`, beside `_form_number`: bind the field as `str | None` and refuse the blank with
`<field>: Field required`, the wording #745 chose, so every field that refuses a blank says it alike.
Two handlers needed no refusal of their own because their own validators already had the words
(`validate_username_password` for the Users form, the password checks on Profile) — those are asserted
here too, because what they were *reaching* is the point.

`strategy` on the virtual edit form was the one field this sweep left alone while #757 asked whether
#745 supersedes #660's 422. The ruling (2026-12-14, option A) says it does: the flash wins, `strategy`
joins the sweep with the same `strategy: Field required` sentence, and its refusal is pinned in
`tests/test_validation_error_body.py::test_the_web_doors_validation_error_still_reaches_the_caller`.
"""
from __future__ import annotations

import asyncio
import html as _html
import os
import re

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    AdminApiToken,
    ClientKey,
    ConnectMode,
    NodeType,
    Server,
    ShareScope,
    User,
    VirtualProfile,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

NAME_REQUIRED = "name: Field required"


# --------------------------------------------------------------------------- helpers
def _login(client: TestClient) -> None:
    client.get("/login")
    assert client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                        "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    ).status_code == 303


def _csrf(client: TestClient, page: str) -> str:
    client.get(page)
    return client.cookies.get("lr_csrf") or ""


def _flashes(client: TestClient, path: str) -> list[tuple[str, str]]:
    out = []
    for match in re.finditer(r'class="flash flash-(\w+)"[^>]*>(.*?)</div>', client.get(path).text, re.S):
        text = _html.unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
        out.append((match.group(1), re.sub(r"\s+", " ", text).strip()))
    return out


def _error_flash(client: TestClient, path: str) -> str:
    errors = [text for category, text in _flashes(client, path) if category == "error"]
    assert errors, f"expected an error flash on {path}, got {_flashes(client, path)}"
    return " | ".join(errors)


def _count(model) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            return len((await s.exec(select(model))).all())

    return asyncio.run(_go())


def _server_row(name: str = "mandatory-card") -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            srv = Server(name=name, owner_id=admin.id, engine_url="http://127.0.0.1:59999",
                         connect_mode=ConnectMode.direct, max_concurrent=4,
                         node_type=NodeType.auto, share_scope=ShareScope.owner)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _server_fields(server_id: int) -> tuple[str, NodeType, ShareScope]:
    async def _go() -> tuple[str, NodeType, ShareScope]:
        async with get_session_factory()() as s:
            row = await s.get(Server, server_id)
            return row.name, row.node_type, row.share_scope

    return asyncio.run(_go())


def _card_form(csrf: str, **over) -> dict[str, str]:
    """What the card's own form submits, so only the field under test can be at fault."""
    fields = {"name": "mandatory-card", "display_name": "", "engine_url": "",
              "max_concurrent": "4", "node_type": "auto", "share_scope": "owner",
              "model_access_mode": "blocklist", "full_settings": "on", "csrf_token": csrf}
    fields.update(over)
    return fields


# --------------------------------------------------------------------------- the server card
def test_a_cleared_server_name_is_a_flash_and_changes_nothing():
    """The browser-reachable case: the card's Name box has no `required`, so Save sends it blank."""
    with TestClient(app) as client:
        _login(client)
        sid = _server_row()
        before = _server_fields(sid)

        r = client.post(f"/servers/{sid}", data=_card_form(_csrf(client, f"/servers/{sid}"), name=""),
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert "application/json" not in r.headers.get("content-type", ""), r.headers
        assert _error_flash(client, r.headers["location"]) == NAME_REQUIRED
        assert _server_fields(sid) == before, "a refusal must not rename the row"

        # Omitted entirely is the same answer: FastAPI reports empty and absent alike.
        form = _card_form(_csrf(client, f"/servers/{sid}"))
        form.pop("name")
        r = client.post(f"/servers/{sid}", data=form, follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, r.headers["location"]) == NAME_REQUIRED
        assert _server_fields(sid) == before


def test_a_whitespace_server_name_is_refused_rather_than_saved_as_unchanged():
    """`"   "` is a value to the framework, and the old `or server.name` fallback swallowed it.

    The row kept its name and the flash said "Server updated." — a success for an edit that did not
    happen, which is the shape #660 refused and #745 quoted it on.
    """
    with TestClient(app) as client:
        _login(client)
        sid = _server_row()
        before = _server_fields(sid)

        for blank in ("   ", " \t ", " \n "):
            r = client.post(f"/servers/{sid}",
                            data=_card_form(_csrf(client, f"/servers/{sid}"), name=blank),
                            follow_redirects=False)
            assert r.status_code == 303, r.text
            assert _error_flash(client, r.headers["location"]) == NAME_REQUIRED, blank
            assert _server_fields(sid) == before, blank

        # The ordinary rename still renames, and is still the same flash #207's card gives.
        r = client.post(f"/servers/{sid}",
                        data=_card_form(_csrf(client, f"/servers/{sid}"), name="renamed-after-755"),
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _server_fields(sid)[0] == "renamed-after-755"


def test_a_cleared_select_on_the_same_card_is_refused_by_the_same_sentence():
    """The card must answer one way for a blank, whatever the control is.

    A `<select>` cannot post a blank from a browser, so these two are the crafted-post half of the
    family; what they proved before the fix is that the *same card* answered a bad `share_scope`
    **value** with a flash and a blank one with a page of JSON. The value wording is the control group.
    """
    with TestClient(app) as client:
        _login(client)
        sid = _server_row()
        before = _server_fields(sid)

        for field, sentence in (("node_type", "node_type: Field required"),
                                ("share_scope", "share_scope: Field required")):
            r = client.post(f"/servers/{sid}",
                            data=_card_form(_csrf(client, f"/servers/{sid}"), **{field: ""}),
                            follow_redirects=False)
            assert r.status_code == 303, r.text
            assert _error_flash(client, r.headers["location"]) == sentence, field
            assert _server_fields(sid) == before, field

        # Bad values keep #141's and #99's own sentences.
        r = client.post(f"/servers/{sid}",
                        data=_card_form(_csrf(client, f"/servers/{sid}"), share_scope="everyone"),
                        follow_redirects=False)
        assert r.status_code == 303
        assert "Unknown share scope 'everyone'." in _error_flash(client, r.headers["location"])
        r = client.post(f"/servers/{sid}",
                        data=_card_form(_csrf(client, f"/servers/{sid}"), node_type="turbo"),
                        follow_redirects=False)
        assert r.status_code == 303
        assert "Unknown node type 'turbo'." in _error_flash(client, r.headers["location"])
        assert _server_fields(sid) == before


# --------------------------------------------------------------------------- the create forms
def test_a_cleared_key_name_mints_nothing_and_names_the_box():
    """The Keys form's Name box was `Form(...)`: the framework answered a blank, not `or "key"`.

    A key silently named `key` would have been its own bug — an operator cannot tell the next one apart
    from it — so the blank is a refusal and the row is not created.
    """
    with TestClient(app) as client:
        _login(client)
        page = "/keys"
        before = _count(ClientKey)
        r = client.post(page, data={"name": "", "priority": "medium", "privacy_mode": "",
                                    "csrf_token": _csrf(client, page)}, follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, r.headers["location"]) == NAME_REQUIRED
        assert _count(ClientKey) == before


def test_a_cleared_token_name_mints_nothing_and_names_the_box():
    """`_parse_token_name` already had the door's sentence (#60); the mandatory binding hid it."""
    with TestClient(app) as client:
        _login(client)
        page = "/tokens"
        before = _count(AdminApiToken)
        r = client.post(page, data={"name": "", "expires_in_days": "30",
                                    "csrf_token": _csrf(client, page)}, follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, r.headers["location"]) == NAME_REQUIRED
        assert _count(AdminApiToken) == before


def test_a_cleared_account_name_or_password_is_the_validator_s_refusal():
    """The Users form reached neither `validate_username_password` nor its own row while blank.

    #246's validator is the rule signup uses, and its sentence is the one an operator should get; the
    JSON page was answering a mistyped box in framework vocabulary.
    """
    with TestClient(app) as client:
        _login(client)
        page = "/users"
        before = _count(User)
        for missing in ("username", "password"):
            fields = {"username": "mandatory-user", "password": "mandatory-pass-1",
                      "email": "mandatory@example.com"}
            fields[missing] = ""
            r = client.post(page, data={**fields, "csrf_token": _csrf(client, page)},
                            follow_redirects=False)
            assert r.status_code == 303, r.text
            flash = _error_flash(client, r.headers["location"])
            assert "at least" in flash.lower(), (missing, flash)
            assert "username" in flash.lower() or "password" in flash.lower(), (missing, flash)
        assert _count(User) == before


def test_a_cleared_password_on_profile_answers_the_profile_page_not_json():
    """Profile renders its own inline errors with a 422 status; the framework's body never arrived."""
    with TestClient(app) as client:
        _login(client)
        page = "/profile"
        csrf = _csrf(client, page)
        for missing in ("current_password", "new_password"):
            fields = {"current_password": ADMIN_PASS, "new_password": "a-newer-password-1",
                      "confirm_password": "a-newer-password-1"}
            fields[missing] = ""
            r = client.post("/profile/password", data={**fields, "csrf_token": csrf})
            assert r.status_code == 422, r.status_code
            assert not r.text.lstrip().startswith("{"), "the answer was a page of JSON"
            assert "password" in r.text.lower()
        # The password is still the one that was there: the login that opened this test still works.
        _login(client)


def test_a_cleared_profile_name_is_the_slug_hint():
    """The Virtual form's Name box refused nothing at all while the framework held it."""
    with TestClient(app) as client:
        _login(client)
        page = "/virtual"
        before = _count(VirtualProfile)
        r = client.post(page, data={"name": "", "strategy": "any", "entries": "",
                                    "share_scope": "owner", "csrf_token": _csrf(client, page)},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert "Virtual model name:" in _error_flash(client, r.headers["location"])
        assert _count(VirtualProfile) == before

        # The ordinary create still creates, so the refusal did not swallow the route.
        r = client.post(page, data={"name": "mandatory-pool", "strategy": "any", "entries": "",
                                    "share_scope": "owner", "csrf_token": _csrf(client, page)},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _count(VirtualProfile) == before + 1


# --------------------------------------------------------------------------- the deliberate remainder
def test_fields_with_no_box_to_clear_keep_the_frameworks_answer():
    """Three mandatory fields have no control an operator can empty, and are left as they were.

    `enabled` is the one that matters: a blank there must **not** read as "disable this server", and the
    framework's refusal is the safe answer for a hand-written POST. `model` is the benchmark button's
    hidden input, and `copy_from` is an integer the params page's picker always fills — binding either
    as text would move an unparseable value into the handler, where `copy_from` would need its own
    integer parse to avoid a 500. #755 is about the boxes a person can clear.
    """
    with TestClient(app) as client:
        _login(client)
        sid = _server_row("mandatory-toggle")
        csrf = _csrf(client, f"/servers/{sid}")
        r = client.post(f"/servers/{sid}/enabled", data={"enabled": "", "csrf_token": csrf},
                        follow_redirects=False)
        assert r.status_code == 422, r.text
        assert r.json()["detail"][0]["loc"] == ["body", "enabled"]
        async def enabled() -> bool:
            async with get_session_factory()() as s:
                return (await s.get(Server, sid)).enabled

        assert asyncio.run(enabled()) is True, "the refusal wrote nothing"
