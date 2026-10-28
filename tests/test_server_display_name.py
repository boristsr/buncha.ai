"""#207 option 2: `Server.display_name` — a human label beside the slug.

The label is decoration, and this file exists to prove that: it round-trips through REST, the web
form, the config document and the analytics rows, but it never takes part in addressing. The slug
in `Server.name` remains the only thing `<server>/<model>` public ids, bare-id prefix matching,
share scopes and `RequestLog.server_id` resolve on, so relabelling a server breaks no client
config and rewrites no history.

The rules pinned here:

* free text — no slug check (spaces, `/`, unicode are all fine) and no uniqueness: two servers may
  carry the same label, and a label may equal another server's name or a live username, because
  nothing splits or compares on it (`name_checks.server_name_taken()` stays a name-only rule);
* `PATCH` semantics like the other partial fields: omit = unchanged, `""` = cleared, value = set;
* None everywhere means "no label", so every surface falls back to the slug — an upgraded instance
  displays exactly what it displayed before;
* not withheld (#206): a grantee who can see the server can see its label, exactly as they can
  see its name.
"""
from __future__ import annotations

import asyncio
import html
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.auth.keys import KeyPrincipal
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
)
from llm_router.monitor import analytics
from llm_router.proxy.eligibility import resolve_candidates_full
from llm_router.proxy.errors import OpenAIAPIError
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


@pytest.fixture(autouse=True)
def _ensure_schema():
    """Boot the app once per test so create_all + the bootstrap admin exist before direct DB use."""
    with TestClient(app):
        yield


def _login(client: TestClient) -> None:
    client.get("/login")
    client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _admin_id() -> int:
    async def _go() -> int:
        async with get_engine().begin() as conn:
            from llm_router import models as m
            await conn.run_sync(m.SQLModel.metadata.create_all)
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _seed_server(name: str, owner_id: int, *, display_name: str | None = None,
                 share_scope: ShareScope = ShareScope.owner) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner_id, name=name, display_name=display_name,
                         connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                         share_scope=share_scope)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerModel(server_id=server_id, model_id=model_id))
            await s.commit()

    asyncio.run(_go())


def _row(server_id: int) -> dict:
    async def _go() -> dict:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            assert srv is not None
            return {"name": srv.name, "display_name": srv.display_name}

    return asyncio.run(_go())


def _set_label(server_id: int, label: str | None) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            assert srv is not None
            srv.display_name = label
            s.add(srv)
            await s.commit()

    asyncio.run(_go())


def _resolve_prefix(requested: str, user_id: int) -> list[str]:
    """Server names `resolve_candidates_full` accepts for a requested public id."""
    async def _go() -> list[str]:
        principal = KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                                 privacy_mode=False, is_admin=True)
        async with get_session_factory()() as s:
            cands, _profile = await resolve_candidates_full(s, principal, requested)
            return sorted({srv.name for srv, _ in cands})

    return asyncio.run(_go())


def _resolve_status(requested: str, user_id: int) -> int:
    """The status `resolve_candidates_full` raises for an id it cannot resolve (200 if it can)."""
    async def _go() -> int:
        principal = KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                                 privacy_mode=False, is_admin=True)
        async with get_session_factory()() as s:
            try:
                await resolve_candidates_full(s, principal, requested)
            except OpenAIAPIError as exc:
                return exc.status
            return 200

    return asyncio.run(_go())


def _cleanup(server_ids: list[int]) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            for sid in server_ids:
                for sm in (await s.exec(select(ServerModel).where(ServerModel.server_id == sid))).all():
                    await s.delete(sm)
                for log in (await s.exec(select(RequestLog).where(RequestLog.server_id == sid))).all():
                    await s.delete(log)
                srv = await s.get(Server, sid)
                if srv:
                    await s.delete(srv)
            await s.commit()

    asyncio.run(_go())


def _register_form(page: str) -> str:
    """The collapsed "Register a server" form only — a server card has a `name` input too."""
    start = page.index('<form method="post" action="/servers" class="card">')
    return page[start:page.index("</form>", start)]


# --------------------------------------------------------------------------- REST round-trip


def test_create_reports_the_label_and_blank_means_no_label():
    _admin_id()
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        named = c.post("/admin/api/v1/servers", json={
            "name": f"labelled-{tag}", "display_name": "Studio Mac", "engine_url": DEAD_ENGINE,
        })
        assert named.status_code == 201, named.text
        assert named.json()["display_name"] == "Studio Mac"
        assert named.json()["name"] == f"labelled-{tag}"

        # Omitted, null, "" and whitespace all mean "no label" — never a value the API invents.
        for i, body in enumerate(({"engine_url": DEAD_ENGINE}, {"display_name": None},
                                  {"display_name": ""}, {"display_name": "   "})):
            r = c.post("/admin/api/v1/servers", json={**body, "name": f"plain-{tag}-{i}"})
            assert r.status_code == 201, r.text
            assert r.json()["display_name"] is None

        listed = {s["name"]: s["display_name"] for s in c.get("/admin/api/v1/servers").json()}
        assert listed[f"labelled-{tag}"] == "Studio Mac"
        assert listed[f"plain-{tag}-0"] is None
        for s in c.get("/admin/api/v1/servers").json():
            if tag in s["name"]:
                assert c.delete(f"/admin/api/v1/servers/{s['id']}").status_code == 204



def test_patch_replaces_clears_and_leaves_the_label_alone():
    admin = _admin_id()
    sid = _seed_server(f"patch-{uuid.uuid4().hex[:8]}", admin, display_name="First Label")
    try:
        with TestClient(app) as c:
            _login(c)
            assert c.patch(f"/admin/api/v1/servers/{sid}", json={}).json()["display_name"] == "First Label"
            assert _row(sid)["display_name"] == "First Label"
            # null is "I did not touch this field", exactly like upstream_api_key (#11).
            assert c.patch(f"/admin/api/v1/servers/{sid}",
                           json={"display_name": None}).json()["display_name"] == "First Label"
            assert c.patch(f"/admin/api/v1/servers/{sid}",
                           json={"display_name": "Renamed Office"}).json()["display_name"] == "Renamed Office"
            # "" is the instruction to clear; the row then renders the slug again.
            assert c.patch(f"/admin/api/v1/servers/{sid}",
                           json={"display_name": ""}).json()["display_name"] is None
            assert _row(sid)["display_name"] is None
            # An over-long label is a 422, not a silent truncation.
            assert c.patch(f"/admin/api/v1/servers/{sid}",
                           json={"display_name": "x" * 121}).status_code == 422
    finally:
        _cleanup([sid])


def test_label_is_free_text_and_not_unique_or_slug_checked():
    """Spaces, a `/`, and unicode are all fine — and two servers may share one label (#207)."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    ids = [
        _seed_server(f"free-a-{tag}", admin, display_name="Big Rig in the Office"),
        _seed_server(f"free-b-{tag}", admin, display_name="Big Rig in the Office"),
        _seed_server(f"free-c-{tag}", admin, display_name="gpu/1"),  # the separator SLUG_RE forbids
        _seed_server(f"free-d-{tag}", admin, display_name="工作室 · 24 GB"),
    ]
    try:
        with TestClient(app) as c:
            _login(c)
            rows = {s["name"]: s["display_name"] for s in c.get("/admin/api/v1/servers").json()}
            assert rows[f"free-a-{tag}"] == "Big Rig in the Office"
            assert rows[f"free-b-{tag}"] == "Big Rig in the Office"
            assert rows[f"free-c-{tag}"] == "gpu/1"
            assert rows[f"free-d-{tag}"] == "工作室 · 24 GB"
    finally:
        _cleanup(ids)


def test_a_label_may_equal_a_name_or_a_username_without_touching_the_namespace():
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    model = f"m-{tag}"
    # `shadow` is what server B is *named*; server A wears it as a label.
    a = _seed_server(f"a-{tag}", admin, display_name=f"shadow-{tag}")
    b = _seed_server(f"shadow-{tag}", admin)
    _seed_model(a, model)
    _seed_model(b, model)
    try:
        # A prefix resolves on the NAME only: the labelled server never answers to its label.
        assert _resolve_prefix(f"shadow-{tag}/{model}", admin) == [f"shadow-{tag}"]
        assert _resolve_prefix(f"a-{tag}/{model}", admin) == [f"a-{tag}"]
        # A bare id still spans both servers, regardless of their labels.
        assert _resolve_prefix(model, admin) == [f"a-{tag}", f"shadow-{tag}"]
        # A label that looks like a username is still only decoration — `<admin>/<model>` resolves
        # on the *name* namespace, where no server or profile lives, so it stays a 404.
        _set_label(a, ADMIN_USER)
        assert _resolve_status(f"{ADMIN_USER}/{model}", admin) == 404
        with TestClient(app) as c:
            _login(c)
            ids = {e["public_id"] for e in c.get("/admin/api/v1/model-catalog").json()}
            assert f"a-{tag}/{model}" in ids and f"shadow-{tag}/{model}" in ids
            # The catalog addresses by name; the label appears nowhere in a public id.
            assert not any(ADMIN_USER in i for i in ids)
    finally:
        _cleanup([a, b])


def test_relabelling_does_not_disturb_attribution_or_public_ids():
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"attr-{tag}", admin, display_name="Before")
    _seed_model(sid, f"kept-{tag}")
    log_id = _seed_log(sid, f"kept-{tag}", admin)
    try:
        with TestClient(app) as c:
            _login(c)
            before = c.get("/admin/api/v1/model-catalog").json()
            assert any(e["public_id"] == f"attr-{tag}/kept-{tag}" and e["server"] == f"attr-{tag}"
                       for e in before)
            _set_label(sid, "After")
            after = c.get("/admin/api/v1/model-catalog").json()
            assert any(e["public_id"] == f"attr-{tag}/kept-{tag}" and e["server"] == f"attr-{tag}"
                       for e in after), "a label change must not move a public id"
            assert _row(sid)["name"] == f"attr-{tag}"
            assert _log_server_id(log_id) == sid, "history keeps its server attribution (#88 semantics)"
    finally:
        _cleanup([sid])


def _seed_log(server_id: int, model: str, user_id: int) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            log = RequestLog(server_id=server_id, user_id=user_id, model_requested=model,
                             model_resolved=model, status=200, streamed=False)
            s.add(log)
            await s.commit()
            await s.refresh(log)
            return log.id

    return asyncio.run(_go())


def _log_server_id(log_id: int) -> int | None:
    async def _go() -> int | None:
        async with get_session_factory()() as s:
            log = await s.get(RequestLog, log_id)
            return log.server_id if log else None

    return asyncio.run(_go())


# --------------------------------------------------------------------------- analytics rows


def test_live_rows_carry_the_label_and_a_grantee_still_sees_it():
    """#206 trims the owner's own figures from a shared server; a label is not one of them (#207)."""
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    viewer = _seed_user(f"viewer-{tag}")
    sid = _seed_server(f"live-{tag}", admin, display_name="Shared Studio",
                       share_scope=ShareScope.all)
    try:
        async def _go() -> tuple[dict, dict]:
            async with get_session_factory()() as s:
                mine = next(r for r in await analytics.server_status(db=s, user_id=admin, is_admin=True)
                            if r["id"] == sid)
                theirs = next(r for r in await analytics.server_status(db=s, user_id=viewer, is_admin=False)
                              if r["id"] == sid)
                return mine, theirs

        mine, theirs = asyncio.run(_go())
        assert mine["display_name"] == "Shared Studio" and mine["name"] == f"live-{tag}"
        assert theirs["owned"] is False  # the #206 trim actually applied to this row
        assert theirs["display_name"] == "Shared Studio", "a label is visible to whoever sees the server"
        assert theirs["name"] == f"live-{tag}"
        with TestClient(app) as c:
            _login(c)
            rows = c.get("/admin/api/v1/analytics/live").json()
            assert next(r for r in rows if r["id"] == sid)["display_name"] == "Shared Studio"
    finally:
        _cleanup([sid])
        _drop_user(viewer)


def _seed_user(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            u = User(username=username, password_hash=hash_password(f"{username}-pw-1234"))
            s.add(u)
            await s.commit()
            await s.refresh(u)
            return u.id

    return asyncio.run(_go())


def _drop_user(user_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            u = await s.get(User, user_id)
            if u:
                await s.delete(u)
            await s.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- web surfaces


def test_register_form_offers_the_label_and_the_card_shows_it_beside_the_slug():
    _admin_id()
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        form = _register_form(c.get("/servers").text)
        assert 'name="display_name"' in form, "the register form must offer a label"
        assert "not</strong> the name clients address" in form

        r = c.post("/servers", data={"csrf_token": _csrf(c), "name": f"web-{tag}",
                                     "display_name": "Studio Mac", "engine_url": DEAD_ENGINE,
                                     "connect_mode": "tunnel"})
        assert r.status_code == 200, r.status_code
        page = html.unescape(r.text)
        assert "<strong>Studio Mac</strong>" in page
        # The slug beside the label carries the tooltip that says what it is for: the id a client
        # sends. (The page is unescaped, so the template's `&lt;model&gt;` reads as `<model>` here.)
        assert (f'<span class="muted" title="Public-id prefix: clients address '
                f"web-{tag}/<model>\">web-{tag}</span>") in page, "the slug stays visible beside the label"
        sid = next(s["id"] for s in c.get("/admin/api/v1/servers").json() if s["name"] == f"web-{tag}")
        assert _row(sid)["display_name"] == "Studio Mac"
        assert re.search(r'name="display_name" value="Studio Mac"', page), "the settings field is filled in"

        # The settings form always submits the field: blank means "no label", the card falls back.
        r2 = c.post(f"/servers/{sid}", data={
            "csrf_token": _csrf(c), "name": f"web-{tag}", "display_name": "",
            "engine_url": DEAD_ENGINE, "max_concurrent": "2", "node_type": "auto",
            "share_scope": "owner", "model_access_mode": "blocklist",
        }, follow_redirects=True)
        assert r2.status_code == 200 and "flash-error" not in r2.text
        assert _row(sid)["display_name"] is None
        assert f"<strong>web-{tag}</strong>" in html.unescape(c.get("/servers").text)
        assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204



def test_a_label_with_a_slug_breaking_character_is_still_accepted_by_the_form():
    """No client-side `pattern` and no server-side slug rule apply to a label (#207)."""
    _admin_id()
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        _login(c)
        r = c.post("/servers", data={"csrf_token": _csrf(c), "name": f"odd-{tag}",
                                     "display_name": "GPU 1 / office", "engine_url": DEAD_ENGINE,
                                     "connect_mode": "tunnel"}, follow_redirects=True)
        assert r.status_code == 200 and "flash-error" not in r.text, html.unescape(r.text)
        sid = next(s["id"] for s in c.get("/admin/api/v1/servers").json() if s["name"] == f"odd-{tag}")
        assert _row(sid)["display_name"] == "GPU 1 / office"
        assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204



def test_tombstoned_server_keeps_its_label():
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"dead-{tag}", admin, display_name="Old Studio")
    with TestClient(app) as c:
        _login(c)
        assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204
        row = next(s for s in c.get("/admin/api/v1/servers?deleted=all").json() if s["id"] == sid)
        assert row["deleted"] is True and row["display_name"] == "Old Studio"
        page = html.unescape(c.get("/servers").text)
        assert "<strong>Old Studio</strong>" in page
        assert f"dead-{tag}" in page, "the slug stays visible in the tombstone section too (#78/#88)"
    _cleanup([sid])


# --------------------------------------------------------------------------- config document


def test_config_export_and_import_round_trip_the_label():
    admin = _admin_id()
    tag = uuid.uuid4().hex[:8]
    sid = _seed_server(f"cfg-{tag}", admin, display_name="Declarative Studio")
    created = f"cfg-new-{tag}"
    untouched = f"cfg-keep-{tag}"
    sid2 = _seed_server(untouched, admin, display_name="Keep Me")
    try:
        with TestClient(app) as c:
            _login(c)
            doc = c.get("/admin/api/v1/config?format=json").json()
            entry = next(e for e in doc["servers"] if e["name"] == f"cfg-{tag}")
            assert entry["display_name"] == "Declarative Studio"

            r = c.post("/admin/api/v1/config?format=json", json={
                "version": 1,
                "servers": [
                    # create with a label
                    {"name": created, "display_name": "Fresh Studio", "connect_mode": "tunnel"},
                    # update: replace the label
                    {"name": f"cfg-{tag}", "display_name": "Renamed Studio"},
                    # update: a present "" clears the label
                    {"name": untouched, "display_name": ""},
                ],
            })
            assert r.status_code == 200, r.text
            assert r.json()["servers_created"] == 1 and r.json()["servers_updated"] == 2
            rows = {s["name"]: s["display_name"] for s in c.get("/admin/api/v1/servers").json()}
            assert rows[created] == "Fresh Studio"
            assert rows[f"cfg-{tag}"] == "Renamed Studio"
            assert rows[untouched] is None

            # An entry without the key must not strip an existing label — an import of an older
            # export stays idempotent (#144's additive semantics).
            assert c.post("/admin/api/v1/config?format=json", json={
                "version": 1, "servers": [{"name": created, "max_concurrent": 3}],
            }).status_code == 200
            assert _row(next(s["id"] for s in c.get("/admin/api/v1/servers").json()
                             if s["name"] == created))["display_name"] == "Fresh Studio"
    finally:
        _cleanup([sid, sid2])
        with TestClient(app) as c:
            _login(c)
            row = next((s for s in c.get("/admin/api/v1/servers").json() if s["name"] == created), None)
            if row:
                assert c.delete(f"/admin/api/v1/servers/{row['id']}").status_code == 204

