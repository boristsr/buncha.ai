"""#243: an administrator's authority over a server they do not own, and what a change leaves behind.

The maintainer's answer splits the powers four ways, and each is pinned here from both the REST and
the SSR surface:

- **A — credentials are the owner's.** An admin cannot re-point `engine_url`, set or clear the engine
  API key, or mint a tunnel token: those decide what the router talks to on someone else's hardware
  and who can connect to it. `revoke` stays an admin lever (it stops the server and mints nothing),
  and so does delete.
- **B2 — names are the operator's.** `name` and `display_name` remain admin-editable, with the usual
  slug and collision rules.
- **C3 — an admin may only reduce.** Lowering concurrency, making the node less preferred, turning
  single-model mode on, closing the nested-router gate, hiding models and disabling are accepted;
  anything that asks *more* of the machine is refused with the reason, not silently clamped.
  Wire protocols are not on this list: #239 took the field off the edit surface, so a request
  naming one is a schema 422 before any ownership rule runs.
- **D — an accepted foreign edit is recorded and announced.** A `serveredit` row plus a
  ``server_edited_by_admin`` notification, read back through ``GET /servers/{id}/edits`` and printed
  on the owner's card. Per-model generation defaults are owner-or-admin (#150's rule, unchanged by the
  review), so D is what makes an administrator's retune of someone else's model visible rather than
  silent — the last section here pins that for the REST and the page legs.

Round-trip echoes (an agent that PATCHes back what a GET returned, or a settings form re-submitting
the card's current state) stay working: an unchanged field is not a touch, which is #194's precedent
on `enabled`. The bulk config import keeps #141's shape — refused fields are logged and skipped, so a
fleet export stays re-importable.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.server_authority import ServerChanges, describe, snapshot
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.genparams import stored_params
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    ModelStatus,
    Server,
    ServerEdit,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
)
from buncha_ai.notify import ServerEditedByAdmin
from buncha_ai.notify.manager import NotificationManager

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"
OTHER_ENGINE = "http://127.0.0.1:59998"
_CSS = Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai/static/style.css"


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    assert client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    ).status_code == 303


def _login_as(client: TestClient, username: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    assert client.post(
        "/login", data={"username": username, "password": USER_PASS, "csrf_token": token},
        follow_redirects=False,
    ).status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _create_user(client: TestClient, username: str) -> int:
    r = client.post(
        "/admin/api/v1/users",
        json={"username": username, "password": USER_PASS, "is_admin": False},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _user_id_by_name(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(select(User).where(User.username == username))).first().id

    return asyncio.run(_go())


def _seed_server(
    owner_id: int,
    *,
    connect_mode: ConnectMode = ConnectMode.direct,
    max_concurrent: int = 8,
    node: str = "fast",
    model_ids: tuple[str, ...] = ("alpha", "beta"),
    mode: str = "allowlist",
    selection: tuple[str, ...] = ("alpha",),
    single_model: bool = True,
    nested: bool = True,
    protocols: tuple[str, ...] = ("anthropic", "openai"),
    engine_key: bool = True,
) -> int:
    """A foreign server in the shape #243's rules are interesting for.

    Every knob starts away from its default, so both the allowed direction and the refused one can be
    exercised without setup, and `protocols_json`/`model_selection_json` are real JSON — the columns
    are parsed, not printed, by the code under test.
    """
    name = f"auth-{uuid.uuid4().hex[:8]}"

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            server = Server(
                owner_id=owner_id, name=name, connect_mode=connect_mode, engine_url=DEAD_ENGINE,
                max_concurrent=max_concurrent, node_type=node, model_access_mode=mode,
                model_selection_json=json.dumps(list(selection)), single_model_mode=single_model,
                allow_nested_router=nested, protocols_json=json.dumps(list(protocols)),
                engine_api_key_enc="stored-ciphertext-placeholder" if engine_key else None,
                # Unique per call: `tunnel_token_hash` is a unique column, so a fixed literal let only
                # one tunnel server exist across a whole run, and a second test seeding one died on an
                # IntegrityError rather than on anything it was asserting (#671 hit this).
                tunnel_token_hash=f"old-hash-{name}" if connect_mode == ConnectMode.tunnel else None,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            sid = server.id
            for mid in model_ids:
                session.add(ServerModel(server_id=sid, model_id=mid, status=ModelStatus.ready))
            await session.commit()
            return sid

    return asyncio.run(_go())


def _row(server_id: int) -> Server:
    async def _go() -> Server:
        factory = get_session_factory()
        async with factory() as session:
            return await session.get(Server, server_id)

    return asyncio.run(_go())


def _edit_rows(server_id: int) -> list[ServerEdit]:
    async def _go() -> list[ServerEdit]:
        factory = get_session_factory()
        async with factory() as session:
            return list(
                (
                    await session.exec(
                        select(ServerEdit)
                        .where(ServerEdit.server_id == server_id)
                        .order_by(ServerEdit.id)
                    )
                ).all()
            )

    return asyncio.run(_go())


def _grant(server_id: int, user_id: int) -> None:
    """Share the server with one account the way an owner's sharing edit does (#141's shape), so a
    grantee can be shown not to reach the audit trail."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            server = await session.get(Server, server_id)
            server.share_scope = ShareScope.specific
            session.add(server)
            session.add(ServerUser(server_id=server_id, user_id=user_id))
            await session.commit()

    asyncio.run(_go())


def _card(html: str, server_id: int) -> str:
    """One server card's markup, anchored on its settings form.

    The id is printed twice on the page (the per-server stats table above the cards shows the same
    `#id`), and the card header re-renders when a label is set, so the form action is the only
    per-card anchor that survives both.
    """
    i = html.index(f'action="/servers/{server_id}" class="server-form"')
    start = html.rindex('class="card server-card server-row"', 0, i)
    end = html.find('class="card server-card server-row"', i)
    return html[start:end if end != -1 else len(html)]


_FORM_KEYS = (
    "csrf_token",
    "full_settings",
    "name",
    "display_name",
    "engine_url",
    "max_concurrent",
    "node_type",
    "share_scope",
    "share_user_ids",
    "model_access_mode",
    "model_selected",
    "single_model_mode",
    "allow_nested_router",
)


def _form(server: Server, client: TestClient, *, reduced: bool = False, **overrides: object) -> dict:
    """The settings form as the card posts it: replace semantics on every field it renders.

    ``reduced`` drops the fields an admin's card for someone else's server does not *submit* — engine
    URL, single-model/nesting boxes, the engine key and the `full_settings` marker — so the same POST
    shape a foreign card produces can be compared with a hand-crafted one that adds those fields
    back. #671 renders four of those five on a foreign card as `disabled` controls, and a browser
    does not submit a disabled control, so "does not render" and "does not submit" are still the same
    set and this helper is unchanged by it. Wire protocols are not a form field at all (#239).
    """
    data: dict = {
        "csrf_token": _csrf(client),
        "full_settings": "1",
        "name": server.name,
        "display_name": server.display_name or "",
        "engine_url": server.engine_url,
        "max_concurrent": str(server.max_concurrent),
        "node_type": server.node_type.value,
        "share_scope": server.share_scope.value,
        "share_user_ids": [],
        "model_access_mode": server.model_access_mode.value,
        "model_selected": json.loads(server.model_selection_json or "[]"),
        "single_model_mode": "true" if server.single_model_mode else None,
        "allow_nested_router": "true" if server.allow_nested_router else None,
    }
    if reduced:
        for key in ("full_settings", "engine_url", "single_model_mode", "allow_nested_router"):
            data.pop(key, None)
    for key, value in overrides.items():
        assert key in _FORM_KEYS, key
        data[key] = value
    # An unchecked checkbox is absent from a real POST, and an absent field means "unchanged" to the
    # reduced form's rule, so None must not be encoded as an empty value.
    return {k: v for k, v in data.items() if v is not None}


class Capture:
    """A notification provider that records everything it receives."""

    name = "capture"

    def __init__(self) -> None:
        self.events: list = []

    async def send(self, event) -> None:
        self.events.append(event)


def _fresh_bus(monkeypatch) -> tuple[NotificationManager, Capture]:
    bus = NotificationManager()
    cap = Capture()
    bus.register(cap)
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", bus)
    return bus, cap


@contextlib.contextmanager
def _settings(**values):
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


def _ensure_tables() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)

    asyncio.run(_go())


# --------------------------------------------------------------------------- A: the connection
def test_an_admin_cannot_re_point_or_re_credential_someone_elses_engine():
    """Answer A: engine_url, the stored engine key and the tunnel token are the owner's. Each refusal
    names the field and why, and writes nothing; revoke stays an admin lever because it mints
    nothing."""
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid, connect_mode=ConnectMode.tunnel)
        before = _row(sid)

        url = c.patch(f"/admin/api/v1/servers/{sid}", json={"engine_url": OTHER_ENGINE})
        assert url.status_code == 403 and "owner" in url.json()["detail"].lower()
        key = c.patch(f"/admin/api/v1/servers/{sid}", json={"upstream_api_key": "sk-anything"})
        assert key.status_code == 403
        clear = c.patch(f"/admin/api/v1/servers/{sid}", json={"upstream_api_key": ""})
        assert clear.status_code == 403  # reading is not theirs, so neither is wiping
        mint = c.post(f"/admin/api/v1/servers/{sid}/regenerate-token")
        assert mint.status_code == 403 and "token" in mint.json()["detail"].lower()

        assert _row(sid).engine_url == DEAD_ENGINE
        assert _row(sid).engine_api_key_enc == before.engine_api_key_enc
        assert _row(sid).tunnel_token_hash == before.tunnel_token_hash  # untouched
        assert _edit_rows(sid) == []  # a refused edit leaves no record for anyone to read

        # Stopping the server without taking it over stays an admin lever, and it is recorded.
        rev = c.post(f"/admin/api/v1/servers/{sid}/revoke")
        assert rev.status_code == 200 and _row(sid).tunnel_token_hash is None
        assert "revoked its tunnel token" in _edit_rows(sid)[0].changes_json

        # The owner keeps all three.
    with TestClient(app) as o:
        _login_as(o, owner)
        assert o.patch(
            f"/admin/api/v1/servers/{sid}", json={"engine_url": OTHER_ENGINE}
        ).status_code == 200
        assert o.post(f"/admin/api/v1/servers/{sid}/regenerate-token").status_code == 200
        assert _row(sid).engine_url == OTHER_ENGINE
        assert _row(sid).tunnel_token_hash != before.tunnel_token_hash
        assert len(_edit_rows(sid)) == 1  # the owner's own edit adds nothing to the trail


def test_the_web_card_gives_an_admin_neither_the_connection_fields_nor_the_token_button():
    """#671: the reduced card now *shows* the owner-only fields, disabled, and still refuses every
    write through them — so the assertion moves from "absent" to "present and inert".

    The engine URL and the four flags render with the stored value and `disabled`, because an admin
    reading the fleet needs to see how those machines are wired; #243 stripped them out and left the
    configuration unreadable. What #243 actually enforces is unchanged and still checked here: the
    marker that makes those fields live (`full_settings`) is not rendered, a hand-crafted POST naming
    them — even with the owner's marker — is refused before anything is written, and the credential
    and the token mint stay withheld outright (a disabled password box would render empty whatever the
    stored key is, and Regenerate token destroys the owner's live agent rather than deferring).

    Wire protocols appear on every card as read-only text (#239), so no card has a protocol control
    to name at all."""
    _ensure_tables()
    owner = f"own-web-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid, connect_mode=ConnectMode.tunnel)
        server = _row(sid)

        card = _card(c.get("/servers").text, sid)
        # #671: shown, and shown inert — the stored URL is readable, the field is not writable.
        assert f'name="engine_url" value="{DEAD_ENGINE}" disabled' in card
        # The marker that would make those fields live is still absent, so a disabled field's value
        # cannot reach the handler.
        assert 'name="full_settings"' not in card
        # The credential is reported as state, never as a control — and never as a disabled one
        # either, because an empty password box would teach nothing about the stored key.
        assert 'name="upstream_api_key"' not in card
        assert 'name="protocols"' not in card
        assert "Regenerate token" not in card
        assert "belongs to another user" in card
        assert "shown so you can read how this server is configured" in card
        assert "Engine API key: <strong>stored</strong>" in card

        # The reduced form may lower the cap, and it lands.
        c.post(
            f"/servers/{sid}",
            data=_form(server, c, reduced=True, max_concurrent="3"),
            follow_redirects=False,
        )
        assert "Server updated." in c.get("/servers").text
        assert _row(sid).max_concurrent == 3

        # A field the reduced form does not render is *inert*, not merely unchecked: adding it to
        # the POST by hand changes nothing, because the handler only reads it when the marker that the
        # owner's form sends is present.
        c.post(
            f"/servers/{sid}",
            data=_form(server, c, reduced=True, engine_url=OTHER_ENGINE, max_concurrent="3"),
            follow_redirects=False,
        )
        assert "Server updated." in c.get("/servers").text
        assert _row(sid).engine_url == DEAD_ENGINE
        assert _row(sid).protocols_json == json.dumps(["anthropic", "openai"])

        # With the owner's marker the handler *would* write that field, so the authority rule refuses
        # the whole edit rather than applying the half it likes.
        c.post(
            f"/servers/{sid}",
            data=_form(server, c, engine_url=OTHER_ENGINE, max_concurrent="3"),
            follow_redirects=False,
        )
        assert "may change its engine URL, engine API key" in c.get("/servers").text
        assert _row(sid).engine_url == DEAD_ENGINE

        # Regenerate is not offered to the admin and refuses them anyway.
        c.post(f"/servers/{sid}/regenerate", data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert "may mint a fresh tunnel token" in c.get("/servers").text
        assert _row(sid).tunnel_token_hash == server.tunnel_token_hash  # untouched

    with TestClient(app) as o:
        _login_as(o, owner)
        card = _card(o.get("/servers").text, sid)
        assert 'name="engine_url"' in card and 'name="full_settings"' in card
        assert "Regenerate token" in card


def test_a_foreign_card_shows_the_owner_only_settings_disabled_and_saves_no_wrong_value():
    """#671: the fields #243 stripped out of a foreign card now render, disabled, carrying their
    stored value — so an administrator reading the fleet can see how those machines are wired.

    Two things are being pinned, and the second is the one that matters. First the presentation: each
    owner-only control is present, `disabled`, and showing the state its owner set. Then the
    consequence of showing them: a browser does not submit a disabled control, so a save made from
    this card must leave every one of those values exactly where it was. A greying that let a foreign
    card write `single_model_mode=false` or re-point the engine URL would be worse than the field
    being absent, because it would look permitted while doing something #243 refuses."""
    _ensure_tables()
    owner = f"own-ro-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        # single_model and nested both start True, so a foreign card that wrongly submitted them
        # unchecked would flip both — the failure this test exists to catch.
        sid = _seed_server(uid, connect_mode=ConnectMode.tunnel, single_model=True, nested=True)
        server = _row(sid)
        assert server.single_model_mode and server.allow_nested_router

        card = _card(c.get("/servers").text, sid)
        # The markup is normalised first: the template breaks an attribute onto its own line, and a
        # test that pinned the raw newline would be testing the template's indentation.
        flat = re.sub(r"\s+", " ", card)
        # The engine URL reads, with its stored value, and cannot be typed into.
        assert f'name="engine_url" value="{DEAD_ENGINE}" disabled' in flat
        # The three flags render as the boxes they are, checked as the owner left them, greyed.
        assert 'name="single_model_mode" value="true" checked disabled' in flat
        assert 'name="allow_nested_router" value="true" checked disabled' in flat
        # And the page says why they are grey, rather than leaving a dashed border unexplained.
        assert "shown so you can read how this server is configured" in card

        # The marker that makes those fields live is not on the card, so none of them can be written.
        assert 'name="full_settings"' not in card

        # A save from this card's own fields — what an admin may actually change — lands, and leaves
        # every disabled value untouched.
        form = _form(server, c, reduced=True, max_concurrent="2")
        form.pop("csrf_token")
        c.post(f"/servers/{sid}", data={**form, "csrf_token": _csrf(c)}, follow_redirects=False)
        after = _row(sid)
        assert after.max_concurrent == 2                       # the one thing the card may change
        assert after.engine_url == DEAD_ENGINE                 # disabled: unread by the handler
        assert after.single_model_mode is True                 # a disabled box submits nothing
        assert after.allow_nested_router is True
        assert after.name == server.name


def _css_declarations(selector: str) -> str:
    """The body of the first `style.css` rule naming `selector`.

    Deliberately a substring hunt rather than a CSS parser: what the callers ask is "does this rule say
    this", and a parser would let a rewrite of the rule satisfy the test by moving the declaration
    somewhere else. Pass a leading newline to anchor a short selector at the start of a line.
    """
    css = _CSS.read_text()
    if selector not in css:
        raise AssertionError(f"style.css has no rule naming {selector!r}")
    brace = css.index("{", css.index(selector))
    return css[brace + 1:css.index("}", brace)]


def test_a_field_that_is_not_the_admins_to_move_looks_not_movable():
    """#976: #671 greyed a foreign card's owner-only fields, and nothing on the screen showed it.

    #671's marker was a dashed border plus a `--well` fill — on a control whose *editable* neighbours
    are filled with `--well` and bordered in the same colour. Measured in Chromium on a rendered foreign
    card, the disabled engine URL and the editable Max concurrent box beside it came back with the same
    text colour rgb(23,29,38), the same fill rgb(238,241,245), and borders of the same colour
    rgb(214,219,228) differing only in dash pattern. One pixel of dash pattern is not a signal, and the
    maintainer's read of that card was the correct one: "nothing greys them out so it's visually clear
    they are read only".

    Pixels cannot be asserted from `TestClient`, so this pins the two things a suite can hold. First the
    markup each viewer is handed: the fields are `disabled` for the admin and editable for the owner,
    and the notice explaining them renders on the foreign card and not on the owner's own. Then the rule
    those `disabled` attributes meet, which must differ from what an editable field is painted with —
    not by dash pattern, but by giving up the well and the frame, by cursing the pointer, and by
    restoring the value's own text fill (Blink paints a disabled control's text at 33 % alpha once the
    native widget is gone, which is the trap that turned "grey it out" into "print nothing"). A checkbox
    gets an outline because it has no frame to take away, and an unchecked read-only box would otherwise
    be identical to an unchecked editable one.
    """
    _ensure_tables()
    owner = f"own-vis-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid, connect_mode=ConnectMode.direct, single_model=True)
        card = re.sub(r"\s+", " ", _card(c.get("/servers").text, sid))
        assert f'name="engine_url" value="{DEAD_ENGINE}" disabled' in card
        assert "readonly-note" in card, "a foreign card must carry the caption its inert fields need"
        assert "The greyed fields below are shown" in card

    with TestClient(app) as o:
        _login_as(o, owner)
        own = re.sub(r"\s+", " ", _card(o.get("/servers").text, sid))
    assert f'name="engine_url" value="{DEAD_ENGINE}"' in own
    assert f'name="engine_url" value="{DEAD_ENGINE}" disabled' not in own
    assert "readonly-note" not in own, "an owner's own card has no inert fields to caption"

    disabled = _css_declarations(".server-form input:disabled")
    assert "var(--well)" not in disabled, (
        "#671's no-op: every editable input is already filled with --well, so tinting a disabled one "
        "with the same variable was the difference nobody could see"
    )
    assert "background: transparent" in disabled and "border-radius: 0" in disabled
    assert "cursor: not-allowed" in disabled
    assert "-webkit-text-fill-color" in disabled, (
        "with the native widget gone, Blink's own :disabled rule paints the value at 33 % alpha"
    )
    assert "var(--well)" in _css_declarations("\ninput {"), (
        "the editable baseline above is only meaningful while an editable field still takes --well"
    )
    assert "outline" in _css_declarations('input[type="checkbox"]:disabled')


def test_a_foreign_card_never_orders_its_reader_to_do_the_owners_work():
    """#741: the copy on a card an admin may only read names the remedy without commanding it.

    #671 put the owner-only settings back on a foreign card, greyed. Two sentences there still spoke
    to the reader as though they could act: the plain-HTTP warning ended "*Set the URL to https://, or
    register the server in tunnel mode*", and the single-model tooltip explained "*saving with the box
    moved makes the value yours for good … a flag you have changed*". On that card the URL field is
    `disabled` and the box is `disabled` too, so both describe an action the reader cannot take, and
    "yours" addresses the wrong person — the confusion #671 set out to remove, in the one place the
    page deliberately explains itself.

    The information is right and stays: an admin who cannot re-point an engine still needs to know the
    link is plain HTTP, and still needs to know which flags the router inferred. What changed is the
    imperative and the second person. This pins both halves — the warning reads as a statement of what
    the URL *should* be, and the foreign tooltip drops the half about moving a box that is greyed —
    while the owner's own card keeps the full explanation, because there the reader can act.
    """
    _ensure_tables()
    owner = f"own-copy-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid, connect_mode=ConnectMode.direct, single_model=True, engine_key=True)

        # The warning only renders when the stored verdict says the transport is plain HTTP to a
        # public address; set the column directly rather than driving a save through the resolver.
        async def _flag() -> None:
            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(Server, sid)
                row.insecure_transport = True
                await session.commit()

        asyncio.run(_flag())

        card = _card(c.get("/servers").text, sid)
        flat = re.sub(r"\s+", " ", card)

        # The warning is present (the fact is worth showing) but no longer an order.
        assert "insecure transport" in card, "the warning must still render on a foreign card"
        assert "plain HTTP to a public address" in card
        assert "Set the URL to" not in flat, (
            "the foreign card must not command the reader to set the URL — the field is disabled"
        )
        assert "register the server in tunnel mode" not in flat, (
            "the foreign card must not command the reader to register the server — that is the owner's"
        )
        # The neutral phrasing replaces the imperative: what the URL *should* be, not a command.
        assert "should be registered in tunnel mode" in flat

        # The single-model tooltip on this card drops the half about moving a greyed box.
        assert "Saving with the box moved" not in flat, (
            "the foreign card's tooltip must not describe saving a box that is disabled"
        )
        assert "a flag you have changed" not in flat, (
            "the foreign card's tooltip must not address 'you have changed' — the reader changed nothing"
        )
        # The first half of the tooltip — what the mode *does* — is addressed to any reader and stays.
        assert "Run concurrent requests only for one model at a time" in flat

        # And the owner's own card keeps the full imperative explanation, because there it is actionable.
        with TestClient(app) as o:
            _login_as(o, owner)
            own_card = _card(o.get("/servers").text, sid)
            assert "Single-model mode" in own_card
            # The owner can move the box, so the tooltip's second half belongs on their card.
            assert "Saving with the box moved" in own_card or "Moving this box" in own_card


# --------------------------------------------------------------------------- B2: names
def test_an_admin_may_rename_a_foreign_server_and_the_rules_still_apply():
    """Answer B2: renaming is how a fleet gets identified, so an admin keeps it — with the slug and
    collision checks intact, and with the public-id consequence recorded for the owner to read."""
    _ensure_tables()
    owner = f"own-ren-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        other_sid = _seed_server(uid)
        old_name = _row(sid).name
        other_name = _row(other_sid).name

        bad = c.patch(f"/admin/api/v1/servers/{sid}", json={"name": "not a slug"})
        assert bad.status_code == 422
        clash = c.patch(f"/admin/api/v1/servers/{sid}", json={"name": other_name})
        assert clash.status_code == 409
        assert _row(sid).name == old_name

        new_name = f"renamed-{uuid.uuid4().hex[:8]}"
        ok = c.patch(
            f"/admin/api/v1/servers/{sid}", json={"name": new_name, "display_name": "rack two"}
        )
        assert ok.status_code == 200 and ok.json()["name"] == new_name
        row = _edit_rows(sid)[0]
        assert f"renamed '{old_name}' to '{new_name}'" in row.changes_json
        assert "rack two" in row.changes_json

        # The no-JavaScript name roll (#220) is an admin lever too; a typed name is not rollable.
        c.post(
            f"/servers/{sid}/roll-name", data={"csrf_token": _csrf(c)}, follow_redirects=False
        )
        assert "is a name you chose, not a generated one" in c.get("/servers").text
        assert _row(sid).name == new_name


# --------------------------------------------------------------------------- C3: reduce only
def test_an_admin_may_only_ask_less_of_someone_elses_machine():
    """Answer C3, field by field. Every widening is refused and changes nothing; every reduction is
    accepted; an unchanged echo of a field is not a touch (#194's precedent)."""
    _ensure_tables()
    owner = f"own-red-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)

        refused = [
            {"max_concurrent": 12},  # more admission slots
            {"single_model_mode": False},  # admits more models at once
            {"max_concurrent": 9, "single_model_mode": False},  # two widenings named in one refusal
            {"model_selection": ["alpha", "beta"]},  # un-hides `beta`
            {"model_access_mode": "blocklist"},  # allowlist → blocklist reveals everything else
        ]
        for body in refused:
            r = c.patch(f"/admin/api/v1/servers/{sid}", json=body)
            assert r.status_code == 403, (body, r.text)
            assert "reduce" in r.json()["detail"].lower() or "owner" in r.json()["detail"].lower()

        # A protocol is not a widening an authority rule has to weigh: #239 took the field off the
        # request body, so the schema refuses it with 422 before any ownership check runs.
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"protocols": ["openai"]})
        assert r.status_code == 422
        row = _row(sid)
        assert (row.max_concurrent, row.node_type.value, row.single_model_mode) == (8, "fast", True)
        assert row.model_access_mode.value == "allowlist"
        assert row.protocols_json == json.dumps(["anthropic", "openai"])
        assert _edit_rows(sid) == []

        # Node preference is monotonic-down: fast → auto → slow is a reduction, the other direction
        # asks a foreign machine for more traffic, so promoting `auto` to `fast` is refused.
        promote = _seed_server(uid, node="auto")
        assert c.patch(
            f"/admin/api/v1/servers/{promote}", json={"node_type": "fast"}
        ).status_code == 403
        assert _row(promote).node_type.value == "auto"
        assert c.patch(f"/admin/api/v1/servers/{promote}", json={"node_type": "slow"}).status_code == 200

        # Opening the nesting gate is refused while it is closed; closing it is the admin's lever.
        closed = _seed_server(uid, nested=False)
        assert c.patch(
            f"/admin/api/v1/servers/{closed}", json={"allow_nested_router": True}
        ).status_code == 403
        assert _row(closed).allow_nested_router is False

        accepted = [
            {"max_concurrent": 2},
            {"node_type": "slow"},
            {"single_model_mode": True},  # an echo of a flag already on
            {"allow_nested_router": False},
            {"model_access_mode": "disabled"},  # hides every model: pure reduction
        ]
        for body in accepted:
            r = c.patch(f"/admin/api/v1/servers/{sid}", json=body)
            assert r.status_code == 200, (body, r.text)
        row = _row(sid)
        assert (row.max_concurrent, row.node_type.value, row.allow_nested_router) == (2, "slow", False)

        # A read-modify-write round trip that echoes the row back is a no-op, not a widening.
        out = c.get(f"/admin/api/v1/servers/{sid}").json()
        echo = c.patch(
            f"/admin/api/v1/servers/{sid}",
            json={
                "engine_url": out["engine_url"],
                "max_concurrent": out["max_concurrent"],
                "node_type": out["node_type"],
                "model_access_mode": out["model_access_mode"],
                "model_selection": out["model_selection"],
                "single_model_mode": out["single_model_mode"],
                "allow_nested_router": out["allow_nested_router"],
            },
        )
        assert echo.status_code == 200, echo.text


def test_an_unlimited_cap_reads_as_the_widest_value_and_not_the_smallest():
    """#697: `0` is *no ceiling*, so C3 has to compare meanings rather than numbers.

    `0 > 2` is False, so the rule as written before #697 would have let an administrator turn a
    capped foreign machine into an uncapped one — the exact spending of resources its owner never
    authorised that C3 exists to refuse — while refusing to put a number on a machine its owner
    left unlimited, which is a reduction it should accept. Both directions, plus the echo.
    """
    _ensure_tables()
    owner = f"own-unlim-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)

        capped = _seed_server(uid, max_concurrent=2)
        r = c.patch(f"/admin/api/v1/servers/{capped}", json={"max_concurrent": 0})
        assert r.status_code == 403, r.text
        assert "unlimited" in r.json()["detail"], r.text
        assert _row(capped).max_concurrent == 2
        assert _edit_rows(capped) == []

        # Putting a number on somebody else's unlimited machine is asking *less* of it: allowed,
        # recorded like any other accepted foreign edit.
        free = _seed_server(uid, max_concurrent=0)
        # Echoing the value the row already holds is not a touch, and 0 is that value here.
        assert c.patch(f"/admin/api/v1/servers/{free}", json={"max_concurrent": 0}).status_code == 200
        assert _edit_rows(free) == []
        assert c.patch(f"/admin/api/v1/servers/{free}", json={"max_concurrent": 3}).status_code == 200
        assert _row(free).max_concurrent == 3
        assert any("unlimited (0) to 3" in change
                   for row in _edit_rows(free) for change in json.loads(row.changes_json))

        # Once an owner's unlimited machine has been capped, unlimited is again a widening: the same
        # rule, read from the other side of the reduction.
        assert c.patch(f"/admin/api/v1/servers/{free}", json={"max_concurrent": 0}).status_code == 403
        assert _row(free).max_concurrent == 3


# --------------------------------------------------------------------------- D: record + announce
def test_an_accepted_foreign_edit_is_recorded_read_by_the_owner_and_announced(monkeypatch):
    """Answer D: the owner sees who changed their server and what changed — on the card, through the
    API, and on the notification bus. An owner's own edit writes nothing, because nobody has to be
    told about it."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-rec-{uuid.uuid4().hex[:8]}"
    grantee = f"grn-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        gid = _create_user(c, grantee)
        sid = _seed_server(uid)
        _grant(sid, gid)
        name = _row(sid).name

        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 2}).status_code == 200
        assert c.post(f"/admin/api/v1/servers/{sid}/disable").status_code == 200
        asyncio.run(bus.drain())

        edits = [e for e in cap.events if e.event_name == "server_edited_by_admin"]
        assert len(edits) == 2
        assert edits[0].payload()["changes"] == ["max concurrent 8 to 2"]
        assert edits[0].payload()["server_name"] == name
        assert edits[0].payload()["actor_name"] == ADMIN_USER
        assert edits[1].payload()["changes"][0].startswith("took it out of rotation")

        trail = c.get(f"/admin/api/v1/servers/{sid}/edits").json()
        assert [e["actor_name"] for e in trail] == [ADMIN_USER, ADMIN_USER]  # newest first
        assert "took it out of rotation" in " ".join(trail[0]["changes"])
        assert "max concurrent 8 to 2" in " ".join(trail[1]["changes"])

    with TestClient(app) as o:
        _login_as(o, owner)
        # The owner reads their own history, and their own edit adds nothing to it.
        assert len(o.get(f"/admin/api/v1/servers/{sid}/edits").json()) == 2
        assert o.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 5}).status_code == 200
        assert len(o.get(f"/admin/api/v1/servers/{sid}/edits").json()) == 2
        card = _card(o.get("/servers").text, sid)
        assert "changed this server" in card
        assert "took it out of rotation" in card  # the card prints the newest change
        assert "You can put any of it back" in card

    with TestClient(app) as g:
        _login_as(g, grantee)
        # Being shared with a server does not make its operating history yours to read.
        assert g.get(f"/admin/api/v1/servers/{sid}/edits").status_code == 404


def test_deleting_a_foreign_server_is_recorded_and_stays_readable(monkeypatch):
    """Delete is the least recoverable thing an admin can do to someone else's machine, so it must be
    the most findable: the row survives the tombstone, and the trail does too."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-del-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)

        assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204
        asyncio.run(bus.drain())
        recorded = [e for e in cap.events if e.event_name == "server_edited_by_admin"]
        assert len(recorded) == 1
        assert "deleted the server" in recorded[0].payload()["changes"][0]

        trail = c.get(f"/admin/api/v1/servers/{sid}/edits").json()
        assert len(trail) == 1 and "deleted the server" in " ".join(trail[0]["changes"])

    with TestClient(app) as o:
        _login_as(o, owner)
        # A tombstoned server still answers `/edits` for its owner — that is the point of keeping it.
        assert o.get(f"/admin/api/v1/servers/{sid}/edits").status_code == 200


def test_turning_off_the_notification_keeps_the_record(monkeypatch):
    """D is two things: a durable row and a notice. Switching the notice off must not erase the row,
    because the owner still needs to be able to find out."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-flag-{uuid.uuid4().hex[:8]}"
    with _settings(notify_server_edit_enabled=False), TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 3}).status_code == 200
        asyncio.run(bus.drain())
        assert cap.events == []
        assert len(_edit_rows(sid)) == 1


# --------------------------------------------------------------------------- bulk config import
def test_a_config_import_may_only_reduce_a_foreign_server_and_says_what_it_skipped(capfd):
    """The importer is a third write surface. #141's rule there is skip-and-log rather than fail the
    entry, so #243 follows the same shape: the reductions land, the widening is logged and skipped,
    and the applied part is recorded as an admin edit."""
    _ensure_tables()
    owner = f"own-cfg-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        name = _row(sid).name

        r = c.post(
            "/admin/api/v1/config",
            json={"servers": [{
                "name": name, "connect_mode": "direct", "engine_url": OTHER_ENGINE,
                "max_concurrent": 16, "display_name": "from config",
            }]},
        )
        assert r.status_code == 200
        assert r.json()["servers_updated"] == 1
        row = _row(sid)
        assert row.engine_url == DEAD_ENGINE, "an import may not re-point a foreign engine"
        assert row.max_concurrent == 8, "an import may not raise a foreign cap"
        assert row.display_name == "from config", "labels stay editable (#243 B2)"

        logged = capfd.readouterr().out
        assert "config_server_field_skipped" in logged
        assert "admin_edited_foreign_server" in logged

        # The same entry against the admin's own server applies everything.
        mine = _seed_server(_user_id_by_name(ADMIN_USER))
        r = c.post(
            "/admin/api/v1/config",
            json={"servers": [{
                "name": _row(mine).name, "connect_mode": "direct", "engine_url": OTHER_ENGINE,
                "max_concurrent": 16,
            }]},
        )
        assert r.status_code == 200
        assert _row(mine).max_concurrent == 16 and _row(mine).engine_url == OTHER_ENGINE
        assert _edit_rows(mine) == []  # the owner's own import is not an event worth telling anyone


# --------------------------------------------------------------------------- D's second leg: per-model defaults
#
# #150 left `/model-params` owner-or-admin, and the 2026-10-30 review kept that — a generation default
# changes how well a model answers, not what someone's machine is allowed to do. What D adds is that an
# accepted write by a non-owner stops being silent: it lands in the same `serveredit` trail as a server
# PATCH, names the model and each value that moved, and is announced on the same bus. Prices are the
# other half of that review and are stricter (#243's "A, strict"): see `test_model_costs_rest.py`.
def _model_rows(server_id: int) -> dict[str, int]:
    """The model rows of a seeded server, by engine id — a params edit addresses a row id, not a name."""

    async def _go() -> dict[str, int]:
        factory = get_session_factory()
        async with factory() as session:
            rows = (
                await session.exec(select(ServerModel).where(ServerModel.server_id == server_id))
            ).all()
            return {r.model_id: r.id for r in rows}

    return asyncio.run(_go())


def _stored_params(row_id: int) -> dict:
    async def _go() -> dict:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(ServerModel, row_id)
            return stored_params(row)

    return asyncio.run(_go())


def _give_params(row_id: int, blob: dict) -> None:
    """Start a row from a known stored blob, so a test asserts on the *difference* an edit made rather
    than on a state it produced through the route under test."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(ServerModel, row_id)
            row.params_json = json.dumps(blob)
            session.add(row)
            await session.commit()

    asyncio.run(_go())


def _params_changes(server_id: int) -> list[list[str]]:
    """Each recorded row's change lines, oldest first — the shape the trail prints to an owner."""
    return [json.loads(e.changes_json) for e in _edit_rows(server_id)]


def test_an_admin_who_retunes_someone_elses_model_is_recorded_and_announced(monkeypatch):
    """D applied to a model row: the owner sees which model an administrator retuned and by how much.

    Naming the model is the whole point — a server's trail mixes server-level changes with per-model
    ones, and "temperature changed" on a three-model machine is not actionable.
    """
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-par-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid, model_ids=("alpha", "beta"))
        alpha = _model_rows(sid)["alpha"]
        _give_params(alpha, {"temperature": 0.2, "top_p": 0.9})
        name = _row(sid).name

        assert c.patch(f"/admin/api/v1/model-params/{alpha}",
                       json={"params": {"temperature": 0.7}}).status_code == 200
        asyncio.run(bus.drain())
        assert _stored_params(alpha) == {"temperature": 0.7}

        lines = _params_changes(sid)[0]
        assert any("model 'alpha'" in line for line in lines)
        assert any("temperature 0.2 → 0.7" in line for line in lines), \
            "the owner reads the old and the new value, not just 'temperature changed'"
        assert any("top_p" in line for line in lines), \
            "a key the edit dropped is said, because silently losing it is the surprising half"

        trail = c.get(f"/admin/api/v1/servers/{sid}/edits").json()
        assert trail[0]["actor_name"] == ADMIN_USER
        assert "temperature 0.2 → 0.7" in " ".join(trail[0]["changes"])

        notice = [e for e in cap.events if e.event_name == "server_edited_by_admin"]
        assert len(notice) == 1
        assert notice[0].payload()["server_name"] == name
        assert "temperature 0.2 → 0.7" in " ".join(notice[0].payload()["changes"])

    with TestClient(app) as o:
        _login_as(o, owner)
        # The owner's own retune is not an event worth telling anybody about.
        assert o.patch(f"/admin/api/v1/model-params/{alpha}",
                       json={"params": {"temperature": 1.0}}).status_code == 200
        assert len(_edit_rows(sid)) == 1
        assert "temperature 0.2 → 0.7" in _card(o.get("/servers").text, sid)


def test_a_params_write_that_changes_no_value_records_nothing(monkeypatch):
    """A round-trip echo — a script re-PUTting the blob it just read — must not fill a trail with
    entries that changed nothing. Same rule as an unchanged `enabled` PATCH (#194) and a no-op server
    edit."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-echo-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        alpha = _model_rows(sid)["alpha"]
        _give_params(alpha, {"temperature": 0.5})

        echoed = c.get("/admin/api/v1/model-params").json()
        body = next(r for r in echoed if r["id"] == alpha)["params"]
        assert c.patch(f"/admin/api/v1/model-params/{alpha}", json={"params": body}).status_code == 200
        asyncio.run(bus.drain())

        assert _edit_rows(sid) == []
        assert cap.events == []


def test_clearing_someone_elses_defaults_is_recorded_as_a_clear():
    """`params: null` is a deliberate removal, and an owner reading the trail has to be able to tell it
    apart from a retune — the keys are gone, not changed."""
    _ensure_tables()
    owner = f"own-clear-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        alpha = _model_rows(sid)["alpha"]
        _give_params(alpha, {"temperature": 0.5, "top_k": 5})

        assert c.patch(f"/admin/api/v1/model-params/{alpha}", json={"params": None}).status_code == 200
        assert _stored_params(alpha) == {}
        assert _params_changes(sid) == [["cleared the generation defaults of model 'alpha'"]]


def test_copying_defaults_onto_someone_elses_model_names_both_models():
    """The copy affordance moves a whole blob between rows, possibly across owners, so the record
    belongs to the server whose model was overwritten and says where the values came from."""
    _ensure_tables()
    owner = f"own-copy-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        theirs = _seed_server(uid, model_ids=("theirs",))
        mine = _seed_server(_user_id_by_name(ADMIN_USER), model_ids=("mine",))
        source = _model_rows(mine)["mine"]
        target = _model_rows(theirs)["theirs"]
        _give_params(source, {"temperature": 0.9, "max_tokens": 2048})

        assert c.post(f"/admin/api/v1/model-params/{target}/copy",
                      json={"copy_from": source}).status_code == 200
        assert _stored_params(target) == {"temperature": 0.9, "max_tokens": 2048}

        assert _edit_rows(mine) == [], "the source's server lost nothing, so it says nothing"
        lines = _params_changes(theirs)[0]
        assert any(line.startswith("set the generation defaults of model 'theirs'") for line in lines)
        assert any("copied the defaults of 'mine' on" in line for line in lines), \
            "the owner learns which model an administrator's values came from, and from which box"


def test_applying_defaults_across_a_foreign_server_records_the_models_that_moved():
    """One click overwrites every other model's defaults on someone's machine at once, so the record
    names the models it touched. A second click that changes nothing records nothing."""
    _ensure_tables()
    owner = f"own-apply-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid, model_ids=("alpha", "beta", "gamma"))
        rows = _model_rows(sid)
        _give_params(rows["alpha"], {"temperature": 0.5})
        _give_params(rows["beta"], {"temperature": 0.1})

        assert c.post(f"/admin/api/v1/model-params/{rows['alpha']}/apply-to-server").status_code == 200
        assert c.post(f"/admin/api/v1/model-params/{rows['alpha']}/apply-to-server").status_code == 200

        lines = _params_changes(sid)
        assert len(lines) == 1, "an apply that copied an identical blob changed nothing, so it says nothing"
        assert "applied model 'alpha' defaults to 2 other model(s)" in lines[0][0]
        assert "beta" in lines[0][0] and "gamma" in lines[0][0]


def test_the_params_page_records_an_admin_s_save_copy_and_apply(monkeypatch):
    """The SSR page is a separate handler per action, so each leg needs its own check: D is only real
    if a browser retune reaches the same trail as a scripted one."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-page-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid, model_ids=("alpha", "beta", "gamma"))
        rows = _model_rows(sid)
        _give_params(rows["alpha"], {"temperature": 0.3})

        assert c.post(f"/model-params/{rows['alpha']}",
                      data={"f_temperature": "0.8", "csrf_token": _csrf(c)},
                      follow_redirects=False).status_code == 303
        assert _stored_params(rows["alpha"]) == {"temperature": 0.8}

        assert c.post(f"/model-params/{rows['beta']}/copy",
                      data={"copy_from": str(rows["alpha"]), "csrf_token": _csrf(c)},
                      follow_redirects=False).status_code == 303
        assert c.post(f"/model-params/{rows['alpha']}/apply",
                      data={"csrf_token": _csrf(c)}, follow_redirects=False).status_code == 303
        asyncio.run(bus.drain())

        lines = _params_changes(sid)
        assert len(lines) == 3
        assert any("temperature 0.3 → 0.8" in line for line in lines[0])
        assert any(line.startswith("copied the defaults of 'alpha'") for line in lines[1])
        assert lines[2] == ["applied model 'alpha' defaults to 1 other model(s): gamma"], \
            "beta already held the copied blob, so the record names only the model that actually moved"
        assert len([e for e in cap.events if e.event_name == "server_edited_by_admin"]) == 3

    with TestClient(app) as o:
        _login_as(o, owner)
        # An owner editing their own model through the page fills nobody's history.
        assert o.post(f"/model-params/{rows['alpha']}",
                      data={"f_temperature": "0.9", "csrf_token": _csrf(o)},
                      follow_redirects=False).status_code == 303
        assert len(_edit_rows(sid)) == 3


# --------------------------------------------------------------------------- credentials in a stored URL (#275)
CRED_ENGINE = "http://enguser:url-pass-7Gm2@127.0.0.1:59999"


def _seed_credential_url_server(owner_id: int) -> int:
    """A row written *before* the guard refused credentials in `engine_url`.

    Written straight to the database because no save surface accepts this shape any more — and a
    row that already holds a password is exactly what the reporting surfaces have to cope with.
    """
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner_id, name=f"cred-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.direct, engine_url=CRED_ENGINE,
                model_access_mode="allowlist", model_selection_json=json.dumps(["alpha"]),
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def test_an_edit_line_never_names_the_password_in_a_stored_engine_url() -> None:
    """#243 D's sentence is durable, rendered, and announced — so it must not carry a password.

    `describe()`'s output is written into `serveredit.changes_json`, shown on the server's edit page,
    and put on the `server_edited_by_admin` notification payload. A row written before #275 refused
    `user:password@` holds a password in `engine_url`, so quoting the old URL verbatim published it
    to all three at once. Now reported as host and path, the same way the engine API key line says
    "replaced" rather than echoing the key.
    """
    with TestClient(app) as c:
        _login(c)
        admin = c.get("/admin/api/v1/me").json()["id"]

    sid = _seed_credential_url_server(admin)

    async def _go() -> list[str]:
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, sid)
            assert srv is not None
            return describe(await snapshot(session, srv), ServerChanges(engine_url=DEAD_ENGINE))

    lines = asyncio.run(_go())
    named = [line for line in lines if line.startswith("engine URL")]
    assert len(named) == 1, lines
    assert "url-pass-7Gm2" not in named[0], named[0]
    assert "enguser" not in named[0], named[0]
    assert "http://127.0.0.1:59999" in named[0], named[0]  # which endpoint, without the credential
    assert "url-pass-7Gm2" not in " ".join(lines), lines

    event = ServerEditedByAdmin(server_id=sid, server_name="cred", actor_name="admin", changes=lines)
    assert "url-pass-7Gm2" not in json.dumps(event.payload())
    assert "url-pass-7Gm2" not in event.headline()
