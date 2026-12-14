"""#220: roll a fresh generated server name after registration.

#207 gave a server a `<Verb>-<Creature>` name once, at registration, and never again: afterwards
the only way to get another generated name was to type one by hand, which is easy to get wrong and
easy to collide with. This is the regenerate control, and the contract that makes it safe:

* the name comes from the router (`GET /servers/name-suggestion`), not from a browser-side
  generator, so the word list and the namespace rules stay in one place — an answer must be free
  against BOTH halves of the shared `<prefix>/<rest>` namespace and must walk the `-2` counter
  (`name_checks.free_server_name`), exactly like registration does.
* a name the operator typed is never **renamed by the router on its own**. The dice is offered for any
  name and only fills the Name box — #346 widened it, because gating it on the generated shape left a
  hand-typed server with no way to ask for a generated name. The no-JS form, which commits the rename
  on click, stays generated-only and its POST refuses anything else.
* the name is the `<server>/` half of every public model id, so renaming moves ids clients already
  have. The card says so before saving, and the rename's flash says it after.
* #346's other half is the same button on the boxes that are **labels** — the instance name on
  Settings → Branding and a server's Display name. Those ask `GET /labels/name-suggestion`, which
  answers a space-joined `<Verb> <Creature>` and consults no database: a label is not a namespace
  prefix, cannot collide, and moves no public id, so it carries neither the warning nor the confirm
  the name box has.

JavaScript cannot run under TestClient, so the dice's wiring is asserted as served `/static/ui.js`
content (as in `test_server_page_settings.py`), while everything the server renders and enforces is
asserted on the page itself.
"""
from __future__ import annotations

import asyncio
import html
import os
import re
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

import buncha_ai.admin.name_checks as name_checks
from buncha_ai import models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerModel, User
from buncha_ai.names import CREATURES, VERBS, is_generated_name, is_slug
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


def _login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _generated(pair: str) -> str:
    """A unique name of the *generated* shape: `<Verb>-<Creature>-<counter>`.

    The counter has to be digits — `is_generated_name` reads a non-numeric third part as a name the
    operator typed, which is the separate refuse case this file also pins.
    """
    return f"{pair}-{100_000 + uuid.uuid4().int % 900_000}"


def _ensure_admin() -> int:
    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            return admin.id  # type: ignore[return-value]

    return asyncio.run(_go())


def _insert_server(name: str, owner_id: int, model_id: str | None = None) -> int:
    """A tunnel server row, optionally with one advertised model (for the public-id checks)."""
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            server = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.tunnel,
                            engine_url=DEAD_ENGINE)
            session.add(server)
            await session.commit()
            await session.refresh(server)
            if model_id is not None:
                session.add(ServerModel(server_id=server.id, model_id=model_id))
                await session.commit()
            return server.id  # type: ignore[return-value]

    return asyncio.run(_go())


def _add_user(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            user = User(username=username, password_hash=hash_password(f"{username}-pw-1234"))
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id  # type: ignore[return-value]

    return asyncio.run(_go())


def _drop(user_id: int) -> None:
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            await session.delete(user)
            await session.commit()

    asyncio.run(_go())


def _server_name(server_id: int) -> str:
    async def _go() -> str:
        factory = get_session_factory()
        async with factory() as session:
            server = await session.get(Server, server_id)
            assert server is not None
            return server.name

    return asyncio.run(_go())


def _active_names() -> list[str]:
    async def _go() -> list[str]:
        factory = get_session_factory()
        async with factory() as session:
            rows = (await session.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
            return [r.name for r in rows]

    return asyncio.run(_go())


def _card_window(page: str, server_name: str) -> str:
    """One live server card: from its heading to the next card, so an assertion is about this card."""
    start = page.find(f"<strong>{server_name}</strong>")
    assert start != -1, f"{server_name} card missing"
    ends = [i for i in (page.find('class="card server-card server-row"', start + 1),
                        page.find('class="card server-card server-deleted"', start + 1)) if i != -1]
    return page[start:min(ends)] if ends else page[start:]


def _register_form(page: str) -> str:
    start = page.index('<form method="post" action="/servers" class="card">')
    return page[start:page.index("</form>", start)]


# --------------------------------------------------------------------------- the suggestion endpoint
def test_suggestion_requires_login():
    with TestClient(app) as c:
        r = c.get("/servers/name-suggestion")
        assert r.status_code == 401, r.status_code
        assert "login" in r.json()["detail"]


def test_suggestion_is_generated_free_and_creates_nothing():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        before = _active_names()
        name = c.get("/servers/name-suggestion").json()["name"]
        assert is_generated_name(name) and is_slug(name), name
        assert name not in _active_names(), "the answer must already be free"
        assert _active_names() == before, "asking for a name must not reserve or create anything"

        # Claim it, and the next answer must be a different free name rather than the same one.
        taken = c.post("/admin/api/v1/servers", json={"name": name, "connect_mode": "tunnel"})
        assert taken.status_code == 201, taken.text
        try:
            again = c.get("/servers/name-suggestion").json()["name"]
            assert again != name
            assert again not in _active_names()
        finally:
            assert c.delete(f"/admin/api/v1/servers/{taken.json()['id']}").status_code == 204


def test_suggestion_counters_a_taken_pair_like_registration_does(monkeypatch):
    """The same namespace rules as create: a live username blocks the pair, the counter resolves it."""
    _ensure_admin()
    taken = "Galloping-Goliath"
    monkeypatch.setattr(name_checks, "suggested_server_name", lambda rng=None: taken)
    user_id = _add_user(taken)
    try:
        with TestClient(app) as c:
            _login(c)
            assert c.get("/servers/name-suggestion").json()["name"] == f"{taken}-2"
    finally:
        _drop(user_id)


def test_suggestion_works_with_a_bearer_admin_token():
    """Page handlers accept the bearer path too, so an agent can pick a name before it PATCHes one."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        raw = c.post("/admin/api/v1/tokens", json={"name": "name-picker-220"}).json()["token"]
        anon = TestClient(app)
        assert anon.get("/servers/name-suggestion").status_code == 401
        named = anon.get("/servers/name-suggestion", headers={"Authorization": f"Bearer {raw}"})
        assert named.status_code == 200, named.text
        assert is_generated_name(named.json()["name"])


# --------------------------------------------------------------------------- the label suggestion (#346)
def _label_dice(window: str, target: str) -> str:
    """The dice button that fills a given box, or a failure naming that box."""
    match = re.search(rf'<button[^>]*data-target="{target}"[^>]*>', window)
    assert match is not None, f"no dice button targets {target}"
    return match.group(0)


def test_the_label_suggestion_requires_login():
    with TestClient(app) as c:
        r = c.get("/labels/name-suggestion")
        assert r.status_code == 401, r.status_code
        assert "login" in r.json()["detail"]


def test_the_label_suggestion_is_spaced_and_asks_nothing_of_the_database():
    """The label answer is a spaced pair, and unlike the name answer it is never uniqueness-checked.

    `/servers/name-suggestion` must be free against both halves of the shared `<prefix>/<rest>`
    namespace and walk the `-2` counter, because that name is what clients address. A label is not a
    prefix and cannot collide, so handing the same pair out twice is correct rather than a bug — and
    a `-2` suffix would be wrong there: it is a namespace artefact, and a label ending in a counter
    reads like a database row. Nothing is written by either answer.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        before = _active_names()
        answers = [c.get("/labels/name-suggestion").json()["name"] for _ in range(30)]
        assert _active_names() == before, "asking for a label must not reserve or create anything"
        for label in answers:
            verb, creature = label.split(" ")
            assert verb in VERBS and creature in CREATURES, label
            assert not is_slug(label), "the label answer arrived in the slug form"
            assert not is_generated_name(label), "a label is not a generated server name"
            assert not re.search(r"-\d+$", label), f"a namespace counter leaked into a label: {label}"
        assert len(set(answers)) > 1, "the word list must not be fixed"


def test_the_label_suggestion_works_with_a_bearer_admin_token():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        raw = c.post("/admin/api/v1/tokens", json={"name": "label-picker-346"}).json()["token"]
        anon = TestClient(app)
        assert anon.get("/labels/name-suggestion").status_code == 401
        named = anon.get("/labels/name-suggestion", headers={"Authorization": f"Bearer {raw}"})
        assert named.status_code == 200, named.text
        assert " " in named.json()["name"]


# --------------------------------------------------------------------------- what the card offers
def test_a_generated_name_offers_the_dice_and_states_the_consequence():
    admin_id = _ensure_admin()
    name = _generated("Leaping-Unicorn")
    sid = _insert_server(name, admin_id)
    with TestClient(app) as c:
        _login(c)
        card = _card_window(c.get("/servers").text, name)
        assert f'id="server-name-{sid}"' in card
        assert f'data-current-name="{name}"' in card
        # The dice arrives hidden; ui.js reveals it, and only it knows the endpoint to ask.
        dice = re.search(r"<button[^>]*data-roll-name[^>]*>", card).group(0)
        assert "hidden" in dice and 'data-endpoint="/servers/name-suggestion"' in dice
        assert f'data-target="server-name-{sid}"' in dice
        # The consequence is spelled out with the current prefix, and the slot for the new one.
        warning = re.search(r'<p class="hint span-all roll-name-warning"[^>]*hidden>(.*?)</p>', card,
                            re.S).group(1)
        assert "public-id prefix" in warning and f"{name}/&lt;model&gt;" in warning
        assert "data-new-name" in warning
        # The no-JS path: the same action as a plain POST in the card's action row.
        assert f'action="/servers/{sid}/roll-name"' in card
        assert "roll-name-fallback" in card


def test_a_hand_chosen_name_offers_the_dice_but_not_the_immediate_rename():
    """#346, and the asymmetry #220 must not lose. The dice is offered for every name: it only
    *fills* the Name box, so offering it cannot replace a name the operator chose — typing a new slug
    into that box was always allowed. #220 had gated it on `is_generated_name`, which left every
    hand-typed server (`2080ti`, `5700xt`) with no way to ask for a generated name at all, and that is
    the report this ticket is. The no-JS form stays generated-only, because clicking it *commits* the
    rename — that is where #207's rule about a chosen name actually applies — and its handler keeps
    refusing a typed name."""
    admin_id = _ensure_admin()
    name = f"my-vllm-{uuid.uuid4().hex[:6]}"
    sid = _insert_server(name, admin_id)
    grandfathered = f"Old Named Server {uuid.uuid4().hex[:6]}"
    sid2 = _insert_server(grandfathered, admin_id)
    with TestClient(app) as c:
        _login(c)
        page = c.get("/servers").text
        for label, server_id in ((name, sid), (grandfathered, sid2)):
            card = _card_window(page, label)
            dice = re.search(r"<button[^>]*data-roll-name[^>]*>", card).group(0)
            assert f'data-target="server-name-{server_id}"' in dice, label
            assert "hidden" in dice, "ui.js reveals it, as on a generated name's card"
            assert 'data-endpoint="/servers/name-suggestion"' in dice, label
            assert f'data-warning="server-name-warning-{server_id}"' in dice, label
            # The public-id consequence is stated with THIS server's prefix, ready for the rolled name.
            warning = re.search(
                rf'<p class="hint span-all roll-name-warning" id="server-name-warning-{server_id}"'
                r'[^>]*hidden>(.*?)</p>', card, re.S).group(1)
            assert "public-id prefix" in warning and f"{label}/&lt;model&gt;" in warning, label
            assert "data-new-name" in warning, label
            # The card also says a name may be typed or rolled — no JS required to do the first.
            assert "Type any slug you like" in card, label
            # The immediate rename stays generated-only, in markup and in the handler.
            assert "roll-name-fallback" not in card, label
            assert f'action="/servers/{server_id}/roll-name"' not in card, label
        for server_id in (sid, sid2):
            refused = c.post(f"/servers/{server_id}/roll-name", data={"csrf_token": _csrf(c)},
                             follow_redirects=False)
            assert refused.status_code == 303
        page = html.unescape(c.get("/servers").text)
        assert "is a name you chose, not a generated one" in page
        assert _server_name(sid) == name and _server_name(sid2) == grandfathered
        for server_id in (sid, sid2):
            assert c.delete(f"/admin/api/v1/servers/{server_id}").status_code == 204


def test_the_registration_form_can_re_roll_its_suggestion():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        form = _register_form(c.get("/servers").text)
        input_id = re.search(r'<input id="([^"]+)" name="name"', form).group(1)
        dice = re.search(r"<button[^>]*data-roll-name[^>]*>", form).group(0)
        assert f'data-target="{input_id}"' in dice, "the dice must write into the name box"
        assert 'data-endpoint="/servers/name-suggestion"' in dice
        assert "hidden" in dice
        # Re-rolling before submit changes no client's ids, so there is nothing to warn about —
        # and #207's blank-means-generated fallback stays the no-JS answer.
        assert "data-warning" not in dice
        assert "Leave it blank to register with a generated name" in form


def test_the_closed_register_card_says_a_name_can_be_rolled():
    """#346 item 3: the form sits inside a `<details>` closed by default (#95) and the dice is a JS
    control, so an operator who never opens that section concludes the generator does not exist — which
    is the report this ticket is. The `<summary>` therefore carries the #140 `substate` shape saying a
    name is pre-filled and Regenerate name rolls another: that line renders while the section is still shut, the only
    place an operator who does not open it can read it. Opening it leaves the intro to say how."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/servers").text
    start = page.index("<summary>Register a server")
    head = page[start:page.index("</summary>", start)]
    assert "Regenerate name" in head and "pre-filled" in head, head
    assert 'class="muted substate"' in head, "the #140 collapsed-state shape, as on the card subsections"
    intro = page[page.index("</summary>", start):
                 page.index('<form method="post" action="/servers" class="card">', start)]
    assert "Regenerate name" in intro, intro[:300]
    assert "pre-filled" in intro, "the line has to say a name is already there"
    assert "blank" in intro, "#207's blank-means-generated fallback stays stated"


def test_the_registration_form_offers_a_label_dice_and_a_spaced_placeholder():
    """#346: the label box gets its own dice, and its placeholder is the spaced pair.

    Before this the only regenerate button on the page wrote into the slug box, so the label an operator actually
    reads had no generator, and the placeholder shown in it was `Galloping-Goliath` — a hostname in a
    box whose own hint says spaces are fine. #814's one-line ruling moved that sentence from the hint
    line into the box's tooltip; the fact still has to reach the form, so this pins it there.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        form = _register_form(c.get("/servers").text)
        dice = _label_dice(form, "register-display-name")
        assert "hidden" in dice, "ui.js reveals it once the click has an answer"
        assert 'data-endpoint="/labels/name-suggestion"' in dice
        assert "data-warning" not in dice, "a label moves no public id, so there is nothing to warn about"
        placeholder = re.search(
            r'<input id="register-display-name"[^>]*placeholder="([^"]*)"', form
        ).group(1)
        verb, creature = placeholder.split(" ")
        assert verb in VERBS and creature in CREATURES, placeholder
        # #814: the fact moved from the one-line hint into the box's tooltip — it still has to
        # reach the form, and the tooltip is where the ruling sent it.
        title = re.search(r'<input id="register-display-name"[^>]*title="([^"]*)"', form).group(1)
        assert "Spaces are fine" in title


def test_each_server_card_offers_a_label_dice_beside_the_name_dice():
    """Two dice per card, and only one of them is allowed to warn about public ids."""
    admin_id = _ensure_admin()
    name = _generated("Prancing-Ostrich")
    sid = _insert_server(name, admin_id)
    try:
        with TestClient(app) as c:
            _login(c)
            card = _card_window(c.get("/servers").text, name)
            assert f'id="server-display-name-{sid}"' in card, "the label box needs an id to be targeted"
            label_dice = _label_dice(card, f"server-display-name-{sid}")
            assert "hidden" in label_dice
            assert 'data-endpoint="/labels/name-suggestion"' in label_dice
            assert "data-warning" not in label_dice
            # The identity box keeps the first dice and the public-id warning: relabelling must not
            # borrow that wording, and renaming must not lose it.
            name_dice = re.search(r"<button[^>]*data-roll-name[^>]*>", card).group(0)
            assert f'data-target="server-name-{sid}"' in name_dice
            assert 'data-endpoint="/servers/name-suggestion"' in name_dice
            assert f'data-warning="server-name-warning-{sid}"' in name_dice
            assert card.index(name_dice) < card.index(label_dice)
            assert "Roll a generated label" in card
    finally:
        with TestClient(app) as c:
            _login(c)
            assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204


def test_the_instance_name_box_on_settings_offers_the_label_dice():
    """#346: the instance name is the only Branding field that is a label, so it is the only one rolled.

    The dice writes into the box and saves nothing — `ui.js` fires the `input` event that reveals the
    #74 Save bar, and the inline Save below is still the no-JS path. `ui_locale` is a language code,
    not a name, so giving it a generator would invite an operator to roll nonsense into it.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings").text
        start = page.index("<h2>Branding</h2>")
        branding = page[start:page.index("<h2>Tunnel command", start)]
        dice = _label_dice(branding, "server_name")
        assert "hidden" in dice and 'data-endpoint="/labels/name-suggestion"' in dice
        assert 'data-target="ui_locale"' not in branding
        assert page.count('data-endpoint="/labels/name-suggestion"') == 1, (
            "the instance name is the only label among the page's settings controls"
        )


def test_the_dice_is_wired_in_the_served_script():
    """The JS half cannot run under TestClient, so its wiring is asserted as served content."""
    with TestClient(app) as c:
        script = c.get("/static/ui.js").text
    for fragment in ("data-roll-name", "roll-name-fallback", "data-new-name",
                     "data-current-name", "window.confirm"):
        assert fragment in script, fragment
    assert "form.remove()" in script, "the dice supersedes the no-JS rename form"
    # #346: writing `value` from script fires no event, and the Settings page reveals its #74 Save bar
    # on a bubbling `input`. Without this the instance-name dice fills the box and the page still
    # looks unchanged.
    assert 'new Event("input", { bubbles: true })' in script


# --------------------------------------------------------------------------- the no-JS rename path
def test_rolling_a_name_renames_and_reports_the_public_id_move():
    admin_id = _ensure_admin()
    old = _generated("Galloping-Goliath")
    model = "qwen3.5-4b"
    sid = _insert_server(old, admin_id, model)
    with TestClient(app) as c:
        _login(c)
        before = [m["public_id"] for m in c.get(f"/admin/api/v1/servers/{sid}/models").json()]
        assert before == [f"{old}/{model}"]

        r = c.post(f"/servers/{sid}/roll-name", data={"csrf_token": _csrf(c)},
                   follow_redirects=True)
        assert r.status_code == 200, r.status_code
        page = html.unescape(r.text)
        assert "flash-success" in page
        assert f"Renamed '{old}' to" in page, page[:600]
        assert f"{old}/<model>" in page, "the flash must say what breaks for clients"

        new = _server_name(sid)
        assert new != old and is_generated_name(new) and is_slug(new), new
        assert _active_names().count(new) == 1, "the rolled name must not collide"
        after = [m["public_id"] for m in c.get(f"/admin/api/v1/servers/{sid}/models").json()]
        assert after == [f"{new}/{model}"], "the advertised ids move with the prefix"
        assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204


def test_rolling_refuses_a_name_the_operator_chose():
    admin_id = _ensure_admin()
    name = f"studio-mac-{uuid.uuid4().hex[:6]}"
    sid = _insert_server(name, admin_id)
    with TestClient(app) as c:
        _login(c)
        r = c.post(f"/servers/{sid}/roll-name", data={"csrf_token": _csrf(c)},
                   follow_redirects=True)
        page = html.unescape(r.text)
        assert "flash-error" in page, page[:600]
        assert "a name you chose, not a generated one" in page
        assert _server_name(sid) == name, "a chosen name is never replaced silently"
        assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204


def test_rolling_requires_the_owner_or_an_admin():
    admin_id = _ensure_admin()
    other = _generated("Leaping-Octopus")
    sid = _insert_server(other, admin_id)
    username = f"roller-{uuid.uuid4().hex[:6]}"
    user_id = _add_user(username)
    try:
        with TestClient(app) as c:
            _login(c, username, f"{username}-pw-1234")
            r = c.post(f"/servers/{sid}/roll-name", data={"csrf_token": _csrf(c)},
                       follow_redirects=True)
            assert "Server not found." in html.unescape(r.text)
            assert _server_name(sid) == other, "another operator's server is not yours to rename"
        with TestClient(app) as c:
            _login(c)
            # The owner path still needs a matching CSRF token: a forged form must not rename.
            bad = c.post(f"/servers/{sid}/roll-name", data={"csrf_token": "nope"},
                         follow_redirects=False)
            assert bad.status_code == 403, bad.status_code
            assert _server_name(sid) == other
    finally:
        with TestClient(app) as c:
            _login(c)
            assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204
        _drop(user_id)
