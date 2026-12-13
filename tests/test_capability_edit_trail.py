"""#273: an administrator's capability overlay on somebody else's server leaves a trail.

#243's answer D is that an accepted foreign change is *recorded and announced* — a `serveredit` row
plus ``server_edited_by_admin`` — and the two capability surfaces did not do that: the REST PATCH wrote
the overlay and returned, and the config import section took no actor at all, so it rewrote foreign rows
with neither an ownership test nor a record. #273's answer keeps both surfaces owner-or-admin rather than
making them strict like a price. The reasoning is the opposite of the price case: a restore has to be able
to put a fleet's declarations back, so a refusal would break the operation while a record only makes it
explainable afterwards. What an overlay changes is not trivial either — ``declared`` outranks the engine's
own answer and a door's observation, so it decides whether that machine is a candidate at all.

Pinned here, from both surfaces:

* an overlay applied on a **foreign** server produces one history line naming the scope and the flags that
  moved, and one notification naming the server and the actor — the shape #243 D established for a params
  retune;
* the **import** path records too, so a document is not an invisible write: the line reads as though the
  operator had made the same declaration by hand;
* an entry naming a server the importer does not own **still applies** — that is the decision, asserted
  beside the sibling price section, which refuses such an entry, so the two shapes stay distinguishable;
* nothing is recorded when nobody else needs telling: the importer's or owner's own servers, a document
  that already matches the stored overlay, a scope merely left out, a refused write, a skipped entry.
* #144's round-trip and #64's validation are untouched: a declaration is still configuration, a typo is
  still a 400 that stores nothing, and the two skip reasons are still skips.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.server_authority import CAPABILITY_RULE, describe_capability_changes
from buncha_ai.capabilities import overlay_scopes
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerEdit, ServerModel, User
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"
REPO = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- helpers
def _ensure_tables() -> None:
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                                 is_admin=True))
                await session.commit()

    asyncio.run(_go())


def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303


def _login_as(client: TestClient, username: str) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": username, "password": USER_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303


def _create_user(client: TestClient, username: str) -> int:
    r = client.post("/admin/api/v1/users",
                    json={"username": username, "password": USER_PASS, "is_admin": False})
    assert r.status_code == 201, r.text
    assert r.json()["id"] is not None
    return r.json()["id"]


def _new_server_name() -> str:
    """A unique slug: server names are unique among active rows, and #148 runs modules in one DB."""
    return f"cap-{uuid.uuid4().hex[:10]}"


def _seed_server(owner_id: int) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            srv = Server(owner_id=owner_id, name=_new_server_name(), connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str, *, overlay: dict | None = None) -> int:
    """A row whose overlay starts from a known blob, so a test asserts on the difference an edit made
    rather than on a state it produced through the route under test. The floor is written too, to show
    a history line never describes the engine's own answer."""
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = ServerModel(server_id=server_id, model_id=model_id,
                              capabilities_json=json.dumps({"tools": True}),
                              capability_overlay_json=json.dumps(overlay or {}))
            session.add(row)
            await session.commit()
            await session.refresh(row)
            assert row.id is not None
            return row.id

    return asyncio.run(_go())


def _overlay(row_id: int) -> dict:
    async def _go() -> dict:
        async with get_session_factory()() as session:
            row = await session.get(ServerModel, row_id)
            assert row is not None
            return overlay_scopes(row.capability_overlay_json)

    return asyncio.run(_go())


def _server_name(server_id: int) -> str:
    async def _go() -> str:
        async with get_session_factory()() as session:
            srv = await session.get(Server, server_id)
            assert srv is not None
            return srv.name

    return asyncio.run(_go())


def _edit_rows(server_id: int) -> list[ServerEdit]:
    """The recorded trail, oldest first — what `GET /servers/{id}/edits` renders newest first."""
    async def _go() -> list[ServerEdit]:
        async with get_session_factory()() as session:
            return list((await session.exec(
                select(ServerEdit).where(ServerEdit.server_id == server_id).order_by(ServerEdit.id)
            )).all())

    return asyncio.run(_go())


def _changes(server_id: int) -> list[list[str]]:
    return [json.loads(row.changes_json) for row in _edit_rows(server_id)]


class Capture:
    """A notification provider that records what the bus delivered."""

    name = "capture"

    def __init__(self) -> None:
        self.events: list = []

    async def send(self, event) -> None:
        self.events.append(event)


def _fresh_bus(monkeypatch) -> tuple[NotificationManager, Capture]:
    """`emit()` only queues; delivery is the loop's pass, so tests drain the bus explicitly."""
    bus = NotificationManager()
    cap = Capture()
    bus.register(cap)  # type: ignore[arg-type]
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


def _notice(bus: NotificationManager, cap: Capture) -> list:
    asyncio.run(bus.drain())
    return [e for e in cap.events if e.event_name == "server_edited_by_admin"]


def _patch(client: TestClient, row_id: int, body: dict) -> int:
    return client.patch(f"/admin/api/v1/model-capabilities/{row_id}", json=body).status_code


def _import(client: TestClient, doc: dict) -> dict:
    r = client.post("/admin/api/v1/config?format=json", json=doc)
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------------- the rule sentence
def test_the_rule_sentence_describes_a_right_rather_than_refusing_one():
    """The 2026-10-31 answer needs wording of its own, beside `PRICE_RULE` and unlike it (#273).

    #496's sweep took the ticket number off the sentence, so the check is the wording itself.
    """
    assert "owner or by an administrator" in CAPABILITY_RULE  # stated as a right, not a limit
    assert "edit history" in CAPABILITY_RULE and "announced" in CAPABILITY_RULE
    assert "restore" in CAPABILITY_RULE  # the case the maintainer named as the reason to keep it open
    assert "outranks" in CAPABILITY_RULE  # why a declaration is worth recording at all
    assert not CAPABILITY_RULE.startswith("Only")  # nothing on this surface is declined


def test_a_history_line_names_the_scope_and_the_flags_that_moved():
    """The two scopes are different claims of different weight, so the owner reads which one moved."""
    before = overlay_scopes(json.dumps({
        "declared": {"tools": True, "vision": True, "audio": False},
        "protocols": {"openai": {"embedding": True}},
    }))
    after = overlay_scopes(json.dumps({
        "declared": {"tools": False, "vision": True, "audio": False, "reasoning": True},
        "protocols": {"openai": {"embedding": False}},
    }))
    lines = describe_capability_changes(before, after, model="llama-3")
    assert any("declared capability tags" in line and "llama-3" in line for line in lines), lines
    assert any("tools true → false" in line for line in lines), \
        "the owner reads the old and the new value, not just 'tools changed'"
    assert any("added reasoning true" in line for line in lines), lines
    assert any("openai door" in line and "embedding true → false" in line for line in lines), \
        "a door is named, because a door's observation is not the operator's word"

    # An unchanged overlay is not an event worth announcing — what keeps a re-import quiet.
    assert describe_capability_changes(before, before, model="llama-3") == []
    # Clearing a scope is said as a clear, and a dropped key is said without a value: #64's asymmetry
    # is that an absent key ranks a candidate last while an explicit false excludes it.
    cleared = describe_capability_changes(
        before, overlay_scopes(json.dumps({"protocols": before["protocols"]})), model="m")
    assert cleared == ["cleared the declared capability tags of model 'm'"]
    minus = describe_capability_changes(
        overlay_scopes(json.dumps({"declared": {"tools": True, "vision": False}})),
        overlay_scopes(json.dumps({"declared": {"tools": True}})), model="m")
    assert "removed vision" in minus[0] and "false" not in minus[0].split("removed")[1], minus
    # A door the write removed reads as that door being cleared, not as the whole scope vanishing.
    door = describe_capability_changes(before, overlay_scopes(
        json.dumps({"declared": before["declared"]})), model="m")
    assert door == ["cleared the observed capability flags on the openai door of model 'm'"]


# --------------------------------------------------------------------------- the REST surface
def test_an_admin_who_declares_on_a_foreign_model_is_recorded_and_announced(monkeypatch):
    """D applied to the overlay: the owner sees who declared what, on which scope, through both legs."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-cap-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        row_id = _seed_model(sid, "alpha", overlay={"declared": {"tools": True}})
        name = _server_name(sid)

        assert _patch(c, row_id, {"declared": {"tools": False, "vision": True}}) == 200

        assert _overlay(row_id) == {"declared": {"tools": False, "vision": True}, "protocols": {}}
        lines = _changes(sid)[0]
        assert any("declared capability tags" in line for line in lines), lines
        assert any("tools true → false" in line for line in lines), lines
        assert any("added vision true" in line for line in lines), lines
        assert _edit_rows(sid)[0].actor_name == ADMIN_USER

        trail = c.get(f"/admin/api/v1/servers/{sid}/edits").json()
        assert trail[0]["actor_name"] == ADMIN_USER
        assert "tools true → false" in " ".join(trail[0]["changes"])

        notices = _notice(bus, cap)
        assert len(notices) == 1
        assert notices[0].payload()["server_name"] == name
        assert "tools true → false" in " ".join(notices[0].payload()["changes"])

    with TestClient(app) as o:
        _login_as(o, owner)
        # The owner reads their own machine's history — that is what the row exists for.
        assert len(o.get(f"/admin/api/v1/servers/{sid}/edits").json()) == 1


def test_a_door_write_is_recorded_as_that_door_and_an_owner_writes_no_trail(monkeypatch):
    """The scope named in the line is the scope the caller sent; an owner's own write tells nobody."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-cap2-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        row_id = _seed_model(sid, "alpha")
        assert _patch(c, row_id, {"protocols": {"anthropic": {"tools": False}}}) == 200
        assert len(_edit_rows(sid)) == 1
        assert "anthropic door" in _changes(sid)[0][0], _changes(sid)
        assert len(_notice(bus, cap)) == 1

    with TestClient(app) as o:
        _login_as(o, owner)
        assert _patch(o, row_id, {"declared": {"embedding": True}}) == 200
        assert _overlay(row_id)["declared"] == {"embedding": True}
        assert len(_edit_rows(sid)) == 1, "an owner editing their own row leaves no history (#243 D)"
        assert len(_notice(bus, cap)) == 1


def test_a_write_that_changes_no_flag_records_nothing(monkeypatch):
    """A round-trip echo must not fill an owner's history, and a refused write is not a change at all."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-cap3-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        row_id = _seed_model(sid, "alpha", overlay={"declared": {"tools": True}})

        echoed = _overlay(row_id)["declared"]
        assert _patch(c, row_id, {"declared": echoed}) == 200
        assert _edit_rows(sid) == [] and _notice(bus, cap) == []

        # #64's validation is unchanged: a typo is a 400 that stores nothing and records nothing.
        assert _patch(c, row_id, {"declared": {"structured_ouput": True}}) == 400
        assert _overlay(row_id)["declared"] == echoed
        assert _edit_rows(sid) == [] and cap.events == []


def test_turning_off_the_notification_keeps_the_record(monkeypatch):
    """D is two things: a durable row and a notice. Silencing the notice must not erase the row."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-cap4-{uuid.uuid4().hex[:8]}"
    with _settings(notify_server_edit_enabled=False), TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        row_id = _seed_model(sid, "alpha")
        assert _patch(c, row_id, {"declared": {"tools": True}}) == 200
        asyncio.run(bus.drain())
        assert cap.events == []
        assert len(_edit_rows(sid)) == 1


# --------------------------------------------------------------------------- the config import
def test_an_import_that_declares_on_a_foreign_server_applies_it_and_says_so(monkeypatch):
    """The ticket's decision, pinned: apply and record, not skip.

    The sibling price section refuses a foreign entry (#243's strict answer), so both are asserted in
    one test: a reader of this file has to be able to tell the two sections apart, and a later change
    must not "fix" this one into the other.
    """
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-cap5-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        row_id = _seed_model(sid, "alpha", overlay={"declared": {"tools": True}})
        name = _server_name(sid)

        result = _import(c, {"model_capabilities": [
            {"server": name, "model": "alpha", "declared": {"tools": False, "vision": True}}]})
        assert result["capabilities_updated"] == 1
        assert result["capabilities_skipped"] == 0

        assert _overlay(row_id) == {"declared": {"tools": False, "vision": True}, "protocols": {}}
        lines = _changes(sid)[0]
        assert any("tools true → false" in line for line in lines), lines
        assert any("added vision true" in line for line in lines), lines
        assert _edit_rows(sid)[0].actor_name == ADMIN_USER, "the trail says who ran the import"
        notices = _notice(bus, cap)
        assert len(notices) == 1 and notices[0].payload()["server_name"] == name

        # A price on the same foreign server is still refused, and records nothing.
        priced = _import(c, {"model_costs": [
            {"server": name, "model": "alpha", "cost_in_per_mtok": 1.0}]})
        assert priced["costs_skipped"] == 1 and priced["costs_updated"] == 0
        assert len(_edit_rows(sid)) == 1


def test_a_reimported_document_that_matches_the_fleet_records_nothing(monkeypatch):
    """#144's idempotence and D's no-op rule are the same rule: nothing moved, so nothing is said."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-cap6-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        row_id = _seed_model(sid, "alpha", overlay={"declared": {"tools": True}})
        server = _server_name(sid)

        assert _import(c, {"model_capabilities": [
            {"server": server, "model": "alpha", "declared": {"tools": True}}]
        })["capabilities_updated"] == 1
        assert _edit_rows(sid) == [] and _notice(bus, cap) == []
        assert _overlay(row_id)["declared"] == {"tools": True}

        # An entry that names no scope at all is a no-op too, not a clear (#144's shape).
        assert _import(c, {"model_capabilities": [{"server": server, "model": "alpha"}]})[
            "capabilities_updated"] == 1
        assert _edit_rows(sid) == [] and cap.events == []
        assert _overlay(row_id)["declared"] == {"tools": True}


def test_an_entry_naming_the_importers_own_server_applies_and_records_nothing(monkeypatch):
    """The importer acting on its own fleet is not a foreign change — no row, no notice (#243 D)."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    with TestClient(app) as c:
        _login(c)
        sid = _seed_server(_admin_id())
        row_id = _seed_model(sid, "alpha")
        assert _import(c, {"model_capabilities": [
            {"server": _server_name(sid), "model": "alpha", "declared": {"tools": True}}]
        })["capabilities_updated"] == 1
        assert _overlay(row_id)["declared"] == {"tools": True}
        assert _edit_rows(sid) == [] and _notice(bus, cap) == []


def test_a_skipped_capability_entry_records_nothing(monkeypatch):
    """The two skip reasons stay skips, and #64's vocabulary check is one of them (#144 unchanged)."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-cap7-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        row_id = _seed_model(sid, "alpha", overlay={"declared": {"tools": True}})
        server = _server_name(sid)

        result = _import(c, {"model_capabilities": [
            {"server": "not-here", "model": "alpha", "declared": {"tools": False}},
            {"server": server, "model": "beta", "declared": {"tools": False}},
            {"server": server, "model": "alpha", "declared": {"structured_ouput": True}},
        ]})
        assert result["capabilities_skipped"] == 3 and result["capabilities_updated"] == 0
        assert _overlay(row_id) == {"declared": {"tools": True}, "protocols": {}}
        assert _edit_rows(sid) == [] and _notice(bus, cap) == []


def test_a_clear_through_the_import_is_recorded_as_a_clear(monkeypatch):
    """`{}` clears a scope back to "inherit the engine's answer" — an owner must see that happen."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-cap8-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid = _seed_server(uid)
        row_id = _seed_model(sid, "alpha", overlay={"declared": {"tools": True}})
        assert _import(c, {"model_capabilities": [
            {"server": _server_name(sid), "model": "alpha", "declared": {}}]
        })["capabilities_updated"] == 1
        assert _overlay(row_id) == {"declared": {}, "protocols": {}}
        assert _changes(sid)[0][0] == "cleared the declared capability tags of model 'alpha'"
        assert len(_notice(bus, cap)) == 1


# --------------------------------------------------------------------------- the written guide
def test_the_admin_guide_says_which_model_row_writes_are_recorded_and_which_are_refused():
    """The two per-model foreign writes differ by design, so the guide has to say so where it documents
    the capability surface, and again where an agent reads about imports."""
    guide = (REPO / "docs" / "admin-api.md").read_text(encoding="utf-8")
    section = guide.split("### Model capability tags")[1].split("### Model catalog")[0]
    assert "#273" in section
    assert "owner-or-admin" in section
    assert "server_edited_by_admin" in section
    assert "declared capability tags" in section  # the sentence the trail actually prints
    # The contrast an agent will otherwise get wrong: prices of the same shape are refused.
    assert "price" in section.lower() and "refused" in section

    imports = guide.split("## 6. Whole-config import / export")[1].split("## 7.")[0]
    assert "#273" in imports and "model_capabilities" in imports
