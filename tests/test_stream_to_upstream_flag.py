"""#434: the per-server stream-and-reassemble lever, stored and editable.

Ruling 23210 put the lever on the server and made it invisible to the caller; 23215 settled what the
default is — on for engine families the router has probed, off for families nobody has measured, with
the per-server flag overriding that statement in **both** directions. Three positions therefore have to
survive every surface, and this file checks each of them on each one:

- the column, whose NULL is "the family decides" and which has no default of its own;
- the REST surface, where `"default"` is the only spelling that returns a row to the family;
- the settings card, whose control is a select because a checkbox cannot say "hand it back";
- the config document, whose `null` means the same thing as `"default"`;
- #243's authority rule, which lets an administrator turn a foreign machine's lever off and not on.

The last group is the honest-build invariant: no engine family has been measured for reassembled usage
yet, so every shipped default is off and no verdict can be quieter than that. `streamprobe`
(`scripts/loadtest`) is what earns one, and a family that turns on without stating the measurement that
earned it fails the guard here.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import pathlib
import uuid

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import inspect
from sqlalchemy.engine import make_url
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server
from buncha_ai.proxy.engines import base as engines
from buncha_ai.proxy.stream_upstream import (
    family_statement,
    stream_to_upstream_enabled,
    stream_to_upstream_state,
    stream_upstream_for,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"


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


def _csrf(client: TestClient, path: str = "/servers") -> str:
    client.get(path)
    return client.cookies.get("lr_csrf")


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _row(server_id: int) -> Server:
    async def _go() -> Server:
        async with get_session_factory()() as session:
            return await session.get(Server, server_id)

    return asyncio.run(_go())


def _set_engine_type(server_id: int, engine_type: str | None) -> None:
    """Fingerprints a row without running discovery, so a test can ask about a named family.

    Discovery writes this column from a probe; setting it directly is how the family half of the
    verdict gets tested without an engine to probe.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            server = await session.get(Server, server_id)
            server.engine_type = engine_type
            session.add(server)
            await session.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- the resolver
def _server(*, flag: bool | None = None, engine_type: str | None = "vllm") -> Server:
    return Server(id=1, owner_id=1, name="s1", connect_mode=ConnectMode.direct,
                  engine_url=DEAD_ENGINE, engine_type=engine_type, stream_to_upstream=flag)


def test_no_operator_value_follows_the_engine_family():
    assert stream_to_upstream_enabled(_server(flag=None)) is False


def test_the_operator_override_wins_in_both_directions(monkeypatch):
    """The point of 23215's second half: an override outranks the family, whichever way it points."""
    monkeypatch.setattr(engines.EngineAdapter, "stream_to_upstream_default", True)
    assert stream_to_upstream_enabled(_server(flag=None)) is True
    assert stream_to_upstream_enabled(_server(flag=False)) is False
    monkeypatch.setattr(engines.EngineAdapter, "stream_to_upstream_default", False)
    assert stream_to_upstream_enabled(_server(flag=True)) is True


def test_an_unknown_or_unfingerprinted_engine_has_no_family_statement():
    assert family_statement(None) == (False, None)
    assert family_statement("not-a-family") == (False, None)


def test_the_reason_names_whose_verdict_it_is(monkeypatch):
    """#255's rule applied to a three-valued flag: a default an operator cannot see is a bug."""
    on, why = stream_to_upstream_state(_server(flag=True))
    assert (on, why) == (True, "your setting")
    on, why = stream_to_upstream_state(_server(flag=False))
    assert (on, why) == (False, "your setting")

    on, why = stream_to_upstream_state(_server(flag=None, engine_type=None))
    assert on is False and "not been fingerprinted" in why

    on, why = stream_to_upstream_state(_server(flag=None, engine_type="vllm"))
    assert on is False and "vllm" in why and "not been probed" in why

    monkeypatch.setattr(engines.EngineAdapter, "stream_to_upstream_default", True)
    monkeypatch.setattr(engines.EngineAdapter, "stream_to_upstream_evidence",
                        "llama.cpp B9999, 2026-12-14: streamed 12/12 ids and usage 12/12")
    on, why = stream_to_upstream_state(_server(flag=None, engine_type="vllm"))
    assert on is True and "2026-12-14" in why

    # A default turned on with no evidence recorded says so rather than presenting a bare assertion.
    monkeypatch.setattr(engines.EngineAdapter, "stream_to_upstream_evidence", None)
    on, why = stream_to_upstream_state(_server(flag=None, engine_type="vllm"))
    assert on is True and "no evidence recorded" in why


def test_the_lever_says_nothing_about_a_door_that_has_no_mapping():
    """Reassembly is defined for two routes; a lever on cannot make `/v1/responses` reassemblable."""
    server = _server(flag=True)
    assert stream_upstream_for(server, "/v1/chat/completions") is True
    assert stream_upstream_for(server, "/v1/completions") is True
    assert stream_upstream_for(server, "/v1/responses") is False
    assert stream_upstream_for(server, "/v1/messages") is False


def test_every_shipped_family_default_is_off_until_a_probe_earns_it():
    """The honest build: no family has been measured for reassembled usage, so nothing ships on.

    This is a guard rather than a permanent expectation. When `streamprobe` measures a family and its
    adapter turns the default on, this test goes red and the family's comment has to carry the
    measurement — which is #329's discipline, that a shipped verdict states machine, version and date.
    """
    unprobed = [adapter.engine.value for adapter in engines._REGISTRY
                if adapter.stream_to_upstream_default]
    assert unprobed == [], f"shipped on without a probe: {unprobed}"


def test_a_family_that_ships_on_must_state_its_measurement():
    """The companion guard, so the invariant above can be lifted only by evidence, never by a boolean."""
    silent = [adapter.engine.value for adapter in engines._REGISTRY
              if adapter.stream_to_upstream_default and not adapter.stream_to_upstream_evidence]
    assert silent == [], f"on with no evidence sentence: {silent}"


# --------------------------------------------------------------------------- REST surface
def _create(client: TestClient, *, flag: object = ...) -> dict:
    payload: dict = {"name": _unique("stream"), "connect_mode": "tunnel", "engine_url": DEAD_ENGINE}
    if flag is not ...:
        payload["stream_to_upstream"] = flag
    r = client.post("/admin/api/v1/servers", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def test_a_new_server_starts_handed_to_the_family():
    """Omitting the field is not "off": it is the third state, so a family turned on later lights up."""
    with TestClient(app) as client:
        _login(client)
        body = _create(client)
        assert body["stream_to_upstream"] is None
        assert body["stream_to_upstream_effective"] is False
        assert "not been fingerprinted" in (body["stream_to_upstream_reason"] or "")
        assert _row(body["id"]).stream_to_upstream is None


def test_create_accepts_either_override():
    with TestClient(app) as client:
        _login(client)
        on = _create(client, flag=True)
        off = _create(client, flag=False)
        assert _row(on["id"]).stream_to_upstream is True
        assert _row(off["id"]).stream_to_upstream is False
        assert on["stream_to_upstream_effective"] is True
        assert on["stream_to_upstream_reason"] == "your setting"
        assert off["stream_to_upstream_reason"] == "your setting"


def test_a_named_engine_reports_its_family_verdict_on_the_row():
    with TestClient(app) as client:
        _login(client)
        body = _create(client)
        _set_engine_type(body["id"], "llama.cpp")
        row = client.get(f"/admin/api/v1/servers/{body['id']}").json()
        assert row["stream_to_upstream_effective"] is False
        assert "llama.cpp" in row["stream_to_upstream_reason"]


def test_patch_sets_the_lever_and_default_returns_it_to_the_family():
    with TestClient(app) as client:
        _login(client)
        body = _create(client)
        sid = body["id"]

        assert client.patch(f"/admin/api/v1/servers/{sid}",
                            json={"stream_to_upstream": True}).json()["stream_to_upstream"] is True
        assert client.patch(f"/admin/api/v1/servers/{sid}",
                            json={"stream_to_upstream": False}).json()["stream_to_upstream"] is False
        # `"default"` is the only spelling that reaches NULL, because two booleans cannot say
        # "the engine family decides".
        back = client.patch(f"/admin/api/v1/servers/{sid}", json={"stream_to_upstream": "default"})
        assert back.status_code == 200, back.text
        assert back.json()["stream_to_upstream"] is None
        assert _row(sid).stream_to_upstream is None
        # Omitting the field is not an edit (#243's read-modify-write rule).
        assert client.patch(f"/admin/api/v1/servers/{sid}",
                            json={"display_name": "renamed"}).json()["stream_to_upstream"] is None
        assert _row(sid).stream_to_upstream is None


def test_a_spelling_that_is_not_a_boolean_or_default_is_422():
    with TestClient(app) as client:
        _login(client)
        body = _create(client)
        r = client.patch(f"/admin/api/v1/servers/{body['id']}", json={"stream_to_upstream": "maybe"})
        assert r.status_code == 422


# --------------------------------------------------------------------------- #243's authority rule
def _create_peer(client: TestClient, username: str) -> str:
    r = client.post("/admin/api/v1/users",
                    json={"username": username, "password": USER_PASS, "is_admin": False})
    assert r.status_code == 201, r.text
    return username


def test_an_admin_may_turn_a_foreign_lever_off_and_not_on():
    with TestClient(app) as client:
        _login(client)
        peer = _create_peer(client, _unique("peer"))
        _login_as(client, peer)
        body = _create(client)
        _login(client)  # the admin acting on somebody else's server
        sid = body["id"]

        refused = client.patch(f"/admin/api/v1/servers/{sid}", json={"stream_to_upstream": True})
        assert refused.status_code == 403, refused.text
        assert "stream-to-upstream" in refused.text
        assert _row(sid).stream_to_upstream is None

        accepted = client.patch(f"/admin/api/v1/servers/{sid}", json={"stream_to_upstream": False})
        assert accepted.status_code == 200, accepted.text
        assert _row(sid).stream_to_upstream is False


def test_handing_a_foreign_row_back_to_an_on_family_is_refused(monkeypatch):
    """`"default"` is not a no-op: with a family whose statement is on it turns the lever on.

    The gate is given the proposal and resolves it against the server's own engine family, so a request
    that reads as "leave it alone" cannot smuggle a widening past a reduce-only rule.
    """
    monkeypatch.setattr(engines.EngineAdapter, "stream_to_upstream_default", True)
    with TestClient(app) as client:
        _login(client)
        peer = _create_peer(client, _unique("peer"))
        _login_as(client, peer)
        body = _create(client, flag=False)
        _login(client)
        _set_engine_type(body["id"], "vllm")

        refused = client.patch(f"/admin/api/v1/servers/{body['id']}",
                               json={"stream_to_upstream": "default"})
        assert refused.status_code == 403, refused.text
        assert _row(body["id"]).stream_to_upstream is False


def test_handing_a_foreign_row_back_to_an_off_family_is_allowed(monkeypatch):
    monkeypatch.setattr(engines.EngineAdapter, "stream_to_upstream_default", False)
    with TestClient(app) as client:
        _login(client)
        peer = _create_peer(client, _unique("peer"))
        _login_as(client, peer)
        body = _create(client, flag=False)
        _login(client)

        accepted = client.patch(f"/admin/api/v1/servers/{body['id']}",
                                json={"stream_to_upstream": "default"})
        assert accepted.status_code == 200, accepted.text
        assert _row(body["id"]).stream_to_upstream is None


# --------------------------------------------------------------------------- the settings card
def _card_html(client: TestClient, server_id: int) -> str:
    html = client.get("/servers").text
    i = html.index(f'action="/servers/{server_id}" class="server-form"')
    start = html.rindex('class="card server-card server-row"', 0, i)
    end = html.find('class="card server-card server-row"', i)
    return html[start:end if end != -1 else len(html)]


def _save(client: TestClient, server: Server, **overrides: object) -> None:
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
        "residency_enabled": "true" if server.residency_enabled else None,
        "stream_to_upstream": "family",
    }
    data = {k: v for k, v in data.items() if v is not None}
    data.update(overrides)
    r = client.post(f"/servers/{server.id}", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text


def test_the_card_offers_three_positions_and_says_which_is_in_force():
    with TestClient(app) as client:
        _login(client)
        body = _create(client)
        card = _card_html(client, body["id"])
        assert 'name="stream_to_upstream"' in card
        for value in ("family", "on", "off"):
            assert f'value="{value}"' in card
        assert "Engine family's default" in card
        assert "not been fingerprinted" in card


def test_the_card_writes_the_position_it_was_given():
    with TestClient(app) as client:
        _login(client)
        body = _create(client)
        sid = body["id"]
        for value, expected in (("on", True), ("off", False), ("family", None)):
            _save(client, _row(sid), stream_to_upstream=value)
            assert _row(sid).stream_to_upstream is expected, value


def test_a_foreign_card_shows_the_setting_and_save_leaves_it_alone():
    """#671's shape: readable and greyed on somebody else's card, and a save that does not name it
    must not write the owner's column."""
    with TestClient(app) as client:
        _login(client)
        peer = _create_peer(client, _unique("peer"))
        _login_as(client, peer)
        body = _create(client, flag=True)
        _login(client)
        server = _row(body["id"])

        card = _card_html(client, body["id"])
        assert "stream_to_upstream" in card
        assert 'name="stream_to_upstream" disabled' in card
        assert "its owner's setting" in card

        # A foreign card renders no `full_settings` marker and posts no owner-only field.
        data = {
            "csrf_token": _csrf(client),
            "name": server.name,
            "display_name": "Relabelled",
            "max_concurrent": str(server.max_concurrent),
            "node_type": server.node_type.value,
            "share_scope": server.share_scope.value,
            "share_user_ids": [],
            "model_access_mode": server.model_access_mode.value,
            "model_selected": json.loads(server.model_selection_json or "[]"),
        }
        r = client.post(f"/servers/{server.id}", data=data, follow_redirects=False)
        assert r.status_code == 303, r.text
        after = _row(server.id)
        assert after.stream_to_upstream is True
        assert after.display_name == "Relabelled"


def test_a_hand_crafted_foreign_post_that_turns_the_lever_on_is_refused():
    with TestClient(app) as client:
        _login(client)
        peer = _create_peer(client, _unique("peer"))
        _login_as(client, peer)
        body = _create(client)
        _login(client)
        server = _row(body["id"])

        _save(client, server, stream_to_upstream="on")
        assert _row(server.id).stream_to_upstream is None


def test_the_badge_shows_only_when_the_lever_is_in_effect():
    with TestClient(app) as client:
        _login(client)
        off = _create(client, flag=False)
        on = _create(client, flag=True)
        assert "streams upstream" not in _card_html(client, off["id"])
        assert "streams upstream" in _card_html(client, on["id"])


# --------------------------------------------------------------------------- the audit line (#243 D)
def _edit_lines(server_id: int) -> list[list[str]]:
    from buncha_ai.models import ServerEdit

    async def _go() -> list[list[str]]:
        async with get_session_factory()() as session:
            rows = (await session.exec(
                select(ServerEdit).where(ServerEdit.server_id == server_id).order_by(ServerEdit.id)
            )).all()
            return [json.loads(r.changes_json) for r in rows]

    return asyncio.run(_go())


def test_an_accepted_foreign_edit_says_what_it_left_in_force():
    """The owner reads one line and learns both the position and its consequence.

    The two are not the same sentence for this flag: `"default"` is a real edit whose effect depends on
    the row's engine family, so the line states the resolved verdict rather than the word the caller
    sent.
    """
    with TestClient(app) as client:
        _login(client)
        peer = _create_peer(client, _unique("peer"))
        _login_as(client, peer)
        body = _create(client)
        _login(client)
        client.patch(f"/admin/api/v1/servers/{body['id']}", json={"stream_to_upstream": False})

        lines = _edit_lines(body["id"])
        assert len(lines) == 1, lines
        assert any("stream-to-upstream set to off" in s for s in lines[0]), lines[0]
        assert any("the engine is asked for one body" in s for s in lines[0]), lines[0]


def test_an_echoed_position_writes_no_audit_line():
    """A read-modify-write round trip that names the value the row already holds is not an edit.

    Both spellings of "already holds" count: a `true` echoed as `true`, and the select's starting
    position — *the engine family's default* — posted against a row whose column is still NULL. The card
    always submits one of the three positions, so an ordinary Save of a row nobody changed would otherwise
    log a change the owner did not make on every press of the button.
    """
    with TestClient(app) as client:
        _login(client)
        body = _create(client, flag=True)
        client.patch(f"/admin/api/v1/servers/{body['id']}", json={"stream_to_upstream": True})
        assert _edit_lines(body["id"]) == []

        untouched = _create(client)
        _save(client, _row(untouched["id"]), stream_to_upstream="family")
        assert _edit_lines(untouched["id"]) == []


# --------------------------------------------------------------------------- the config document
def _import(client: TestClient, document: dict) -> int:
    r = client.post("/admin/api/v1/config?format=json", json=document)
    assert r.status_code == 200, r.text
    return r.status_code


def _servers_section() -> list[dict]:
    with TestClient(app) as client:
        _login(client)
        return client.get("/admin/api/v1/config?format=json").json()["servers"]


def test_the_lever_round_trips_through_the_config_document():
    with TestClient(app) as client:
        _login(client)
        name = _unique("cfgstream")
        _import(client, {"version": 2, "servers": [
            {"name": name, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
             "stream_to_upstream": True}]})
        assert _server_named(name).stream_to_upstream is True

        exported = [e for e in _servers_section() if e["name"] == name]
        assert exported[0]["stream_to_upstream"] is True

        # Re-importing the export changes nothing, and `null` hands it back to the family.
        _import(client, {"version": 2, "servers": [
            {"name": name, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE}]})
        assert _server_named(name).stream_to_upstream is True
        _import(client, {"version": 2, "servers": [
            {"name": name, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
             "stream_to_upstream": None}]})
        assert _server_named(name).stream_to_upstream is None


def _server_named(name: str) -> Server:
    async def _go() -> Server:
        async with get_session_factory()() as session:
            return (await session.exec(select(Server).where(Server.name == name))).first()

    return asyncio.run(_go())


def test_a_word_in_the_document_is_refused_rather_than_stored():
    """#787's rule extended to the new switch: `bool("false")` is True, which is not what it says."""
    from buncha_ai.admin.config_io import entry_value_problems

    for value in ("false", "no", "off", "true", "yes", 2, [1]):
        problems = entry_value_problems("servers", {"name": "a", "stream_to_upstream": value})
        assert [p[0] for p in problems] == ["stream_to_upstream"], (value, problems)
        assert problems[0][2] == "true or false"
    assert entry_value_problems("servers", {"name": "a", "stream_to_upstream": None}) == []
    assert entry_value_problems("servers", {"name": "a", "stream_to_upstream": False}) == []


# --------------------------------------------------------------------------- the migration
REVISION_FILE = "b4e7d2a9c6f1_server_stream_to_upstream.py"
REVISIONS_DIR = pathlib.Path(__file__).resolve().parents[1] / "packages" / "router" / "alembic" / "versions"


def _load_revision():
    spec = importlib.util.spec_from_file_location("stream_lever_migration", REVISIONS_DIR / REVISION_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_extends_the_head_and_declares_no_default():
    """The column arrives nullable with no `server_default`, because NULL is a state here.

    Read off the revision file rather than run through Alembic: a default would write a boolean into
    every row created before this column existed, which is the ruling's opposite — those servers keep
    answering exactly as they did until their owner moves the lever.
    """
    source = (REVISIONS_DIR / REVISION_FILE).read_text(encoding="utf-8")
    assert "down_revision = 'f3b6d8a2c4e1'" in source  # #752's revision, the head this extends
    column_lines = [line for line in source.splitlines() if "sa.Column(" in line]
    assert len(column_lines) == 1, column_lines
    assert "'stream_to_upstream'" in column_lines[0] and "nullable=True" in column_lines[0]
    assert "server_default" not in column_lines[0], column_lines[0]
    assert "drop_column_if_present('server', 'stream_to_upstream')" in source


def test_a_row_written_before_the_column_reads_the_family_default(tmp_path):
    """Round-trip: an old `server` row comes back as NULL after the upgrade, not as False.

    NULL is the state that means "the engine family decides", so a migration that turned existing rows
    into `False` would freeze every server registered before #434 off even on a family a probe later
    turns on. The downgrade is checked beside it because `drop_column_if_present` is the recovery path,
    and a lever column nobody can remove is a schema change with no way back.
    """
    module = _load_revision()
    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'lever.db'}"))
    with engine.connect() as conn:
        conn.execute(sa.text(
            "CREATE TABLE server (id INTEGER PRIMARY KEY, name TEXT NOT NULL,"
            " connect_mode TEXT NOT NULL, engine_url TEXT, enabled INTEGER NOT NULL DEFAULT 1)"
        ))
        conn.execute(sa.text("INSERT INTO server (id, name, connect_mode) VALUES (1, 'old', 'direct')"))
        conn.commit()

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    columns = {c["name"]: c for c in inspect(engine).get_columns("server")}
    assert columns["stream_to_upstream"]["nullable"] is True
    assert columns["stream_to_upstream"]["default"] is None
    with engine.connect() as conn:
        assert conn.execute(
            sa.text("SELECT stream_to_upstream FROM server WHERE id = 1")
        ).scalar() is None

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
    assert "stream_to_upstream" not in {c["name"] for c in inspect(engine).get_columns("server")}
