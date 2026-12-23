"""#502: a model row carries which thinking levels it takes, and who said so.

Three layers get tested here, because the ticket's value is in all three and each fails differently:

* the accessor (`reasoning.py`) — a stored blob that cannot be read must read as *nothing known*, never
  as *no levels*, because those are different answers and one of them removes a working menu;
* the write path (`reasoning_for_cycle`) — the operator's declaration survives an engine read, and a
  cycle that learned nothing leaves the row alone;
* the REST surface — replace-not-merge, `{}` as the only clear, a refused write storing nothing, and the
  non-owner declaration landing in the server's edit trail like a capability declaration does (#273 D).
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    EDIT_SOURCE_REST,
    ConnectMode,
    Server,
    ServerEdit,
    ServerModel,
    User,
    utcnow,
)
from buncha_ai.proxy.advertised import advertised_reasoning_levels
from buncha_ai.proxy.discovery import reasoning_for_cycle
from buncha_ai.reasoning import (
    MAX_LEVELS,
    ReasoningError,
    levels_from_template_caps,
    levels_json,
    levels_view,
    offered_levels,
    parse_levels,
    validate_levels,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59998"


# --------------------------------------------------------------------------- helpers


def _login(client: TestClient) -> None:
    client.get("/login")
    client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )


def _admin_id() -> int:
    async def _go() -> int:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as s:
            row = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _seed_server(name: str, owner_id: int) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _seed_model(server_id: int, model_id: str, levels_json_value: str = "{}") -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = ServerModel(server_id=server_id, model_id=model_id,
                              reasoning_levels_json=levels_json_value)
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return row.id

    return asyncio.run(_go())


def _stored(row_id: int) -> str:
    async def _go() -> str:
        async with get_session_factory()() as s:
            row = await s.get(ServerModel, row_id)
            assert row is not None
            return row.reasoning_levels_json

    return asyncio.run(_go())


def _edits(server_id: int) -> list[str]:
    """Every `serveredit` sentence recorded for one server, flattened.

    `changes_json` is a list of plain sentences written for the owner rather than for a parser
    (#243 D), so the assertion reads the same text the owner would see on their card.
    """
    async def _go() -> list[str]:
        async with get_session_factory()() as s:
            rows = (await s.exec(
                select(ServerEdit).where(ServerEdit.server_id == server_id)
            )).all()
            out: list[str] = []
            for r in rows:
                out.extend(json.loads(r.changes_json))
            return out

    return asyncio.run(_go())


def _export(client: TestClient) -> dict:
    r = client.get("/admin/api/v1/config?format=json")
    assert r.status_code == 200, r.text
    return r.json()


def _import(client: TestClient, doc: dict) -> dict:
    r = client.post("/admin/api/v1/config?format=json", json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _caps(doc: dict) -> dict[tuple[str, str], dict]:
    return {(e["server"], e["model"]): e for e in doc.get("model_capabilities", [])}


def _levels_of(server_name: str, model_id: str) -> str:
    """The blob a row holds now — the ground truth, not what an endpoint echoed back."""
    async def _go() -> str:
        async with get_session_factory()() as s:
            srv = (await s.exec(select(Server).where(Server.name == server_name))).first()
            assert srv is not None and srv.id is not None
            row = (await s.exec(select(ServerModel).where(
                ServerModel.server_id == srv.id, ServerModel.model_id == model_id))).first()
            assert row is not None
            return row.reasoning_levels_json

    return asyncio.run(_go())


def _drop(servers: list[str]) -> None:
    """Tombstone seeded servers and delete their rows, so a later test's export is not polluted."""
    async def _go() -> None:
        async with get_session_factory()() as s:
            for name in servers:
                srv = (await s.exec(select(Server).where(Server.name == name))).first()
                if srv is None or srv.id is None:
                    continue
                for row in (await s.exec(
                    select(ServerModel).where(ServerModel.server_id == srv.id))).all():
                    await s.delete(row)
                srv.deleted_at = utcnow()
                s.add(srv)
                await s.commit()

    return asyncio.run(_go())


# --------------------------------------------------------------------------- accessor


def test_an_unreadable_blob_reads_as_nothing_known_and_not_as_no_levels():
    """The two absences are different answers, and the dangerous one is the one that deletes a menu."""
    for broken in ("", None, "not json", "[]", "null", '{"levels": "low"}'):
        parsed = parse_levels(broken)
        assert not parsed.known, broken
        assert parsed.levels == [] and parsed.default is None

    # A real answer that the model takes no levels keeps its source, so it stays distinguishable from
    # the silence above even though both have an empty menu.
    stored = parse_levels('{"levels": [], "source": "engine-read"}')
    assert stored.known and not stored.levels and stored.source == "engine-read"


def test_a_partial_or_hand_edited_blob_keeps_everything_it_can_read():
    parsed = parse_levels(
        '{"levels": ["low", 5, "", "high", "low"], "default": "high", "bogus": 1, "source": "declared"}'
    )
    assert parsed.levels == ["low", "high"], "non-strings and repeats dropped, engine order kept"
    assert parsed.default == "high" and parsed.source == "declared"


def test_the_off_spelling_is_derived_from_the_list_and_never_stored_separately():
    """llama.cpp #32763 made `none` a probed candidate, so the list already carries the fact (#502)."""
    assert parse_levels('{"levels": ["none"], "source": "engine-read"}').supports_off
    assert not parse_levels('{"levels": ["low", "high"], "source": "engine-read"}').supports_off
    assert "off" not in json.loads(levels_json(["none"], None, [], "engine-read"))


def test_the_serializer_is_key_stable_so_an_unchanged_menu_does_not_churn_the_row():
    first = levels_json(["low", "medium"], "medium", ["minimal"], "engine-read")
    assert first == levels_json(["low", "medium"], "medium", ["minimal"], "engine-read")
    # An empty rejected list is absent, not `[]`: llama.cpp fills that key only once a level rendered,
    # so writing it empty would claim a fact the engine never stated.
    assert "rejected" not in json.loads(levels_json(["low"], None, [], "engine-read"))


def test_levels_from_template_caps_distinguishes_an_answer_from_an_absence():
    """Strata 0.1.65 answers the object's booleans and no level list (#501, measured on `apoc`)."""
    assert levels_from_template_caps(
        {"supports_tools": True, "supports_preserve_reasoning": True}) is None
    assert levels_from_template_caps(None) is None

    learned = levels_from_template_caps(
        {"reasoning_effort_levels": ["low", "medium", "xhigh"],
         "reasoning_effort_rejected": ["minimal"]})
    assert learned is not None and learned.source == "engine-read"
    assert learned.levels == ["low", "medium", "xhigh"] and learned.rejected == ["minimal"]

    # A present-but-empty menu is the engine saying "this template takes none", which is an answer.
    empty = levels_from_template_caps({"reasoning_effort_levels": []})
    assert empty is not None and empty.levels == []


def test_a_submitted_blob_is_refused_rather_than_normalized_into_a_wrong_menu():
    for bad in (
        ["low"],                                        # not an object
        {"levels": "low"},                              # not a list
        {"levels": [1, 2]},                             # names, not numbers
        {"levels": ["low"], "source": "declared"},      # provenance is the route's to set
        {"levels": ["low"], "default": "ultra"},        # a default the menu cannot offer
        {"levels": ["low"], "thinking": True},          # a key no reader knows
    ):
        try:
            validate_levels(bad, field="reasoning")
        except ReasoningError:
            continue
        raise AssertionError(f"accepted {bad!r}")

    # An empty object is the clear and is valid; a declared empty menu is an answer, and both are kept
    # apart downstream by `source`.
    assert validate_levels({}, field="reasoning") == {}
    assert validate_levels({"levels": []}, field="reasoning") == {"levels": []}

    # Bound checked on the way in, so a caller learns its write was refused rather than reading back a
    # menu that silently lost its tail.
    many = [f"level{i}" for i in range(MAX_LEVELS + 5)]
    try:
        validate_levels({"levels": many}, field="reasoning")
        raise AssertionError("a menu above the bound was accepted")
    except ReasoningError as exc:
        assert str(MAX_LEVELS) in str(exc)


def test_levels_view_names_the_source_because_the_two_means_differ():
    assert levels_view(parse_levels("{}")) == ""
    line = levels_view(parse_levels('{"levels": ["low"], "source": "declared"}'))
    assert "low" in line and "declared" in line


# --------------------------------------------------------------------------- write path


def test_an_operators_declaration_survives_an_engine_read():
    """The whole reason provenance travels in the blob: a health cycle must not delete the operator."""
    declared = levels_json(["low", "high"], "high", [], "declared")
    engine = {"reasoning_effort_levels": ["low", "medium", "xhigh"]}

    assert reasoning_for_cycle(declared, engine) == declared
    # And it survives the cycle that learns nothing too — which is the same result for a different
    # reason, so both branches are pinned deliberately.
    assert reasoning_for_cycle(declared, None) == declared


def test_a_cycle_that_learned_nothing_leaves_a_stored_engine_read_alone():
    """#218's discipline, restated for levels: absence is *nothing learned*, not *none*."""
    stored = levels_json(["low", "medium"], None, [], "engine-read")
    assert reasoning_for_cycle(stored, None) == stored
    assert reasoning_for_cycle(stored, {"supports_tools": True}) == stored


def test_a_cycle_that_read_a_menu_stores_it_as_an_engine_read():
    blob = json.loads(reasoning_for_cycle(
        "{}", {"reasoning_effort_levels": ["low", "medium"], "reasoning_effort_rejected": ["none"]}))
    assert blob["levels"] == ["low", "medium"] and blob["source"] == "engine-read"
    assert blob["rejected"] == ["none"]


def test_a_new_row_with_nothing_to_learn_starts_unknown_rather_than_empty():
    assert reasoning_for_cycle(None, None) == "{}"
    assert not parse_levels(reasoning_for_cycle(None, None)).known


# --------------------------------------------------------------------------- REST surface


def test_declaring_levels_sets_the_source_and_reports_it_back_apart_from_the_engine():
    with TestClient(app) as client:
        _login(client)
        admin = _admin_id()
        server = _seed_server("levels-1", admin)
        row = _seed_model(server, "qwen-levels")

        patch = client.patch(f"/admin/api/v1/model-capabilities/{row}", json={
            "reasoning": {"levels": ["low", "medium", "xhigh"], "default": "xhigh",
                          "rejected": ["minimal"]},
        })
        assert patch.status_code == 200, patch.text
        body = patch.json()
        assert body["reasoning_levels"] == ["low", "medium", "xhigh"]
        assert body["reasoning_default"] == "xhigh"
        assert body["reasoning_rejected"] == ["minimal"]
        assert body["reasoning_source"] == "declared"
        # The capability layers are untouched: a levels declaration is not a capability write.
        assert body["declared"] == {} and body["reported"] == {}

        listed = client.get("/admin/api/v1/model-capabilities").json()
        mine = [r for r in listed if r["id"] == row]
        assert mine and mine[0]["reasoning_source"] == "declared"


def test_an_omitted_reasoning_key_leaves_the_menu_and_only_the_present_scope_moves():
    with TestClient(app) as client:
        _login(client)
        server = _seed_server("levels-2", _admin_id())
        row = _seed_model(server, "qwen-keep",
                          levels_json_value=levels_json(["low"], None, [], "declared"))

        assert client.patch(f"/admin/api/v1/model-capabilities/{row}",
                            json={"declared": {"tools": True}}).status_code == 200
        assert json.loads(_stored(row))["levels"] == ["low"], "a capability write must not touch levels"


def test_an_empty_object_clears_the_menu_back_to_unknown():
    """`{}` is the clear, and *cleared* is *unknown* — not a declared empty menu, which is an answer."""
    with TestClient(app) as client:
        _login(client)
        server = _seed_server("levels-3", _admin_id())
        row = _seed_model(server, "qwen-clear",
                          levels_json_value=levels_json(["low", "high"], "high", [], "declared"))

        out = client.patch(f"/admin/api/v1/model-capabilities/{row}", json={"reasoning": {}}).json()
        assert out["reasoning_levels"] == [] and out["reasoning_source"] is None
        assert not parse_levels(_stored(row)).known


def test_a_refused_levels_write_stores_nothing_at_all():
    with TestClient(app) as client:
        _login(client)
        server = _seed_server("levels-4", _admin_id())
        row = _seed_model(server, "qwen-refuse",
                          levels_json_value=levels_json(["low"], None, [], "engine-read"))

        bad = client.patch(f"/admin/api/v1/model-capabilities/{row}",
                           json={"reasoning": {"levels": ["low"], "default": "ultra"}})
        assert bad.status_code == 400, bad.text
        assert json.loads(_stored(row))["source"] == "engine-read", "a refused write must not move source"


# --------------------------------------------------------------------------- config document


def test_a_declared_menu_round_trips_through_the_config_document_and_an_engine_read_does_not():
    """#144's round-trip, extended to levels: an operator's word travels, a probe's answer does not.

    The asymmetry is the whole point of the section. A declared menu is the only thing a row on `apoc`
    or oMLX will ever know, so a fleet exported without it would have to be re-typed by hand; an
    `engine-read` menu is re-derived by the next health cycle, so exporting it would let an import
    pose a machine's observation as a human claim (#64 says what that costs: the claim then outranks
    the read it contradicts, until the read overwrites it again).
    """
    suffix = uuid.uuid4().hex[:8]
    a = f"cfglvl-{suffix}"
    declared_model, engine_model = f"lvl-declared-{suffix}", f"lvl-engine-{suffix}"
    server = _seed_server(a, _admin_id())
    declared_row = _seed_model(
        server, declared_model,
        levels_json_value=levels_json(["low", "medium", "xhigh"], "xhigh", ["minimal"], "declared"))
    _seed_model(server, engine_model, levels_json_value=levels_json(["low"], None, [], "engine-read"))
    try:
        with TestClient(app) as c:
            _login(c)
            entry = _caps(_export(c))[(a, declared_model)]
            assert entry["reasoning"] == {
                "levels": ["low", "medium", "xhigh"], "default": "xhigh", "rejected": ["minimal"]}
            assert (a, engine_model) not in _caps(_export(c)), \
                "a row that holds only a probe's answer exports nothing, as a probe-only overlay does"

            # Clear it on the card, then bring it back from the document that recorded it.
            assert c.patch(f"/admin/api/v1/model-capabilities/{declared_row}",
                           json={"reasoning": {}}).status_code == 200
            assert _levels_of(a, declared_model) == "{}"
            assert _import(c, {"model_capabilities": [entry]})["capabilities_updated"] >= 1
            blob = json.loads(_levels_of(a, declared_model))
            assert blob["levels"] == ["low", "medium", "xhigh"] and blob["default"] == "xhigh"
            assert blob["source"] == "declared", "an import declares; it never claims to be a read"

            # Re-applying the same document is a no-op the export cannot see.
            again = _import(c, {"model_capabilities": [entry]})
            assert again["capabilities_updated"] >= 1
            assert _caps(_export(c))[(a, declared_model)]["reasoning"] == entry["reasoning"]
    finally:
        _drop([a])


def test_an_entry_with_a_bad_menu_is_skipped_whole_and_moves_nothing():
    """A levels mistake skips the *entry*, like an unknown flag: the row keeps both its flags and its menu.

    Half-applying is the failure worth a test for. An entry that carries good `declared` tags and a menu
    whose default is not in the menu would otherwise leave the model tagged for tools and stripped of the
    levels an operator was relying on, which is exactly the half-fact #502 exists to prevent.
    """
    suffix = uuid.uuid4().hex[:8]
    a = f"cfglvlskip-{suffix}"
    model = f"lvl-skip-{suffix}"
    server = _seed_server(a, _admin_id())
    _seed_model(server, model, levels_json_value=levels_json(["low"], None, [], "declared"))
    try:
        with TestClient(app) as c:
            _login(c)
            out = _import(c, {"model_capabilities": [{
                "server": a, "model": model,
                "declared": {"tools": True},
                "reasoning": {"levels": ["low"], "default": "ultra"},
            }]})
            assert out["capabilities_skipped"] >= 1, out
            assert json.loads(_levels_of(a, model)) == json.loads(
                levels_json(["low"], None, [], "declared")), "a refused entry must not touch the menu"
            async def _overlay_untouched() -> dict:
                async with get_session_factory()() as s:
                    srv = (await s.exec(select(Server).where(Server.name == a))).first()
                    r = (await s.exec(select(ServerModel).where(
                        ServerModel.server_id == srv.id, ServerModel.model_id == model))).first()
                    return json.loads(r.capability_overlay_json)
            assert asyncio.run(_overlay_untouched()) == {}, \
                "the row never had a declared tag, and the entry that would have given it one was refused"
    finally:
        _drop([a])


def test_an_admins_levels_declaration_on_a_foreign_model_names_old_and_new_in_the_trail():
    """#273 D: a declaration decides what a picker offers, so a non-owner write cannot be silent."""
    with TestClient(app) as client:
        _login(client)

        async def _other_owner() -> int:
            async with get_session_factory()() as s:
                other = User(username="levels-foreign", password_hash="x", is_admin=False)
                s.add(other)
                await s.commit()
                await s.refresh(other)
                srv = Server(owner_id=other.id, name="levels-5", connect_mode=ConnectMode.direct,
                             engine_url=DEAD_ENGINE)
                s.add(srv)
                await s.commit()
                await s.refresh(srv)
                row = ServerModel(server_id=srv.id, model_id="qwen-trail",
                                  reasoning_levels_json=levels_json(["low"], None, [], "engine-read"))
                s.add(row)
                await s.commit()
                await s.refresh(row)
                return int(srv.id), int(row.id)

        server, row = asyncio.run(_other_owner())
        assert client.patch(f"/admin/api/v1/model-capabilities/{row}",
                            json={"reasoning": {"levels": ["low", "high"]}}).status_code == 200

        trail = [s for s in _edits(server) if "thinking levels" in s]
        assert trail, f"no levels line in the edit trail: {_edits(server)}"
        assert "qwen-trail" in trail[0] and "low" in trail[0] and "high" in trail[0]
        assert "(from engine-read)" in trail[0] and "(from declared)" in trail[0]

        async def _notice_exists() -> bool:
            async with get_session_factory()() as s:
                rows = (await s.exec(
                    select(ServerEdit).where(ServerEdit.server_id == server)
                )).all()
                return any(r.source == EDIT_SOURCE_REST for r in rows)

        assert asyncio.run(_notice_exists())


# --------------------------------------------------------------------------- #503: the client-facing menu

# In-memory rows: `offered_levels` reads two columns and nothing else, so these tests need no server,
# no database and no engine — they are testing a rule, not a round trip.
def _row(levels: list[str] | None, *, rejected: list[str] | None = None,
         source: str = "engine-read") -> ServerModel:
    """A model row holding one levels blob. `levels` None means the row says nothing at all."""
    blob = "{}" if levels is None else levels_json(levels, None, rejected, source)
    return ServerModel(server_id=1, model_id="m", reasoning_levels_json=blob)


def test_an_id_spanning_two_hosts_offers_only_the_level_both_take():
    """The menu is an intersection, because the client cannot choose which host gets its request.

    This is the rule #503 cannot borrow from `advertised_view`, which merges a capability the other
    way on purpose: any host claiming `tools` makes the id offer tools, since a request needing tools
    can be routed to the host that has them. A thinking level is not like that — routing does not ask
    the client which machine it wants — so a menu unioned from two hosts is a variant that fails on
    whichever host does not take it.
    """
    a = _row(["low", "medium", "xhigh"])
    b = _row(["low", "high"])
    menu, off = offered_levels([a, b])
    assert menu == ["low"], f"only the shared level survives: {menu}"
    assert off is False


def test_the_wire_offer_is_the_stored_menu_with_the_admin_names():
    """#1031: the listing key mirrors the admin row's names, so one fact has one spelling.

    `offered_levels` answers `(menu, off)` for the picker; a client reading JSON wants the four facts
    #502 stores, under the names `GET /admin/api/v1/models` already uses. Asserted together because the
    two surfaces are the thing a client compares — a picker offering `medium` while the wire says
    `["medium"]` under a different key is a bug nobody can see from either side alone.
    """
    row = ServerModel(
        server_id=1, model_id="m",
        reasoning_levels_json=levels_json(["low", "medium", "none"], "medium", ["minimal"], "declared"),
    )
    assert advertised_reasoning_levels([row]) == {
        "levels": ["low", "medium"], "off": True, "default": "medium", "rejected": ["minimal"]
    }

    # An engine that answered "takes none" is an answer, not an absence (#66): the two must stay apart
    # on the wire, because `null` tells a client to go ask and `[]` tells it there is nothing to ask.
    empty = ServerModel(server_id=1, model_id="m",
                        reasoning_levels_json=levels_json([], None, [], "engine-read"))
    assert advertised_reasoning_levels([empty]) == {
        "levels": [], "off": False, "default": None, "rejected": []
    }
    assert advertised_reasoning_levels([_row(None)]) is None, "a row that never answered says nothing"
    assert advertised_reasoning_levels([]) is None, "no rows at all is not an empty menu"


def test_a_shared_default_is_reported_only_when_every_host_agrees():
    """Two machines with two defaults is not one default, because routing picks the machine, not the caller.

    `levels` is an intersection, and a default cannot be: setting nothing on a pool gets whichever host
    answers, so naming one host's default as the pool's would tell a caller what it gets on a machine it
    may never reach. `rejected` is the other way round — a refusal on any host is a refusal the caller
    may meet — so it is the union.
    """
    a = ServerModel(server_id=1, model_id="m",
                    reasoning_levels_json=levels_json(["low", "high"], "low", [], "engine-read"))
    b = ServerModel(server_id=2, model_id="m",
                    reasoning_levels_json=levels_json(["low", "high"], "high", ["minimal"],
                                                      "engine-read"))
    assert advertised_reasoning_levels([a, b]) == {
        "levels": ["low", "high"], "off": False, "default": None, "rejected": ["minimal"]
    }
    assert advertised_reasoning_levels([a, a])["default"] == "low", "two hosts that agree do say one word"


def test_one_host_that_says_nothing_withdraws_the_whole_menu():
    """Absence is unknown, not agreement (#64), so an unprobed host is not a silent yes.

    Skipping the unknown row would promise `#medium` on behalf of a machine that may raise on it. The
    strict version costs a client a variant it might have used; the lenient version sends it a request
    the engine refuses, and the refusal arrives as a failed turn in somebody's conversation. Deliberate.
    """
    known, silent = _row(["low", "medium"]), _row(None)
    assert offered_levels([known, silent]) == ([], False)
    assert offered_levels([silent, known]) == ([], False), "row order must not decide"
    # The same row alone still offers its menu: the strictness is about *spanning* hosts.
    assert offered_levels([known]) == (["low", "medium"], False)


def test_a_level_every_host_rejects_is_withdrawn_even_if_every_host_lists_it():
    """`levels` and `rejected` are different reads, and a name in both means the engine raises on it.

    llama.cpp #32763 lists candidates and probes them, so a name can reach the row as both an offered
    candidate and a confirmed rejection. Offering it anyway is exactly the failure #502 exists to
    remove — a picker that advertises a level the template 400s on — and here the picker would be the
    router itself.
    """
    both = _row(["low", "minimal"], rejected=["minimal"])
    same = _row(["low", "minimal"], rejected=["minimal"])
    assert offered_levels([both, same]) == (["low"], False)
    # Rejection on one host withdraws it for the id, though: the other host's yes does not cover it.
    assert offered_levels([both, _row(["low", "minimal"])]) == (["low"], False)


def test_the_off_spelling_becomes_a_flag_and_never_a_level_of_its_own():
    """`none` is evidence about switching thinking off, and the card says that with `toggle` (#503).

    Left in the menu it would arrive as a `#none` variant *and* a toggle, so the picker would offer
    one fact twice — the same reason #502 derives `supports_off` from the list instead of storing a
    second field beside it.
    """
    menu, off = offered_levels([_row(["none", "low", "medium"])])
    assert off is True and menu == ["low", "medium"], (menu, off)

    # One host without the spelling is enough: a toggle that fails on half the pool is not a toggle.
    assert offered_levels([_row(["none", "low"]), _row(["low"])]) == (["low"], False)
    # …and a host that *rejects* it does not count as evidencing it either.
    assert offered_levels([_row(["none", "low"]),
                           _row(["none", "low"], rejected=["none"])]) == (["low"], False)


def test_rows_nothing_at_all_offer_nothing_at_all():
    assert offered_levels([]) == ([], False)
