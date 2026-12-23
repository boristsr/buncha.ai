"""**#756: a text box refuses at the same length as the REST door, and quotes the door's sentence.**

The rule is #60's, applied to numbers by #745: *a browser post and a JSON body refuse the same value
with the same words*. Text fields were left with only their **shape** checks — the slug pattern,
uniqueness — so the length bound lived in one place, `schemas/admin.py`, and only
`/admin/api/v1/…` ever read it. Measured on `devnext` before the fix, one form submission each with an
over-long value next to the same value on the door that owns the field:

| form | field | page | door | stored |
|---|---|---|---|---|
| Register server | `name` (200) | created, no flash | 422 `…at most 120 characters` | 200 |
| Server card | `name` (200) | `Server updated.` | 422 same words | 200 |
| Keys | `name` (201) | `New key created…` | 422 `…at most 80` | 201 |
| Users | `username` (121) | `User qqqq… created.` | 422 `…at most 120` | created |
| Sign-up | `username` (121) | account created | 422 `…at most 120` | created |
| Invites | `name` (200) | created, **truncated to 120** | 422 same words | 120 |
| Virtual profile | `name` (121) | `Profile probe-admin/qqqq…` | 422 `…at most 120` | 201 |

Only the Tokens form read its bound through the door (`_parse_token_name`, #60) — which is the proof
this was a wiring gap rather than a decision.

That is not cosmetic: `Server.name` is the public-id prefix, so a 200-character slug sits in front of
every model id on that machine and in every request-log row, and the row the page wrote is then refused
by the first caller that renames it through the API. A 65-character username is the same lockout on an
account. The invite row is the other half of #745's rule — a value **rewritten** rather than refused,
with the flash quoting the truncated label back as if it had been typed.

The fix is `_form_length`, beside `_form_number`: run the value through the door model and take only
its `string_too_long` sentence, so a bound that moves moves both doors and the shape refusals the pages
already own (`SLUG_HINT`, #246's hints) stay theirs. Every submitted value is checked, including the
one a card re-submits unchanged: the maintainer ruled out a compatibility path for rows written before
this fix (#756), and a card that refuses while its name is illegal is still fixable because the box
that shortens it accepts a legal value.
"""
from __future__ import annotations

import asyncio
import html as _html
import os
import re

from fastapi.testclient import TestClient

from buncha_ai.account_rules import USERNAME_TOO_LONG
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    InviteCode,
    NodeType,
    Server,
    ShareScope,
    User,
    VirtualProfile,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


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
            return len((await s.exec(_select(model))).all())

    return asyncio.run(_go())


def _select(model):
    from sqlmodel import select

    return select(model)


def _names(model) -> list[str]:
    async def _go() -> list[str]:
        async with get_session_factory()() as s:
            return [row.name for row in (await s.exec(_select(model))).all()]

    return asyncio.run(_go())


def _server_row(name: str, display_name: str | None = None) -> int:
    """A row written straight to the database: the pre-fix shape, with no door in the way."""
    async def _go() -> int:
        async with get_session_factory()() as s:
            admin = (await s.exec(_select(User).where(User.username == ADMIN_USER))).first()
            srv = Server(name=name, display_name=display_name, owner_id=admin.id,
                         engine_url=DEAD_ENGINE, connect_mode=ConnectMode.direct,
                         max_concurrent=4, node_type=NodeType.auto, share_scope=ShareScope.owner)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _server_fields(server_id: int) -> tuple[str, str | None, int]:
    async def _go() -> tuple[str, str | None, int]:
        async with get_session_factory()() as s:
            row = await s.get(Server, server_id)
            return row.name, row.display_name, row.max_concurrent

    return asyncio.run(_go())


def _card_form(client: TestClient, server_id: int, **over) -> dict[str, str]:
    """What the card's own form submits, so only the field under test can be at fault."""
    fields = {"name": over.pop("name", None) or _server_fields(server_id)[0],
              "display_name": over.pop("display_name", "") or "",
              "engine_url": "", "max_concurrent": "4", "node_type": "auto",
              "share_scope": "owner", "model_access_mode": "blocklist",
              "full_settings": "on", "csrf_token": _csrf(client, f"/servers/{server_id}")}
    fields.update(over)
    return fields


def _too_long(sentence: str, limit: int) -> tuple[str, str]:
    """``(value, expected sentence)`` one character past the bound, for the boundary tests."""
    return "q" * (limit + 1), f"String should have at most {limit} characters"


# --------------------------------------------------------------------------- register form
def test_a_name_past_the_door_bound_registers_nothing():
    """120 characters is `ServerCreate.name`'s bound; the page used to store whatever it was given.

    The slug check that was already here accepts a 200-character name — the charset is the only shape
    rule — so the length refusal has to come from the door model, not from a copy of the number.
    """
    with TestClient(app) as client:
        _login(client)
        before = _count(Server)
        value, sentence = _too_long("name", 120)
        r = client.post("/servers", data={"name": value, "display_name": "",
                                          "engine_url": DEAD_ENGINE, "connect_mode": "tunnel",
                                          "csrf_token": _csrf(client, "/servers")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        flash = _error_flash(client, r.headers["location"])
        assert flash == f"name: {sentence}", flash
        assert _count(Server) == before, "a refusal must not register a machine"

        # The boundary itself: the door accepts 120, so the page must too. A successful register
        # renders the Servers page (`_render_servers`); it is the refusals that redirect.
        r = client.post("/servers", data={"name": "q" * 120, "display_name": "",
                                          "engine_url": DEAD_ENGINE, "connect_mode": "tunnel",
                                          "csrf_token": _csrf(client, "/servers")},
                        follow_redirects=False)
        assert r.status_code == 200, r.text[:400]
        assert _count(Server) == before + 1


def test_a_label_past_the_door_bound_registers_nothing():
    """`display_name` is free text (#207) — no slug rule — so length was its only unchecked bound."""
    with TestClient(app) as client:
        _login(client)
        before = _count(Server)
        value, sentence = _too_long("display_name", 120)
        r = client.post("/servers", data={"name": "bounds-label-ok", "display_name": value,
                                          "engine_url": DEAD_ENGINE, "connect_mode": "tunnel",
                                          "csrf_token": _csrf(client, "/servers")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, r.headers["location"]) == f"display_name: {sentence}"
        assert _count(Server) == before


# --------------------------------------------------------------------------- server card
def test_the_card_refuses_a_new_name_past_the_bound_and_changes_nothing():
    with TestClient(app) as client:
        _login(client)
        sid = _server_row("bounds-card")
        before = _server_fields(sid)
        value, sentence = _too_long("name", 120)
        r = client.post(f"/servers/{sid}", data=_card_form(client, sid, name=value),
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, r.headers["location"]) == f"name: {sentence}"
        assert _server_fields(sid) == before

        # 120 renames, which is what makes the refusal a bound rather than a broken field.
        r = client.post(f"/servers/{sid}", data=_card_form(client, sid, name="q" * 120),
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _server_fields(sid)[0] == "q" * 120


def test_a_row_written_before_the_fix_must_be_made_legal_before_it_saves():
    """No compatibility path, by the maintainer's ruling on #756: an illegal value is refused, whoever
    submitted it — including the one the card re-submits unchanged.

    The consequence is stated here rather than discovered later: such a card refuses to save until the
    name is shortened, and the name box is exactly the box that can shorten it, so the row is fixable
    from the page. #207's grandfathering of an old name with *spaces* is a charset rule and still holds,
    which is why the rename below keeps a name the slug check would have refused on a new server.
    """
    legacy_name = "legacy" + "z" * 194  # 200 characters, over the door's 120
    with TestClient(app) as client:
        _login(client)
        sid = _server_row(legacy_name)
        assert _server_fields(sid)[0] == legacy_name

        form = _card_form(client, sid)
        form["max_concurrent"] = "6"
        r = client.post(f"/servers/{sid}", data=form, follow_redirects=False)
        assert r.status_code == 303, r.text
        assert "at most 120 characters" in _error_flash(client, r.headers["location"])
        assert _server_fields(sid) == (legacy_name, None, 4), "the refusal wrote nothing at all"

        # Renaming to a legal value saves, and the edit that was refused lands with it.
        form = _card_form(client, sid)
        form["name"] = "renamed-into-legal"
        form["max_concurrent"] = "6"
        r = client.post(f"/servers/{sid}", data=form, follow_redirects=False)
        assert r.status_code == 303, r.text
        assert not any(category == "error" for category, _ in _flashes(client, "/servers"))
        assert _server_fields(sid) == ("renamed-into-legal", None, 6)


def test_an_over_long_label_must_be_shortened_before_the_card_saves():
    """The same rule for `display_name`: the stored value is checked every save, not only a changed one."""
    legacy_label = "L" * 200
    with TestClient(app) as client:
        _login(client)
        sid = _server_row("bounds-label-legacy", display_name=legacy_label)
        form = _card_form(client, sid)
        form["display_name"] = legacy_label
        form["max_concurrent"] = "5"
        r = client.post(f"/servers/{sid}", data=form, follow_redirects=False)
        assert r.status_code == 303, r.text
        assert "display_name: String should have at most 120 characters" in \
            _error_flash(client, r.headers["location"])
        assert _server_fields(sid)[1] == legacy_label

        r = client.post(f"/servers/{sid}", data=_card_form(client, sid, display_name="shortened"),
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _server_fields(sid)[1] == "shortened"


# --------------------------------------------------------------------------- keys
def test_a_key_label_past_the_bound_mints_nothing():
    """80 is `KeyCreate.name`'s bound; the page minted a 201-character label and printed it back."""
    with TestClient(app) as client:
        _login(client)
        before = _count(ClientKey)
        value, sentence = _too_long("name", 80)
        r = client.post("/keys", data={"name": value, "priority": "medium", "privacy_mode": "",
                                       "csrf_token": _csrf(client, "/keys")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, r.headers["location"]) == f"name: {sentence}"
        assert _count(ClientKey) == before

        r = client.post("/keys", data={"name": "k" * 80, "priority": "medium", "privacy_mode": "",
                                       "csrf_token": _csrf(client, "/keys")},
                        follow_redirects=False)
        # A minted key renders the Keys page with the secret shown once; only refusals redirect.
        assert r.status_code == 200, r.text[:400]
        assert _count(ClientKey) == before + 1


# --------------------------------------------------------------------------- accounts
def test_a_username_past_the_bound_is_refused_by_the_users_page():
    """#246's validator is the minimum and the charset; the maximum is `UserCreate`'s, and only the
    door read it — so the page created a row the API then refused to rename."""
    with TestClient(app) as client:
        _login(client)
        before = _count(User)
        value, _sentence = _too_long("username", 120)
        r = client.post("/users", data={"username": value, "password": "bounds-pass-999",
                                        "email": "bounds-long@example.com",
                                        "csrf_token": _csrf(client, "/users")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, r.headers["location"]) == USERNAME_TOO_LONG
        assert _count(User) == before


def test_a_username_past_the_bound_is_an_inline_hint_on_sign_up():
    """The public door is the widest one, so it needs the same cap — as an inline hint, not a flash.

    #237 pins #246's hint wording, which is why the page's shape refusals keep their own sentences;
    this one is new text because no page had ever named the maximum.
    """
    with TestClient(app) as client:
        before = _count(User)
        value, _sentence = _too_long("username", 120)
        r = client.post("/signup", data={"username": value, "password": "bounds-pass-999",
                                         "email": "bounds-signup@example.com",
                                         "csrf_token": _csrf(client, "/signup")},
                        follow_redirects=False)
        assert r.status_code == 422, r.status_code
        assert not r.text.lstrip().startswith("{"), "the answer was a page of JSON"
        assert USERNAME_TOO_LONG in r.text
        assert _count(User) == before


# --------------------------------------------------------------------------- invites
def test_an_invite_label_past_the_bound_is_refused_rather_than_truncated():
    """The old `[:120]` was #745's quiet clamp in text form.

    A 200-character campaign label became a 120-character one and the flash quoted the truncated name
    back as though it had been typed — a success flash describing a different row than the one the
    operator asked for.
    """
    with TestClient(app) as client:
        _login(client)
        before = _count(InviteCode)
        value, sentence = _too_long("name", 120)
        r = client.post("/users/invites", data={"name": value, "max_uses": "5",
                                               "expires_in_days": "7",
                                               "csrf_token": _csrf(client, "/users")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, r.headers["location"]) == f"name: {sentence}"
        assert _count(InviteCode) == before

        r = client.post("/users/invites", data={"name": "i" * 120, "max_uses": "5",
                                               "expires_in_days": "7",
                                               "csrf_token": _csrf(client, "/users")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _count(InviteCode) == before + 1
        assert "i" * 120 in _names(InviteCode), "the accepted label is stored whole, not truncated"


# --------------------------------------------------------------------------- virtual profiles
def test_a_pool_name_past_the_bound_creates_nothing():
    """120 is `VirtualProfileCreate.name`'s bound (#1014), and a pool name is what every caller types."""
    with TestClient(app) as client:
        _login(client)
        before = _count(VirtualProfile)
        value, sentence = _too_long("name", 120)
        r = client.post("/virtual", data={"name": value, "strategy": "any", "entries": "",
                                          "share_scope": "owner",
                                          "csrf_token": _csrf(client, "/virtual")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _error_flash(client, r.headers["location"]) == f"name: {sentence}"
        assert _count(VirtualProfile) == before

        r = client.post("/virtual", data={"name": "v" * 120, "strategy": "any",
                                          "entries": "", "share_scope": "owner",
                                          "csrf_token": _csrf(client, "/virtual")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        assert not any(category == "error" for category, _ in _flashes(client, "/virtual"))
        assert _count(VirtualProfile) == before + 1


# --------------------------------------------------------------------------- the control groups
def test_the_shape_refusals_the_pages_already_own_are_unchanged():
    """`_form_length` takes only `string_too_long`, so the pages keep their own shape wording.

    `ServerCreate`'s slug validator raises the same `SLUG_HINT` text with the door's prefix, and the
    grandfathered-name rule lives in the handler rather than the model: borrowing every door error
    would rewrite refusals this surface has chosen (#207's hint, #246's hints).
    """
    with TestClient(app) as client:
        _login(client)
        before = _count(Server)
        r = client.post("/servers", data={"name": "not a slug", "display_name": "",
                                          "engine_url": DEAD_ENGINE, "connect_mode": "tunnel",
                                          "csrf_token": _csrf(client, "/servers")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        flash = _error_flash(client, r.headers["location"])
        assert flash.startswith("Server name: "), flash
        assert "at most" not in flash
        assert _count(Server) == before

        r = client.post("/users", data={"username": "also not a slug", "password": "bounds-pass-999",
                                        "email": "bounds-slug@example.com",
                                        "csrf_token": _csrf(client, "/users")},
                        follow_redirects=False)
        assert r.status_code == 303
        assert "at most" not in _error_flash(client, r.headers["location"])
