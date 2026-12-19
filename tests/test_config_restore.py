"""#286: `?restore=true` re-applies a config document across the owner boundary, and says so.

A backup is the thing an operator re-applies after breaking a configuration, and the request history,
users and keys have to survive — which is what a config import does and a database file restore does
not. But #243 makes a foreign server reducible only and its prices the owner's alone, so an ordinary
import cannot put a broken fleet back: the fields that broke it are the fields the import refuses.
The maintainer's answer A (comment 7425) adds a declared restore flag rather than loosening the rule,
on the condition that the write is loud. Pinned here, in that order:

* **the flag lifts the reduce-only gate and the price rule** — a raised `max_concurrent`, a revealed
  hidden model, an opened nested-router gate, a preferred node and a price all land on a foreign server;
* **without it the import is unchanged** — the same document skips exactly what it skips today, and
  the counters report zero restored rows either way;
* **it lifts nothing else**: an engine URL, a widened share scope (#141), a minted or cleared tunnel
  token and a posture loosening (#279) are all still refused, and `restore` does not imply
  `acknowledge_posture`;
* **every foreign row it writes announces itself** — `source=config_restore` (#285) in that server's
  history, `server_edited_by_admin` to its owner, `restore_applied`/`restore_rows` in the response, and
  one `config_import_restore_applied` line naming the actor, the servers and the price rows.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    EDIT_SOURCE_CONFIG_IMPORT,
    EDIT_SOURCE_CONFIG_RESTORE,
    ConnectMode,
    ModelAccessMode,
    ModelStatus,
    NodeType,
    Server,
    ServerEdit,
    ServerModel,
    ShareScope,
    User,
)
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import reset_runtime_settings, set_runtime_setting
from buncha_ai.share_windows import ShareWindow, dump_windows

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:9/"
OTHER_ENGINE = "http://127.0.0.1:9999/"
OLD_TOKEN_HASH = "token-hash-that-a-restore-must-not-touch"


# --------------------------------------------------------------------------- helpers
def _ensure_tables() -> None:
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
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


def _add_user(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            user = User(username=username, password_hash=hash_password("foreignpwd1"),
                        is_admin=False)
            session.add(user)
            await session.commit()
            assert user.id is not None
            return user.id

    return asyncio.run(_go())


def _add_foreign_server(owner_id: int, *, tunnel: bool = False) -> tuple[int, str]:
    """Somebody else's server, every knob set the way an import may not move it (#243 C3).

    `slow`, a low cap, the gate closed and one model hidden in a blocklist are each the *refused*
    direction of a restore, so one document exercises all four; the model row is discovered-looking and
    unpriced, which is what a price entry needs to land on.
    """
    name = f"rst-{uuid.uuid4().hex[:10]}"

    async def _go() -> tuple[int, str]:
        async with get_session_factory()() as session:
            srv = Server(
                owner_id=owner_id, name=name,
                connect_mode=ConnectMode.tunnel if tunnel else ConnectMode.direct,
                engine_url=DEAD_ENGINE, max_concurrent=2, node_type=NodeType.slow,
                model_access_mode=ModelAccessMode.blocklist,
                model_selection_json=json.dumps(["alpha"]),
                allow_nested_router=False, single_model_mode=False,
                share_scope=ShareScope.owner,
                tunnel_token_hash=OLD_TOKEN_HASH if tunnel else None,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            session.add(ServerModel(server_id=srv.id, model_id="alpha", status=ModelStatus.ready))
            await session.commit()
            assert srv.id is not None
            return srv.id, srv.name

    return asyncio.run(_go())


def _price(name: str, model_id: str, *, cin: float, cout: float) -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None and srv.id is not None
            row = (await session.exec(select(ServerModel).where(
                ServerModel.server_id == srv.id, ServerModel.model_id == model_id))).first()
            assert row is not None
            row.cost_in_per_mtok = cin
            row.cost_out_per_mtok = cout
            session.add(row)
            await session.commit()

    asyncio.run(_go())


def _server(name: str) -> Server:
    async def _go() -> Server:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None
            return srv

    return asyncio.run(_go())


def _set_schedule(name: str, windows: list[ShareWindow]) -> None:
    """Give a server a schedule directly, so a test starts from a drawn one rather than an empty column."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            srv.share_windows_json = dump_windows(windows)
            session.add(srv)
            await session.commit()

    asyncio.run(_go())


def _prices(name: str, model_id: str) -> dict[str, float | None]:
    async def _go() -> dict[str, float | None]:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None and srv.id is not None
            row = (await session.exec(select(ServerModel).where(
                ServerModel.server_id == srv.id, ServerModel.model_id == model_id))).first()
            assert row is not None
            return {"in": row.cost_in_per_mtok, "cached": row.cost_cached_in_per_mtok,
                    "out": row.cost_out_per_mtok}

    return asyncio.run(_go())


def _edit_rows(name: str) -> list[ServerEdit]:
    async def _go() -> list[ServerEdit]:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None
            return list((await session.exec(
                select(ServerEdit).where(ServerEdit.server_id == srv.id).order_by(ServerEdit.id)
            )).all())

    return asyncio.run(_go())


def _sources(name: str) -> list[str | None]:
    return [row.source for row in _edit_rows(name)]


def _changes(name: str) -> list[str]:
    return [str(c) for row in _edit_rows(name) for c in json.loads(row.changes_json)]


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


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303


def _import(client: TestClient, doc: dict, *, restore: bool = False,
            acknowledge: bool = False) -> dict:
    """The route with the two acknowledgements spelled out separately (#286's shape: neither implies
    the other, so a test that wants both passes both)."""
    url = "/admin/api/v1/config?format=json"
    if restore:
        url += "&restore=true"
    if acknowledge:
        url += "&acknowledge_posture=true"
    r = client.post(url, json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _raise_everything(name: str) -> dict:
    """One document that asks, of a foreign server, for everything #243's reduce-only rule refuses.

    A raised cap, a preferred node, an opened gate, a revealed hidden model and a reprice. Written as
    one document because the point of the flag is that a restore re-applies a whole fleet export, not
    one field at a time. The credential and share fields a restore must still refuse are their own
    document below, so a reader can see the two halves apart.
    """
    return {
        "servers": [{
            "name": name,
            "max_concurrent": 8,
            "node_type": "fast",
            "allow_nested_router": True,
            "model_access_mode": "blocklist",
            "model_selection": [],
        }],
        "model_costs": [{"server": name, "model": "alpha",
                         "cost_in_per_mtok": 0.5, "cost_out_per_mtok": 1.5}],
    }


def _credentials_and_share(name: str) -> dict:
    """The two fields a restore does not lift: what the router talks to (#243 A), and who may read it
    (#141 — a widening share is not a repair of anything, so the flag leaves it alone)."""
    return {"servers": [{"name": name, "engine_url": OTHER_ENGINE, "share_scope": "all"}]}


# --------------------------------------------------------------------------- what the flag lifts
def test_a_restore_applies_the_fields_an_import_refuses(monkeypatch):
    """The ticket's use case, pinned: the same document restores what an ordinary import skips."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    owner = f"own-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        _sid, name = _add_foreign_server(_add_user(owner))
        _price(name, "alpha", cin=1.0, cout=2.0)

        result = _import(c, _raise_everything(name), restore=True)
        assert result["servers_updated"] == 1, result
        assert result["costs_updated"] == 1, result
        assert result["costs_skipped"] == 0, result

        srv = _server(name)
        assert srv.max_concurrent == 8, "a restore must be able to raise a cap"
        assert srv.node_type == NodeType.fast
        assert srv.allow_nested_router is True, "a fleet whose gate was open restores open"
        assert json.loads(srv.model_selection_json) == [], "a hidden model comes back hidden-free"
        assert srv.engine_url == DEAD_ENGINE, "but re-pointing the engine stays the owner's (#243 A)"
        assert srv.share_scope == ShareScope.owner, "#141's share rule is not a #243 rule"
        assert _prices(name, "alpha") == {"in": 0.5, "cached": None, "out": 1.5}, \
            "a price is the other thing a restore has to be able to put back"
        assert result["restore_applied"] == 2, result

        rows = _edit_rows(name)
        assert [row.source for row in rows] == [EDIT_SOURCE_CONFIG_RESTORE] * 2, \
            "the owner's trail must say a restore, not an unexplained raise"
        blob = " ".join(_changes(name))
        assert "max concurrent 2 to 8" in blob
        assert "changed model 'alpha' prices" in blob and "0.5" in blob and "1.5" in blob
        assert "engine_url" not in blob and "share scope" not in blob

        notices = _notices(bus, cap)
        assert len(notices) == 2
        assert {e.payload()["source"] for e in notices} == {EDIT_SOURCE_CONFIG_RESTORE}
        assert all("restored from a config document" in e.headline() for e in notices), \
            [e.headline() for e in notices]


def test_restore_rows_name_the_server_the_kind_and_the_sentences():
    """`restore_rows` is the operator's own view of what the flag reached across (#286)."""
    _ensure_tables()
    with TestClient(app) as c:
        _login(c)
        _owner, name = _add_foreign_server(_add_user(f"own-{uuid.uuid4().hex[:8]}"))
        _price(name, "alpha", cin=1.0, cout=2.0)
        result = _import(c, _raise_everything(name), restore=True)

        rows = result["restore_rows"]
        assert len(rows) == result["restore_applied"] == 2
        assert {row["kind"] for row in rows} == {"server fields", "model price"}
        assert {row["server"] for row in rows} == {name}
        priced = next(row for row in rows if row["kind"] == "model price")
        assert priced["model"] == "alpha"
        # The same words the owner reads in their history, so nothing says it twice differently.
        assert priced["changes"] == _changes(name)[-1:]
        assert "over the API" not in " ".join(c for row in rows for c in row["changes"])


def test_the_same_document_without_the_flag_changes_nothing_it_may_not_change():
    """No flag, no door: every #243 refusal still happens, and the counters say nothing was restored."""
    _ensure_tables()
    with TestClient(app) as c:
        _login(c)
        _sid, name = _add_foreign_server(_add_user(f"own-{uuid.uuid4().hex[:8]}"))
        _price(name, "alpha", cin=1.0, cout=2.0)

        with capture_logs() as logs:
            result = _import(c, _raise_everything(name))
        assert result["restore_applied"] == 0
        assert result["restore_rows"] == []
        assert result["costs_updated"] == 0 and result["costs_skipped"] == 1

        srv = _server(name)
        assert srv.max_concurrent == 2 and srv.node_type == NodeType.slow
        assert srv.allow_nested_router is False
        assert json.loads(srv.model_selection_json) == ["alpha"]
        assert srv.engine_url == DEAD_ENGINE and srv.share_scope == ShareScope.owner
        assert _prices(name, "alpha") == {"in": 1.0, "cached": None, "out": 2.0}

        skips = [e for e in logs if e["event"] == "config_server_field_skipped"]
        assert len(skips) == 4, [e["reason"] for e in skips]  # cap, node, gate, hidden model
        assert all("may only reduce a server they do not own" in e["reason"] for e in skips)
        assert _edit_rows(name) == [], "a refused field leaves no record for anyone to read"


def test_a_restore_reports_the_price_rows_it_wrote_and_who_ran_it():
    """The loud half of the answer: one warning line per import, naming actor, servers and prices."""
    _ensure_tables()
    with TestClient(app) as c:
        _login(c)
        first = _add_foreign_server(_add_user(f"own-a-{uuid.uuid4().hex[:8]}"))
        second = _add_foreign_server(_add_user(f"own-b-{uuid.uuid4().hex[:8]}"))
        for name in (first[1], second[1]):
            _price(name, "alpha", cin=1.0, cout=2.0)
        doc = {"servers": [{"name": first[1], "max_concurrent": 6}],
               "model_costs": [{"server": first[1], "model": "alpha", "cost_out_per_mtok": 9.0},
                               {"server": second[1], "model": "alpha", "cost_out_per_mtok": 7.0}]}

        with capture_logs() as logs:
            result = _import(c, doc, restore=True)

        line = next(e for e in logs if e["event"] == "config_import_restore_applied")
        assert line["actor_name"] == ADMIN_USER
        assert line["foreign_servers"] == 2
        assert line["price_rows"] == 2
        assert "owner boundary" in line["rule"] and "?acknowledge_posture" in line["rule"], \
            "the log line must say what the flag was allowed to lift, not only that it wrote"
        assert result["restore_applied"] == 3  # two reprices + one server-field row
        assert result["servers_updated"] == 1
        assert [row["kind"] for row in result["restore_rows"]] == [
            "server fields", "model price", "model price"]
        assert [e["event"] for e in logs].count("config_import_restore_applied") == 1, \
            "one line per call, not one per row"


def test_a_version1_fleetwide_entry_reaches_the_whole_fleet_only_when_restoring():
    """A price entry with no server is fleet-wide by definition; the flag decides whose fleet."""
    _ensure_tables()
    with TestClient(app) as c:
        _login(c)
        foreign = _add_foreign_server(_add_user(f"own-{uuid.uuid4().hex[:8]}"))
        doc = {"model_costs": [{"model": "alpha", "cost_out_per_mtok": 4.0}]}

        _import(c, doc)
        assert _prices(foreign[1], "alpha")["out"] is None, \
            "without the flag a version-1 entry stays inside the importer's own fleet (#243)"
        _import(c, doc, restore=True)
        assert _prices(foreign[1], "alpha")["out"] == 4.0
        assert EDIT_SOURCE_CONFIG_RESTORE in _sources(foreign[1])


def test_a_capability_declaration_from_a_restore_says_it_came_from_a_restore(monkeypatch):
    """The overlay section never refused a foreign server (#273), so the flag changes its *wording*
    only — and that wording is still the difference the owner has to see."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    name = _add_foreign_server(_add_user(f"own-{uuid.uuid4().hex[:8]}"))[1]
    doc = {"model_capabilities": [{"server": name, "model": "alpha",
                                   "declared": {"tools": True}}]}
    with TestClient(app) as c:
        _login(c)
        plain = _import(c, doc)
        assert plain["capabilities_updated"] == 1
        assert plain["restore_applied"] == 0
        assert _sources(name) == [EDIT_SOURCE_CONFIG_IMPORT]

        restored = _import(c, {"model_capabilities": [{"server": name, "model": "alpha",
                                                      "declared": {"tools": False}}]},
                           restore=True)
        assert restored["capabilities_updated"] == 1
        assert restored["restore_applied"] == 1
        assert restored["restore_rows"][0]["kind"] == "capability overlay"
        assert _sources(name) == [EDIT_SOURCE_CONFIG_IMPORT, EDIT_SOURCE_CONFIG_RESTORE]
        assert "restored from a config document" in _notices(bus, cap)[-1].headline()


# --------------------------------------------------------------------------- what the flag does not lift
def test_a_restore_still_refuses_an_engine_url_and_a_widened_share():
    """The credential gate and #141 are not #243's reduce-only rule, and the flag lifts neither."""
    _ensure_tables()
    with TestClient(app) as c:
        _login(c)
        name = _add_foreign_server(_add_user(f"own-{uuid.uuid4().hex[:8]}"))[1]
        with capture_logs() as logs:
            result = _import(c, _credentials_and_share(name), restore=True)

        srv = _server(name)
        assert srv.engine_url == DEAD_ENGINE
        assert srv.share_scope == ShareScope.owner
        assert result["restore_applied"] == 0, "a refused field is not a restored row"
        assert _edit_rows(name) == []
        reasons = [e["reason"] for e in logs if e["event"] == "config_server_field_skipped"]
        assert any("owner" in r.lower() for r in reasons), reasons
        assert any(e["event"] == "config_server_share_skipped" for e in logs)


def test_a_restore_cannot_give_a_foreign_server_its_first_schedule():
    """#141's schedule rule survives #243's flag, at the case the minute test used to miss.

    Ruling 24662 ¶4 puts a document's `share_windows` under the same narrowing rule as `share_scope`, and
    ¶2's parenthetical calls the **first** window on a server that had none a widening. A restore raises
    a cap and puts prices back, and still cannot do this; the entry's other field lands, because the
    import skips a field rather than aborting an entry.
    """
    _ensure_tables()
    with TestClient(app) as c:
        _login(c)
        name = _add_foreign_server(_add_user(f"own-{uuid.uuid4().hex[:8]}"))[1]
        with capture_logs() as logs:
            _import(c, {"servers": [{"name": name, "max_concurrent": 8,
                                     "share_windows": [{"days": [0], "start": "09:00", "end": "17:00"}]}]},
                    restore=True)
        assert any(e["event"] == "config_server_schedule_skipped" for e in logs), logs
    srv = _server(name)
    assert srv.max_concurrent == 8, "a refused schedule is a skipped field, not a skipped entry"
    assert json.loads(srv.share_windows_json) == [], "the first window must not reach the row"


def test_a_config_entry_may_cut_a_foreign_schedule_but_not_widen_it():
    """Both sides of ruling 24662 ¶2 through the import door, which is where #693's review looked next.

    The minute comparison — not the new no-schedule rule — is what decides these two, so they are the
    pair that keeps the gate honest on a server that already has a schedule: a document may take hours
    away from somebody else's machine and may not give it back. Each entry carries `max_concurrent`
    because a skipped field must not become a skipped entry.
    """
    _ensure_tables()
    monday = ShareWindow(days=(0,), start=9 * 60, end=17 * 60)
    with TestClient(app) as c:
        _login(c)
        wide, tight = (_add_foreign_server(_add_user(f"own-{uuid.uuid4().hex[:8]}"))[1] for _ in range(2))
        _set_schedule(wide, [monday])
        _set_schedule(tight, [monday])

        with capture_logs() as logs:
            _import(c, {"servers": [
                {"name": wide, "display_name": "wide",
                 "share_windows": [{"days": [0], "start": "08:00", "end": "17:00"}]},
                {"name": tight, "display_name": "tight",
                 "share_windows": [{"days": [0], "start": "10:00", "end": "16:00"}]},
            ]})
        skipped = [e for e in logs if e["event"] == "config_server_schedule_skipped"]
        assert [e["name"] for e in skipped] == [wide], skipped
    narrowed = ShareWindow(days=(0,), start=10 * 60, end=16 * 60)
    for name, expect, label in ((wide, [monday], "wide"), (tight, [narrowed], "tight")):
        srv = _server(name)
        assert json.loads(srv.share_windows_json) == json.loads(dump_windows(expect)), name
        # The entry was not skipped along with the field: the label beside a refused schedule landed.
        assert srv.display_name == label, name


def test_a_restore_never_mints_or_clears_a_tunnel_token():
    """A restore repairs configuration, not credentials — an export carries no token to put back."""
    _ensure_tables()
    with TestClient(app) as c:
        _login(c)
        _sid, name = _add_foreign_server(_add_user(f"own-{uuid.uuid4().hex[:8]}"), tunnel=True)
        _import(c, {"servers": [{"name": name, "max_concurrent": 9}]}, restore=True)
        srv = _server(name)
        assert srv.tunnel_token_hash == OLD_TOKEN_HASH
        assert srv.max_concurrent == 9, "the field the restore was asked for still applied"


def test_a_restore_does_not_loosen_posture_unless_that_is_acknowledged_too():
    """Two separate acknowledgements (#286's answer): a backup is not a licence to drop a protection."""
    _ensure_tables()

    def _clean() -> None:
        asyncio.run(reset_runtime_settings())

    _clean()
    try:
        with TestClient(app) as c:
            _login(c)
            # Signed in first, then the protection goes on: `cookie_secure` makes every *new* cookie
            # Secure, and TestClient speaks plain HTTP, so flipping it before the sign-in would break
            # the sign-in rather than the import (#279's test does the same dance).
            asyncio.run(set_runtime_setting("cookie_secure", True))
            name = _add_foreign_server(_add_user(f"own-{uuid.uuid4().hex[:8]}"))[1]
            doc = {"settings": {"cookie_secure": False},
                   "servers": [{"name": name, "max_concurrent": 7}]}

            restored = _import(c, doc, restore=True)
            assert restored["posture_skipped"] == 1 and restored["posture_applied"] == 0
            assert restored["restore_applied"] == 1, "the server row still restored"
            assert _server(name).max_concurrent == 7
            assert c.get("/admin/api/v1/settings").json()["overrides"].get("cookie_secure") is True, \
                "the refused row must not have moved the protection"

            both = _import(c, doc, restore=True, acknowledge=True)
            assert both["posture_applied"] == 1 and both["posture_skipped"] == 0
            assert both["posture_changed"]["cookie_secure"] == [True, False]
            assert c.get("/admin/api/v1/settings").json()["overrides"]["cookie_secure"] is False
    finally:
        _clean()


def test_a_restore_of_the_importers_own_fleet_reports_nothing_crossed(monkeypatch):
    """A restore that touches only the importer's servers restores them and tells nobody anything."""
    _ensure_tables()
    bus, cap = _fresh_bus(monkeypatch)
    with TestClient(app) as c:
        _login(c)
        name = _add_foreign_server(_admin_id())[1]  # owned by the account running the import
        _price(name, "alpha", cin=1.0, cout=2.0)
        result = _import(c, _raise_everything(name), restore=True)

        assert result["servers_updated"] == 1 and result["costs_updated"] == 1
        assert result["restore_applied"] == 0 and result["restore_rows"] == []
        assert _edit_rows(name) == [], "an owner's own write needs no notice (#243 D)"
        assert _notices(bus, cap) == []
        assert _server(name).max_concurrent == 8


def test_a_restore_ahead_of_the_fleet_is_still_a_skip():
    """The flag widens who may be written, never what exists: no server, no row invented (#253)."""
    _ensure_tables()
    with TestClient(app) as c:
        _login(c)
        doc = {"servers": [{"name": f"gone-{uuid.uuid4().hex[:8]}", "max_concurrent": 4}],
               "model_costs": [{"server": f"no-such-{uuid.uuid4().hex[:8]}", "model": "alpha",
                                "cost_out_per_mtok": 1.0}]}
        result = _import(c, doc, restore=True)
        assert result["servers_created"] == 1, "a new entry is still created by a restore"
        assert result["costs_skipped"] == 1 and result["costs_updated"] == 0
        assert result["restore_applied"] == 0, "a created row is not a cross-owner write"


def test_every_import_reports_the_restore_counters_even_when_nobody_asked():
    """An absent key would read as 'this router does not report restores' rather than as an answer."""
    _ensure_tables()
    with TestClient(app) as c:
        _login(c)
        name = _add_foreign_server(_admin_id())[1]
        result = _import(c, {"servers": [{"name": name, "max_concurrent": 3}]})
        assert result["restore_applied"] == 0
        assert result["restore_rows"] == []


def test_the_guide_and_the_security_page_both_state_the_exception():
    """A documented door around an answer of record has to be found where a reader looks (#286)."""
    import pathlib

    repo = pathlib.Path(__file__).resolve().parents[1]
    guide = (repo / "docs" / "admin-api.md").read_text(encoding="utf-8")
    section = guide.split("## 6. Whole-config import / export")[1].split("## 7.")[0]
    assert "?restore=true" in section
    assert "restore_applied" in section and "restore_rows" in section
    assert "config_import_restore_applied" in section
    assert "PRICE_RULE" in section or "price" in section
    for still_refused in ("acknowledge_posture", "engine key", "tunnel token"):
        assert still_refused in section, still_refused

    hardening = (repo / "docs" / "security.md").read_text(encoding="utf-8")
    subsection = hardening.split("### An administrator's authority over someone else's server")[1]
    assert "?restore=true" in subsection
    assert "#286" in subsection
    assert "config_restore" in subsection
