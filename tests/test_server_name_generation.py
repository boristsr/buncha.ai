"""#207: a server registered without a name gets a generated `<Verb>-<Creature>` one.

The old fallback was the literal `"server"`, which collided the moment a second server was
registered, so every blank-name path (web form, `POST /admin/api/v1/servers`) now generates
`Galloping-Goliath`-style names (`names.suggested_server_name`). Dash-joined because `SLUG_RE`
forbids spaces — a generated name is slug-safe by construction, since it becomes the `<server>/`
half of every public model id.

Two namespace rules are pinned here as well, both in-ticket (#207):

* bulk setup validated nothing. `POST /admin/api/v1/config` accepted any non-empty server name
  while REST and the web form enforced the slug, so an import could create a name containing the
  `/` separator and corrupt `split_prefixed`'s first-slash split — that server's models then
  stopped resolving by their public ids. Profiles already validated in the same importer.
* a server name and a username share the FIRST-slash namespace (`<server>/<model>` vs
  `<username>/<profile>`, and `proxy.eligibility` resolves a prefix as a server first), so a
  generated name must skip a live username, a supplied name cannot take one, and the counter
  fallback (`Galloping-Goliath-2`) covers two operators being handed the same suggestion.

#346 added the spaced sibling — `names.suggested_display_name`, for the instance name and a server's
display name, which are labels rather than ids — and the last test below pins why the two joins stay
two functions rather than one configurable separator.
"""
from __future__ import annotations

import asyncio
import html
import os
import random
import re
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

import llm_router.admin.name_checks as name_checks
import llm_router.admin.web as web
from llm_router import models
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server, ServerStatus, User
from llm_router.names import (
    CREATURES,
    SLUG_HINT,
    VERBS,
    countered,
    is_generated_name,
    is_slug,
    public_id,
    split_prefixed,
    suggested_display_name,
    suggested_server_name,
)
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _register_form(page: str) -> str:
    """The collapsed "Register a server" form only — a server card has a `name` input too."""
    start = page.index('<form method="post" action="/servers" class="card">')
    return page[start:page.index("</form>", start)]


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


def _insert_server(name: str, owner_id: int) -> int:
    """Direct row: a name the create paths would now refuse (a grandfathered one with a space)."""
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            server = Server(
                owner_id=owner_id, name=name, connect_mode=ConnectMode.tunnel,
                engine_url=DEAD_ENGINE, status=ServerStatus.offline,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return server.id  # type: ignore[return-value]

    return asyncio.run(_go())


def _server_names() -> list[str]:
    async def _go() -> list[str]:
        factory = get_session_factory()
        async with factory() as session:
            rows = (await session.exec(
                select(Server).where(Server.deleted_at.is_(None))
            )).all()
            return [r.name for r in rows]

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


def _drop_user(user_id: int) -> None:
    """Tombstones the account, which renames it and so frees the username (#168 semantics)."""
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            await session.delete(user)
            await session.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- the generator (unit)
def test_generated_suggestion_is_slug_safe_and_shaped():
    rng = random.Random(207)
    for _ in range(60):
        name = suggested_server_name(rng)
        # The name is the `<server>/` prefix of a public id, so the charset is not cosmetic.
        assert is_slug(name), name
        assert is_generated_name(name)
        verb, creature = name.split("-")
        assert verb in VERBS and creature in CREATURES
        assert split_prefixed(public_id(name, "meta-llama/Llama-3")) == (name, "meta-llama/Llama-3")
    assert len({suggested_server_name(rng) for _ in range(40)}) > 1, "the word list must not be fixed"

    assert countered("Galloping-Goliath", 2) == "Galloping-Goliath-2"
    assert is_generated_name("Galloping-Goliath-2")
    assert is_generated_name("galloping-goliath")  # recasing does not hide a suggestion
    for not_generated in ("server", "my-vllm", "My Test Server", "Galloping-Nonexistent",
                          "Galloping-Goliath-x", "Galloping", "a-b-c", ""):
        assert not is_generated_name(not_generated), not_generated


def test_the_label_form_is_the_same_pair_spaced_and_never_a_slug():
    """#346: a spaced generator for the boxes a person reads, over the same word lists.

    The two joins are not a style preference. A server name is the `<server>/` half of every public
    model id, so `SLUG_RE` forbids a space there and `NAME_SEPARATOR` is a dash by necessity. The
    instance name (`server_name`, Settings → Branding) and a server's `display_name` are free text no
    client addresses, and handing those boxes `Galloping-Goliath` made the generator look like a
    hostname generator — in a field whose own hint reads "spaces are fine, e.g. Studio Mac".

    What must stay asymmetric is the predicate. `is_generated_name` decides whether a *slug* is still
    a suggestion the router may rename on its own (#207's rule behind the no-JS rename form); a label
    matching it would put that rule on a field that moves no ids, and the spaced form is not slug-safe
    in the first place.
    """
    rng = random.Random(346)
    for _ in range(60):
        label = suggested_display_name(rng)
        verb, creature = label.split(" ")
        assert verb in VERBS and creature in CREATURES, label
        assert "-" not in label, label
        # A label is decoration: it cannot be a namespace prefix, and must not pretend to be one.
        assert not is_slug(label), label
        assert not is_generated_name(label), label
    assert len({suggested_display_name(rng) for _ in range(40)}) > 1, "the word list must not be fixed"

    # Same two lists, same draws, different join: the label form is the name form with a space.
    slug_rng, label_rng = random.Random(11), random.Random(11)
    assert suggested_server_name(slug_rng).replace("-", " ") == suggested_display_name(label_rng)


# --------------------------------------------------------------------------- REST create
def test_rest_create_without_a_name_generates_a_unique_one():
    _ensure_admin()
    created: list[int] = []
    with TestClient(app) as c:
        _login(c)
        for payload in ({"connect_mode": "tunnel"}, {}, {"name": "   "}, {"name": ""}):
            r = c.post("/admin/api/v1/servers", json=payload)
            assert r.status_code == 201, (payload, r.text)
            created.append(r.json()["id"])
            assert is_generated_name(r.json()["name"]), r.json()["name"]
            assert is_slug(r.json()["name"])
        names = [s["name"] for s in c.get("/admin/api/v1/servers").json() if s["id"] in created]
        assert len(names) == 4 and len(set(names)) == 4, names
        # The shown-once secret still comes back for a generated name (nothing else changed).
        assert c.get(f"/admin/api/v1/servers/{created[0]}").json()["name"] == names[0]
        for sid in created:
            assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204


def test_generated_name_skips_a_username_and_counters_a_taken_pair(monkeypatch):
    """Both halves of the namespace are avoided, and a taken pair falls back to a counter."""
    _ensure_admin()
    taken = "Galloping-Goliath"
    monkeypatch.setattr(name_checks, "suggested_server_name", lambda rng=None: taken)
    user_id = _add_user(taken)
    try:
        with TestClient(app) as c:
            _login(c)
            r = c.post("/admin/api/v1/servers", json={"connect_mode": "tunnel"})
            assert r.status_code == 201, r.text
            assert r.json()["name"] == f"{taken}-2", r.json()["name"]
            assert r.json()["name"] != taken
            assert not any(n == taken for n in _server_names())
            assert c.delete(f"/admin/api/v1/servers/{r.json()['id']}").status_code == 204
    finally:
        _drop_user(user_id)


def test_supplied_names_still_conflict_loudly(monkeypatch):
    """A name the caller chose is never silently renamed, and a bad slug is still a 422."""
    _ensure_admin()
    # A deliberate name that happens to look generated must stay an error, not a `-2` surprise.
    monkeypatch.setattr(name_checks, "suggested_server_name", lambda rng=None: "Jumping-Dragon")
    with TestClient(app) as c:
        _login(c)
        assert c.post("/admin/api/v1/servers", json={"name": "Jumping-Dragon"}).status_code == 201
        again = c.post("/admin/api/v1/servers", json={"name": "Jumping-Dragon"})
        assert again.status_code == 409 and "already exists" in again.json()["detail"]

        user_id = _add_user("alice207")
        clash = c.post("/admin/api/v1/servers", json={"name": "alice207"})
        assert clash.status_code == 409 and "username" in clash.json()["detail"]
        _drop_user(user_id)

        bad = c.post("/admin/api/v1/servers", json={"name": "bad/name"})
        assert bad.status_code == 422 and SLUG_HINT in str(bad.json())

        names = _server_names()
        assert names == ["Jumping-Dragon"], names  # only the accepted name exists
        for row in c.get("/admin/api/v1/servers").json():
            if row["name"] == "Jumping-Dragon":
                assert c.delete(f"/admin/api/v1/servers/{row['id']}").status_code == 204


# --------------------------------------------------------------------------- rename (§6.5 grandfathering)
def test_rename_keeps_grandfathering_but_refuses_a_username():
    admin_id = _ensure_admin()
    sid = _insert_server("My Test Server", admin_id)
    with TestClient(app) as c:
        _login(c)
        # An unchanged grandfathered name, and an edit that does not touch it, stay accepted.
        assert c.patch(f"/admin/api/v1/servers/{sid}",
                       json={"name": "My Test Server"}).status_code == 200
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 3}).status_code == 200

        changed = c.patch(f"/admin/api/v1/servers/{sid}", json={"name": "admin"})
        assert changed.status_code == 409 and "username" in changed.json()["detail"]
        unslugged = c.patch(f"/admin/api/v1/servers/{sid}", json={"name": "New Name"})
        assert unslugged.status_code == 422 and SLUG_HINT in unslugged.json()["detail"]
        assert c.get(f"/admin/api/v1/servers/{sid}").json()["name"] == "My Test Server"
        assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204


# --------------------------------------------------------------------------- web form
def test_web_form_prefills_a_generated_name_and_blank_registers_one():
    _ensure_admin()
    created: list[int] = []
    with TestClient(app) as c:
        _login(c)
        form = _register_form(c.get("/servers").text)
        prefilled = re.search(r'name="name" value="([^"]*)"', form).group(1)
        assert is_generated_name(prefilled) and is_slug(prefilled), prefilled
        # A blank submit must reach the server rather than being refused by the browser.
        assert "required" not in re.search(r"<input[^>]*name=\"name\"[^>]*>", form).group(0)
        # The name is a public-id prefix, and the form has to say so before anyone types one.
        assert "public-id prefix" in form

        r = c.post("/servers", data={"csrf_token": _csrf(c), "name": "", "engine_url": DEAD_ENGINE,
                                     "connect_mode": "tunnel"})
        assert r.status_code == 200, r.status_code
        registered = re.search(r"Registered “([^”]+)”", html.unescape(r.text)).group(1)
        assert is_generated_name(registered) and is_slug(registered), registered
        row = next(s for s in c.get("/admin/api/v1/servers").json() if s["name"] == registered)
        created.append(row["id"])
        for sid in created:
            assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204


def _pin(monkeypatch, suggestion: str, fresh: str = "Zooming-Zebu") -> None:
    """Pin the page's pre-filled suggestion (`web`) and the fallback generator separately.

    Using a DIFFERENT pair for the fallback proves the retry counters the submitted suggestion
    (`Leaping-Unicorn-2`) instead of quietly handing out a fresh, unrelated pair.
    """
    monkeypatch.setattr(web, "suggested_server_name", lambda rng=None: suggestion)
    monkeypatch.setattr(name_checks, "suggested_server_name", lambda rng=None: fresh)


def test_web_collision_on_a_suggestion_retries_with_a_generated_name(monkeypatch):
    """The pre-filled suggestion can be claimed between render and submit; the form must not fail."""
    _ensure_admin()
    suggestion = "Leaping-Unicorn"
    _pin(monkeypatch, suggestion)
    created: list[int] = []
    with TestClient(app) as c:
        _login(c)
        first = c.post("/admin/api/v1/servers", json={"name": suggestion})
        assert first.status_code == 201
        created.append(first.json()["id"])

        assert f'value="{suggestion}"' in _register_form(c.get("/servers").text)
        r = c.post("/servers", data={"csrf_token": _csrf(c), "name": suggestion,
                                     "engine_url": DEAD_ENGINE, "connect_mode": "tunnel"})
        assert r.status_code == 200 and "flash-error" not in r.text
        page = html.unescape(r.text)
        assert f"“{suggestion}” was already taken" in page
        assert f"Registered “{suggestion}-2”" in page, page[:400]
        second = next(s for s in c.get("/admin/api/v1/servers").json() if s["name"] == f"{suggestion}-2")
        created.append(second["id"])
        for sid in created:
            assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204


def test_web_collision_on_a_typed_name_is_an_error():
    _ensure_admin()
    name = "typed-name-207"
    created: list[int] = []
    with TestClient(app) as c:
        _login(c)
        first = c.post("/admin/api/v1/servers", json={"name": name})
        assert first.status_code == 201
        created.append(first.json()["id"])
        r = c.post("/servers", data={"csrf_token": _csrf(c), "name": name,
                                     "engine_url": DEAD_ENGINE, "connect_mode": "tunnel"})
        assert r.status_code == 200 and "flash-error" in r.text
        assert f"A server named '{name}' already exists." in html.unescape(r.text)
        assert _server_names().count(name) == 1
        for sid in created:
            assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204


def test_web_rename_to_a_username_is_an_error():
    admin_id = _ensure_admin()
    sid = _insert_server("renameme-207", admin_id)
    user_id = _add_user("bob207")
    try:
        with TestClient(app) as c:
            _login(c)
            # The settings form always posts the full state; only `name` is the point here.
            r = c.post(f"/servers/{sid}", data={
                "csrf_token": _csrf(c), "name": "bob207", "engine_url": DEAD_ENGINE,
                "max_concurrent": "2", "node_type": "auto", "share_scope": "owner",
                "model_access_mode": "blocklist",
            }, follow_redirects=True)
            assert r.status_code == 200 and "flash-error" in r.text
            assert "username" in r.text
            assert c.get(f"/admin/api/v1/servers/{sid}").json()["name"] == "renameme-207"
    finally:
        with TestClient(app) as c:
            _login(c)
            assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204
        _drop_user(user_id)

# --------------------------------------------------------------------------- bulk setup (§10.2, #207)
def test_config_import_refuses_a_name_that_breaks_the_namespace():
    admin_id = _ensure_admin()
    bad_slug = "bad/name-207"
    clash = "carol207"
    ok = f"cfg-ok-{uuid.uuid4().hex[:8]}"
    grandfathered = "My Grandfathered Server"
    with TestClient(app) as c:
        _login(c)
        user_id = _add_user(clash)
        _insert_server(grandfathered, admin_id)
        try:
            doc = {
                "version": 1,
                "servers": [
                    {"name": bad_slug, "connect_mode": "tunnel"},
                    {"name": clash, "connect_mode": "tunnel"},
                    {"name": ok, "connect_mode": "tunnel"},
                    # A name already in the database with a space is grandfathered: re-importing
                    # an export must stay idempotent rather than start skipping the row.
                    {"name": grandfathered, "connect_mode": "tunnel", "max_concurrent": 5},
                ],
            }
            r = c.post("/admin/api/v1/config?format=json", json=doc)
            assert r.status_code == 200, r.text
            result = r.json()
            assert result["servers_created"] == 1
            assert result["servers_skipped"] == 2
            assert result["servers_updated"] == 1
            names = _server_names()
            assert ok in names and bad_slug not in names and clash not in names
            assert grandfathered in names, "a grandfathered row must not become un-importable"
            for wanted in (ok, grandfathered):
                row = next(s for s in c.get("/admin/api/v1/servers").json() if s["name"] == wanted)
                if wanted == grandfathered:
                    assert row["max_concurrent"] == 5, "the update path must still apply fields"
                assert c.delete(f"/admin/api/v1/servers/{row['id']}").status_code == 204
        finally:
            _drop_user(user_id)
