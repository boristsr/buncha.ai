"""#26: what a config document and the first-boot seed may declare about a pool's sharing.

The seeding itself predates this ticket — `seed_config_from_yaml` already reads `virtual_profiles`
on first boot only, through `_apply_virtual`, owned by the bootstrap admin, matched by owner and
live name. What was missing is one field: `_apply_virtual` wrote `owner_id`, `name`, `strategy` and
`entries_json` and never `share_scope`, so every seeded pool landed on `ShareScope.owner`
(`models.py:565`). A starter pool that only its owner can route is not a starter pool — the point of
seeding a fresh install is that a second account can address `<admin>/fastest` with nothing set up —
and the settled answer (ticket comment 7677) is that a document states the scope of a pool it creates.

Two rules, and they are different rules, so they are tested separately:

* **creating is the importer's own choice** — `share_scope` is honoured on a profile the seed or the
  import creates. #141's "may narrow, never widen" is about acting on *another account's* object, and
  a row being created for you is not one;
* **an existing pool is not re-shared by a document** — the #141 ladder applies even to the owner's
  own pool, because a config file is an artifact people replay and re-applying an old one must not
  hand a pool somebody has since narrowed back to every account.

`owner` stays read-only in both directions: profiles an import creates belong to the account running
it, so naming a third account cannot move a row into or out of anybody's hands. Routing, not the
column, is what every assertion below reads — `accessible_profiles` is what eligibility consults.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import yaml
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, delete, select
from structlog.testing import capture_logs

from buncha_ai.admin.config_io import seed_config_from_yaml
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ShareScope, User, VirtualProfile
from buncha_ai.proxy.eligibility import accessible_profiles
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            return admin.id

    return asyncio.run(_go())


def _make_user(name: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            u = User(username=name, password_hash=hash_password(USER_PASS))
            s.add(u)
            await s.commit()
            assert u.id is not None
            return u.id

    return asyncio.run(_go())


def _profile_of(owner_id: int, name: str) -> VirtualProfile | None:
    """A snapshot, not a live instance: every assertion below re-reads the row, because the point
    is what the database says after the call, not what an object held across it says."""
    async def _go() -> VirtualProfile | None:
        async with get_session_factory()() as s:
            return (await s.exec(select(VirtualProfile).where(
                VirtualProfile.owner_id == owner_id, VirtualProfile.name == name
            ))).first()

    return asyncio.run(_go())


def _profile_count() -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            return len((await s.exec(select(VirtualProfile))).all())

    return asyncio.run(_go())


def _routable_by(user_id: int) -> set[str]:
    """The pool names this account can address in a request — routing's answer, not a column."""
    async def _go() -> set[str]:
        async with get_session_factory()() as s:
            return {p.name for p in await accessible_profiles(s, user_id)}

    return asyncio.run(_go())


def _delete(name: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            await s.exec(delete(VirtualProfile).where(VirtualProfile.name == name))
            await s.commit()

    asyncio.run(_go())


def _wipe_pools() -> None:
    """Empty the pool table. Every seeding test needs it: the seed is a first-boot path guarded by
    `_table_empty(VirtualProfile)`, and this module shares its database with whatever ran earlier in
    it, so a leftover row would silently stop the path under test from running at all."""
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as s:
            await s.exec(delete(VirtualProfile))
            await s.commit()

    asyncio.run(_go())


def _write_seed(pools: list[dict]) -> None:
    """A seed file with a pool section and nothing else — no `settings`, so the Setting table and
    other modules' runtime overrides are untouched."""
    get_settings().config_yaml_path.write_text(yaml.safe_dump({"virtual_profiles": pools}),
                                               encoding="utf-8")


def _remove_seed() -> None:
    get_settings().config_yaml_path.unlink(missing_ok=True)  # never leave a seed for later startups


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": csrf},
                       follow_redirects=False).status_code == 303


def _import(client: TestClient, doc: dict) -> dict:
    r = client.post("/admin/api/v1/config", json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _skips(logs: list[dict]) -> list[dict]:
    return [e for e in logs if e["event"] == "config_profile_share_skipped"]


# --------------------------------------------------------------------------- first boot
def test_a_seeded_pool_shares_the_way_its_entry_says():
    """The ticket's point: a first-boot pool with `share_scope: all` is routable by an account that
    did not create it, in the boot that seeded it."""
    admin = _admin_id()
    other = _make_user(f"seed26-other-{uuid.uuid4().hex[:8]}")
    _wipe_pools()
    name = f"fastest-{uuid.uuid4().hex[:8]}"
    _write_seed([{"name": name, "strategy": "fastest", "share_scope": "all",
                  "entries": ["gpu1/llama-3.1-8b"]}])
    try:
        result = asyncio.run(seed_config_from_yaml())
        assert result["profiles_created"] == 1, result

        row = _profile_of(admin, name)
        assert row is not None, "the seed creates its pools under the bootstrap admin"
        assert row.share_scope is ShareScope.all, \
            "a starter pool only its owner can route is not a starter pool (#26)"
        assert row.strategy.value == "fastest"
        assert name in _routable_by(other), \
            "a second account must be able to address the pool it was given out of the box"
        assert name in _routable_by(admin)
    finally:
        _remove_seed()
        _wipe_pools()


def test_a_seeded_pool_that_names_no_scope_is_its_owners_own():
    """Silence keeps the column default: this is the no-surprise half of honouring the field.

    Honouring `share_scope` must not mean that every older document, and every entry somebody
    forgot to annotate, starts sharing its pools with the whole instance.
    """
    admin = _admin_id()
    other = _make_user(f"seed26-quiet-{uuid.uuid4().hex[:8]}")
    _wipe_pools()
    name = f"any-{uuid.uuid4().hex[:8]}"
    _write_seed([{"name": name, "strategy": "any", "entries": []}])
    try:
        assert asyncio.run(seed_config_from_yaml())["profiles_created"] == 1
        row = _profile_of(admin, name)
        assert row is not None and row.share_scope is ShareScope.owner
        assert name not in _routable_by(other)
    finally:
        _remove_seed()
        _wipe_pools()


def test_re_seeding_a_box_that_already_has_pools_changes_nothing():
    """#26's idempotency question, settled by the first-boot guard rather than by matching rows.

    The lifespan runs on every start, so a seed file left in place is read again. The pool table
    being non-empty stops the section entirely, so neither the scope nor the contents of a pool the
    instance has since edited can be overwritten by the file that created it — and no second copy
    appears beside it.
    """
    admin = _admin_id()
    _wipe_pools()
    name = f"restart-{uuid.uuid4().hex[:8]}"
    _write_seed([{"name": name, "strategy": "any", "share_scope": "owner", "entries": ["a"]}])
    try:
        assert asyncio.run(seed_config_from_yaml())["profiles_created"] == 1

        # The operator narrows the pool by hand; the file on disk still claims `all` and `fastest`.
        _write_seed([{"name": name, "strategy": "fastest", "share_scope": "all", "entries": ["b"]}])
        result = asyncio.run(seed_config_from_yaml())
        assert result.get("profiles_created", 0) == 0 and result.get("profiles_updated", 0) == 0, result

        row = _profile_of(admin, name)
        assert row is not None and row.share_scope is ShareScope.owner
        assert row.strategy.value == "any" and row.entries_json == '[{"model": "a"}]'
        assert _profile_count() == 1, "a restart must not seed a second copy of the pool"
    finally:
        _remove_seed()
        _wipe_pools()


# --------------------------------------------------------------------------- the import route
def test_an_import_that_creates_a_pool_shares_it_as_named():
    """The same rule over the documented interface, because `POST /config` is the surface an agent
    drives and the one an install is declared with."""
    admin = _admin_id()
    other = _make_user(f"seed26-import-{uuid.uuid4().hex[:8]}")
    name = f"cfg26-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {"version": 2, "virtual_profiles": [
                {"name": name, "strategy": "fastest", "share_scope": "all", "entries": ["x"]}]})
            assert result["profiles_created"] >= 1, result

        row = _profile_of(admin, name)
        assert row is not None and row.share_scope is ShareScope.all
        assert name in _routable_by(other)
    finally:
        _delete(name)


def test_replaying_an_entry_cannot_reshare_a_pool_that_was_narrowed():
    """The privacy half, and the reason the rule is not simply "the owner may do as they like".

    The importer owns every pool this path touches, so #141's ownership test would allow anything;
    what is protected here is the *audience somebody chose afterwards*. Narrowing applies, widening
    is refused and named, and the entry's other fields still land — the field-by-field shape a
    refused server field already has, so one refused field never makes a document unusable.
    """
    admin = _admin_id()
    other = _make_user(f"seed26-replay-{uuid.uuid4().hex[:8]}")
    name = f"cfg26-scope-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(app) as c:
            _login(c)
            _import(c, {"virtual_profiles": [{"name": name, "strategy": "any",
                                              "share_scope": "all", "entries": ["x"]}]})
            assert name in _routable_by(other), "created shared, so created routable"

            # Tighten it: allowed, and it shows up in routing rather than only in the column.
            with capture_logs() as logs:
                _import(c, {"virtual_profiles": [{"name": name, "strategy": "fastest",
                                                  "share_scope": "owner", "entries": ["y"]}]})
            assert not _skips(logs), "tightening a pool is never a refusal"
            assert name not in _routable_by(other)
            row = _profile_of(admin, name)
            assert row is not None and row.strategy.value == "fastest"
            assert row.entries_json == '[{"model": "y"}]'

            # Replay the document that once shared it: refused, named, and the rest still applies.
            with capture_logs() as logs:
                result = _import(c, {"virtual_profiles": [{"name": name, "strategy": "preferred_order",
                                                          "share_scope": "all", "entries": ["z"]}]})
            assert result["profiles_updated"] >= 1, \
                "the entry still counts as applied — only the scope was refused"
            refused = _skips(logs)
            assert refused, \
                "a silent refusal reads to the operator as a pool that is now shared with everyone"
            assert refused[0]["name"] == name and "would widen" in refused[0]["reason"]
            row = _profile_of(admin, name)
            assert row is not None and row.share_scope is ShareScope.owner
            assert name not in _routable_by(other), \
                "the audience is what must not move, whatever the document says"
            assert row.strategy.value == "preferred_order"
    finally:
        _delete(name)


def test_an_entry_naming_only_the_scope_leaves_the_pool_it_was_not_editing_alone():
    """#301, the finding: the one-line edit an operator actually makes emptied the pool.

    `strategy` and `entries` were applied whatever the entry carried, so an omitted `entries` became
    `[]` and an omitted `strategy` became `any`. The route's own promise is that "a field the
    document omits is left alone", and every server field that arrived after that promise keeps it
    (#207, #239, #255). What the operator sees is not an error but an absence — a pool that routed
    two models now routes nothing, and `profiles_updated` counted the entry as applied.
    """
    admin = _admin_id()
    name = f"cfg301-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(app) as c:
            _login(c)
            _import(c, {"virtual_profiles": [{"name": name, "strategy": "fastest",
                                              "entries": ["a", "b"]}]})
            before = _profile_of(admin, name)
            assert before is not None
            assert before.entries_json == '[{"model": "a"}, {"model": "b"}]'
            assert before.strategy.value == "fastest"

            with capture_logs() as logs:
                result = _import(c, {"virtual_profiles": [{"name": name, "share_scope": "all"}]})
            assert result["profiles_updated"] >= 1, "the entry is still applied, per field"
            refused = _skips(logs)
            assert refused, \
                "`owner` → `all` is a widening, which an import may not do even on its own pool (#26)"
            assert "named no other field" in refused[0]["reason"], \
                "the reason must not claim fields the entry never carried"

            after = _profile_of(admin, name)
            assert after is not None
            assert after.entries_json == '[{"model": "a"}, {"model": "b"}]', \
                "a refused sharing edit must not take the pool's contents with it"
            assert after.strategy.value == "fastest", "an omitted strategy is not a request for `any`"
            assert after.share_scope is ShareScope.owner
    finally:
        _delete(name)


def test_an_explicit_empty_entries_list_still_clears_the_pool():
    """Presence is not truthiness. Writing `"entries": []` is the statement "this pool is empty",
    which is a legitimate edit and must stay possible; the omission above is not the same thing."""
    admin = _admin_id()
    name = f"cfg301-clear-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(app) as c:
            _login(c)
            _import(c, {"virtual_profiles": [{"name": name, "strategy": "any",
                                              "entries": ["a", "b"]}]})
            result = _import(c, {"virtual_profiles": [{"name": name, "entries": []}]})
            assert result["profiles_updated"] >= 1
        row = _profile_of(admin, name)
        assert row is not None and row.entries_json == "[]", \
            "an explicit empty list is a decision, and the pool must say empty"
    finally:
        _delete(name)


def test_an_entry_naming_the_strategy_but_not_the_entries_moves_only_the_strategy():
    """The two keys are independent, so naming one cannot reset the other."""
    admin = _admin_id()
    name = f"cfg301-strat-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(app) as c:
            _login(c)
            _import(c, {"virtual_profiles": [{"name": name, "strategy": "any",
                                              "entries": ["a", "b"]}]})
            _import(c, {"virtual_profiles": [{"name": name, "strategy": "fastest"}]})
        row = _profile_of(admin, name)
        assert row is not None and row.strategy.value == "fastest"
        assert row.entries_json == '[{"model": "a"}, {"model": "b"}]'
    finally:
        _delete(name)


def test_a_captured_export_still_declares_every_pool_field():
    """Export writes both keys always, so a document taken from the router re-declares the pool in
    full — presence semantics only bite on documents a person wrote by hand."""
    admin = _admin_id()
    name = f"cfg301-round-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(app) as c:
            _login(c)
            _import(c, {"virtual_profiles": [{"name": name, "strategy": "fastest",
                                              "entries": ["a", "b"]}]})
            captured = c.get("/admin/api/v1/config?format=json")
            assert captured.status_code == 200, captured.text
            entry = next(e for e in captured.json()["virtual_profiles"] if e["name"] == name)
            assert entry["strategy"] == "fastest" and entry["entries"] == ["a", "b"], \
                "#301 must not turn the export into a partial document"

            _import(c, {"virtual_profiles": [{"name": name, "entries": ["c"]}]})
            _import(c, {"virtual_profiles": [entry]})
        row = _profile_of(admin, name)
        assert row is not None
        assert row.entries_json == '[{"model": "a"}, {"model": "b"}]'
        assert row.strategy.value == "fastest"
    finally:
        _delete(name)


def test_re_importing_the_same_document_is_a_no_op_not_a_refusal():
    """An equal scope is not a widening, which is what keeps a fleet export re-importable.

    `GET /config` always writes `share_scope`, so replaying one's own export has to be a no-op;
    refusing it would break the documented round trip on the pool section alone.
    """
    admin = _admin_id()
    name = f"cfg26-same-{uuid.uuid4().hex[:8]}"
    doc = {"virtual_profiles": [{"name": name, "strategy": "any", "share_scope": "all",
                                 "entries": ["x"]}]}
    try:
        with TestClient(app) as c:
            _login(c)
            _import(c, doc)
            with capture_logs() as logs:
                _import(c, doc)
            assert not _skips(logs), \
                "a no-op scope must not be reported as a refusal, or every re-import is one"
        row = _profile_of(admin, name)
        assert row is not None and row.share_scope is ShareScope.all
        assert _profile_count() == 1
    finally:
        _delete(name)


def test_owner_in_an_entry_describes_an_export_and_does_not_move_a_pool():
    """`owner` stays read-only: a document cannot put a pool into, or out of, somebody's hands.

    The field exists because an export has to say whose pool it captured. Read as an instruction it
    would be the one thing #141 forbids on every surface — an importer creating a row inside another
    account's namespace — so it is ignored in both directions while `share_scope` on the same entry
    is honoured (#26). Two neighbouring fields in a document, opposite treatments, on purpose.
    """
    admin = _admin_id()
    other = _make_user(f"seed26-owner-{uuid.uuid4().hex[:8]}")
    name = f"cfg26-owner-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(app) as c:
            _login(c)
            result = _import(c, {"virtual_profiles": [
                {"name": name, "owner": _username_of(other), "strategy": "any",
                 "share_scope": "owner", "entries": ["x"]}]})
            assert result["profiles_created"] >= 1, result

        assert _profile_of(admin, name) is not None, \
            "the pool belongs to the account that ran the import"
        assert _profile_of(other, name) is None, \
            "an entry naming a third account must not create a pool in that account's namespace"
        assert name not in _routable_by(other)
    finally:
        _delete(name)


def _username_of(user_id: int) -> str:
    async def _go() -> str:
        async with get_session_factory()() as s:
            u = await s.get(User, user_id)
            assert u is not None
            return u.username

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the promises on paper
def test_the_guide_says_what_a_seed_file_may_declare():
    """`docs/deployment.md`, `docs/admin-api.md` and the route's own description say this to
    operators, so a stale sentence is a stale promise (#109's rule).

    Nothing validates a seed file's shape — a person writes it on a machine — so the sentence an
    operator reads is the only thing telling them whether a starter pool reaches their other
    accounts.
    """
    deployment = _read(os.path.join(ROOT, "docs", "deployment.md"))
    assert "### What the seed file declares" in deployment
    assert "share_scope: all" in deployment, "the example must show a shared starter pool, not only a private one"
    assert "honoured when an entry creates the pool" in deployment
    assert "`strategy` and `entries` apply only when the entry names them (#301)" in deployment, \
        "a file an operator edits by hand must say that editing one key cannot empty the pool"

    guide = _read(os.path.join(ROOT, "docs", "admin-api.md"))
    section = guide.split("## 6. Whole-config import / export")[1]
    assert "`owner` and `share_scope` are **export-only**" not in section, \
        "the guide still says both fields are export-only, which #26 made false for share_scope"
    assert "honoured only on the create" in section
    assert "config_profile_share_skipped" in section
    assert "declarative **per key** (#301)" in section, \
        "without it the guide still promises that `strategy` and `entries` are always written"

    api = _read(os.path.join(ROOT, "packages", "router", "src", "buncha_ai", "admin", "api.py"))
    assert "`owner` and `share_scope` are export-only" not in api, \
        "the route description published on /docs still promises the old behaviour"
    assert "may narrow that pool's sharing and never widen it" in api
    assert "cannot empty it" in api, "#301's presence rule belongs in the description /docs publishes"


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()
