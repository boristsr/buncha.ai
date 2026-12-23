"""#658: a config entry value that cannot be parsed is refused, and never takes the router down.

#656 closed the section *shape* hole. This is the sibling: a document whose sections are exactly the
shape asked for, holding an entry whose **value** no applier can parse — `node_type: gpu`, a strategy
called `roundrobin`, a price of `"free"`. Three faces were measured on a throwaway router before any
of this was fixed:

* **both import doors answered 500**, from `ValueError: 'gpu' is not a valid NodeType` inside
  `_apply_servers`, where the route's own contract promises a refusal.
* **and the document half-applied.** The appliers commit per entry, so in a document carrying a valid
  server and then a bad one, the valid one was created before the exception climbed out — which is
  precisely what #325's whole-document refusal exists to make impossible.
* **at first boot the router would not start at all.** `seed_config_from_yaml` calls the appliers
  from `main.py`'s lifespan, so the same typo printed `Application startup failed. Exiting.`: a
  one-character edit to `data/config.yaml` bricked a box, recoverable only with shell access.

The fix follows #656's shape rather than inventing one: a table of tracked fields
(`CONFIG_ENTRY_VALUE_KINDS`), the shared door refusing the document whole, and the seed degrading one
entry at a time. The check *is* the cast each applier performs, which is what keeps it honest — it
cannot refuse a value the applier would have accepted, so `max_concurrent: "8"` and this router's own
`GET /config` export keep working.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import uuid

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, delete, select
from structlog.testing import capture_logs

from buncha_ai.admin import config_io
from buncha_ai.admin.config_io import (
    CONFIG_ENTRY_VALUE_KINDS,
    entry_value_problems,
    entry_value_refusal,
    malformed_entry_values,
    seed_config_from_yaml,
)
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerModel, User, VirtualProfile
from buncha_ai.schemas.admin import MAX_CONCURRENT_CEILING

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
ADMIN_POST = "/admin/api/v1/config?format=json"
SCOPED_POST = "/admin/api/v1/config/account?format=json"

# The eight fields measured on 2026-12-11 answering 500 on both doors, each with the value an
# operator's typo actually looks like and the sentence the refusal has to contain.
BAD_FIELDS = [
    ("servers", "connect_mode", "proxy", "one of: tunnel, direct"),
    ("servers", "node_type", "gpu", "one of: fast, slow, auto"),
    ("servers", "share_scope", "everyone", "one of: owner, specific, all"),
    ("servers", "model_access_mode", "only", "one of: blocklist, allowlist, disabled"),
    ("servers", "max_concurrent", "eight", "a whole number"),
    ("virtual_profiles", "strategy", "roundrobin", "one of: any, preferred_order, fastest, custom"),
    ("virtual_profiles", "share_scope", "everyone", "one of: owner, specific, all"),
    ("model_costs", "cost_in_per_mtok", "free", "a number"),
]


def _entry(section: str, field: str, value) -> dict:
    """A minimal entry of the named section carrying one field, plus whatever names it needs."""
    if section == "model_costs":
        return {"server": "gpu1", "model": "m1", field: value}
    entry = {"name": _name()}
    if section == "servers":
        entry["connect_mode"] = "tunnel"
    entry[field] = value
    return entry


def _name(prefix: str = "entryval") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


# --------------------------------------------------------------------------- helpers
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
    """Empty the server table: the seed's server section is guarded by `_table_empty(Server)`, so a
    leftover row would silently stop the path under test from running at all."""
    async def _go() -> None:
        async with get_session_factory()() as s:
            await s.exec(delete(Server))
            await s.commit()

    asyncio.run(_go())


def _server_names() -> set[str]:
    async def _go() -> set[str]:
        async with get_session_factory()() as s:
            return {r.name for r in (await s.exec(select(Server))).all()}

    return asyncio.run(_go())


def _write_seed(document: dict) -> None:
    get_settings().config_yaml_path.write_text(yaml.safe_dump(document), encoding="utf-8")


def _remove_seed() -> None:
    get_settings().config_yaml_path.unlink(missing_ok=True)


def _entry_skips(logs: list[dict]) -> list[dict]:
    return [e for e in logs if e["event"] == "config_seed_entry_skipped"]


# --------------------------------------------------------------------------- the check itself
def test_every_measured_field_is_named_with_what_it_wanted():
    """All eight fields, in one pass over the table rather than eight requests.

    The expectation text is asserted because it is the whole product: `node_type: gpu` is a mistake
    the caller can only fix if the answer says which values exist, and the list is read off the enum
    itself, so it cannot go stale when a value is added.
    """
    for section, field, value, expectation in BAD_FIELDS:
        problems = entry_value_problems(section, _entry(section, field, value))
        assert [p[0] for p in problems] == [field], (section, field, problems)
        assert problems[0][2] == expectation, (field, problems[0][2])

        refusal = entry_value_refusal({"version": 2, section: [_entry(section, field, value)]})
        assert refusal is not None and f"`{field}`" in refusal, field
        assert expectation in refusal, field


def test_one_document_names_every_mistake_it_carries():
    """Two bad fields, one answer (#656's reason, restated because it applies identically here): a
    caller told about one mistake and left to discover the second by re-posting is being charged a
    round trip for nothing. The sections are also both covered, so the walk is not stopping after the
    first section it finds a problem in."""
    doc = {
        "version": 2,
        "servers": [_entry("servers", "node_type", "gpu"),
                    _entry("servers", "max_concurrent", "eight")],
        "virtual_profiles": [_entry("virtual_profiles", "strategy", "roundrobin")],
    }
    found = {(s, f) for s, _e, f, _v, _x in malformed_entry_values(doc)}
    assert found == {("servers", "node_type"), ("servers", "max_concurrent"),
                     ("virtual_profiles", "strategy")}, found
    refusal = entry_value_refusal(doc)
    assert refusal.count("cannot parse") == 1  # one sentence, not three refusals glued together


def test_silence_is_not_a_bad_value():
    """`null` means "this entry says nothing about the field", and a falsy enum value is skipped by
    the applier's own truthiness test — both import today, and both must keep importing. Refusing
    them would turn a working 200 into a 422, and this router's own export writes `null` for a
    section it has nothing to say about."""
    assert entry_value_problems("servers", {"name": "a", "node_type": None}) == []
    assert entry_value_problems("servers", {"name": "a", "node_type": ""}) == []
    assert entry_value_problems("servers", {"name": "a", "connect_mode": ""}) == []
    assert entry_value_problems("virtual_profiles", {"name": "a", "strategy": None}) == []
    # ...and the entry that simply omits every tracked field is the common case, not a problem.
    assert entry_value_problems("servers", {"name": "a"}) == []


def test_values_the_appliers_parse_are_not_refused():
    """The check is the applier's cast, so it cannot dislike what the applier accepts.

    `max_concurrent: "8"` and `cost_in_per_mtok: "0.5"` are what a YAML file and a hand-edited JSON
    document both write, and both must keep importing: a value that fails *this* test means the door
    has grown a policy the appliers do not share. Two field families are the recorded exceptions —
    `max_concurrent`'s range because #697 changed what a non-positive cap *means*, and the three prices'
    sign because #662 ruled a price is non-negative or unset. Both are refused on a rule the typed REST
    door already had, not on a rule only this door holds; each has its own test below.
    """
    assert entry_value_problems("servers", {"name": "a", "max_concurrent": "8"}) == []
    assert entry_value_problems("servers", {"name": "a", "max_concurrent": 8}) == []
    assert entry_value_problems("model_costs", {
        "server": "s", "model": "m", "cost_in_per_mtok": 0}) == []
    assert entry_value_problems("model_costs", {
        "server": "s", "model": "m", "cost_in_per_mtok": -0.0}) == []
    assert entry_value_problems("model_costs", {
        "server": "s", "model": "m", "cost_out_per_mtok": "0.5"}) == []
    assert entry_value_refusal({"version": 2, "servers": [{"name": "a", "max_concurrent": "8"}]}) is None


@pytest.mark.parametrize("field", ["cost_in_per_mtok", "cost_cached_in_per_mtok",
                                   "cost_out_per_mtok"])
@pytest.mark.parametrize("value", [-5, "-0.0001", -1e308])
def test_a_negative_price_is_refused_by_the_document_door(field: str, value) -> None:
    """#662's ruling on the third door: a price is non-negative or unset, everywhere.

    Until the ruling this was the repo's only surface that called `-5` a price: `float("-5")` parses, the
    applier stores it, and #658's principle — "the check is the applier's own cast, so it cannot refuse
    what the applier would take" — kept the door out of it deliberately. That tolerance was written for
    values that *crash* the applier. A negative price crashes nothing and steers instead:
    `routing/virtual.py:32` adds the column into the cost tie-breaker, so a row priced at `-5` is first
    in every comparison its model appears in, permanently, and `cost_cached_in_per_mtok` (#162) is a
    billing figure. `PATCH /admin/api/v1/models/{id}` already answered `422` on this value, so the
    document door was contradicting the schema in the same build.

    `-0.0` is the value that must still import: it is `0.0`, which is free, and free is a price.
    """
    entry = {"server": "s", "model": "m", field: value}
    if value == -0.0:
        assert entry_value_problems("model_costs", entry) == []
        return
    problems = entry_value_problems("model_costs", entry)
    assert [p[0] for p in problems] == [field], problems
    assert problems[0][2].startswith("a number at or above"), problems
    refusal = entry_value_refusal({"version": 2, "model_costs": [entry]})
    assert refusal is not None and f"`{field}`" in refusal, refusal
    assert "Nothing in this document was applied" in refusal


def test_a_negative_price_is_named_apart_from_a_typo_and_a_non_finite_number() -> None:
    """Three refusals, three sentences, so the fix is obvious from the answer (#667's order).

    All three are values in a price field, and the thing an operator does about them is different each
    time: look at the value, look for a division by zero, or take the minus off. The order the checks
    run in is what decides which sentence they get, so it is pinned here: parse, then finite, then sign.
    """
    entry = lambda value: {"server": "s", "model": "m", "cost_in_per_mtok": value}  # noqa: E731
    assert entry_value_problems("model_costs", entry("free")) == [
        ("cost_in_per_mtok", "'free'", "a number")]
    assert entry_value_problems("model_costs", entry(float("nan"))) == [
        ("cost_in_per_mtok", "nan", "a finite number")]
    assert entry_value_problems("model_costs", entry(-5))[0][2] == "a number at or above 0"


def test_a_numeric_field_that_cannot_parse_is_refused_even_when_falsy():
    """The one place the door is *not* uniformly permissive, and it follows the appliers: the enum
    fields are read behind `if entry.get(k)` (so `""` never reaches the constructor), while
    `max_concurrent` is read behind `is not None` and goes straight into `int("")` — which 500s
    today. Parity means refusing it, not waving it through because it happens to be falsy."""
    assert [p[0] for p in entry_value_problems("servers", {"name": "a", "max_concurrent": ""})] == [
        "max_concurrent"]
    assert entry_value_problems("model_costs", {
        "server": "s", "model": "m", "cost_in_per_mtok": ""})


# --------------------------------------------------------------------------- the admin door
def test_the_admin_route_answers_422_for_each_unparsable_value():
    """Face 1, as the ticket measured it: all eight fields were 500s on this route.

    The cost field is included even though a price entry names a server this test does not have: the
    refusal happens at the door, before any row is looked up, so a 500 from deeper in the applier
    would fail this test rather than excuse it.
    """
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        for section, field, value, expectation in BAD_FIELDS:
            r = client.post(ADMIN_POST, json={"version": 2, section: [_entry(section, field, value)]})
            assert r.status_code == 422, (field, r.status_code, r.text)
            detail = r.json()["detail"]
            assert f"`{field}`" in detail, (field, detail)
            assert expectation in detail, (field, detail)


def test_the_scoped_route_answers_422_for_the_same_document():
    """Both doors, from one shared check (#336's door) — the reason the refusal lives in
    `_read_config_document` rather than in `import_config`. A scoped account typoing `node_type` was
    measured answering 500 exactly like the admin route, and it is the account least able to read a
    stack trace as a typo."""
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        r = client.post(SCOPED_POST, json={
            "version": 2, "servers": [_entry("servers", "connect_mode", "proxy")]})
        assert r.status_code == 422, r.text
        assert "`connect_mode`" in r.json()["detail"]


def test_a_refused_document_creates_nothing_even_after_a_valid_entry():
    """Face 2, the one that made this more than a status-code ticket.

    Before the fix the same document answered 500 **and created the first server**: `_apply_servers`
    commits per entry, so the good row had landed before `NodeType('gpu')` raised. The route's
    docstring promises 422 "rather than a partial apply", and #325 says a refused document leaves the
    router exactly as it was — asserted here by reading the table rather than trusting the counter,
    because a counter in a response the request never returns is not evidence."""
    _tables_ready()
    good, bad = _name(), _name()
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, json={"version": 2, "servers": [
            {"name": good, "connect_mode": "tunnel", "max_concurrent": 3},
            {"name": bad, "connect_mode": "proxy"},
        ]})
        assert r.status_code == 422, r.text
        names = _server_names()
        assert good not in names, "the document was refused, so its valid entry must not exist"
        assert bad not in names


def test_valid_values_still_import_after_the_check_landed():
    """The refusal must not become a config import that does nothing.

    A numeric string for `max_concurrent` and an empty enum are both measured 200s on the pre-fix
    router, so they are the regression guard for over-refusal; the stored value is read back because
    a 200 whose entry was skipped for an unrelated reason would pass this test otherwise."""
    _tables_ready()
    name = _name()
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, json={"version": 2, "servers": [
            {"name": name, "connect_mode": "tunnel", "max_concurrent": "8", "node_type": ""}]})
        assert r.status_code == 200, r.text
        assert r.json()["servers_created"] + r.json()["servers_updated"] == 1, r.json()

        async def _row():
            async with get_session_factory()() as s:
                return (await s.exec(select(Server).where(Server.name == name))).first()

        server = asyncio.run(_row())
        assert server is not None and server.max_concurrent == 8


@pytest.mark.parametrize("value", [-5, MAX_CONCURRENT_CEILING + 1])
def test_a_cap_the_typed_door_refuses_is_named_by_this_door_too(value: int):
    """#697 turned an out-of-range cap from merely wrong into dangerous, and this door had nothing to catch it.

    `int("-5")` parses, the applier stores it, and a cap that is not positive now means **no ceiling**
    rather than the 1 the scheduler used to clamp it to — so the minus someone typed into
    `data/config.yaml` would open a machine its owner capped, while `POST /admin/api/v1/servers` refuses
    that same field. The bounds are read off `ServerCreate` rather than repeated here, which is the
    #745/#788 rule one type over: the importer honours the bound the other door already has. The ceiling
    is the constant, not a literal (#995 moved it from 64 to 4096, and a number repeated in a parametrize
    list is a number that quietly stops being true).
    """
    expect = f"between 0 and {MAX_CONCURRENT_CEILING}, where 0 means unlimited"
    assert entry_value_problems("servers", {"name": "a", "max_concurrent": value}) == [
        ("max_concurrent", repr(value), expect)]


def test_no_ceiling_is_a_value_this_door_passes():
    """`0` is the value #697 introduced, so the entry door has to let it through on both spellings."""
    assert entry_value_problems("servers", {"name": "a", "max_concurrent": 0}) == []
    assert entry_value_problems("servers", {"name": "a", "max_concurrent": "0"}) == []


def test_an_import_that_says_no_ceiling_stores_the_zero_it_was_given():
    """`entry.get("max_concurrent") or 8` read a deliberate `0` as a field that was not there.

    Harmless while 0 could not be stored; the bug now that it can. The declared uncapped machine came
    back capped at 8, with a 200, a `servers_created: 1`, and nothing said — the quiet substitution
    #660 refused, on the import surface rather than a form.
    """
    _tables_ready()
    name = _name()
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, json={"version": 2, "servers": [
            {"name": name, "connect_mode": "tunnel", "max_concurrent": 0}]})
        assert r.status_code == 200, r.text
        assert r.json()["servers_created"] == 1, r.json()

        async def _row():
            async with get_session_factory()() as s:
                return (await s.exec(select(Server).where(Server.name == name))).first()

        server = asyncio.run(_row())
        assert server is not None and server.max_concurrent == 0


def test_this_routers_own_export_round_trips():
    """The strongest no-over-refusal check available: the document this router writes is the one
    artifact guaranteed to be re-imported, and it carries every tracked field with its real value —
    including `null`s and empty enums for fields a row does not have. If the door grows a preference
    the appliers do not share, this is where it surfaces."""
    _tables_ready()
    with TestClient(app) as client:
        _login(client)
        exported = client.get("/admin/api/v1/config?format=json")
        assert exported.status_code == 200
        doc = exported.json()
        assert entry_value_refusal(doc) is None, entry_value_refusal(doc)
        r = client.post(ADMIN_POST, json=doc)
        assert r.status_code == 200, r.text


# --------------------------------------------------------------------------- first-boot seed
def test_the_seed_boots_past_an_unparsable_entry_value():
    """Face 3. Measured with a throwaway data dir whose one-server `config.yaml` said
    `node_type: gpu`: `ValueError: 'gpu' is not a valid NodeType` and
    `ERROR: Application startup failed. Exiting.` — #656's Face 2 one level down, in a file whose
    sections were all the right shape, so #656's fix could not see it.

    What is asserted is that `main.py`'s lifespan ran to completion with that file in place. The log
    line and the good-row half are the next test's job: entering `TestClient` re-runs
    `configure_logging()`, which replaces structlog's processors and disarms any `capture_logs()`
    opened before it, so asserting a log line inside this block would pass vacuously.
    """
    _tables_ready()
    _wipe_servers()
    _write_seed({"version": 2, "servers": [
        {"name": _name(), "connect_mode": "tunnel", "node_type": "gpu"}]})
    try:
        with TestClient(app) as client:
            assert client.get("/login").status_code == 200
    finally:
        _remove_seed()


def test_the_seed_names_the_entry_it_dropped_and_keeps_the_good_one():
    """The granularity: a typo in one server row says nothing about the file's other rows, so the
    entry is dropped and the section keeps seeding. `config_seed_section_skipped` (#656) drops a whole
    section because a section of the wrong shape has no salvageable entries; this one names a field.

    Driven through `seed_config_from_yaml()` directly so the log capture is still armed, for the
    reason above."""
    _tables_ready()
    _wipe_servers()
    bad, good = _name("seedbad"), _name("seedgood")
    _write_seed({"version": 2, "servers": [
        {"name": bad, "connect_mode": "tunnel", "node_type": "gpu"},
        {"name": good, "connect_mode": "tunnel", "max_concurrent": 2},
    ]})
    try:
        with capture_logs() as logs:
            asyncio.run(seed_config_from_yaml())
        skips = _entry_skips(logs)
        assert [e["section"] for e in skips] == ["servers"], skips
        assert skips[0]["field"] == "node_type"
        assert skips[0]["found"] == "'gpu'"
        assert "fast" in skips[0]["expected"]
        assert bad in skips[0]["entry"]
        names = _server_names()
        assert good in names, "the bad row must not cost the good one"
        assert bad not in names
    finally:
        _remove_seed()


def test_a_clean_seed_seeds_without_the_skip_line():
    """A well-formed seed is not slowed, skipped, or announced: if this fails, the validator is
    rejecting what it should accept and the box is silently not seeding."""
    _tables_ready()
    _wipe_servers()
    name = _name("seedclean")
    _write_seed({"version": 2, "settings": {}, "servers": [
        {"name": name, "connect_mode": "tunnel", "max_concurrent": 2, "node_type": "auto"}]})
    try:
        with capture_logs() as logs:
            asyncio.run(seed_config_from_yaml())
        assert _entry_skips(logs) == []
        assert name in _server_names()
    finally:
        _remove_seed()


# --------------------------------------------------------------------------- #667: the value that parses
# The two values `entry_value_problems`' own cast cannot see, measured on a throwaway router. The
# float ones *parse* — `float("nan")` and `float("inf")` are perfectly good calls — so before #667 the
# door waved them through and the applier stored them. The int one raises `OverflowError`, which is
# neither of the two exceptions the `except` named, so it escaped the door, the route, and the seed
# file's drop: `max_concurrent: .inf` in `data/config.yaml` answered
# `ERROR: Application startup failed. Exiting.` with the traceback pointing at this function.
NON_FINITE = [
    ("servers", "max_concurrent", float("inf"), "a whole number"),
    ("servers", "max_concurrent", float("-inf"), "a whole number"),
    ("model_costs", "cost_in_per_mtok", float("inf"), "a finite number"),
    ("model_costs", "cost_cached_in_per_mtok", float("nan"), "a finite number"),
    ("model_costs", "cost_out_per_mtok", float("-inf"), "a finite number"),
]
# `1e999` in a JSON body *is* `inf` by the time any handler sees it — `json.loads` does that on the way
# in — and these are the spellings a hand-written YAML file carries, including `.inf`, which is what
# `GET /config?format=yaml` writes for a price that is already infinite.
NON_FINITE_STRINGS = ["inf", "Infinity", "-Infinity", "nan", "NaN", "1e999", ".inf"]


def test_a_non_finite_number_is_refused_though_the_cast_accepts_it():
    """Every tracked numeric field, for each spelling: named, with the expectation it broke.

    Asserted on the problem tuple rather than a status code because the two halves failed differently
    — the int half as a `500`, the float half as a `200` that wrote the row — and both are supposed to
    end up here, in the same sentence the door already writes for `node_type: gpu`.
    """
    for section, field, value, expectation in NON_FINITE:
        problems = entry_value_problems(section, _entry(section, field, value))
        assert [p[0] for p in problems] == [field], (section, field, value, problems)
        assert problems[0][2] == expectation, (field, value, problems[0][2])

        refusal = entry_value_refusal({"version": 2, section: [_entry(section, field, value)]})
        assert refusal is not None and f"`{field}`" in refusal, (field, value, refusal)
        assert expectation in refusal, (field, value, refusal)


@pytest.mark.parametrize("spelling", NON_FINITE_STRINGS)
def test_a_non_finite_number_written_as_a_string_is_refused_too(spelling: str):
    """A YAML file carries an infinity as text, and `float(text)` is just as happy as the number.

    `.inf` is the spelling that matters: it is what this router's own YAML export writes for a stored
    infinite price, so the poison's route into the next box is a backup file, and it lands in
    `data/config.yaml` — the file whose malformed values #658 promised would never stop a boot.
    """
    problems = entry_value_problems("model_costs", {
        "server": "s", "model": "m", "cost_in_per_mtok": spelling})
    assert [p[0] for p in problems] == ["cost_in_per_mtok"], (spelling, problems)


def test_a_typo_and_a_non_finite_number_are_named_apart():
    """The wording is the product, and the order of the two checks is a decision (#667).

    `cost_in_per_mtok: "free"` used to read `not a number`, which is the sentence that tells an
    operator to look at the value. Refusing `Infinity` with that same sentence would have been true
    and less useful, so the finiteness check sits *after* the parse and names its own expectation:
    an operator reading `not a finite number` goes looking for a division by zero, not a typo.
    """
    problems = entry_value_problems("model_costs", {
        "server": "s", "model": "m", "cost_in_per_mtok": "free"})
    assert problems == [("cost_in_per_mtok", "'free'", "a number")], problems
    problems = entry_value_problems("model_costs", {
        "server": "s", "model": "m", "cost_in_per_mtok": float("inf")})
    assert problems == [("cost_in_per_mtok", "inf", "a finite number")], problems
    assert entry_value_problems("servers", {"name": "a", "max_concurrent": "eight"}) == [
        ("max_concurrent", "'eight'", "a whole number")]


def _plant_priced_model(server_name: str, model_id: str, price: float) -> tuple[str, int]:
    """A server this router owns and one priced model row, for the door test that has to prove it
    wrote nothing. Returns the pair a repricing document has to name."""
    async def _go() -> tuple[str, int]:
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            srv = Server(owner_id=admin.id, name=server_name, connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:9/")
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            row = ServerModel(server_id=srv.id, model_id=model_id, cost_in_per_mtok=price)
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return srv.name, row.id

    return asyncio.run(_go())


def _price_of(row_id: int):
    async def _go():
        async with get_session_factory()() as s:
            row = await s.get(ServerModel, row_id)
            return row.cost_in_per_mtok if row else None

    return asyncio.run(_go())


def _forget(server_name: str, row_id: int) -> None:
    """Remove what the plant added, model row first.

    Not tidiness: this module's own seed tests, and other modules', empty the server table with
    `DELETE FROM server`, which a leftover child row turns into a FOREIGN KEY failure.
    """
    async def _go() -> None:
        async with get_session_factory()() as s:
            row = await s.get(ServerModel, row_id)
            if row is not None:
                await s.delete(row)
                await s.commit()
            srv = (await s.exec(select(Server).where(Server.name == server_name))).first()
            if srv is not None:
                await s.delete(srv)
                await s.commit()

    asyncio.run(_go())


@pytest.mark.parametrize("door", [ADMIN_POST, SCOPED_POST])
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_both_import_doors_refuse_a_non_finite_price_and_change_nothing(door: str, value: float):
    """The write side of #661's ruling, on the third door.

    #661 refused a non-finite price on the Costs form and on `PATCH /models/{id}` — "a row that said
    infinity while every read of it said unset" — and left the config document alone. Measured on a
    throwaway router, `{"model_costs":[…, "cost_in_per_mtok": Infinity]}` answered `200` with
    `costs_updated: 1` on **both** import routes, and the row then read `null` from
    `GET /admin/api/v1/models`, `$inf` on the Costs page, and `inf` in the cost tie-breaker that
    `routing/virtual.py` sums. The assertion is the stored number, never the status code: `200` was
    the bug's answer.
    """
    _tables_ready()
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as client:
        _login(client)  # creates the bootstrap admin the plant needs an owner id from
        server_name, row_id = _plant_priced_model(f"nfsrv-{tag}", f"nf-{tag}", 1.5)
        try:
            body = {"version": 2, "model_costs": [
                {"server": server_name, "model": f"nf-{tag}", "cost_in_per_mtok": value}]}
            # Raw bytes, because a caller does not choose to send this: `json.dumps` writes `NaN` and
            # `Infinity` for a non-finite float without asking (#663's sender).
            r = client.post(door, content=json.dumps(body).encode(),
                            headers={"Content-Type": "application/json"})
            assert r.status_code == 422, (door, value, r.status_code, r.text[:200])
            assert "cost_in_per_mtok" in r.text, r.text[:200]
            stored = _price_of(row_id)
        finally:
            _forget(server_name, row_id)
    assert stored == 1.5, "the stored price moved behind a refusal"


@pytest.mark.parametrize("door", [ADMIN_POST, SCOPED_POST])
@pytest.mark.parametrize("value", [-5, "-0.0001"])
def test_both_import_doors_refuse_a_negative_price_and_change_nothing(door: str, value: str):
    """#662's ruling on the write side, on both document doors, with the row as the witness.

    The unit-level refusal above is half of it. This is the half that matters to an operator: a
    hand-edited `data/config.yaml`-shaped document, or the one an agent posts to
    `POST /admin/api/v1/config`, that reprices a live model to `-5` now applies nothing at all — and the
    row still reads the price it had. The assertion is the stored number, never the status code, because
    `200` with `costs_updated: 1` was this door's answer and is exactly what a green banner looks like
    to a scripted caller.

    The cost of the ruling is here too: a document that imported before this landed stops importing, so
    `docs/admin-api.md`'s #658 sentence is rewritten in the same commit rather than left promising a
    tolerance the code no longer has.
    """
    _tables_ready()
    tag = uuid.uuid4().hex[:8]
    with TestClient(app) as client:
        _login(client)
        server_name, row_id = _plant_priced_model(f"negsrv-{tag}", f"neg-{tag}", 1.5)
        try:
            body = {"version": 2, "model_costs": [
                {"server": server_name, "model": f"neg-{tag}", "cost_in_per_mtok": value}]}
            r = client.post(door, json=body)
            assert r.status_code == 422, (door, value, r.status_code, r.text[:300])
            assert "cost_in_per_mtok" in r.text, r.text[:300]
            stored = _price_of(row_id)
        finally:
            _forget(server_name, row_id)
    assert stored == 1.5, "a refused document moved the price behind the refusal"


def test_a_valid_server_and_an_overflowed_one_import_nothing():
    """The whole-document promise, on the value the door used to miss.

    #658 established that a refused document creates nothing, because the appliers commit per entry;
    this pins that the new refusal joins the same door rather than arriving after the apply.
    `max_concurrent: 1e999` was measured answering `500` on both routes *after* nothing had been
    written — so this test would also have caught the 500 on its own.
    """
    _tables_ready()
    good, bad = _name("nfok"), _name("nfbad")
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, content=json.dumps({"version": 2, "servers": [
            {"name": good, "connect_mode": "tunnel", "max_concurrent": 3},
            {"name": bad, "connect_mode": "tunnel", "max_concurrent": float("inf")},
        ]}).encode(), headers={"Content-Type": "application/json"})
        assert r.status_code == 422, r.text
        names = _server_names()
        assert good not in names, "a refused document must not leave its valid entry behind"
        assert bad not in names


def test_the_seed_boots_past_a_yaml_file_holding_an_infinity():
    """The file that used to brick the box, run through `main.py`'s lifespan.

    Measured on a fresh data directory: `max_concurrent: .inf` on the second entry of an otherwise
    valid `data/config.yaml` gave `OverflowError: cannot convert float infinity to integer` inside
    `entry_value_problems`, reached from `_drop_unparsable_seed_entries`, and
    `ERROR: Application startup failed. Exiting.` That is the exact failure #658's helper was written
    to remove — "a one-line file edit nobody can walk back" — reappearing for the one value that
    helper's own cast could not see.
    """
    _tables_ready()
    _wipe_servers()
    good = _name("nfgood")
    _write_seed({"version": 2, "servers": [
        {"name": good, "connect_mode": "tunnel", "max_concurrent": 2},
        {"name": _name("nfbricks"), "connect_mode": "tunnel", "max_concurrent": float("inf")},
    ]})
    try:
        with TestClient(app) as client:
            assert client.get("/login").status_code == 200
    finally:
        _remove_seed()


def test_the_seed_drops_the_infinite_entry_and_still_seeds_the_file():
    """The drop is named, and a bad value in one row still costs only that row."""
    _tables_ready()
    _wipe_servers()
    good, bad = _name("nfkeep"), _name("nfdrop")
    _write_seed({"version": 2, "servers": [
        {"name": good, "connect_mode": "tunnel", "max_concurrent": 2},
        {"name": bad, "connect_mode": "tunnel", "max_concurrent": float("inf")},
    ]})
    try:
        with capture_logs() as logs:
            asyncio.run(seed_config_from_yaml())
        skips = _entry_skips(logs)
        assert [e["field"] for e in skips] == ["max_concurrent"], skips
        assert skips[0]["found"] == "inf"
        assert skips[0]["expected"] == "a whole number"
        assert bad in skips[0]["entry"]
        names = _server_names()
        assert good in names, "the infinite row must not cost the valid one"
        assert bad not in names
    finally:
        _remove_seed()


# --------------------------------------------------------------------------- drift guard
def test_every_cast_an_applier_performs_is_tracked():
    """A field this table forgot is a 500 this door would wave through, and the omission would only
    show up as a live import.

    So read the appliers' own source instead of trusting this comment: every enum constructor or
    numeric cast applied to a value read out of an entry — directly (`NodeType(entry["node_type"])`)
    or through one local (`cin = entry.get("cost_in_per_mtok")` … `float(cin)`) — has to appear in
    `CONFIG_ENTRY_VALUE_KINDS`. Adding a field to an applier without adding it to the table turns
    this test red, which is the point: the table and the appliers are not allowed to be two facts.
    """
    casts, _plain_bools = _entry_casts_in(config_io, {"_apply_servers", "_apply_virtual", "_apply_costs"})
    tracked = {(kind.__name__, field)
               for fields in CONFIG_ENTRY_VALUE_KINDS.values()
               for field, kind in fields.items() if hasattr(kind, "__name__")}
    untracked = sorted(casts - tracked)
    assert not untracked, f"applier casts the door does not know about: {untracked}"


def test_a_switch_field_is_read_through_the_cast_the_door_can_refuse():
    """#787's half of the drift guard, for the one cast that raises nothing.

    `bool(entry.get("single_model_mode") or False)` parses anything and answers True for the string
    `"false"`, so a table that forgot it would never go red on its own: the door has nothing to catch,
    the import answers 200, and the machine is misconfigured. Switch fields are therefore read through
    `_bool_flag`, and the only plain `bool()` of an entry value left in the appliers is `strategy`'s
    presence test (#658: a falsy enum is the entry saying nothing). A new boolean entry field written
    with a bare `bool(...)` lands in this set and fails it, which is the only way such a field is
    visible to the suite.
    """
    _casts, plain_bools = _entry_casts_in(config_io, {"_apply_servers", "_apply_virtual", "_apply_costs"})
    assert plain_bools == {"strategy"}, f"switch fields read with a bare bool(): {sorted(plain_bools)}"


def _entry_casts_in(module, func_names: set[str]) -> tuple[set[tuple[str, str]], set[str]]:
    """(cast, entry field) for every cast of an entry value inside the named functions, and the
    fields read with a bare `bool()` — which is a presence test, not a value cast, and #787's rule
    is that a switch must not be read that way."""
    tree = ast.parse(inspect.getsource(module))
    found: set[tuple[str, str]] = set()
    plain_bools: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in func_names):
            continue
        locals_: dict[str, str] = {}  # cin -> "cost_in_per_mtok"
        for sub in ast.walk(node):
            if isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(
                    sub.targets[0], ast.Name):
                key = _literal_key(sub.value)
                if key:
                    locals_[sub.targets[0].id] = key
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                name = sub.func.id
                # `_share_window_list` (#693) is in this set the way `_name_list` is: the applier parses
                # rather than casts, so the pair is what keeps the table and the applier one fact.
                if name not in {"ConnectMode", "NodeType", "ShareScope", "ModelAccessMode",
                                "VirtualStrategy", "int", "float", "bool",
                                "_bool_flag", "_name_list", "_share_window_list"}:
                    continue
                if not sub.args:
                    continue
                field = _literal_key(sub.args[0])
                if field is None and isinstance(sub.args[0], ast.Name):
                    field = locals_.get(sub.args[0].id)
                if not field:
                    continue
                if name == "bool":
                    plain_bools.add(field)
                    continue
                found.add((name, field))
    return found, plain_bools


def _literal_key(node) -> str | None:
    """The entry key an expression reads: `entry["k"]`, `entry.get("k", …)`, or either inside a
    boolean default (`entry.get("k") or Default.value`, which is how the appliers spell "absent")."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return node.slice.value if isinstance(node.slice.value, str) else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        return _literal_key(node.args[0]) if node.args else None
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            key = _literal_key(value)
            if key:
                return key
        return None
    return None


# --------------------------------------------------------------------------- #787: the casts that cannot fail
# Five fields `CONFIG_ENTRY_VALUE_KINDS` did not track, measured on a throwaway router 2026-12-12.
# Their applier's cast raises nothing, so #658's door — which waits for the cast to fail — waved them
# through, and #658's three faces came back through them: `model_selection: 5` answered **500** on both
# import doors with the document's earlier entry already committed, the same value in
# `data/config.yaml` answered `ERROR: Application startup failed. Exiting.` (the `TypeError` from
# `for x in 5` is not a `ValueError`), and `single_model_mode: "false"` answered 200 while storing
# `true` — which also stamps #255's ownership marker, so the fingerprint cycle never corrects it.
SWITCH_FIELDS = ["single_model_mode", "residency_enabled", "allow_nested_router", "stream_to_upstream"]
SWITCH_WORDS = ["false", "no", "off", "true", "yes", "0", "1", 2, -1, [1], {}, {"a": 1}]
LIST_FIELDS = [("servers", "model_selection"), ("virtual_profiles", "entries")]
LIST_SCALARS = [5, "abc", 0, True, {"model": "qwen"}, 1e999]
LIST_BAD_ITEMS = [[None], [{}], [[]], [5], [True], ["", "x"], ["qwen", None], [{"no_model": "x"}]]


def _profiles() -> dict[str, str]:
    async def _go() -> dict[str, str]:
        async with get_session_factory()() as s:
            return {p.name: p.entries_json for p in (await s.exec(select(VirtualProfile))).all()}

    return asyncio.run(_go())


def _server_field(name: str, field: str):
    """One column of the row the import wrote, read back rather than trusted from the counter."""
    async def _run() -> object:
        async with get_session_factory()() as s:
            srv = (await s.exec(select(Server).where(Server.name == name))).first()
            return None if srv is None else getattr(srv, field)

    return asyncio.run(_run())


def _wipe_profiles() -> None:
    """The seed's profile section is guarded by `_table_empty(VirtualProfile)`, so a leftover row
    would silently stop the path under test from running at all."""
    async def _go() -> None:
        async with get_session_factory()() as s:
            await s.exec(delete(VirtualProfile))
            await s.commit()

    asyncio.run(_go())


@pytest.mark.parametrize("field", SWITCH_FIELDS)
def test_a_word_in_a_switch_field_is_refused_though_bool_accepts_it(field: str) -> None:
    """Every spelling `bool()` reads as True, including the ones that *say* false.

    The expectation is asserted because it is the fix: `bool("false") is True` is not a fact an
    operator can infer from a 200, and the sentence has to name what the field wanted. `"true"` is
    refused with the same words on purpose — a quoted boolean is a word, and accepting it while
    refusing `"no"` would make the door's rule depend on which word the operator typoed.
    """
    for value in SWITCH_WORDS:
        problems = entry_value_problems("servers", {"name": "a", field: value})
        assert [p[0] for p in problems] == [field], (field, value, problems)
        assert problems[0][2] == "true or false", (field, value, problems[0][2])


def test_a_real_boolean_and_the_empties_are_not_refused() -> None:
    """No document that worked before this ticket stops working: `true`, `false`, the numbers `bool()`
    already reads, an empty string, and `null` all import today and must keep importing. YAML's
    unquoted `yes`/`no`/`on`/`off` arrive as real booleans, so they are among these too."""
    for field in SWITCH_FIELDS:
        for value in (True, False, 0, 1, 0.0, "", None):
            assert entry_value_problems("servers", {"name": "a", field: value}) == [], (field, value)
    assert entry_value_refusal({"version": 2, "servers": [
        {"name": "a", "single_model_mode": False, "residency_enabled": True,
         "allow_nested_router": 0}]}) is None


@pytest.mark.parametrize("section,field", LIST_FIELDS)
@pytest.mark.parametrize("value", LIST_SCALARS)
def test_a_scalar_where_a_list_belongs_is_refused_rather_than_iterated(section: str, field: str,
                                                                       value) -> None:
    """`for x in 5` raises `TypeError`, which is not in #658's `except` — and that handler is in the
    door anyway, which never looked at this field. The value list is a scalar of every kind, including
    `True` (iterate it and Python says so) and `1e999`, which is `inf` by the time it arrives."""
    problems = entry_value_problems(section, {"name": "a", field: value})
    assert [p[0] for p in problems] == [field], (section, field, value, problems)
    assert problems[0][2] == "a list of model names", (section, field, value, problems[0][2])


@pytest.mark.parametrize("section,field", LIST_FIELDS)
@pytest.mark.parametrize("value", LIST_BAD_ITEMS)
def test_an_item_that_is_not_a_model_name_is_refused(section: str, field: str, value) -> None:
    """The second half, and the half that produced no error at all: a string iterated into
    one-character names, a dict `str()`-ed into a model literally called `{}`, a `null` into one
    called `None`. Each was measured stored, on a router that answered 200.

    Each case is a list holding one bad item, because a bare scalar is the other test's job and a
    bare `null` is the entry saying nothing. An empty list is absent from this list because it is not
    a mistake: `"entries": []` is #301's statement that the pool is empty.
    """
    problems = entry_value_problems(section, {"name": "a", field: value})
    assert [p[0] for p in problems] == [field], (section, field, value, problems)


def test_profile_params_are_validated_by_the_generation_params_rules() -> None:
    """#992: a virtual profile's config `params` takes the same rules as the model-params doors."""
    assert entry_value_problems("virtual_profiles", {
        "name": "a", "params": {"temperature": 0.5, "top_k": 10}}) == []
    for value in ("abc", [], 5, {"temperature": 99}, {"messages": []},
                  {"temperature": float("nan")}, {"chat_template_kwargs": {"x": float("inf")}}):
        problems = entry_value_problems("virtual_profiles", {"name": "a", "params": value})
        assert [p[0] for p in problems] == ["params"], (value, problems)
        assert problems[0][2] == "a JSON object of generation parameters"
    assert entry_value_refusal({"version": 2, "virtual_profiles": [
        {"name": "a", "entries": ["m"], "params": {"stream": True}}]}) is not None


def test_a_string_is_not_a_list_of_one_character_models() -> None:
    """The specific garbage the ticket was filed for: `model_selection: "abc"` stored
    `["a", "b", "c"]`, so a typoed quote ruled the one-letter names in or out of that machine's
    routing, and `entries: "abc"` gave a pool three members that no engine hosts. Both are refused.

    A list of names, and a list of `{model: …}` maps, are not: the second is the shape
    `_profile_entries` reads on the way out, so reading it as the name it carries is the round trip
    the export already implies.
    """
    assert entry_value_problems("servers", {"name": "a", "model_selection": "abc"})
    assert entry_value_problems("virtual_profiles", {"name": "a", "entries": "abc"})
    assert entry_value_problems("servers", {"name": "a", "model_selection": []}) == []
    assert entry_value_problems("virtual_profiles", {"name": "a", "entries": []}) == []
    assert entry_value_problems("virtual_profiles", {"name": "a", "entries": ["qwen", "llama"]}) == []
    assert entry_value_problems("virtual_profiles", {
        "name": "a", "entries": [{"model": "qwen"}]}) == []


def test_a_sharing_window_that_cannot_parse_is_refused_rather_than_dropped() -> None:
    """#693's field, and the reason its cast cannot be the check.

    `_share_window_list` drops a window it cannot parse — harmless for a model list, and for a sharing
    schedule the **widest** answer the field holds, because no schedule means shared around the clock. A
    document whose author wrote a restriction would then open the machine. So every item is checked: the
    day range, the `HH:MM` spelling, the window cap, and the list-and-item shapes around them.
    """
    problems = entry_value_problems("servers", {
        "name": "a", "share_windows": [{"days": [0], "start": "10pm", "end": "17:00"}]})
    assert [p[0] for p in problems] == ["share_windows"], problems
    assert "sharing windows" in problems[0][2], problems

    # An empty schedule is the entry saying "no schedule", not a mistake (#301's reading of `[]`).
    assert entry_value_problems("servers", {"name": "a", "share_windows": []}) == []
    assert entry_value_problems("servers", {"name": "a", "share_windows": [
        {"days": [0, 1], "start": "09:00", "end": "17:00"}]}) == []
    for value in (
        "09:00",  # a scalar is not a schedule
        5,
        [{"days": [], "start": "09:00", "end": "17:00"}],  # a window with no day shares nothing
        [{"days": [7], "start": "09:00", "end": "17:00"}],  # and 7 is not a weekday
        [{"start": "09:00", "end": "17:00"}],
        ["qwen"],
    ):
        assert entry_value_problems("servers", {"name": "a", "share_windows": value}), value


def test_the_seed_drops_a_window_it_cannot_read_rather_than_seeding_it_open() -> None:
    """The seed degrades instead of refusing (#658), which on this field is the dangerous direction.

    Dropping the **value** would create the server with no schedule — shared with everyone its scope
    reaches, from a file whose author had written a restriction. Dropping the **entry** creates nothing:
    the box boots, the good rows seed, and the machine this row describes stays as its owner left it.
    """
    _tables_ready()
    _wipe_servers()
    bad, good = _name("swbad"), _name("swgood")
    _write_seed({"version": 2, "servers": [
        {"name": bad, "connect_mode": "tunnel", "share_scope": "all",
         "share_windows": [{"days": [1], "start": "10pm", "end": "02:00"}]},
        {"name": good, "connect_mode": "tunnel", "max_concurrent": 2},
    ]})
    try:
        with capture_logs() as logs:
            asyncio.run(seed_config_from_yaml())
        skips = _entry_skips(logs)
        assert [e["field"] for e in skips] == ["share_windows"], skips
        names = _server_names()
        assert bad not in names, "an unreadable window must not seed a server with no schedule"
        assert good in names, "and the bad row must not cost the good one"
    finally:
        _remove_seed()


@pytest.mark.parametrize("door", [ADMIN_POST, SCOPED_POST])
@pytest.mark.parametrize("section,field,value", [
    ("servers", "single_model_mode", "false"),
    ("servers", "residency_enabled", "no"),
    ("servers", "allow_nested_router", "off"),
    ("servers", "model_selection", 5),
    ("servers", "model_selection", "abc"),
    ("servers", "share_windows", "09:00"),
    ("servers", "share_windows", [{"days": [1], "start": "10pm", "end": "02:00"}]),
    ("virtual_profiles", "entries", 5),
    ("virtual_profiles", "entries", "abc"),
])
def test_both_import_doors_refuse_the_shape_and_write_nothing(door: str, section: str, field: str,
                                                             value) -> None:
    """Face 1 and face 2 together, on both doors: the 500 and the half-apply.

    A valid entry is placed *before* the bad one so the assertion is about the row, not the status
    code — before this fix the good row had already committed when the `TypeError` climbed out, which
    is what #372's "nothing in this document was applied" promise forbids.
    """
    _tables_ready()
    good, bad = _name("ok787"), _name("bad787")
    with TestClient(app) as client:
        _login(client)
        doc: dict = {"version": 2, "servers": [
            {"name": good, "connect_mode": "tunnel", "max_concurrent": 3}]}
        entry = {"name": bad, field: value}
        if section == "servers":
            entry["connect_mode"] = "tunnel"
            doc["servers"].append(entry)
        else:
            doc["virtual_profiles"] = [entry]
        r = client.post(door, json=doc)
        assert r.status_code == 422, (door, field, value, r.status_code, r.text[:200])
        assert f"`{field}`" in r.text, r.text[:200]
        names = _server_names()
        assert good not in names, "a refused document must not have created its valid entry"
        assert bad not in names
        assert bad not in _profiles()


def test_a_switch_stores_the_value_the_document_meant() -> None:
    """The other half of the fix: what a valid boolean writes, read back from the row.

    `single_model_mode: false` is the case that matters most — #255 stamps `single_model_human_set_at`
    when a config document names the flag, so a value that arrived as the opposite did not merely
    misconfigure the machine, it opted that machine out of inference's correction permanently.
    """
    _tables_ready()
    name = _name("flags787")
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, json={"version": 2, "servers": [{
            "name": name, "connect_mode": "tunnel", "single_model_mode": False,
            "residency_enabled": True, "allow_nested_router": False}]})
        assert r.status_code == 200, r.text
        assert _server_field(name, "single_model_mode") is False
        assert _server_field(name, "residency_enabled") is True
        assert _server_field(name, "allow_nested_router") is False


def test_a_model_map_item_imports_as_the_name_it_carries() -> None:
    """`entries: [{model: qwen}]` used to store a pool member named `{'model': 'qwen'}`.

    That shape is this module's own reader (`_profile_entries` reads `entry.get("model")`), so the
    document form the export supports was the document form the import corrupted — and a pool whose
    members match no engine answers every request with a route gap while looking configured on the
    Virtual Models page.
    """
    _tables_ready()
    _wipe_profiles()
    name = _name("pool787")
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, json={"version": 2, "virtual_profiles": [
            {"name": name, "entries": [{"model": "qwen"}]}]})
        assert r.status_code == 200, r.text
        stored = json.loads(_profiles()[name])
        assert stored == [{"model": "qwen"}], stored


def test_an_explicit_empty_selection_or_pool_is_still_a_statement() -> None:
    """#301's rule untouched by the new kind: `"entries": []` clears the pool and `"model_selection":
    []` clears the selection, because an empty list is what the operator wrote, not an omission."""
    _tables_ready()
    _wipe_profiles()
    server, pool = _name("sel787"), _name("pool787")
    with TestClient(app) as client:
        _login(client)
        r = client.post(ADMIN_POST, json={"version": 2, "servers": [
            {"name": server, "connect_mode": "tunnel", "model_selection": ["a", "b"]}],
            "virtual_profiles": [{"name": pool, "entries": ["x", "y"]}]})
        assert r.status_code == 200, r.text
        assert json.loads(_server_field(server, "model_selection_json")) == ["a", "b"]
        assert json.loads(_profiles()[pool]) == [{"model": "x"}, {"model": "y"}]
        r = client.post(ADMIN_POST, json={"version": 2, "servers": [
            {"name": server, "model_selection": []}],
            "virtual_profiles": [{"name": pool, "entries": []}]})
        assert r.status_code == 200, r.text
        assert json.loads(_server_field(server, "model_selection_json")) == []
        assert json.loads(_profiles()[pool]) == []


def test_the_seed_boots_past_a_scalar_list_field_and_names_the_entry() -> None:
    """Face 3, which is why this was not merely a status-code ticket: `model_selection: 5` in
    `data/config.yaml` raised out of `seed_config_from_yaml`, into `main.py`'s lifespan, and the box
    printed `Application startup failed. Exiting.` — #658's failure returning through a field its
    table had not learned, recoverable only with shell access on the machine.

    The good row in the same file must still seed: one typoed value says nothing about the other rows.
    """
    _tables_ready()
    _wipe_servers()
    _wipe_profiles()
    good, bad = _name("keep787"), _name("brick787")
    _write_seed({"version": 2, "servers": [
        {"name": good, "connect_mode": "tunnel", "max_concurrent": 2},
        {"name": bad, "connect_mode": "tunnel", "model_selection": 5}]})
    try:
        with TestClient(app) as client:
            assert client.get("/login").status_code == 200
        names = _server_names()
        assert good in names, "the bad row must not cost the good one"
        assert bad not in names
    finally:
        _remove_seed()


def test_the_seed_drops_a_scalar_pool_membership_and_says_which_field() -> None:
    """The same drop for the profile section, named: `config_seed_entry_skipped` carries the field and
    the value as written, so the operator can find the line in the file."""
    _tables_ready()
    _wipe_servers()
    _wipe_profiles()
    good, bad = _name("keeppool"), _name("badpool")
    _write_seed({"version": 2, "virtual_profiles": [
        {"name": good, "entries": ["m1"]},
        {"name": bad, "entries": "abc"}]})
    try:
        with capture_logs() as logs:
            asyncio.run(seed_config_from_yaml())
        skips = _entry_skips(logs)
        assert [e["field"] for e in skips] == ["entries"], skips
        assert skips[0]["found"] == "'abc'"
        assert skips[0]["expected"] == "a list of model names"
        assert bad in skips[0]["entry"]
        profiles = _profiles()
        assert good in profiles and bad not in profiles
        assert json.loads(profiles[good]) == [{"model": "m1"}]
    finally:
        _remove_seed()
