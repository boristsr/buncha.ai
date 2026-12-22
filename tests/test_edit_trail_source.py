"""#285: an audit row says which surface wrote it, and a row that never said so stays unsaid.

#243 D made an administrator's change to someone else's server visible — a `serveredit` row, a
notification, a line on the card — but every row read the same way ("admin 'root' changed this
server"), so an owner could not tell a settings change made over the REST API from an agent
credential revoked from the admin panel. `serveredit.source` records the **surface** the write
arrived on, while the existing `action` text keeps saying **what happened**; the two together are
what makes a trail row readable.

Pinned here:
* each of the surfaces writes its own value — `rest`, `web`, `config_import`, `config_restore`,
  `engine_inference` and `cascade` (#299: the account cascade's tombstone leg) — so no value in
  the vocabulary is a constant nobody passes;
* `GET /servers/{id}/edits` reports it, and the notification payload and headline say it too;
* a value outside the vocabulary is refused at the write, so the column cannot drift into free text;
* a row written before the column existed reports `None` and is said as "source not recorded" — the
  router does not invent a surface for a row nobody wrote one into (#66's discipline);
* and the card's line is clearable (#978): a dismiss stamps a cutoff the card reads, deletes nothing,
  and the next foreign edit is above it, so the notice returns on its own.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.server_authority import edit_history, record_edit
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    EDIT_SOURCE_CASCADE,
    EDIT_SOURCE_CONFIG_IMPORT,
    EDIT_SOURCE_CONFIG_RESTORE,
    EDIT_SOURCE_INFERENCE,
    EDIT_SOURCE_LABELS,
    EDIT_SOURCE_REST,
    EDIT_SOURCE_WEB,
    EDIT_SOURCES,
    ConnectMode,
    ModelStatus,
    Server,
    ServerEdit,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
    edit_source_label,
)
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"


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


def _grant(server_id: int, user_id: int) -> None:
    """Share the server with one account the way an owner's sharing edit does (#141's shape), so the
    trail page can be shown not to answer a grantee."""

    async def _go() -> None:
        async with get_session_factory()() as session:
            srv = await session.get(Server, server_id)
            srv.share_scope = ShareScope.specific
            session.add(srv)
            session.add(ServerUser(server_id=server_id, user_id=user_id))
            await session.commit()

    asyncio.run(_go())


def _create_user(client: TestClient, username: str) -> int:
    r = client.post("/admin/api/v1/users",
                    json={"username": username, "password": USER_PASS, "is_admin": False})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _seed_server(owner_id: int) -> tuple[int, str]:
    """A foreign direct-mode server with one ready model, plus its name for a config document.

    Written straight to the database so the test's surface under test is the *write* being recorded,
    not whatever route happened to create the row.
    """
    name = f"src-{uuid.uuid4().hex[:10]}"

    async def _go() -> tuple[int, str]:
        async with get_session_factory()() as session:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE, max_concurrent=8)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            session.add(ServerModel(server_id=srv.id, model_id="alpha", status=ModelStatus.ready))
            await session.commit()
            assert srv.id is not None
            return srv.id, srv.name

    return asyncio.run(_go())


def _model_row(server_id: int) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id)
            )).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _edit_rows(server_id: int) -> list[ServerEdit]:
    async def _go() -> list[ServerEdit]:
        async with get_session_factory()() as session:
            return list((await session.exec(
                select(ServerEdit).where(ServerEdit.server_id == server_id).order_by(ServerEdit.id)
            )).all())

    return asyncio.run(_go())


def _sources(server_id: int) -> list[str | None]:
    return [row.source for row in _edit_rows(server_id)]


def _row(server_id: int) -> Server:
    async def _go() -> Server:
        async with get_session_factory()() as session:
            return await session.get(Server, server_id)

    return asyncio.run(_go())


class Capture:
    """A notification provider that records what the bus delivered."""

    name = "capture"
    enabled = True

    def __init__(self) -> None:
        self.events = []

    async def send(self, event) -> None:
        # The protocol is structural (#110): any object with event_name/payload/headline.
        self.events.append(event)

    async def available(self) -> bool:
        return True


def _fresh_bus(monkeypatch) -> tuple[NotificationManager, Capture]:
    bus = NotificationManager()
    cap = Capture()
    bus.register(cap)
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", bus)
    return bus, cap


def _notices(bus: NotificationManager, cap: Capture) -> list:
    asyncio.run(bus.drain())
    return [e for e in cap.events if e.event_name == "server_edited_by_admin"]


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


# --------------------------------------------------------------------------- one value per surface
def test_a_rest_edit_records_the_api_as_its_surface(monkeypatch):
    """The REST route writes `rest` on both a field change and an action-only row."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-rest-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, _name = _seed_server(uid)

        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 2}).status_code == 200
        assert c.post(f"/admin/api/v1/servers/{sid}/disable").status_code == 200
        assert c.post(f"/admin/api/v1/servers/{sid}/refresh").status_code in (200, 502)
        assert _sources(sid) == [EDIT_SOURCE_REST, EDIT_SOURCE_REST], \
            "a field change and an action-only row both name the surface"

        trail = c.get(f"/admin/api/v1/servers/{sid}/edits").json()
        assert [row["source"] for row in trail] == [EDIT_SOURCE_REST, EDIT_SOURCE_REST], \
            "the API's own trail must carry the value, not only the database row"

        notices = _notices(bus, cap)
        assert [e.payload()["source"] for e in notices] == [EDIT_SOURCE_REST, EDIT_SOURCE_REST]
        assert "over the API" in notices[0].headline()


def test_a_panel_form_post_records_the_panel_as_its_surface(monkeypatch):
    """The SSR routes are separate handlers, so each leg needs its own check; the delete leg is the
    one whose row an owner can only ever read after the fact."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-web-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, name = _seed_server(uid)

        assert c.post(
            f"/servers/{sid}",
            data={"csrf_token": _csrf(c), "name": name, "display_name": "", "engine_url": "",
                  "max_concurrent": "3", "node_type": "auto", "share_scope": "owner",
                  "model_access_mode": "blocklist"},
            follow_redirects=False,
        ).status_code == 303
        assert _row(sid).max_concurrent == 3
        assert c.post(f"/servers/{sid}/delete",
                      data={"csrf_token": _csrf(c)}, follow_redirects=False).status_code == 303
        assert _sources(sid) == [EDIT_SOURCE_WEB, EDIT_SOURCE_WEB]

        notices = _notices(bus, cap)
        assert [e.payload()["source"] for e in notices] == [EDIT_SOURCE_WEB, EDIT_SOURCE_WEB]
        assert "from the admin panel" in notices[1].headline()


def test_a_config_import_records_the_import_as_its_surface(monkeypatch):
    """A document must not be an invisible write: its rows say where they came from (#273's path)."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-imp-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, name = _seed_server(uid)

        r = c.post("/admin/api/v1/config?format=json",
                   json={"servers": [{"name": name, "max_concurrent": 5}]})
        assert r.status_code == 200, r.text
        assert _sources(sid) == [EDIT_SOURCE_CONFIG_IMPORT]

        notices = _notices(bus, cap)
        assert notices[0].payload()["source"] == EDIT_SOURCE_CONFIG_IMPORT
        assert "by a config import" in notices[0].headline()


def _all_events(bus: NotificationManager, cap: Capture) -> list:
    """Every event the bus delivered, drained once. `_notices` filters; this census does not, and
    #299's assertion is about what the cascade announced *instead* of a per-server notice."""
    asyncio.run(bus.drain())
    return list(cap.events)


# --------------------------------------------------------------------------- the account cascade (#299)
def test_deleting_an_account_records_one_row_per_server_it_tombstoned(monkeypatch):
    """The cascade used to stop a fleet silently: a tombstoned server's own trail said nobody had
    touched it, at the moment its engine secrets, model rows and routes were gone. Deleting one server
    through its own route has always written that row as `rest` or `web`, so the two paths disagreed
    about what a tombstone is worth recording.

    One announcement covers the act (#294's `account_deleted`), so the per-server notice is suppressed
    here: five machines stopped by one delete is one event, and the bus's rate guard would drop the
    later alerts while the rows they stand for survive.
    """
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-casc-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        first, _name = _seed_server(uid)
        second, _other = _seed_server(uid)

        assert c.delete(f"/admin/api/v1/users/{uid}").status_code == 204
        assert _sources(first) == [EDIT_SOURCE_CASCADE]
        assert _sources(second) == [EDIT_SOURCE_CASCADE], \
            "one row per machine the cascade stopped, not one row for the account"

        events = _all_events(bus, cap)
        assert not [e for e in events if e.event_name == "server_edited_by_admin"], \
            "the notice is shared by the act, so a fleet-wide stop must not post one alert per server"
        deleted = [e for e in events if e.event_name == "account_deleted"]
        assert len(deleted) == 1, "one account-wide announcement for one act"
        assert deleted[0].payload()["servers"] == 2
        assert deleted[0].payload()["shared_servers"] == [], \
            "the event names the servers that were shared beyond the account (#294), not every machine"

        trail = c.get(f"/admin/api/v1/servers/{first}/edits").json()
        assert trail[0]["source"] == EDIT_SOURCE_CASCADE, \
            "a tombstoned server still answers its own trail, and the row says where it came from"
        assert any("tombstoned when its account was deleted" in change for change in trail[0]["changes"])
        assert trail[0]["actor_name"] == ADMIN_USER, \
            "the administrator who performed the erasure is named, not the erased account"


def test_the_tombstoned_servers_trail_says_an_account_deletion_arrived(monkeypatch):
    """An administrator reading a dead machine's history sees the act in prose, not an empty trail."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-casc-page-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, name = _seed_server(uid)
        assert c.delete(f"/admin/api/v1/users/{uid}").status_code == 204
        _all_events(bus, cap)

        page = c.get(f"/servers/{sid}/edits")
        assert page.status_code == 200, page.text
        assert name in page.text
        assert "This server is deleted" in page.text
        assert "<td>by an account deletion</td>" in page.text
        assert "tombstoned when its account was deleted" in page.text


def test_an_account_erasing_itself_records_no_per_server_rows(monkeypatch):
    """#294's rule, applied to #299's rows: an account acting on itself has nobody to tell, and
    `record_edit` writes nothing when the actor owns the server. Its own `account_deleted` row on the
    account is the record, and the servers' trails stay as they were."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-casc-self-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, _name = _seed_server(uid)

    with TestClient(app) as o:
        _login_as(o, owner)
        r = o.post("/admin/api/v1/users/me/delete", json={"password": USER_PASS})
        assert r.status_code == 200, r.text
        assert r.json()["servers_tombstoned"] == 1

    assert _sources(sid) == [], "a self-erase is not an administrator edit of somebody else's machine"
    events = _all_events(bus, cap)
    assert not [e for e in events if e.event_name == "server_edited_by_admin"]
    assert len([e for e in events if e.event_name == "account_deleted"]) == 1


def _call_sites(text: str, marker: str = "record_edit(") -> list[str]:
    """Every call to `marker` in a module's source, read through to its matching close paren.

    Whole calls, not lines: a site that picks its surface per branch (#286 — an import records an
    ordinary document as `config_import` and a declared restore as `config_restore`) passes both
    constants inside one wrapped call, and a line-by-line scan would report a missing writer.
    """
    sites: list[str] = []
    for start in range(len(text) - len(marker)):
        if text[start:start + len(marker)] != marker:
            continue
        if text[max(0, start - 10):start].endswith(("async def ", "def ")):
            continue  # the definition, not a use of it
        depth = 0
        end = start + len(marker) - 1
        while end < len(text):
            if text[end] == "(":
                depth += 1
            elif text[end] == ")":
                depth -= 1
                if depth == 0:
                    break
            end += 1
        sites.append(text[start:end + 1])
    return sites


def test_every_surface_in_the_vocabulary_has_a_writer():
    """A constant nobody passes is a vocabulary that lies about what the router can record.

    Derived from the source of the write modules rather than from a hand-written list, so adding a
    surface without a call site — or a call site without a surface — fails here. One entry is not a
    surface at all: `engine_inference` (#255) is a *kind*, written by discovery's fingerprint cycle
    straight into `ServerEdit` rather than through `record_edit`, because there is no actor to hand
    a User and no notification to emit for nobody acting. It is censused against that write, so the
    kind cannot be added to the vocabulary without a writer any more than a surface can.
    """
    root = pathlib.Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai/admin"
    names = {
        "EDIT_SOURCE_REST": EDIT_SOURCE_REST,
        "EDIT_SOURCE_WEB": EDIT_SOURCE_WEB,
        "EDIT_SOURCE_CONFIG_IMPORT": EDIT_SOURCE_CONFIG_IMPORT,
        "EDIT_SOURCE_CONFIG_RESTORE": EDIT_SOURCE_CONFIG_RESTORE,
        "EDIT_SOURCE_INFERENCE": EDIT_SOURCE_INFERENCE,
        "EDIT_SOURCE_CASCADE": EDIT_SOURCE_CASCADE,
    }
    assert set(names.values()) == set(EDIT_SOURCES), "a vocabulary entry nobody even named"
    written: set[str] = set()
    for module in ("servers.py", "web.py", "config_io.py", "model_params.py",
                   "model_capabilities.py", "account_lifecycle.py"):
        for call in _call_sites((root / module).read_text()):
            written.update(value for name, value in names.items() if name in call)
    discovery = (
        pathlib.Path(__file__).resolve().parents[1]
        / "packages/router/src/buncha_ai/proxy/discovery.py"
    ).read_text()
    for call in _call_sites(discovery, marker="ServerEdit("):
        written.update(value for name, value in names.items() if name in call)
    assert written == set(EDIT_SOURCES), f"vocabulary {EDIT_SOURCES} vs writers {sorted(written)}"


def test_every_surface_in_the_vocabulary_has_prose_to_say_it():
    """A value the ledger accepts but has no wording for prints a raw identifier on the trail (#285).

    Checked as an exact match in both directions: a surface nobody can say, and a wording for a surface
    the ledger refuses to store, are both the same kind of drift.
    """
    assert set(EDIT_SOURCES) == set(EDIT_SOURCE_LABELS)


# --------------------------------------------------------------------------- the write refuses a made-up value
def test_record_edit_refuses_a_surface_that_is_not_in_the_vocabulary():
    """Keeping the column machine-readable is what makes it filterable and reportable later (#285)."""
    _ensure_tables()

    async def _go() -> None:
        async with get_session_factory()() as session:
            owner = User(username=f"own-vocab-{uuid.uuid4().hex[:8]}",
                         password_hash=hash_password(USER_PASS))
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            srv = Server(owner_id=owner.id, name=f"vocab-{uuid.uuid4().hex[:8]}",
                         connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            try:
                await record_edit(session, srv, admin, ["lowered its cap"], source="rest ")
            except ValueError as exc:
                assert "unknown edit source" in str(exc) and "rest" in str(exc)
            else:
                raise AssertionError("an unknown surface must not be stored as if it were one")
            assert not (await session.exec(
                select(ServerEdit).where(ServerEdit.server_id == srv.id)
            )).first()

    asyncio.run(_go())


# --------------------------------------------------------------------------- rows that never said
def test_a_row_written_before_the_column_existed_says_so_rather_than_guessing():
    """NULL is an honest "not recorded"; the trail, the API and the label all report it as such."""
    _ensure_tables()

    async def _seed_legacy(owner_id: int, actor_id: int, server_id: int) -> None:
        async with get_session_factory()() as session:
            session.add(ServerEdit(server_id=server_id, actor_id=actor_id, actor_name="root",
                                   changes_json=json.dumps(["lowered the cap"])))
            await session.commit()

    owner = f"own-legacy-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, _name = _seed_server(uid)
        admin_id = _edit_owner_uid()
        asyncio.run(_seed_legacy(uid, admin_id, sid))

        assert _sources(sid) == [None]
        trail = c.get(f"/admin/api/v1/servers/{sid}/edits").json()
        assert len(trail) == 1 and trail[0]["source"] is None

        rows = _history(sid)
        assert rows[0]["source"] is None
        assert rows[0]["source_label"] == "source not recorded"

    assert edit_source_label(None) == "source not recorded"
    assert edit_source_label("") == "source not recorded"
    # A value the vocabulary has no label for is still said by its own name, not swallowed.
    assert edit_source_label("future_surface") == "future_surface"


def _edit_owner_uid() -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _history(server_id: int) -> list[dict]:
    async def _go() -> list[dict]:
        async with get_session_factory()() as session:
            return await edit_history(session, server_id)

    return asyncio.run(_go())


def _card(html: str, server_id: int) -> str:
    """One server card's markup, anchored on its settings form (#228's anchor note)."""
    i = html.index(f'action="/servers/{server_id}" class="server-form"')
    start = html.rindex('class="card server-card server-row"', 0, i)
    end = html.find('class="card server-card server-row"', i)
    return html[start:end if end != -1 else len(html)]


# --------------------------------------------------------------------------- the readable trail (#285)
def test_the_trail_page_reads_the_whole_history_to_its_owner(monkeypatch):
    """The card prints one line; the page is where the owner reads the rest, without a script.

    Both halves of #285 are asserted together, because that is what the page is for: the verb the
    owner cannot undo (`took it out of rotation`) beside the surface it came from (`over the API`),
    newest first, and the sentence saying which of it the owner can put back.
    """
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-page-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, name = _seed_server(uid)
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 2}).status_code == 200
        assert c.post(f"/admin/api/v1/servers/{sid}/disable").status_code == 200
        _notices(bus, cap)

    with TestClient(app) as o:
        _login_as(o, owner)
        page = o.get(f"/servers/{sid}/edits")
        assert page.status_code == 200, page.text
        assert name in page.text
        assert "max concurrent 8 to 2" in page.text
        assert "took it out of rotation" in page.text
        assert page.text.index("took it out of rotation") < page.text.index("max concurrent 8 to 2"), \
            "newest first, like the card and the API"
        assert page.text.count("<td>over the API</td>") == 2, \
            "one surface cell per row, so a reader can see both came from the same place"
        assert "only an owner re-enables" in page.text
        assert "GET /admin/api/v1/servers/" in page.text  # the same rows as data, for a script


def test_a_grantee_and_a_stranger_get_the_not_found_answer_rather_than_a_trail():
    """Being shared with a server does not make its operating history yours (#206's read rule)."""
    _ensure_tables()
    owner = f"own-grn-{uuid.uuid4().hex[:8]}"
    grantee = f"grn-{uuid.uuid4().hex[:8]}"
    other = f"oth-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, _name = _seed_server(uid)
        _grant(sid, _create_user(c, grantee))
        _create_user(c, other)
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 2}).status_code == 200

    for username in (grantee, other):
        with TestClient(app) as v:
            _login_as(v, username)
            miss = v.get(f"/servers/{sid}/edits", follow_redirects=False)
            assert miss.status_code == 303 and miss.headers["location"] == "/servers", \
                "an empty trail would say 'nothing happened', which is a different lie"
            assert "Server not found." in v.get("/servers").text
            assert "max concurrent 8 to 2" not in v.get("/servers").text


def test_a_signed_out_viewer_is_sent_to_sign_in():
    """The page is a page, so it follows the panel's sign-in rule rather than answering 401."""
    _ensure_tables()
    with TestClient(app) as anon:
        r = anon.get("/servers/1/edits", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_a_deleted_servers_trail_page_is_where_the_owner_reads_the_aftermath(monkeypatch):
    """#168 keeps the rows past the anonymization precisely so this page can still answer."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-tomb-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, name = _seed_server(uid)
        assert c.post(f"/servers/{sid}",
                      data={"csrf_token": _csrf(c), "name": name, "display_name": "",
                            "engine_url": "", "max_concurrent": "3", "node_type": "auto",
                            "share_scope": "owner", "model_access_mode": "blocklist"},
                      follow_redirects=False).status_code == 303
        assert c.post(f"/servers/{sid}/delete", data={"csrf_token": _csrf(c)},
                      follow_redirects=False).status_code == 303
        _notices(bus, cap)

    with TestClient(app) as o:
        _login_as(o, owner)
        page = o.get(f"/servers/{sid}/edits")
        assert page.status_code == 200, page.text
        assert "This server is deleted" in page.text
        assert "deleted the server" in page.text
        assert "max concurrent 8 to 3" in page.text
        assert page.text.count("<td>from the admin panel</td>") == 2


def test_a_server_nobody_has_changed_says_so(monkeypatch):
    """An empty trail is an answer, not a blank page: the owner has to be able to tell the two apart."""
    _ensure_tables()
    owner = f"own-clean-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        sid, _name = _seed_server(_create_user(c, owner))

    with TestClient(app) as o:
        _login_as(o, owner)
        page = o.get(f"/servers/{sid}/edits")
        assert page.status_code == 200, page.text
        assert "No administrator has changed this server" in page.text
        assert "only an owner re-enables" in page.text


def test_the_card_names_the_surface_and_links_to_the_trail(monkeypatch):
    """The one line on the card is where the owner learns a trail exists, so it says which surface
    wrote it and points at the page that shows the rest (#285)."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-card-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, _name = _seed_server(uid)
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 2}).status_code == 200
        _notices(bus, cap)

    with TestClient(app) as o:
        _login_as(o, owner)
        card = _card(o.get("/servers").text, sid)
        assert "over the API" in card
        assert f'href="/servers/{sid}/edits"' in card
        assert "max concurrent 8 to 2" in card


# --------------------------------------------------------------------------- clearing the line (#978)
def _stamp(server_id: int):
    """The owner's dismiss stamp, read straight from the row."""
    async def _go():
        async with get_session_factory()() as session:
            srv = await session.get(Server, server_id)
            return srv.edits_acknowledged_at

    return asyncio.run(_go())


def _dismiss(client: TestClient, server_id: int, **kwargs):
    return client.post(f"/servers/{server_id}/edits/dismiss",
                       data={"csrf_token": _csrf(client)}, follow_redirects=False, **kwargs)


def test_dismissing_the_card_line_clears_it_without_touching_the_record(monkeypatch):
    """#978: the alert used to be forever. Dismissing hides the card's line and deletes nothing —
    the trail page and the REST door still read every row, which is the whole point of stamping a
    cutoff instead of dropping a row an auditor owns."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-dism-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, _name = _seed_server(uid)
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 2}).status_code == 200
        assert c.post(f"/admin/api/v1/servers/{sid}/disable").status_code == 200
        _notices(bus, cap)

    with TestClient(app) as o:
        _login_as(o, owner)
        before = _card(o.get("/servers").text, sid)
        assert "took it out of rotation" in before, "the card prints the newest row only"
        assert f'action="/servers/{sid}/edits/dismiss"' in before, "the control is on the line"
        assert _stamp(sid) is None

        r = _dismiss(o, sid)
        assert r.status_code == 303 and r.headers["location"] == "/servers"
        assert _stamp(sid) is not None
        page = o.get("/servers")
        assert "Hid the notice" in page.text
        card = _card(page.text, sid)
        assert "max concurrent 8 to 2" not in card
        assert "took it out of rotation" not in card
        assert f'action="/servers/{sid}/edits/dismiss"' not in card, "nothing to dismiss, no button"

        # The record is untouched, on both doors that read it.
        page = o.get(f"/servers/{sid}/edits")
        assert page.status_code == 200, page.text
        assert "max concurrent 8 to 2" in page.text
        assert "took it out of rotation" in page.text
        api = o.get(f"/admin/api/v1/servers/{sid}/edits")
        assert api.status_code == 200, api.text
        assert len(api.json()) == 2, "the door still returns both rows: a stamp hides a line, not a record"


def test_a_newer_foreign_edit_brings_the_notice_back_by_itself(monkeypatch):
    """A dismiss means "I have read everything up to now", never "stop telling me".

    This is the assertion that separates the two: with a mute, or with a deletion, the line would
    stay gone and an owner would never learn about the change that came after.
    """
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-ret-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, _name = _seed_server(uid)
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 2}).status_code == 200

    with TestClient(app) as o:
        _login_as(o, owner)
        assert _dismiss(o, sid).status_code == 303
        assert "max concurrent 8 to 2" not in _card(o.get("/servers").text, sid)

    with TestClient(app) as c:
        _login(c)
        # A *reduction*, because #243's reduce-only gate refuses an admin raising a foreign server's
        # `max_concurrent` — the widening here would flash a refusal instead of writing a trail row,
        # and the test would then prove nothing about the stamp.
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 1}).status_code == 200
        _notices(bus, cap)

    with TestClient(app) as o:
        _login_as(o, owner)
        card = _card(o.get("/servers").text, sid)
        assert "max concurrent 2 to 1" in card, "the line returns for the change after the stamp"
        assert "/edits/dismiss" in card, "with its own control again, because there is something to dismiss"


def test_dismissing_a_server_nobody_changed_says_there_is_nothing_to_dismiss():
    """An owner's own edits write no rows (#243 D), so a clean card has no line and a stamp would
    claim a success the reader cannot see. The `info` flash is the honest answer, and it writes
    nothing."""
    _ensure_tables()
    owner = f"own-cln-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        sid, _name = _seed_server(_create_user(c, owner))

    with TestClient(app) as o:
        _login_as(o, owner)
        assert "admin-edit-note" not in _card(o.get("/servers").text, sid)
        r = _dismiss(o, sid)
        assert r.status_code == 303
        assert "nothing to dismiss" in o.get("/servers").text.lower()
        assert _stamp(sid) is None


def test_only_the_owner_can_dismiss_somebodys_notice():
    """The line is addressed to the owner; an administrator clearing it would hide the notice
    before the person it tells has read it. A grantee never sees the line at all (#206)."""
    _ensure_tables()
    owner = f"own-who-{uuid.uuid4().hex[:8]}"
    grantee = f"grn-who-{uuid.uuid4().hex[:8]}"
    other = f"oth-who-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c, owner)
        sid, _name = _seed_server(uid)
        _grant(sid, _create_user(c, grantee))
        _create_user(c, other)
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 2}).status_code == 200

    with TestClient(app) as v:
        _login_as(v, grantee)
        assert _dismiss(v, sid).status_code == 303
        assert "Server not found." in v.get("/servers").text, \
            "a grantee gets the same not-found answer as the trail page (#206), not a message " \
            "that says a notice exists on a machine they merely borrow"
        assert _stamp(sid) is None

    with TestClient(app) as v:
        _login_as(v, other)
        assert _dismiss(v, sid).status_code == 303
        assert "Server not found." in v.get("/servers").text
        assert _stamp(sid) is None

    # An administrator reads the trail and cannot stamp it either.
    with TestClient(app) as a:
        _login(a)
        assert "admin-edit-note" not in _card(a.get("/servers").text, sid), \
            "the line is the owner's, so an admin's card of a foreign server carries nothing"
        assert _dismiss(a, sid).status_code == 303
        assert "Only the owner can dismiss" in a.get("/servers").text
        assert _stamp(sid) is None
        assert a.get(f"/servers/{sid}/edits").status_code == 200, "reading is not the same as clearing"


def test_a_signed_out_viewer_is_sent_to_sign_in_rather_than_stamping():
    """The route is a panel POST, so it follows the panel's sign-in rule like the trail page."""
    _ensure_tables()
    with TestClient(app) as anon:
        r = anon.post("/servers/1/edits/dismiss", data={"csrf_token": "x"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
