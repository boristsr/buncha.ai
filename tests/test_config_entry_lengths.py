"""#788: the config importer honours the length bounds `POST /servers` declares.

Measured on a throwaway router 2026-12-12, the same entry through both doors:

| entry | `POST /config` | stored | `POST /servers` |
|---|---|---|---|
| `name: "x" * 300` | 200, `servers_created: 1` | a row whose name is 300 characters | 422 `String should have at most 120 characters` |
| `display_name: "z" * 300` | 200, `servers_created: 1` | a 300-character label | 422 the same |
| `virtual_profiles[].name: "p" * 300` | 200, `profiles_created: 1` | a pool named with 300 characters | 422 `String should have at most 80 characters` |
| `name: "a/b"` | 200, entry skipped, `config_server_skipped` | nothing | 422 the slug rule |

The middle column is the finding. The importer runs the slug rule (#207) and the SSRF rule (§11) by
hand and skips an entry that breaks either, but it never read the maximum length the typed door
declares, so the config document was the one surface where an over-long `name` reached the row every
public model id is built from: `<server>/<model>` rides the model listing, the request log, and every
card on the Servers page. #298 closed the same divergence for the capability overlay's size cap and
#756 for the web forms — three doors, one rule.

Each bound is read off the schema the other door validates against, not copied into the importer,
because two copies of a number are two numbers that can drift — and these two are not even the same
number: a server slug allows 120 characters, a pool name 80.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import yaml
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, delete, select
from structlog.testing import capture_logs

from buncha_ai.admin.config_io import CONFIG_ENTRY_VALUE_KINDS, entry_value_refusal, seed_config_from_yaml
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import Server, VirtualProfile
from buncha_ai.schemas.admin import ServerCreate, VirtualProfileCreate

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
ADMIN_POST = "/admin/api/v1/config?format=json"
SCOPED_POST = "/admin/api/v1/config/account?format=json"
BOUND = 120
POOL_BOUND = 80


def _name(prefix: str = "len788") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": csrf},
                       follow_redirects=False).status_code == 303


def _tables_ready() -> None:
    """The schema this module reads, recreated after another module's `drop_all`."""
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    asyncio.run(_go())


def _wipe_servers() -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            await s.exec(delete(Server))
            await s.commit()

    asyncio.run(_go())


def _rows() -> list[Server]:
    async def _go() -> list[Server]:
        async with get_session_factory()() as s:
            return list((await s.exec(select(Server))).all())

    return asyncio.run(_go())


def _wipe_profiles() -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            await s.exec(delete(VirtualProfile))
            await s.commit()

    asyncio.run(_go())


def _pool_names() -> list[str]:
    async def _go() -> list[str]:
        async with get_session_factory()() as s:
            return [p.name for p in (await s.exec(select(VirtualProfile))).all()]

    return asyncio.run(_go())


def _write_seed(document: dict) -> None:
    get_settings().config_yaml_path.write_text(yaml.safe_dump(document), encoding="utf-8")


def _remove_seed() -> None:
    get_settings().config_yaml_path.unlink(missing_ok=True)


def test_the_bound_the_importer_uses_is_the_one_the_rest_door_declares() -> None:
    """One fact per field, read from the schema the other door validates against.

    `ServerCreate` is what `POST /servers` checks and `VirtualProfileCreate` what
    `POST /admin/api/v1/virtual` checks, so if a bound ever changes there the importer follows it.
    This test is the drift guard: it fails the day someone edits a schema and leaves the importer
    behind, which is the same failure this ticket measured in the other direction.
    """
    declared = {
        (section, field): next(
            m.max_length for m in schema.model_fields[field].metadata
            if getattr(m, "max_length", None))
        for section, schema, field in (
            ("servers", ServerCreate, "name"),
            ("servers", ServerCreate, "display_name"),
            ("virtual_profiles", VirtualProfileCreate, "name"),
        )
    }
    for (section, field), length in declared.items():
        assert CONFIG_ENTRY_VALUE_KINDS[section][field].max_length == length, (section, field)
    # The two name bounds are deliberately different numbers, which is the reason neither one is
    # written as a literal in the importer.
    assert declared[("servers", "name")] != declared[("virtual_profiles", "name")]


def test_an_over_long_name_or_label_is_named_with_the_bound() -> None:
    """The sentence is the fix: a 200 that wrote a 300-character slug told the operator nothing.

    One character over the bound is included because that is the case a truncating UI hides — the row
    exists and the label simply stops rendering.
    """
    for field in ("name", "display_name"):
        for length in (BOUND + 1, 300):
            entry = {"name": _name() if field == "display_name" else "x" * length,
                     "connect_mode": "tunnel"}
            if field == "display_name":
                entry["display_name"] = "z" * length
            refusal = entry_value_refusal({"version": 2, "servers": [entry]})
            assert refusal is not None, (field, length)
            assert f"`{field}`" in refusal, (field, length, refusal)
            assert f"at most {BOUND} characters" in refusal, (field, length, refusal)
            assert "Nothing in this document was applied" in refusal, refusal


def test_a_value_at_the_bound_and_a_normal_one_are_not_refused() -> None:
    """No over-refusal: `name` and `display_name` up to the bound import as they do today, and the
    label is free text (spaces, punctuation, any casing) below it — #207's rule, unchanged."""
    assert entry_value_refusal({"version": 2, "servers": [
        {"name": "x" * BOUND, "connect_mode": "tunnel"}]}) is None
    assert entry_value_refusal({"version": 2, "servers": [
        {"name": _name(), "display_name": "z" * BOUND, "connect_mode": "tunnel"}]}) is None
    assert entry_value_refusal({"version": 2, "servers": [
        {"name": _name(), "display_name": "Lab machine, rack 3", "connect_mode": "tunnel"}]}) is None
    # Absent and null still mean the entry says nothing about the label (#207).
    assert entry_value_refusal({"version": 2, "servers": [
        {"name": _name(), "display_name": None, "connect_mode": "tunnel"}]}) is None


def test_both_import_doors_refuse_a_long_name_and_create_nothing() -> None:
    """Both doors, and the row is the assertion rather than the counter.

    A valid entry is placed before the bad one so a partial apply cannot pass: #372's rule is that a
    refused document leaves the router exactly as it was.
    """
    _tables_ready()
    good, bad = _name("keep"), "x" * 300
    for door in (ADMIN_POST, SCOPED_POST):
        with TestClient(app) as client:
            _login(client)
            _wipe_servers()
            r = client.post(door, json={"version": 2, "servers": [
                {"name": good, "connect_mode": "tunnel", "max_concurrent": 3},
                {"name": bad, "connect_mode": "tunnel"},
            ]})
            assert r.status_code == 422, (door, r.status_code, r.text[:200])
            assert "`name`" in r.text, r.text[:200]
            names = {s.name for s in _rows()}
            assert good not in names, "a refused document must not have created its valid entry"
            assert bad not in names


def test_a_long_label_is_refused_on_the_update_path_too() -> None:
    """The update path is the other half: `existing.display_name = _display_name_entry(entry)` had no
    bound either, so re-importing a document could lengthen a label the REST door would never set."""
    _tables_ready()
    name = _name("upd788")
    with TestClient(app) as client:
        _login(client)
        assert client.post(ADMIN_POST, json={"version": 2, "servers": [
            {"name": name, "connect_mode": "tunnel", "display_name": "short label"}]}
        ).status_code == 200
        r = client.post(ADMIN_POST, json={"version": 2, "servers": [
            {"name": name, "display_name": "z" * 300}]})
        assert r.status_code == 422, r.text[:200]
        row = next(s for s in _rows() if s.name == name)
        assert row.display_name == "short label", "the refused import must not have touched the label"


def test_the_rest_door_refuses_the_same_value_with_the_same_bound() -> None:
    """The parity claim, asserted on the door the operator already has.

    Both answers must refuse; what differs is only the wording, and the importer's sentence now says
    the number pydantic says.
    """
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        r = client.post("/admin/api/v1/servers", json={"name": "x" * 300,
                                                       "connect_mode": "direct"})
        assert r.status_code == 422, r.text[:200]
        assert "at most 120 characters" in r.text, r.text[:200]


def test_the_seed_skips_an_over_long_entry_and_still_boots() -> None:
    """The first-boot face of the same rule (#658's): `data/config.yaml` with one 300-character server
    name must not stop the box, and the drop must name the field so the line is findable."""
    _tables_ready()
    _wipe_servers()
    good, bad = _name("seedkeep"), "y" * 300
    _write_seed({"version": 2, "servers": [
        {"name": good, "connect_mode": "tunnel", "max_concurrent": 2},
        {"name": bad, "connect_mode": "tunnel"},
    ]})
    try:
        with TestClient(app) as client:
            assert client.get("/login").status_code == 200
        with capture_logs() as logs:
            _wipe_servers()
            asyncio.run(seed_config_from_yaml())
        skips = [e for e in logs if e["event"] == "config_seed_entry_skipped"]
        assert [e["field"] for e in skips] == ["name"], skips
        assert "at most 120 characters" in skips[0]["expected"]
        names = {s.name for s in _rows()}
        assert good in names, "the over-long row must not cost the good one"
        assert bad not in names
    finally:
        _remove_seed()


def test_an_over_long_pool_name_is_named_with_its_own_bound() -> None:
    """The pool's name has a *different* bound, and the sentence must state that one.

    Refusing it with "at most 120 characters" would be a refusal that sends the operator to fix a
    name their own door would have accepted at 100 characters.
    """
    for length in (POOL_BOUND + 1, 300):
        refusal = entry_value_refusal({"version": 2, "virtual_profiles": [
            {"name": "p" * length, "strategy": "any", "entries": []}]})
        assert refusal is not None, length
        assert "`name`" in refusal, (length, refusal)
        assert f"at most {POOL_BOUND} characters" in refusal, (length, refusal)
        assert "`virtual_profiles`" in refusal, refusal
    # A name inside the bound, and one inside the *server* bound but outside the pool's, are not.
    assert entry_value_refusal({"version": 2, "virtual_profiles": [
        {"name": "p" * POOL_BOUND, "strategy": "any", "entries": []}]}) is None
    assert entry_value_refusal({"version": 2, "virtual_profiles": [
        {"name": "p" * (POOL_BOUND + 1), "strategy": "any", "entries": []}]}
    ) is not None


def test_both_import_doors_refuse_a_long_pool_name_and_create_nothing() -> None:
    """Same rule as the server section on the second section: 422, and nothing written.

    The scoped door matters here in a way it does not for servers — pool names are per-owner
    (#686), so an account can create a pool of a name nobody else owns, and before this change that
    path stored whatever length the document carried.
    """
    _tables_ready()
    good, bad = _name("keeppool"), "p" * 300
    for door in (ADMIN_POST, SCOPED_POST):
        with TestClient(app) as client:
            _login(client)
            _wipe_profiles()
            r = client.post(door, json={"version": 2, "virtual_profiles": [
                {"name": good, "strategy": "any", "entries": ["m1"]},
                {"name": bad, "strategy": "any", "entries": []},
            ]})
            assert r.status_code == 422, (door, r.status_code, r.text[:200])
            assert "`name`" in r.text, r.text[:200]
            names = _pool_names()
            assert good not in names, "a refused document must not have created its valid pool"
            assert bad not in names


def test_the_virtual_door_refuses_the_same_value_with_its_own_bound() -> None:
    """The parity claim for the pool's name, asserted on the door the operator already has."""
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        r = client.post("/admin/api/v1/virtual", json={"name": "p" * 300,
                                                       "strategy": "any", "entries": []})
        assert r.status_code == 422, r.text[:200]
        assert "at most 80 characters" in r.text, r.text[:200]


def test_the_seed_skips_an_over_long_pool_and_still_boots() -> None:
    """The first-boot face for the pool section, with the good pool kept beside the bad one."""
    _tables_ready()
    _wipe_profiles()
    good, bad = _name("seedpool"), "p" * 300
    _write_seed({"version": 2, "virtual_profiles": [
        {"name": good, "strategy": "any", "entries": ["m1"]},
        {"name": bad, "strategy": "any", "entries": []},
    ]})
    try:
        with TestClient(app) as client:
            assert client.get("/login").status_code == 200
        with capture_logs() as logs:
            _wipe_profiles()
            asyncio.run(seed_config_from_yaml())
        skips = [e for e in logs if e["event"] == "config_seed_entry_skipped"]
        assert [e["field"] for e in skips] == ["name"], skips
        assert skips[0]["section"] == "virtual_profiles"
        assert "at most 80 characters" in skips[0]["expected"]
        names = _pool_names()
        assert good in names, "the over-long pool must not cost the good one"
        assert bad not in names
    finally:
        _remove_seed()


def test_this_routers_own_export_still_round_trips() -> None:
    """The general no-over-refusal guard: a document this router wrote for its own rows, with labels
    inside the bound, imports as a 200."""
    _tables_ready()
    _wipe_servers()
    _wipe_profiles()
    with TestClient(app) as client:
        _login(client)
        assert client.post(ADMIN_POST, json={"version": 2, "servers": [
            {"name": _name("round788"), "connect_mode": "tunnel",
             "display_name": "Bench box, rack 2"}]}).status_code == 200
        assert client.post(ADMIN_POST, json={"version": 2, "virtual_profiles": [
            {"name": _name("pool788"), "strategy": "any", "entries": []}]}).status_code == 200
        doc = client.get("/admin/api/v1/config?format=json").json()
        assert entry_value_refusal(doc) is None, entry_value_refusal(doc)
        assert client.post(ADMIN_POST, json=doc).status_code == 200
